"""Offline same-asset transfer rules and bounded review scores."""

from collections import defaultdict, Counter, deque
from hashlib import sha256
import json
import math
import numpy as np
from .events import ZERO, save_json
from .fusion import POLICY
from .observations import read_array

DEFAULT = {
    "seconds": 900,
    "large_quantile": 0.995,
    "min_reference": 30,
    "large_points": 28,
    "fan_out": 4,
    "fan_points": 24,
    "fan_in": 3,
    "max_out_peers": 2,
    "in_out_ratio": 0.4,
    "collection_points": 30,
    "rapid_ratio": 0.5,
    "rapid_points": 22,
    "risk_threshold": 80,
    "risk_points": 22,
    "large_cap": 48,
    "large_step": 6,
}
STATS = [
    ("score", "u1"),
    ("flags", "u1"),
    ("incoming", "<u4"),
    ("outgoing", "<u4"),
    ("received", "<f8"),
    ("balance", "<f8"),
    ("recent", "<f8"),
    ("large_points", "u1"),
    ("boost", "u1"),
]


def compute_rules(e, scores, labels, zero, cfg, alerts=None, progress=None, asset="USDT"):
    src, dst, t, v = [e[k] for k in ("src", "dst", "ts", "value")]
    eligible = (src != dst) & (src != zero) & (dst != zero) & (v > 0)
    service = labels[:, 2].astype(bool)
    risk = labels[:, 0].astype(bool) | (scores >= cfg["risk_threshold"])
    thresholds = []
    large = np.zeros(len(e), dtype=np.uint8)
    for group in (False, True):
        mask = eligible & (service[src] == group)
        vals = v[mask]
        floor = POLICY["material_floor"][asset]
        cutoff = (
            max(floor, float(np.quantile(vals, cfg["large_quantile"])))
            if len(vals) >= cfg["min_reference"]
            else floor
        )
        thresholds.append({"value": cutoff, "n": len(vals), "floor": floor})
        hit = mask & (v >= cutoff)
        large[hit] = np.minimum(
            cfg["large_cap"], cfg["large_points"] + cfg["large_step"] * np.log10(v[hit] / cutoff)
        )
    incoming = defaultdict(Counter)
    outgoing = defaultdict(Counter)
    received = defaultdict(float)
    active = deque()
    n = len(labels)
    # For each wallet keep a running balance, unspent recent volume, and a
    # cumulative survival factor. Expiry removes only the *remaining* inflow.
    balance = [0.0] * n
    recent = [0.0] * n
    survival = [0.0] * n
    generation = [0] * n
    stats = np.zeros(len(e), dtype=STATS)
    if alerts is None:
        alerts = np.zeros(len(e), dtype=np.uint8)
    for i, (s, d, ts, amount) in enumerate(zip(src.tolist(), dst.tolist(), t.tolist(), v.tolist())):
        if progress and i % 250000 == 0:
            progress(f"{asset} · 核查第 {i+1:,} 条事件的有效入账")
        if not eligible[i]:
            continue
        while active and active[0][0] < ts - cfg["seconds"]:
            _, a, b, w, gen, old = active.popleft()
            mi = incoming[b]
            mo = outgoing[a]
            mi[a] -= 1
            mo[b] -= 1
            if not mi[a]:
                del mi[a]
            if not mo[b]:
                del mo[b]
            received[b] -= w
            if gen == generation[b]:
                recent[b] = max(0.0, recent[b] - w * math.exp(survival[b] - old))
            if not mi:
                del incoming[b], received[b]
                recent[b] = 0.0
            if not mo:
                del outgoing[a]
        outgoing[s][d] += 1
        nin = len(incoming.get(s, ()))
        nout = len(outgoing[s])
        total = received.get(s, 0.0)
        pre = balance[s]
        support = min(pre, recent[s])
        scatter = nout >= cfg["fan_out"]
        gather = (
            nin >= cfg["fan_in"]
            and nout <= cfg["max_out_peers"]
            and total > 0
            and amount >= total * cfg["in_out_ratio"]
        )
        # Spending is distributed pro rata among observed lots, never assigned
        # solely to whichever micro-credit happened to be the latest.
        quick = (
            support > 0
            and amount >= support * cfg["rapid_ratio"]
            and support >= max(pre, amount) * cfg["rapid_ratio"]
        )
        tagged = bool(risk[s] or risk[d])
        flow = max(
            cfg["fan_points"] if scatter else 0,
            cfg["collection_points"] if gather else 0,
            cfg["rapid_points"] if quick else 0,
        )
        score = flow + int(large[i]) + (cfg["risk_points"] if tagged else 0)
        boost = max(0, int(alerts[i]) - score)
        bits = int(large[i] > 0) + 2 * int(scatter) + 4 * int(gather) + 8 * int(quick) + 16 * int(tagged)
        stats[i] = (score + boost, bits, nin, nout, total, pre, support, large[i], boost)
        if pre <= amount:
            balance[s] = recent[s] = survival[s] = 0.0
            generation[s] += 1
        else:
            ratio = (pre - amount) / pre
            survival[s] += math.log(ratio)
            recent[s] = support * ratio
            balance[s] = pre - amount
        incoming[d][s] += 1
        received[d] += amount
        recent[d] += amount
        balance[d] += amount
        active.append((ts, s, d, amount, generation[d], survival[d]))
    return stats, thresholds


def index_rules(folder, model_id, progress=print, cfg=None):
    cfg = dict(DEFAULT if cfg is None else cfg)
    assets = json.loads((folder / "assets.json").read_text())
    addresses = read_array(folder, "addresses")
    zero = np.flatnonzero(addresses == ZERO.encode())
    zero = int(zero[0]) if len(zero) else -1
    # Never use the final composite score for a counterparty. That would create
    # a cycle between the address score and the rules used to explain it.
    scores = read_array(folder, "model_scores")
    labels = read_array(folder, "labels")
    rules = {}
    for asset in assets:
        progress(asset + " · 检查金额、窗口、归集、转移与风险对手")
        e = read_array(folder, asset)
        stats, limits = compute_rules(
            e, scores, labels, zero, cfg, read_array(folder, asset + "_alerts"), progress, asset
        )
        np.save(folder / f"{asset}_rules.npy", stats)
        ix = np.lexsort((-np.arange(len(e)), -e["ts"], -e["value"], -stats["score"].astype(np.int16))).astype(
            np.int32
        )
        np.save(folder / f"{asset}_ranked.npy", ix[e["value"][ix] > 0])
        rules[asset] = dict(
            large=limits,
            positive_event_count=int((e["value"] > 0).sum()),
            trigger_counts=[int(np.count_nonzero(stats["flags"] & k)) for k in (1, 2, 4, 8, 16)],
            flagged=int((stats["score"] > 0).sum()),
            major=int(np.count_nonzero(stats["boost"])),
        )
    snapshot = dict(
        config=cfg,
        by_asset=rules,
        model_id=model_id,
        behavior_policy=json.loads((folder / "policy.json").read_text()),
    )
    snapshot["rule_id"] = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    save_json(folder / "rules.json", snapshot)
    progress("已冻结地址与交易队列")
