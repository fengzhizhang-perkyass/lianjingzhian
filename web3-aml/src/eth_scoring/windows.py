"""Segmented same-asset rolling summaries. Never join different token amounts."""

import numpy as np
from .events import save_json

DURATIONS = (300, 900, 3600)
EXTRA = [
    ("relative_max", "最大额相对典型金额（对数）", 0),
    ("dust_rate", "微额交易占比", 0),
    ("in_percentile", "同类最大入账分位", 1),
    ("out_percentile", "同类最大出账分位", 1),
    ("in_excess", "入账相对同类高位倍数（对数）", 1),
    ("out_excess", "出账相对同类高位倍数（对数）", 1),
    ("volume_mad", "同类交易笔数稳健偏离", 1),
    ("first_delay", "显著入账至首次转出秒数", 2),
]
for seconds in DURATIONS:
    for key, text in [
        ("ratio", "最大短时流转比例"),
        ("volume", "最大短时过账量（对数）"),
        ("burst", "最大窗口转出笔数"),
        ("collection", "最大窗口转入笔数"),
    ]:
        EXTRA.append((key + str(seconds), str(seconds // 60) + " 分钟" + text, 2))


def rolling(ev, asset, view, idx, flags, zero, folder):
    n = len(view)

    def get(key):
        return view[:, idx[key]].astype(np.float64)

    def put(key, value):
        view[:, idx[key]] = value

    base = 1e-18 if asset == "ETH" else 1e-6
    dust = 1e-5 if asset == "ETH" else 0.01
    typical = get("median")
    total = get("in_n") + get("out_n")
    size = np.maximum(get("in_max"), get("out_max"))
    put("relative_max", np.log1p(size / np.maximum(base, typical)))
    small = (ev["value"] > 0) & (ev["value"] <= dust)
    count = np.bincount(ev["src"][small], minlength=n) + np.bincount(ev["dst"][small], minlength=n)
    put("dust_rate", count / np.maximum(1, total))
    # Reference populations exclude risk labels. Cohorts use only observed activity and service role.
    group = flags[:, 2].astype(np.int32) * 10 + np.digitize(total, [2, 5, 20, 100, 1000])
    ref = {"in": {}, "out": {}}
    np.save(folder / f"{asset}_cohort.npy", group.astype(np.uint8))
    for side in ("in", "out"):
        z = get(side + "_max")
        percent = np.full(n, np.nan)
        excess = percent.copy()
        for g in np.unique(group):
            chosen = (group == g) & (z > 0)
            if not np.any(chosen):
                continue
            peers = chosen
            scope = "同角色和活跃度"
            if chosen.sum() < 50:
                peers = (group // 10 == g // 10) & (z > 0)
                scope = "同角色"
            if peers.sum() < 50:
                peers = z > 0
                scope = "同币种"
            pool = np.sort(z[peers])
            p995 = float(np.quantile(pool, 0.995)) if len(pool) >= 30 else None
            if p995:
                percent[chosen] = np.searchsorted(pool, z[chosen], side="right") / len(pool)
                excess[chosen] = np.log1p(z[chosen] / p995)
            ref[side][str(g)] = {"n": len(pool), "scope": scope, "p995": p995}
        put(side + "_percentile", percent)
        put(side + "_excess", excess)
    save_json(folder / f"{asset}_cohort.json", ref)
    robust = np.full(n, np.nan)
    for role in (False, True):
        select = (flags[:, 2] == role) & (total > 0)
        if select.sum() < 30:
            continue
        z = np.log1p(total[select])
        med = np.median(z)
        spread = 1.4826 * np.median(np.abs(z - med))
        if spread > 0:
            robust[select] = (z - med) / spread
    put("volume_mad", robust)
    valid = (ev["src"] != ev["dst"]) & (ev["src"] != zero) & (ev["dst"] != zero) & (ev["value"] > 0)
    use = np.flatnonzero(valid)
    if not len(use):
        return
    # Transform paired event sides to a contiguous per-address timeline. Integer
    # event index retains the within-second order chosen by the source adapter.
    ids = np.r_[ev["src"][use], ev["dst"][use]]
    event = np.tile(use, 2)
    order = np.lexsort((event, ids))
    incoming = order >= len(use)
    ids = ids[order]
    event = event[order]
    times = ev["ts"][event]
    values = ev["value"][event]
    # One large cumulative sum over unrelated wallets would lose tiny transfers.
    # Use per-participant normalized amounts and reset offsets across active cohorts.
    cap = np.zeros(n)
    np.maximum.at(cap, ids, values)
    weights = values / cap[ids]
    stride = int(times.max() - times.min()) + 3602
    keys = (times - times.min()) + ids.astype(np.int64) * stride
    ix = np.arange(len(event))
    outbound = ~incoming
    significant = incoming & (values >= np.maximum(dust, cap[ids] * 0.01))
    first = np.full(n, len(event), dtype=np.int64)
    np.minimum.at(first, ids[significant], ix[significant])
    later = outbound & (first[ids] < ix)
    delay = np.full(n, np.inf)
    np.minimum.at(delay, ids[later], times[later] - times[first[ids[later]]])
    delay[~np.isfinite(delay)] = np.nan
    put("first_delay", delay)
    del order, first, significant, later, delay, ix, values, event, times
    sent = np.r_[0.0, np.cumsum(weights * outbound)]
    received = np.r_[0.0, np.cumsum(weights * incoming)]
    n_in = np.r_[0, np.cumsum(incoming)]
    n_out = np.r_[0, np.cumsum(outbound)]

    def put_max(key, arr):
        result = np.zeros(n)
        np.maximum.at(result, ids, arr)
        put(key, result)

    for seconds in DURATIONS:
        left = np.searchsorted(keys, keys - seconds, side="left")
        vi = received[1:] - received[left]
        count_in = n_in[1:] - n_in[left]
        count_out = n_out[1:] - n_out[left]
        # Compare outgoing behavior following a credit, not pre-existing debits.
        candidates = incoming.nonzero()[0]
        c = np.searchsorted(candidates, left)
        start = np.maximum(left, np.r_[candidates, len(ids)][c])
        start = np.minimum(start, np.arange(len(ids)) + 1)
        vo = sent[1:] - sent[start]
        ratio = np.divide(vo, vi, out=np.zeros_like(vo), where=vi > 0)
        put_max("ratio" + str(seconds), np.minimum(1, ratio))
        put_max("volume" + str(seconds), np.log1p(np.minimum(vi, vo) * cap[ids]))
        put_max("burst" + str(seconds), count_out)
        put_max("collection" + str(seconds), count_in)
