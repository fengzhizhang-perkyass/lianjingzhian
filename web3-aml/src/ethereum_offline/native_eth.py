"""本地原生 ETH：磁盘关联、完整调用树校验及标准资金事件。

原始调用树与真正的资金动作使用不同的资源限制。大字段仅保存
业务规则需要的调用输入，其余保留长度及摘要；CSV 始终只读。
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import sqlite3
from time import perf_counter
from collections import Counter
from pathlib import Path

from .config import ADDRESS, HASH, JobError, utc, write_json
from .engine import Transfer
from .eth_input import (
    NATIVE_ASSET,
    UNKNOWN_BUSINESS,
    UNISWAP_V2_ROUTER,
    WETH9,
    unix_seconds,
    validate_block_times,
    csv_rows,
    decode_v2_swap,
    explicit_status,
    funds_action,
    path_key,
    path_text,
    trace_path,
)
from .sources import CsvStore, sha256

FIELDS = {
    "transactions": "event_time block_number transaction_index tx_hash from_address to_address amount_raw input gas_price".split(),
    "receipts": "tx_hash tx_status contract_address gas_used".split(),
    "traces": "tx_hash trace_address subtraces from_address to_address amount_raw trace_type call_type trace_status error input".split(),
    "tokens": "tx_hash log_index token_address from_address to_address amount_raw".split(),
}


def native_source(source, resolve_path):
    """由统一配置入口调用，所有输入路径均相对任务文件解析。"""
    if source.get("adapter") != "csv":
        raise JobError("原生 ETH 当前只支持本地 CSV")
    for key in ("path", "receipts_path", "traces_path"):
        source[key] = resolve_path(source.get(key, ""))
        if not Path(source[key]).is_file():
            raise JobError(f"ETH {key} 不存在或不是文件")
    source.setdefault("time_encoding", "unix_seconds")
    if source["time_encoding"] != "unix_seconds":
        raise JobError("ETH 仅接受原始 Unix 秒：time_encoding=unix_seconds")
    if "time_calibration" in source:
        raise JobError("时间校准已移除，请删除 source.time_calibration 并使用原始 Unix 秒数据")
    for name in ("transactions", "receipts", "traces"):
        key = "field_map" if name == "transactions" else name + "_field_map"
        mapping = source.setdefault(key, {field: field for field in FIELDS[name]})
        if not set(FIELDS[name]) <= set(mapping) or len(set(mapping.values())) != len(mapping):
            raise JobError(f"ETH {name} 字段映射缺失或重复")
    return source


class NativeEthStore(CsvStore):
    """与 ERC-20 存储接口一致，原始表始终在 SQLite 中关联。"""

    def __init__(self, config, directory, progress=lambda message: None):
        self.config, self.directory, self.progress = config, Path(directory), progress
        self.assets = {a["asset_id"]: a for a in config["assets"]}
        self.db_path = self.directory / "native_prepared.sqlite"
        self.db = sqlite3.connect(self.db_path)
        self.db.executescript(
            "PRAGMA auto_vacuum=FULL; PRAGMA temp_store=MEMORY; PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
            f"PRAGMA cache_size=-{config.get('preparation', {}).get('sqlite_cache_mb', 256) * 1024};"
        )
        self.counts, self.observed = Counter(), []
        self.blocks = {}
        self.batch_size = config.get("preparation", {}).get("batch_size", 10000)
        self.pending = {}
        self.stages = {}
        self.event_buffer, self.detail_buffer = [], []
        self.phase_times = {}

    def rows(self, name, path=None, fields=None):
        source, limits = self.config["source"], self.config["resources"]
        keys = {
            "transactions": "path",
            "receipts": "receipts_path",
            "traces": "traces_path",
        }
        mapping = "field_map" if name == "transactions" else name + "_field_map"
        phase_started = perf_counter()
        for number, row in csv_rows(
            path or source[keys[name]],
            fields or source[mapping],
            limits["max_raw_traces"] if name == "traces" else limits["max_input_rows"],
            limits["max_csv_field_chars"],
            self.progress,
            self.counts,
            name,
        ):
            if number % 100000 == 0:
                self.flush_all()
                self.db.commit()
                if shutil.disk_usage(self.directory).free < limits["min_free_disk_bytes"]:
                    raise JobError("可用磁盘空间不足，已停止准备 ETH 数据")
            yield number, row
        self.flush_all()
        self.phase_times[name + "_import_seconds"] = perf_counter() - phase_started

    def insert(self, table, values, identity):
        """有界缓冲；先验证批内重复，再在 SQL 中检查与已有数据的冲突。"""
        pending = self.pending.setdefault(table, {})
        key = tuple(values[: len(identity)])
        previous = pending.get(key)
        if previous is not None:
            if previous[:-1] != values[:-1]:
                raise JobError(
                    f"{table} 同一身份记录内容冲突；原行 {previous[-1]}，当前行 {values[-1]}，不能直接去重"
                )
            self.counts[table + "_duplicates"] += 1
            return
        pending[key] = values
        if table not in self.stages:
            columns = [row[1] for row in self.db.execute(f"PRAGMA table_info({table})")]
            stage = "batch_" + table
            self.db.execute(f"CREATE TEMP TABLE {stage} AS SELECT * FROM {table} WHERE 0")
            self.stages[table] = (stage, columns, identity)
        if len(pending) >= self.batch_size:
            self.flush_table(table)

    def flush_table(self, table):
        pending = self.pending.get(table)
        if not pending:
            return
        stage, columns, identity = self.stages[table]
        self.db.execute(f"DELETE FROM {stage}")
        self.db.executemany(
            f"INSERT INTO {stage} VALUES ({','.join('?' for _ in columns)})",
            [pending[key] for key in sorted(pending)],
        )
        join = " AND ".join(f"s.{key}=t.{key}" for key in identity)
        different = " OR ".join(f"s.{key} IS NOT t.{key}" for key in columns[:-1])
        conflict = self.db.execute(
            f"SELECT t.line,s.line FROM {stage} s JOIN {table} t ON {join} WHERE {different} LIMIT 1"
        ).fetchone()
        if conflict:
            raise JobError(
                f"{table} 同一身份记录内容冲突；原行 {conflict[0]}，当前行 {conflict[1]}，不能直接去重"
            )
        before = self.db.total_changes
        self.db.execute(f"INSERT OR IGNORE INTO {table} SELECT * FROM {stage}")
        self.counts[table + "_duplicates"] += len(pending) - (self.db.total_changes - before)
        pending.clear()

    def flush_events(self):
        if self.event_buffer:
            self.db.executemany("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", self.event_buffer)
            self.db.executemany("INSERT INTO details VALUES(?,?,?,?,?,?)", self.detail_buffer)
            self.event_buffer.clear()
            self.detail_buffer.clear()

    def flush_all(self):
        for table in self.pending:
            self.flush_table(table)
        self.flush_events()

    @staticmethod
    def identity(row):
        tx = row["tx_hash"].lower()
        if not HASH.fullmatch(tx):
            raise JobError("ETH 交易哈希格式无效")
        return bytes.fromhex(tx[2:])

    @staticmethod
    def address(value, optional=False):
        value = value.lower()
        if (value or not optional) and not ADDRESS.fullmatch(value):
            raise JobError(f"ETH 地址格式无效：{value}")
        return value

    @staticmethod
    def amount(value, optional=False):
        if not value and optional:
            return ""
        if not value.isdecimal() or not 0 <= int(value) < 2**256:
            raise JobError("ETH amount_raw 必须是非负整数 Wei")
        return str(int(value))

    @staticmethod
    def call_data(row):
        data = row["input"].lower()
        if data and (not re.fullmatch(r"0x[0-9a-f]*", data) or len(data) % 2):
            raise JobError("ETH input 不是完整的十六进制数据")
        # 全字段摘要用于冲突检查；只为明确业务规则保留长输入。
        digest = hashlib.sha256(data.encode()).hexdigest()
        return (data if row["to_address"].lower() in {WETH9, UNISWAP_V2_ROUTER} else data[:10]), digest

    def standardize(self, name, r, line):
        tx = self.identity(r)
        if name == "receipts":
            return (
                "receipt",
                (
                    tx,
                    explicit_status(r["tx_status"], "tx_status"),
                    self.address(r["contract_address"], True),
                    self.amount(r["gas_used"]),
                    line,
                ),
                ["h"],
            )
        data, digest = self.call_data(r)
        if name == "transactions":
            b, i = int(r["block_number"]), int(r["transaction_index"])
            if not 0 < b < 2**63 or not 0 <= i < 2**31:
                raise JobError("ETH 区块或交易位置无效")
            ts = unix_seconds(r["event_time"])
            values = (
                tx,
                b,
                i,
                ts,
                self.address(r["from_address"]),
                self.address(r["to_address"], True),
                self.amount(r["amount_raw"]),
                data,
                digest,
                self.amount(r["gas_price"]),
                line,
            )
            if self.blocks.setdefault(b, ts) != ts:
                raise JobError(f"区块 {b} 存在不同的交易时间")
            return "tx", values, ["h"]
        path, n = trace_path(r["trace_address"]), int(r["subtraces"])
        if not 0 <= n < 2**31:
            raise JobError("subtraces 数量不合法")
        return (
            "frame",
            (
                tx,
                path_key(path),
                n,
                explicit_status(r["trace_status"], "trace_status"),
                r["error"],
                r["trace_type"].lower(),
                r["call_type"].lower(),
                self.amount(r["amount_raw"], True),
                self.address(r["from_address"], True),
                self.address(r["to_address"], True),
                data,
                digest,
                line,
            ),
            ["h", "p"],
        )

    def import_events(self):
        if shutil.disk_usage(self.directory).free < self.config["resources"]["min_free_disk_bytes"]:
            raise JobError("可用磁盘空间低于 ETH 准备阶段要求")
        self.db.executescript(
            """
            CREATE TABLE fees(tx TEXT PRIMARY KEY,payer TEXT,gas_price TEXT,gas_used TEXT) WITHOUT ROWID;
            CREATE TABLE tx(h BLOB PRIMARY KEY,b INT,i INT,t INT,s TEXT,d TEXT,v TEXT,data TEXT,digest TEXT,gas_price TEXT,line INT) WITHOUT ROWID;
            CREATE TABLE receipt(h BLOB PRIMARY KEY,ok INT,target TEXT,gas_used TEXT,line INT) WITHOUT ROWID;
            CREATE TABLE frame(h BLOB,p BLOB,n INT,ok INT,error TEXT,typ TEXT,call TEXT,v TEXT,s TEXT,d TEXT,data TEXT,digest TEXT,line INT,PRIMARY KEY(h,p)) WITHOUT ROWID;
            CREATE TABLE events(block INTEGER,idx INTEGER,ts INTEGER,tx TEXT,token TEXT,src TEXT,dst TEXT,raw TEXT,line INTEGER,UNIQUE(block,idx),UNIQUE(tx,idx));
            CREATE TABLE details(tx TEXT,idx INTEGER,path TEXT,action TEXT,business TEXT,evidence TEXT,PRIMARY KEY(tx,idx));
            CREATE TABLE contracts(address TEXT PRIMARY KEY) WITHOUT ROWID;
        """
        )
        bad = set()
        for name in ("transactions", "receipts", "traces"):
            for line, r in self.rows(name):
                try:
                    table, values, identity = self.standardize(name, r, line)
                except (ValueError, OverflowError) as exc:
                    if HASH.fullmatch(r["tx_hash"].lower()):
                        bad.add(self.identity(r))
                    with (self.directory / "rejected.csv").open(
                        "a", encoding="utf-8", newline=""
                    ) as handle:
                        csv.writer(handle).writerow([name, line, str(exc)])
                    self.counts["rejected_rows"] += 1
                    continue
                self.insert(table, values, identity)
        # Never retain the other calls of an invalid transaction: a missing
        # failed ancestor could otherwise turn a reverted call into evidence.
        if bad:
            for table in ("tx", "receipt", "frame"):
                self.db.executemany(f"DELETE FROM {table} WHERE h=?", ((h,) for h in bad))
            self.counts["quarantined_transactions"] = len(bad)
        try:
            self.db.execute("CREATE UNIQUE INDEX tx_position ON tx(b,i)")
        except sqlite3.IntegrityError as exc:
            raise JobError("ETH 交易区块和位置重复，请核对源数据") from exc
        validate_block_times(self.blocks)
        self.db.commit()
        checks = [
            (
                "交易缺少收据",
                "SELECT 1 FROM tx t LEFT JOIN receipt r ON t.h=r.h WHERE r.h IS NULL LIMIT 1",
            ),
            (
                "收据没有对应交易",
                "SELECT 1 FROM receipt r LEFT JOIN tx t ON t.h=r.h WHERE t.h IS NULL LIMIT 1",
            ),
            (
                "调用没有对应交易",
                "SELECT 1 FROM frame f LEFT JOIN tx t ON t.h=f.h WHERE t.h IS NULL LIMIT 1",
            ),
        ]
        for message, sql in checks:
            if self.db.execute(sql).fetchone():
                raise JobError(message + "，需补齐一致的源数据")
        self.progress("批量关联交易手续费")
        self.db.execute(
            "INSERT INTO fees SELECT '0x'||lower(hex(t.h)),t.s,t.gas_price,r.gas_used FROM tx t JOIN receipt r ON t.h=r.h"
        )
        self.progress("逐交易校验调用结构、回滚并生成实际 ETH 资金动作")
        clean_started = perf_counter()
        self.clean_events()
        self.flush_all()
        self.phase_times["call_tree_cleaning_seconds"] = perf_counter() - clean_started
        start, end = self.config["_window"]["start"], self.config["_window"]["end"]
        self.db.execute("DELETE FROM events WHERE ts<? OR ts>=?", (start, end))
        self.db.execute(
            "DELETE FROM details WHERE NOT EXISTS (SELECT 1 FROM events e WHERE e.tx=details.tx AND e.idx=details.idx)"
        )
        self.db.executescript(
            "CREATE INDEX events_sender ON events(token,src,block,idx); DROP TABLE frame; DROP TABLE receipt; DROP TABLE tx;"
        )
        self.db.commit()
        compact_started = perf_counter()
        # Incremental free pages are reclaimed by auto_vacuum on commit.
        self.phase_times["compact_seconds"] = perf_counter() - compact_started
        lo, hi = self.db.execute(
            "SELECT min(ts),max(ts) FROM events WHERE ts>=? AND ts<?",
            (self.config["_window"]["start"], self.config["_window"]["end"]),
        ).fetchone()
        self.observed = [utc(lo), utc(hi)] if lo is not None else []
        self.counts["input_rows"] = self.counts["transactions_rows"]
        self.counts["loaded_rows"] = self.db.execute(
            "SELECT count(*) FROM events WHERE ts>=? AND ts<?",
            (self.config["_window"]["start"], self.config["_window"]["end"]),
        ).fetchone()[0]
        write_json(
            self.directory / "native_quality.json",
            {
                "counts": dict(self.counts),
                "phase_times": self.phase_times,
                "precision": self.config["arithmetic"]["precision"],
                "observed": self.observed,
                "window": self.window_signature(),
                "source": self.source_signature(),
                "source_hashes": self.config.get("_input_hashes", {}),
                "adapter_hashes": self.adapter_hashes(),
                "prepared_sha256": sha256(self.db_path),
            },
        )
        return dict(self.counts)

    def source_signature(self):
        return {key: value for key, value in self.config["source"].items() if key != "prepared_run"}

    def window_signature(self):
        return {key: self.config["_window"][key] for key in ("start", "end")}

    @staticmethod
    def adapter_hashes():
        return {name: sha256(Path(__file__).with_name(name)) for name in ("native_eth.py", "eth_input.py")}

    def lookup_token_output(self, tx_hash, decoded):
        # Use the same validated log index as the ERC-20 view. Never query
        # a rejected transfer or propagate a native lot into a token event.
        db = getattr(self, "token_db", None)
        if db is None:
            return ()
        return db.execute(
            "SELECT idx,substr(token,10),src,dst,raw FROM events "
            "WHERE tx=? AND token=? AND dst=? AND raw!='0' ORDER BY idx",
            (tx_hash, "ethereum:" + decoded["output_asset"], decoded["beneficiary"]),
        )

    def clean_events(self):
        max_frames = self.config["resources"]["max_traces_per_transaction"]
        gaps = []
        frame_rows = iter(self.db.execute("SELECT * FROM frame ORDER BY h,p"))
        current = next(frame_rows, None)
        for number, tx in enumerate(
            self.db.execute(
                "SELECT t.h,t.b,t.i,t.t,t.s,t.d,t.v,t.data,t.digest,t.line,r.ok,r.target FROM tx t JOIN receipt r ON t.h=r.h ORDER BY t.h"
            ),
            1,
        ):
            (
                h,
                block,
                txi,
                _,
                sender,
                receiver,
                value,
                data,
                tx_digest,
                txline,
                ok,
                created,
            ) = tx
            rows = []
            while current is not None and current[0] == h:
                rows.append(current)
                if len(rows) > max_frames:
                    raise JobError("单交易原始调用数量超过资源上限，没有截断调用树")
                current = next(frame_rows, None)
            if len(rows) > max_frames:
                raise JobError("单交易原始调用数量超过资源上限，没有截断调用树")
            frames = {r[1]: r for r in rows}
            self.counts["max_transaction_frames"] = max(self.counts["max_transaction_frames"], len(rows))
            children = Counter(p[:-4] for p in frames if p)
            first_child, last_child = {}, {}
            for p in frames:
                if p:
                    index = int.from_bytes(p[-4:], "big")
                    first_child[p[:-4]] = min(first_child.get(p[:-4], index), index)
                    last_child[p[:-4]] = max(last_child.get(p[:-4], index), index)
            if b"" not in frames:
                raise JobError("交易缺少根调用，无法证明内部资金动作完整")
            for p, r in frames.items():
                if (p and p[:-4] not in frames) or children[p] != r[2]:
                    raise JobError("调用树缺父节点或 subtraces 数量冲突，需要一致的调用数据")
                if r[2] and (first_child[p] != 0 or last_child[p] != r[2] - 1):
                    raise JobError("调用路径的子节点编号不连续，需要一致的调用数据")
            root = frames[b""]
            if root[3] != ok or (ok and root[4]) or (root[7] and root[7] != value):
                raise JobError("顶层交易、收据与根调用的状态或金额冲突")
            if (
                root[8] != sender
                or (receiver and root[9] != receiver)
                or (not receiver and created and root[9] and root[9] != created)
            ):
                raise JobError("根调用的双方地址与顶层交易／创建收据冲突")
            if root[11] != tx_digest:
                raise JobError("根调用 input 与顶层交易 input 不一致，需要核对数据来源")
            effective = {}
            swaps = {}
            for ordinal, r in enumerate(rows):
                (
                    _,
                    p,
                    _,
                    status,
                    error,
                    typ,
                    call,
                    raw,
                    src,
                    dst,
                    input_data,
                    _,
                    line,
                ) = r
                effective[p] = bool(ok and status == 1 and not error and (not p or effective[p[:-4]]))
                if not effective[p]:
                    self.counts["reverted_frames"] += 1
                    continue
                action = funds_action(typ, call, not p)
                if not action:
                    self.counts["non_funds_frames"] += 1
                    continue
                if not p:
                    raw, src, dst = value, sender, receiver or created or dst
                    input_data = data
                if raw == "0":
                    self.counts["zero_value_frames"] += 1
                    continue
                path = tuple(int.from_bytes(p[i : i + 4], "big") for i in range(0, len(p), 4))
                idx = txi * 2**32 + ordinal
                tx_hash = "0x" + h.hex()
                if not raw or not src or not dst:
                    gaps.append(
                        {
                            "tx_hash": tx_hash,
                            "trace_address": list(path),
                            "action": action,
                            "from_address": src,
                            "to_address": dst,
                            "amount_raw": raw,
                            "source_row": line,
                        }
                    )
                    self.counts["incomplete_funds_actions"] += 1
                    # 0 金额屏障并非虚构转账：归因核心将在此处将发送方预算标待核实。
                    if src:
                        self.add_event(
                            block,
                            idx,
                            tx_hash,
                            src,
                            src,
                            "0",
                            line,
                            path,
                            "data_gap",
                            "native_data_gap",
                            gaps[-1],
                        )
                    continue
                if len(raw) > self.config["arithmetic"]["precision"]:
                    raise JobError("ETH 原始金额超过 Decimal 精度，请提高 arithmetic.precision")
                if p:
                    self.db.execute("INSERT OR IGNORE INTO contracts VALUES(?)", (src,))
                business, evidence = "", {}
                decoded = decode_v2_swap(dst, input_data)
                if decoded and action in {"top_level_call", "internal_call"}:
                    decoded["observed_output_transfers"] = [
                        {
                            "log_index": log,
                            "token_address": token,
                            "from_address": src,
                            "to_address": dst,
                            "amount_raw": raw,
                        }
                        for log, token, src, dst, raw in self.lookup_token_output(tx_hash, decoded)
                    ]
                    swaps[p] = decoded
                    evidence = decoded
                if (
                    action in {"top_level_call", "internal_call"}
                    and dst == WETH9
                    and input_data in {"0x", "0xd0e30db0"}
                ):
                    context = [
                        (ancestor, detail)
                        for ancestor, detail in swaps.items()
                        if p.startswith(ancestor) and p != ancestor
                    ]
                    if context:
                        business, evidence = (
                            "eth_swap",
                            max(context, key=lambda item: len(item[0]))[1],
                        )
                    else:
                        business, evidence = "eth_wrap", {
                            "protocol": "Ethereum WETH9",
                            "method": "deposit/fallback",
                            "output_asset": WETH9,
                        }
                elif children[p] or action.endswith("create") or action.endswith("create2"):
                    business = UNKNOWN_BUSINESS
                    self.db.execute("INSERT OR IGNORE INTO contracts VALUES(?)", (dst,))
                self.add_event(
                    block,
                    idx,
                    tx_hash,
                    src,
                    dst,
                    raw,
                    txline if not p else line,
                    path,
                    action,
                    business,
                    evidence,
                )
            if number % 10000 == 0:
                self.flush_all()
                self.db.commit()
                self.progress(f"已校验 {number:,} 个交易的完整调用树")
        write_json(self.directory / "native_data_gaps.json", gaps)

    def add_event(self, block, idx, tx, src, dst, raw, line, path, action, business, evidence):
        self.event_buffer.append((block, idx, self.blocks[block], tx, NATIVE_ASSET, src, dst, raw, line))
        self.detail_buffer.append(
            (tx, idx, path_text(path), action, business, json.dumps(evidence, ensure_ascii=False))
        )
        if len(self.event_buffer) >= self.batch_size:
            self.flush_events()

    def transfer(self, row):
        detail = self.db.execute(
            "SELECT path,action,business,evidence FROM details WHERE tx=? AND idx=?",
            (row[3], row[1]),
        ).fetchone()
        business = detail[2]
        if (
            not business
            and self.db.execute("SELECT 1 FROM contracts WHERE address=?", (row[6],)).fetchone()
        ):
            business = UNKNOWN_BUSINESS
        return Transfer(
            *row,
            "ETH",
            "",
            18,
            "native",
            detail[0],
            detail[1],
            business,
            json.loads(detail[3]),
        )
