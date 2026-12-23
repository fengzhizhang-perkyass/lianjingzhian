"""ERC-20 CSV 校验、隔离及有序资金事件流。"""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from collections import Counter
from decimal import Decimal
from pathlib import Path

from .config import ADDRESS, HASH, JobError, epoch, utc
from .engine import Transfer


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class CsvStore:
    def __init__(self, config, directory, progress=lambda message: None):
        self.config = config
        self.directory = Path(directory)
        self.progress = progress
        self.assets = {a["asset_id"]: a for a in config["assets"]}
        self.contracts = {a["contract"]: a for a in config["assets"]}
        self.db_path = self.directory / "prepared.sqlite"
        self.db = sqlite3.connect(self.db_path)
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA synchronous=OFF")
        self.db.execute(
            "CREATE TABLE events (block INTEGER, idx INTEGER, ts INTEGER, tx TEXT, "
            "token TEXT, src TEXT, dst TEXT, raw TEXT, line INTEGER, "
            "UNIQUE(block,idx), UNIQUE(tx,idx))"
        )
        self.counts = Counter()
        self.observed = []

    def import_events(self):
        """流式读取；完全重复去重，异常行隔离，身份冲突时停止发布。"""
        cfg = self.config
        mapping = cfg["source"]["field_map"]
        start, end = cfg["_window"]["start"], cfg["_window"]["end"]
        rejected_path = self.directory / "rejected.csv"
        low = high = None
        with rejected_path.open("w", encoding="utf-8-sig", newline="") as errors:
            rejected = csv.writer(errors)
            rejected.writerow(["source", "source_row", "reason"])
            with Path(cfg["source"]["path"]).open(encoding="utf-8-sig", newline="") as source:
                reader = csv.DictReader(source)
                headers = reader.fieldnames or []
                if len(headers) != len(set(headers)):
                    raise JobError("CSV 表头存在重复列名")
                missing = set(mapping.values()) - set(headers)
                if missing:
                    raise JobError(f"CSV 缺少映射字段：{sorted(missing)}")
                for line, original in enumerate(reader, 2):
                    self.counts["input_rows"] += 1
                    if self.counts["input_rows"] > cfg["resources"]["max_input_rows"]:
                        raise JobError("输入记录超过资源上限，未截取数据继续追踪")
                    if line % 50000 == 0:
                        self.progress(f"已读取 {line - 1:,} 条记录")
                    try:
                        if None in original or any(x is None for x in original.values()):
                            raise ValueError("字段数与表头不一致")
                        row = {key: original[value] for key, value in mapping.items()}
                        contract = row["token_address"].strip().lower()
                        if not ADDRESS.fullmatch(contract):
                            raise ValueError("代币合约格式无效")
                        if contract not in self.contracts:
                            self.counts["outside_assets"] += 1
                            continue
                        asset = self.contracts[contract]
                        ts = self.parse_time(row["event_time"])
                        if not 0 <= ts <= 253402300799:
                            raise ValueError("请以 Unix 秒填写时间")
                        if not start <= ts < end:
                            self.counts["outside_window"] += 1
                            continue
                        block, idx, raw = (int(row[k]) for k in ("block_number", "log_index", "amount_raw"))
                        tx, sender, recipient = (
                            row[k].strip().lower() for k in ("tx_hash", "from_address", "to_address")
                        )
                        if not (
                            0 < block < 2**63
                            and 0 <= idx < 2**63
                            and 0 <= raw < 2**256
                            and HASH.fullmatch(tx)
                            and ADDRESS.fullmatch(sender)
                            and ADDRESS.fullmatch(recipient)
                        ):
                            raise ValueError("区块、索引、金额、哈希或地址格式无效")
                        # 拒绝在进入算法前已发生金额舍入的输入。
                        if Decimal(raw).scaleb(-asset["decimals"]).scaleb(asset["decimals"]) != raw:
                            raise ValueError("原始金额超出计算精度，请提高 arithmetic.precision")
                        values = (
                            block,
                            idx,
                            ts,
                            tx,
                            asset["asset_id"],
                            sender,
                            recipient,
                            str(raw),
                            line,
                        )
                        try:
                            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)", values)
                        except sqlite3.IntegrityError:
                            previous = self.db.execute(
                                "SELECT * FROM events WHERE (block=? AND idx=?) OR (tx=? AND idx=?)",
                                (block, idx, tx, idx),
                            ).fetchall()
                            if len(previous) == 1 and tuple(previous[0][:-1]) == values[:-1]:
                                self.counts["duplicate_rows"] += 1
                                continue
                            raise JobError(
                                f"代币表第 {line} 行事件身份冲突，同一区块日志或交易日志内容不一致"
                            )
                        self.counts["loaded_rows"] += 1
                        self.counts[asset["asset_id"]] += 1
                        self.counts["zero_transfer_rows"] += raw == 0
                        self.counts["self_transfer_rows"] += sender == recipient
                        low = ts if low is None else min(low, ts)
                        high = ts if high is None else max(high, ts)
                    except JobError:
                        raise
                    except (ValueError, TypeError, KeyError, AttributeError) as exc:
                        self.counts["rejected_rows"] += 1
                        rejected.writerow(["tokens", line, str(exc)])
        self.db.commit()
        if not self.counts["loaded_rows"]:
            raise JobError("所选资产和追踪窗口内没有数据")
        self.observed = [utc(low), utc(high)]
        # 顺序校验覆盖全部准备事件，validate 命令也执行，不等到归因阶段。
        for n, _ in enumerate(self.ordered_events()):
            if n % 100000 == 0:
                self.progress(f"已核对 {n:,} 条转账顺序")
        return dict(self.counts)

    def parse_time(self, value):
        encoding = self.config["source"]["time_encoding"]
        if encoding == "iso8601":
            return epoch(value)
        number = int(value)
        if encoding == "unix_milliseconds":
            if number % 1000:
                raise ValueError("本版只接受整秒事件；毫秒值不能含小数秒")
            return number // 1000
        return number

    def transfer(self, row):
        asset = self.assets[row[4]]
        return Transfer(*row, asset["symbol"], asset["contract"], asset["decimals"])

    def ordered_events(self):
        block = block_time = previous_time = last_tx = None
        hashes = set()
        for row in self.db.execute("SELECT * FROM events ORDER BY block,idx"):
            transfer = self.transfer(row)
            if transfer.block != block:
                if previous_time is not None and transfer.epoch < previous_time:
                    raise JobError("区块时间发生逆序")
                block, block_time, previous_time = transfer.block, transfer.epoch, transfer.epoch
                hashes.clear()
                last_tx = None
            if transfer.epoch != block_time:
                raise JobError(f"区块 {block} 包含不一致的时间")
            if transfer.tx != last_tx:
                if transfer.tx in hashes:
                    raise JobError(f"区块 {block} 的同交易日志不是连续区段")
                hashes.add(transfer.tx)
                last_tx = transfer.tx
            yield transfer
