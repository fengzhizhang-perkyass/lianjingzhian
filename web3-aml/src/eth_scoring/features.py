"""Asset-specific features. Labels, addresses and case IDs never enter the trees."""

from pathlib import Path
from itertools import combinations
import json
import numpy as np
from .events import ASSETS, ZERO, save_json
from .windows import EXTRA, rolling

GROUPS = ["交易行为画像", "邻域行为偏离", "资金流转特征"]
DEFS = [
    ("available", "数据覆盖", 0),
    ("window", "观察时长（小时）", 0),
    ("in_n", "转入笔数", 0),
    ("out_n", "转出笔数", 0),
    ("zero", "零金额记录数", 0),
    ("zero_rate", "零金额占比", 0),
    ("in_value", "转入合计", 0),
    ("out_value", "转出合计", 0),
    ("in_max", "最大转入", 0),
    ("out_max", "最大转出", 0),
    ("median", "单笔金额中位数", 0),
    ("span", "活跃跨度（秒）", 0),
    ("gap", "平均间隔（秒）", 0),
    ("rate", "每小时笔数", 0),
    ("in_peers", "上游对手数", 2),
    ("out_peers", "下游对手数", 2),
    ("in_concentration", "最大上游笔数占比", 2),
    ("out_concentration", "最大下游笔数占比", 2),
    ("in_delta", "上游交易次数对数差", 1),
    ("out_delta", "下游交易次数对数差", 1),
    ("in_amt_delta", "上游金额中位数对数差", 1),
    ("out_amt_delta", "下游金额中位数对数差", 1),
    ("in_span_delta", "上游活跃跨度对数差", 1),
    ("out_span_delta", "下游活跃跨度对数差", 1),
    ("send_fraction", "转出笔数占比", 2),
    ("value_fraction", "转出金额占比", 2),
    ("reciprocal", "双向交易对手数", 2),
    ("self", "自转笔数", 2),
    ("rapid", "短时连续转出笔数", 2),
    ("burst", "多方短时转入笔数", 2),
]
DEFS.extend(EXTRA)
F = {key: i for i, (key, _, _) in enumerate(DEFS)}
PAIRS = list(combinations(range(3), 2))


def schema():
    return [
        {"name": a + " · " + name, "key": a + "_" + key, "group": g} for a in ASSETS for key, name, g in DEFS
    ] + [
        {"name": ASSETS[i] + " / " + ASSETS[j] + " · 共用对手占比", "key": f"cross_{i}_{j}", "group": 2}
        for i, j in PAIRS
    ]


def pct(x, y):
    return np.divide(x, y, out=np.zeros(len(x), np.float64), where=y > 0)


def group_median(ids, values, n):
    out = np.full(n, np.nan)
    if not len(ids):
        return out
    order = np.lexsort((values, ids))
    counts = np.bincount(ids, minlength=n)
    ends = counts.cumsum()
    ok = counts > 0
    upper = ends[ok] - counts[ok] // 2 - 1
    out[ok] = (values[order[upper]] + values[order[upper + (counts[ok] + 1) % 2]]) / 2
    return out


def asset_features(ev, n, out, window):
    def put(key, x):
        out[:, F[key]] = x

    def cnt(ids, w=None):
        return np.bincount(ids, w, minlength=n)

    def max_by(ids, v):
        x = np.zeros(n)
        np.maximum.at(x, ids, v)
        return x

    put("available", 1)
    put("window", window)
    zero = ev["value"] == 0
    zz = cnt(ev["src"][zero]) + cnt(ev["dst"][zero])
    put("zero", zz)
    put("self", cnt(ev["src"][(~zero) & (ev["src"] == ev["dst"])]))
    e = ev[~zero]
    s, d, t, v = [e[k] for k in ("src", "dst", "ts", "value")]
    inbound = cnt(d)
    outbound = cnt(s)
    total = inbound + outbound
    vi, vo = cnt(d, v), cnt(s, v)
    put("in_n", inbound)
    put("out_n", outbound)
    put("in_value", vi)
    put("out_value", vo)
    put("in_max", max_by(d, v))
    put("out_max", max_by(s, v))
    put("zero_rate", pct(zz, total + zz))
    put("send_fraction", pct(outbound, total))
    put("value_fraction", pct(vo, vi + vo))
    put("rate", total / window)
    med = group_median(np.concatenate((s, d)), np.tile(v, 2), n)
    put("median", med)
    lo = np.full(n, np.iinfo(np.int64).max)
    hi = np.zeros(n, np.int64)
    for ids in (s, d):
        np.minimum.at(lo, ids, t)
        np.maximum.at(hi, ids, t)
    span = np.where(total, hi - lo, 0)
    put("span", span)
    put("gap", np.where(total >= 2, span / np.maximum(total - 1, 1), np.nan))
    keys, counts = np.unique(s.astype(np.int64) * n + d, return_counts=True)
    a = keys // n
    b = keys % n
    for name, ids, peers, count in [("in", b, a, inbound), ("out", a, b, outbound)]:
        npeers = cnt(ids)
        put(name + "_peers", npeers)
        put(name + "_concentration", pct(max_by(ids, counts), count))
        for suf, z in [("delta", total), ("amt_delta", med), ("span_delta", span)]:
            z = np.log1p(z)
            baseline = group_median(ids, z[peers], n)
            put(name + "_" + suf, np.where(npeers >= 2, z - baseline, np.nan))
    rev = b * n + a
    both = np.intersect1d(keys, rev, assume_unique=True)
    put("reciprocal", cnt(both[both // n != both % n] // n))
    for key, ids, peers in [("rapid", s, d), ("burst", d, s)]:
        ix = np.argsort(ids, kind="stable")
        prev, cur = ix[:-1], ix[1:]
        quick = (ids[cur] == ids[prev]) & (t[cur] - t[prev] <= 900) & (peers[cur] != peers[prev])
        put(key, cnt(ids[cur[quick]]))
    return np.union1d(keys, rev)


def build_features(folder, progress=print):
    meta = json.loads((folder / "assets.json").read_text())
    n = len(np.load(folder / "addresses.npy", mmap_mode="r"))
    x = np.lib.format.open_memmap(
        folder / "features.npy", mode="w+", dtype="float32", shape=(n, len(schema()))
    )
    x[:] = np.nan
    seen = {}
    flags = np.load(folder / "labels.npy", mmap_mode="r")
    addresses = np.load(folder / "addresses.npy", mmap_mode="r")
    zero = np.flatnonzero(addresses == ZERO.encode())
    zero = int(zero[0]) if len(zero) else -1
    for i, a in enumerate(ASSETS):
        view = x[:, i * len(F) : (i + 1) * len(F)]
        if a not in meta:
            view[:, 0] = 0
            continue
        progress(f"{a} · 提取收支、邻域与流转特征")
        ev = np.load(folder / f"{a}.npy", mmap_mode="r")
        window = max((meta[a]["end"] - meta[a]["start"]) / 3600, 1 / 3600)
        seen[i] = asset_features(ev, n, view, window)
        progress(a + " · 计算同类分位与多时间窗口")
        rolling(ev, a, view, F, flags, zero, folder)
    for k, (i, j) in enumerate(PAIRS):
        if i not in seen or j not in seen:
            continue
        common = np.intersect1d(seen[i], seen[j], assume_unique=True)
        ncommon = np.bincount(common // n, minlength=n)
        ntotal = np.bincount(seen[i] // n, minlength=n) + np.bincount(seen[j] // n, minlength=n) - ncommon
        x[:, 3 * len(F) + k] = pct(ncommon, ntotal)
    x.flush()
    save_json(folder / "schema.json", schema())
    progress(f"已提取 {x.shape[1]} 维特征")
    return x


def mask_features(x, mask):
    out = np.array(x, copy=True)
    for i in range(3):
        if not mask & (1 << i):
            out[:, i * len(F) : (i + 1) * len(F)] = np.nan
            out[:, i * len(F)] = 0
    for k, (i, j) in enumerate(PAIRS):
        if not (mask & (1 << i) and mask & (1 << j)):
            out[:, 3 * len(F) + k] = np.nan
    return out
