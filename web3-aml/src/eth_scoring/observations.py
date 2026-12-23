"""Independent observations and exact per-address amounts from immutable source rows."""

from contextlib import closing
import json
import numpy as np
from .events import ASSETS, TOKENS, ro, event_source


def read_array(dest, name):
    return np.load(dest / (name + ".npy"), mmap_mode="r", allow_pickle=False)


def observations(folder, dest, progress=print):
    addresses = read_array(dest, "addresses")
    n = len(addresses)
    assets = json.loads((dest / "assets.json").read_text())
    hashes = []
    entries = []
    others = []
    times = []
    for a in assets:
        progress(a + " · 核对原始最小单位、转移动作与独立交易")
        e = read_array(dest, a)
        rows = read_array(dest, a + "_row")
        src = e["src"].tolist()
        dst = e["dst"].tolist()
        incoming = [0] * n
        outgoing = [0] * n
        h = np.zeros(len(e), dtype="V32")
        with closing(ro(event_source(folder, a))) as db:
            pos = 0
            for rid, raw, tx in db.execute(
                "SELECT rowid,raw,tx FROM events NOT INDEXED WHERE token=? ORDER BY rowid",
                (TOKENS[ASSETS.index(a)],),
            ):
                j = rows[pos]
                if rid != e[j]["row"]:
                    raise ValueError("事件编号与原始流水不一致")
                amount = int(raw)
                incoming[dst[j]] += amount
                outgoing[src[j]] += amount
                h[j] = bytes.fromhex(tx[2:])
                pos += 1
                if pos % 500000 == 0:
                    progress(f"{a} · 已核查 {pos:,} 条")
            if len(e) != pos:
                raise ValueError("事件数量与原始流水不一致")
        for kind, nums in [("in", incoming), ("out", outgoing)]:
            width = len(str(max(nums)))
            np.save(dest / f"{a}_{kind}_raw.npy", np.array(nums, dtype=f"S{width}"))
        del incoming, outgoing, src, dst
        ok = (e["value"] > 0) & (e["src"] != e["dst"])
        hashes.append(h[ok])
        entries.append(e["src"][ok])
        others.append(e["dst"][ok])
        times.append(e["ts"][ok])
    del h
    progress("按完整交易哈希与对手去重，评估证据覆盖")
    src = np.concatenate(entries)
    dst = np.concatenate(others)
    ts = np.concatenate(times)
    key = np.unique(np.concatenate(hashes), return_inverse=True)[1].ravel()
    del entries, others, times, hashes
    lo = np.full(n, np.iinfo(np.int64).max)
    hi = np.zeros(n, dtype=np.int64)
    for ids in (src, dst):
        np.minimum.at(lo, ids, ts)
        np.maximum.at(hi, ids, ts)
    raw = np.zeros((n, 4), dtype=np.int64)
    raw[:, 0] = np.bincount(src, minlength=n) + np.bincount(dst, minlength=n)
    # One participant counts once per outer transaction, even with multiple assets/logs.
    pairs = np.union1d(key * n + src, key * n + dst)
    raw[:, 1] = np.bincount(pairs % n, minlength=n)
    del key, pairs
    pairs = np.union1d(src.astype(np.int64) * n + dst, dst.astype(np.int64) * n + src)
    raw[:, 2] = np.bincount(pairs // n, minlength=n)
    raw[:, 3] = np.maximum(hi - lo, 0)
    np.save(dest / "observations.npy", raw)
