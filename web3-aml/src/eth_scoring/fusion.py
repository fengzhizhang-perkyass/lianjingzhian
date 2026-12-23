"""Independent risk evidence. Scores are review priorities, never probabilities."""

import json
import numpy as np
from .observations import read_array
from .events import ASSETS, ZERO, save_json
from .features import F
from .training import rank_addresses
from .windows import DURATIONS

# Levels are tied to the empirical cohort, with a floor to avoid treating a
# micro-transfer in a dust-only batch as materially large.
POLICY = dict(
    windows=list(DURATIONS),
    ratio=0.4,
    min_peers=2,
    min_fraction=0.1,
    material_floor={"ETH": 50.0, "USDT": 100000.0, "USDC": 100000.0},
    min_reference=30,
    quantile=0.995,
    role_adjustment=0.85,
    independent_weights=[0.27, 0.30, 0.23, 0.20],
    saturation=[8, 6, 5, 86400],
    reference_width=50,
    confidence_range=[0.0, 1.0],
)


def confidence(dest):
    z = read_array(dest, "observations")
    parts = np.clip(np.log1p(z) / np.log1p(POLICY["saturation"]), 0, 1)
    # Do not count a batch transaction with 100 logs as 100 independent observations.
    parts[:, 0] = np.minimum(parts[:, 0], parts[:, 1] + 0.1)
    count = parts @ np.array(POLICY["independent_weights"])
    available = np.isfinite(read_array(dest, "features"))
    x = read_array(dest, "features")
    observed = np.array([x[:, j * len(F)] for j in range(3)]).sum(axis=0)
    support = np.zeros(len(z))
    for j, a in enumerate(ASSETS):
        if not (dest / f"{a}_cohort.json").exists():
            continue
        groups = read_array(dest, a + "_cohort")
        indices = json.loads((dest / f"{a}_cohort.json").read_text())
        for side in ("in", "out"):
            for g, info in indices[side].items():
                ok = (groups == int(g)) & (x[:, j * len(F) + F[side + "_max"]] > 0)
                support[ok] = np.maximum(support[ok], min(1.0, info["n"] / POLICY["reference_width"]))
    quality = np.clip((available.sum(axis=1) - (3 - observed)) / (observed * len(F)), 0, 1)
    duration = np.max(np.nan_to_num(x[:, [j * len(F) + F["window"] for j in range(3)]]), axis=1)
    coverage = np.minimum(1.0, duration / 24)
    c = np.clip(count * (0.75 + 0.1 * quality + 0.1 * support + 0.05 * coverage), *POLICY["confidence_range"])
    np.save(dest / "reliability.npy", np.column_stack((c, quality, support, coverage)))
    return c


def selected_sources(dest, asset, events, flags, zero, *, durations=DURATIONS, persist=True):
    """Flag material windows once per actor. Preserve the strongest overlapping
    window and retain its individual event positions for drill-down."""
    e = events
    src, dst, t, v = (e[k] for k in ("src", "dst", "ts", "value"))
    valid = (src != dst) & (src != zero) & (dst != zero) & (v > 0)
    role = flags[:, 2].astype(bool)
    n = len(role)
    signals = np.zeros(n)
    details = {}
    refs = {}
    alert = np.zeros(len(e), np.uint8)
    for side, ids in [("in", dst), ("out", src)]:
        threshold = np.zeros(n)
        ref = {}
        for service in (False, True):
            values = v[valid & (role[ids] == service)]
            floor = POLICY["material_floor"][asset]
            base = max(float(np.quantile(values, POLICY["quantile"])), floor) if len(values) >= 30 else floor
            ref[str(int(service))] = dict(
                n=len(values), value=base, cohort="服务类" if service else "其他地址"
            )
            threshold[role == service] = base
        refs[side] = ref
        index = np.flatnonzero(valid & (v >= threshold[ids]))
        for j in index:
            k = int(ids[j])
            amount = float(v[j])
            limit = threshold[k]
            pts = min(79.0, 36 + 12 * np.log10(amount / limit)) * (
                POLICY["role_adjustment"] if role[k] else 1.0
            )
            if not pts > signals[k]:
                continue
            signals[k] = pts
            details[k] = dict(
                name="显著大额入账" if side == "in" else "显著大额转出",
                points=pts,
                asset=asset,
                time=int(t[j]),
                events=[int(j)],
                threshold=limit,
                detail=f"单笔{amount:,.2f} {asset}，为同类参照线的 {amount/limit:,.2f} 倍。",
            )
        if side == "in":
            entries = index
            in_cut = threshold
    # Ordered per-address lookups. Only material incoming actions seed the detector.
    osrc = read_array(dest, asset + "_src")
    odst = read_array(dest, asset + "_dst")
    lo_src = np.r_[0, np.bincount(src, minlength=n).cumsum()]
    lo_dst = np.r_[0, np.bincount(dst, minlength=n).cumsum()]
    cache = {}
    for j in entries:
        k = int(dst[j])
        limit = float(in_cut[k])
        start = int(t[j])
        if k not in cache:
            ins = odst[lo_dst[k] : lo_dst[k + 1]]
            outs = osrc[lo_src[k] : lo_src[k + 1]]
            ins = ins[valid[ins]]
            outs = outs[valid[outs] & (v[outs] >= limit * POLICY["min_fraction"])]
            cache[k] = (ins, outs, t[ins], t[outs])
        ins, outs, ti, to = cache[k]
        if not len(outs):
            continue
        for sec in durations:
            out = outs[outs.searchsorted(j, "right") : to.searchsorted(start + sec, "right")]
            if not len(out):
                continue
            inc = ins[ins.searchsorted(j) : ti.searchsorted(start + sec, "right")]
            # Evaluate the earliest qualifying prefix, not a later future flow.
            received = np.r_[0.0, v[inc].cumsum()][inc.searchsorted(out, "left")]
            sent = v[out].cumsum()
            new_peer = dst[out] != dst[out[0]]
            split = (np.maximum.accumulate(new_peer)) & (sent >= POLICY["ratio"] * received)
            gather = np.zeros(len(out), dtype=bool)
            significant = inc[v[inc] >= limit * POLICY["min_fraction"]]
            if len(significant) >= 3:
                _, first = np.unique(src[significant], return_index=True)
                if len(first) >= 3:
                    gather = (out > significant[np.sort(first)[2]]) & (sent >= 0.6 * received)
            fast = (sent >= 0.8 * received) & (sent <= received * 1.25)
            matched = np.flatnonzero(split | gather | fast)
            if not len(matched):
                continue
            # Repeatedly moving existing float must not amplify the score beyond available principal.
            at = int(matched[0])
            trigger = int(out[at])
            # Subsequent overlapping windows are not added to the score.
            flow = float(min(sent[at], received[at]))
            if flow < 0.4 * limit:
                continue
            kind = (
                "大额资金快速拆分"
                if split[at]
                else "多方大额归集后转移" if gather[at] else "大额资金快速中转"
            )
            rank = (77 if split[at] else 72 if gather[at] else 66) + 6.5 * np.log10(1 + flow / limit)
            pts = 100 - 0.5 * np.exp(-(rank - 99.5) / 2) if rank > 99.5 else rank
            if role[k]:
                pts *= POLICY["role_adjustment"]
            alert[trigger] = max(int(alert[trigger]), int(pts))
            if pts > signals[k]:
                chosen_out = out[: at + 1]
                chosen_in = inc[inc < trigger]
                parties = len(set(dst[chosen_out].tolist()))
                signals[k] = pts
                details[k] = dict(
                    name=kind,
                    points=pts,
                    asset=asset,
                    time=int(t[trigger]),
                    start=start,
                    seconds=sec,
                    threshold=limit,
                    window_in=float(received[at]),
                    window_out=float(sent[at]),
                    ratio=float(sent[at] / received[at]),
                    out_peers=parties,
                    events=np.sort(np.r_[chosen_in, chosen_out]).astype(int).tolist(),
                    detail=f"{int(t[trigger])-start} 秒内，入账 {received[at]:,.2f} {asset}，向 {parties} 方显著转出 {sent[at]:,.2f} {asset}，占窗口入账 {sent[at]/received[at]:.2%}。",
                )
            break
    if not persist:
        return signals
    np.save(dest / f"{asset}_alerts.npy", alert)
    save_json(dest / f"{asset}_limits.json", refs)
    save_json(dest / f"{asset}_signals.json", details)
    return signals


def combine(dest, model_folder, progress=print):
    c = confidence(dest)
    model = read_array(dest, "model_scores")
    baseline = json.loads((model_folder / "evaluation.json").read_text())["confidence_baseline"]
    adjusted = model - (1 - c) * np.maximum(model - baseline, 0)
    flags = read_array(dest, "labels")
    addresses = read_array(dest, "addresses")
    zeros = np.flatnonzero(addresses == ZERO.encode())
    behavior = np.zeros(len(model))
    for asset in json.loads((dest / "assets.json").read_text()):
        progress(asset + " · 核对主体方向与大额在途行为")
        signals = selected_sources(
            dest, asset, read_array(dest, asset), flags, int(zeros[0]) if len(zeros) else -1
        )
        behavior = np.maximum(signals, behavior)
    np.save(dest / "behavior.npy", behavior)
    np.save(dest / "adjusted.npy", adjusted)
    save_json(dest / "policy.json", dict(POLICY, baseline=baseline))
    rank_addresses(dest, np.maximum(adjusted, behavior))
