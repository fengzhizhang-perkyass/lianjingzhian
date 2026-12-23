"""Read-only source adapters and dense numeric execution indexes."""

import sqlite3
import json
from pathlib import Path
from contextlib import closing
import numpy as np

ASSETS = ("USDT", "USDC", "ETH")
TOKENS = (
    "ethereum:0xdac17f958d2ee523a2206206994597c13d831ec7",
    "ethereum:0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "ethereum:native",
)
ZERO = "0x" + "0" * 40
CASE = "0x5227f603c1ee34ce3c06efe6477003bdfccb2f8c"
EXCLUDED = {
    ZERO,
    CASE,
    "0x28c6c06298d514db089934071355e5743bf21d60",
    "0xdfd5293d8e347dfe59e90efd55b2956a1343963d",
    "0xee7ae85f2fe2239e27d9c1e23fffe168d63b4055",
    "0x9749292d74fd460982d0912ea9515ea24736c762",
    "0x0ddf0480016e6bcb2c1f5d190d221fba1320697e",
}
DT = [("row", "<i8"), ("ts", "<i8"), ("src", "<i4"), ("dst", "<i4"), ("value", "<f8")]


def ro(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA query_only=ON")
    return conn


def event_source(folder, asset):
    return Path(folder) / ("native_prepared.sqlite" if asset == "ETH" else "prepared.sqlite")


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")


def index_events(folder, output, progress=print, sources=None):
    output.mkdir(parents=True, exist_ok=True)
    sources = sources or {a: event_source(folder, a) for a in ASSETS}
    ids = {}
    meta = {}
    for asset, token in zip(ASSETS, TOKENS):
        if not sources[asset].is_file():
            continue
        with closing(ro(sources[asset])) as db:
            count = db.execute("select count(*) from events where token=?", (token,)).fetchone()[0]
            if not count:
                continue
            progress(f"{asset} · 整理 {count:,} 条资金事件")
            data = np.empty(count, DT)
            # Sorting only numeric keys avoids random disk seeks on native trace rows.
            block = np.empty(count, np.int64)
            idx = np.empty(count, np.int64)
            scale = 10 ** (18 if asset == "ETH" else 6)
            for i, (row, b, j, t, s, d, v) in enumerate(
                db.execute("SELECT rowid,block,idx,ts,src,dst,raw FROM events WHERE token=?", (token,))
            ):
                block[i] = b
                idx[i] = j
                data[i] = (row, t, ids.setdefault(s, len(ids)), ids.setdefault(d, len(ids)), int(v) / scale)
            order = np.lexsort((idx, block))
            events = data[order]
            if np.any(np.diff(events["ts"]) < 0):
                raise ValueError("区块与时间顺序冲突")
            np.save(output / f"{asset}.npy", events)
            for side in ("src", "dst", "row"):
                np.save(
                    output / f"{asset}_{side}.npy", np.argsort(events[side], kind="stable").astype(np.int32)
                )
            meta[asset] = dict(count=count, start=int(events[0]["ts"]), end=int(events[-1]["ts"]) + 1)
            del data, events, order, block, idx
    if not ids:
        raise ValueError("当前批次无受支持币种的资金事件")
    addresses = np.array(list(ids), dtype="S42")
    np.save(output / "addresses.npy", addresses)
    np.save(output / "address_order.npy", np.argsort(addresses).astype(np.int32))
    save_json(output / "assets.json", meta)
    progress(f"已建立 {len(ids):,} 个地址的查询索引")
    return ids


def label_arrays(folder, dest, ids, progress=print, source=None):
    progress("核对地址标签与角色冲突")
    f = source or (folder / "labels.sqlite")
    # flags: risk, phishing, service, contract, poison/sanction, explicit label
    flags = np.zeros((len(ids), 6), np.uint8)
    if f.is_file():
        with closing(ro(f)) as db:
            if len(ids) < 70000:

                def selected():
                    for a in ids:
                        item = db.execute("SELECT payload FROM labels WHERE address=?", (a,)).fetchone()
                        if item:
                            yield a, item[0]

                rows = selected()
            else:
                rows = db.execute("SELECT address,payload FROM labels")
            for addr, payload in rows:
                if addr not in ids:
                    continue
                label = json.loads(payload)
                roles = set(label["address_role"])
                cat = set(label["category"])
                suspect = bool(roles & {"address_poisoning", "sanctioned_address"})
                phishing = "phishing_address" in roles
                risk = "risk" in cat or suspect or phishing
                service = bool(
                    cat & {"cex", "defi", "bridge", "mixer"}
                    or roles & {"custody_wallet", "otc_desk", "dex_router"}
                )
                flags[ids[addr]] = [risk, phishing, service, label["address_type"] == "contract", suspect, 1]
    np.save(dest / "labels.npy", flags)
    progress("已核对标签 " + str(flags.sum(axis=0).tolist()))
