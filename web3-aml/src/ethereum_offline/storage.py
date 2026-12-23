"""Batch-local event stores and read-only reference conversion."""

import csv
import json
from pathlib import Path
import sqlite3


from contextlib import closing
from decimal import Decimal, localcontext
from .config import JobError, read_json, write_json
from .sources import sha256
from .engine import Transfer
from .native_eth import NativeEthStore


def add_indexes(db):
    db.executescript(
        """
        PRAGMA temp_store=MEMORY;
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA cache_size=-65536;
        CREATE INDEX IF NOT EXISTS events_out ON events(src,token,block,idx);
        CREATE INDEX IF NOT EXISTS events_in ON events(dst,token,block,idx);
        CREATE INDEX IF NOT EXISTS events_freq ON events(token,src,tx,ts) WHERE raw!='0';
    """
    )
    db.commit()


PROJECT = Path(__file__).resolve().parents[2]
BUILTIN = PROJECT / "artifacts/ethereum_offline/batches/builtin"
TOKENS = {
    "USDT": "ethereum:0xdac17f958d2ee523a2206206994597c13d831ec7",
    "USDC": "ethereum:0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "ETH": "ethereum:native",
}
ASSETS = {value: name for name, value in TOKENS.items()}


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA temp_store=MEMORY")
    return closing(db)


def database(folder, asset):
    return readonly(Path(folder) / ("native_prepared.sqlite" if asset == "ETH" else "prepared.sqlite"))


def meta(folder):
    return read_json(Path(folder) / "offline_meta.json")


def cases(folder):
    path = Path(folder) / "cases.json"
    if not path.is_file():
        return {"address": None, "assets": {}}
    if sha256(path) != meta(folder)["case_sha256"]:
        raise JobError("案件清单校验失败，请恢复原始批次")
    result = read_json(path)
    result["default_event_id"] = result["assets"]["USDT"][0]["event_id"]
    result["parameters"] = {
        asset: dict(
            max_hops=None,
            min_tracked_amount=value,
            display_min=value,
            max_outgoing_per_node=200,
            supernode_tx_threshold=3000,
            strict_services=False,
        )
        for asset, value in [("USDT", "100"), ("USDC", "100"), ("ETH", "1")]
    }
    return result


def label_path(folder):
    path = Path(folder) / "labels.sqlite"
    if path.exists():
        return path
    batch = meta(folder)
    if batch.get("label_source") == "custom" or batch["labels_sha256"] != meta(BUILTIN)["labels_sha256"]:
        raise JobError("批次标签快照不可用，请先恢复原标签索引")
    return BUILTIN / "labels.sqlite"


class LabelIndex:
    lookup_labels = True

    def __init__(self, db):
        self.db = db
        self.cached = {}

    def get(self, key, default=None):
        addr = key[1]
        if addr not in self.cached:
            row = self.db.execute("SELECT payload FROM labels WHERE address=?", (addr,)).fetchone()
            self.cached[addr] = json.loads(row[0]) if row else None
        return self.cached[addr] or default


def labels(folder, addresses):
    with readonly(label_path(folder)) as db:
        index = LabelIndex(db)
        return {a: item for a in addresses if (item := index.get(("ethereum", a.lower())))}


def transfer(db, row):
    if not row:
        raise JobError("找不到指定交易的事件位置")
    asset = ASSETS[row[4]]
    if asset == "ETH":
        native = object.__new__(NativeEthStore)
        native.db = db
        return native.transfer(row)
    return Transfer(*row, asset, row[4].split(":")[1], 6)


def describe(t):
    return dict(
        event_id=t.event_id,
        tx_hash=t.tx,
        asset=t.symbol,
        src=t.sender,
        dst=t.recipient,
        amount=format(t.amount, "f"),
        time=t.epoch,
        block=t.block,
        source_row=t.source_row,
        raw_amount=t.raw,
        log_index=t.log if t.kind != "native" else None,
        event_order=t.log,
        trace_address=json.loads(t.trace_address) if t.trace_address else None,
        action=t.action or "transfer",
        business=t.business,
        business_evidence=t.evidence or {},
    )


def check_snapshot(db, item):
    tx, idx, ts, token, src, dst, amount, _, _, _, _, block, line = item["event"][:13]
    tr = transfer(db, db.execute("SELECT * FROM events WHERE tx=? AND idx=?", (tx, idx)).fetchone())
    if (tr.event_id, tr.epoch, tr.token, tr.sender, tr.recipient, tr.amount, tr.block, tr.source_row) != (
        item["event_id"],
        ts,
        token,
        src,
        dst,
        Decimal(amount),
        block,
        line,
    ):
        raise JobError("案件快照与事件库不匹配 " + item["event_id"])
    return describe(tr)


def records(path):
    with path.open(encoding="utf-8-sig", newline="") as data:
        yield from csv.DictReader(data)


def save_case(snapshots, folder, address):
    # Historical results are projections of a joint run. Preserve the original
    # background seed cohort and ledger attribution, including hidden events.
    case = dict(
        address=address,
        assets={a: [] for a in TOKENS},
        start=1793305200,
        end=1793491200,
        seed_end=1793391600,
    )
    for snap in snapshots:
        manifest = list(records(snap / "起点清单.csv"))
        links = list(records(snap / "逐边种子金额归因.csv"))
        stops = list(records(snap / "终点去向与停止原因.csv"))
        for source in manifest:
            if source["first_recipient"] != address:
                continue
            asset = ASSETS[source["token"]]
            key = source["seed_id"]
            path = snap / "单笔完整链路" / (key + ".json")
            doc = read_json(path)
            seed = doc["seed"]
            events = []
            with database(folder, asset) as db, localcontext() as ctx:
                ctx.prec = 50
                for item in doc["events"]:
                    event = check_snapshot(db, item)
                    parents = [
                        dict(
                            event_id=l["parent_event_id"],
                            amount=l["amount"],
                            seed_id=key,
                            hops=int(l["hops"]),
                        )
                        for l in links
                        if l["seed_id"] == key and l["child_event_id"] == event["event_id"]
                    ]
                    events.append(
                        dict(
                            event,
                            attributed_amount=item["attributed_amount"],
                            hops=max((p["hops"] for p in parents), default=1),
                            parents=parents,
                            reasons=item["event"][10],
                            seed_id=key if event["event_id"] == seed["event_id"] else None,
                        )
                    )
            first = next(e for e in events if e["event_id"] == seed["event_id"])
            if (
                first["dst"],
                first["src"],
                first["tx_hash"],
                first["raw_amount"],
                first["event_order"],
                first["time"],
                first["block"],
                first["source_row"],
            ) != (
                address,
                source["from_address"],
                source["seed_hash"],
                source["raw_amount"],
                seed["idx"],
                seed["ts"],
                seed["block"],
                seed["line"],
            ):
                raise JobError("案件起点记录不一致 " + key)
            endpoints = [
                dict(
                    seed_id=key,
                    event_id=row["last_event_id"],
                    address=row["address"],
                    reason=row["reason"],
                    disposition=row["disposition"],
                    amount=row["attributed_amount"],
                    trigger_event_id=row["limit_trigger_event_id"] or None,
                )
                for row in stops
                if row["seed_id"] == key
            ]
            if len(events) != seed["attributed_events"] or not endpoints:
                raise JobError("案件归因记录不完整")
            out = folder / "cases" / (asset + "_" + key + ".json")
            write_json(
                out,
                dict(
                    events=events,
                    endpoints=endpoints,
                    cohort=[s for s in manifest if s["token"] == source["token"]],
                    original_sha256=sha256(path),
                    source_task=snap.name,
                ),
            )
            case["assets"][asset].append(
                dict(
                    first,
                    wallet=source["wallet"],
                    source_task=snap.name,
                    added=seed["added"],
                    covered=seed["covered"],
                    snapshot_sha256=sha256(out),
                )
            )
    if [[s["seed_id"] for s in case["assets"][a]] for a in TOKENS] != [
        ["H0008", "H0011", "H0030", "H0032"],
        ["H0025", "H0029"],
        ["H0006", "H0008", "H0022", "H0023"],
    ]:
        raise JobError("案件预设与指定任务清单不符")
    return case
