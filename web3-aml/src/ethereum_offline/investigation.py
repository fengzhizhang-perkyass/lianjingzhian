"""Single-asset investigation with independent upstream and downstream evidence."""

from decimal import Decimal as D, localcontext

from .config import JobError, decimal_amount, integer
from .service import fixed, get_fees, graph, matching, normalize, trace
from .storage import database, describe, label_path, meta, readonly, transfer
from .upstream import direct_receipts, order, reverse


def normalize_investigation(folder, params):
    raw = dict(params)
    upstream = raw.get("upstream_hops", 1)
    downstream = raw.get("downstream_hops", raw.get("max_hops"))
    raw["upstream_hops"] = None if upstream is None else integer(upstream, "上游跳数", 1)
    raw["downstream_hops"] = None if downstream is None else integer(downstream, "下游跳数", 1)
    # A case seed arrives at the subject. When the subject is centred its first
    # outgoing edge is downstream hop 1 but historic engine hop 2.
    raw["max_hops"] = downstream + 1 if raw.get("mode") == "case" and downstream is not None else downstream
    p, _, _ = normalize(folder, raw)
    earliest = meta(folder)["start"]
    if p.get("observation_start") is None:
        p["observation_start"] = earliest
    if not earliest <= integer(p["observation_start"], "观察起点") <= p["start"]:
        raise JobError("观察起点必须在批次范围内，且不得晚于起点筛选开始")
    p.setdefault("risk_threshold", 0)
    return p


def _roots(db, p, seeds):
    if p["mode"] == "address" and not p.get("event_id"):
        return direct_receipts(db, p)
    return seeds


def preview_investigation(folder, params):
    with localcontext() as ctx:
        ctx.prec = 50
        p = normalize_investigation(folder, params)
        _, _, preset = normalize(folder, p)
        with database(folder, p["asset"]) as db:
            seeds, message = matching(db, p, preset)
            roots = _roots(db, p, seeds)
        return dict(
            total=len(seeds),
            amount=fixed(sum((D(s["amount"]) for s in seeds), D(0))),
            items=seeds,
            message=message,
            upstream_items=roots,
            upstream_total=len(roots),
            upstream_amount=fixed(sum((D(s["amount"]) for s in roots), D(0))),
        )


def _combine(result, flows):
    events = {ev["event_id"]: ev for ev in result["events"]}
    for ev in events.values():
        ev.update(
            direction="downstream",
            downstream_amount=ev["attributed_amount"],
            upstream_amount="0",
            downstream_hops=ev["hops"],
            upstream_hops=None,
        )
    for key, flow in flows.items():
        amt = flow["amount"]
        if key in events:
            ev = events[key]
            # Two directions are views of one event, not additional transfers.
            ev.update(
                direction="both",
                upstream_amount=amt,
                upstream_hops=flow["hops"],
                attributed_amount=fixed(max(D(amt), D(ev["downstream_amount"]))),
            )
        else:
            ev = dict(flow["event"])
            ev.update(
                seed_id=None,
                direction="upstream",
                upstream_amount=amt,
                downstream_amount="0",
                upstream_hops=flow["hops"],
                downstream_hops=None,
                attributed_amount=amt,
                parents=[],
                contributions={},
                reasons=[],
                hops=flow["hops"],
            )
            events[key] = ev
    result["events"] = sorted(events.values(), key=order)


def _project(folder, result):
    p = result["params"]
    events = result["events"]
    up = result["upstream"]
    old = result["summary"]
    with readonly(label_path(folder)) as lab:
        nodes, edges = graph(events, result["endpoints"] + up["stops"], result["seeds"], p, lab)
    layers = {p["address"]: 0}

    def place(a, layer):
        if a not in layers or abs(layer) < abs(layers[a]):
            layers[a] = layer

    offset = 1 if p["mode"] == "case" else 0
    # When inspecting an incoming transfer the subject is its *recipient*.
    # Keep the investigation's original hop counts while shifting the drawing
    # one column left, so the payer and earlier sources remain upstream.
    receiving = int(
        p["mode"] == "event" and bool(result["seeds"]) and result["seeds"][0]["dst"] == p["address"]
    )
    by_id = {e["event_id"]: e for e in events}
    for e in events:
        if e["upstream_hops"] is not None:
            distance = e["upstream_hops"] + receiving
            place(e["src"], -distance)
            place(e["dst"], 1 - distance)
        if e["downstream_hops"] is not None:
            distance = e["downstream_hops"] - offset - receiving
            place(e["src"], distance - 1)
            place(e["dst"], distance)
    for n in nodes:
        n["layer"] = layers[n["address"]]
        n["hop"] = abs(n["layer"])
    for edge in edges:
        rows = [by_id[key] for key in edge["event_ids"]]
        for key in ("upstream_amount", "downstream_amount"):
            edge[key] = fixed(sum((D(r[key]) for r in rows), D(0)))
        a, b = D(edge["upstream_amount"]), D(edge["downstream_amount"])
        edge["direction"] = "both" if a and b else "upstream" if a else "downstream"
    message = result.get("outgoing_message", "")
    if events and not edges:
        message = "已完成归因，当前展示门槛下没有可见连线，请调低图中最低展示金额"
    elif up["roots"] and not result["seeds"]:
        message = message + "，仅展示符合条件的上游资金来源"
    elif not events:
        message = message + "，也无符合条件的入账"
    fees = result["transaction_fees"]
    stats = dict(
        old,
        node_count=len(nodes),
        edge_count=len(edges),
        event_count=len(events),
        visible_count=sum(e["visible"] for e in events),
        upstream_count=up["summary"]["event_count"],
        downstream_count=sum(r["downstream_hops"] is not None for r in events),
        upstream_hops=up["summary"]["max_hops"],
        downstream_hops=max(
            (e["downstream_hops"] - offset for e in events if e["downstream_hops"] is not None), default=0
        ),
        upstream_known=up["summary"]["known_amount"],
        upstream_unknown=up["summary"]["unknown_amount"],
        fee_count=len(fees),
        fee_eth=fixed(sum((D(v["fee_eth"]) for v in fees.values()), D(0))) if fees else None,
    )
    result.update(nodes=nodes, edges=edges, summary=stats, message=message)
    return result


def redraw(folder, result, display_min):
    """Rebuild display only. The stored ledger and caller's graph remain immutable."""
    with localcontext() as ctx:
        ctx.prec = 50
        d = decimal_amount(display_min, "图中最低展示金额")
        if abs(d.as_tuple().exponent) > 80 or d.adjusted() > 80:
            raise JobError("金额超出可用范围")
        projected = dict(
            result,
            params=dict(result["params"], display_min=fixed(d)),
            events=[dict(e) for e in result["events"]],
        )
        return _project(folder, projected)


def investigate(folder, params, progress=None):
    progress = progress or (lambda _: None)
    with localcontext() as ctx:
        ctx.prec = 50
        p = normalize_investigation(folder, params)
        progress("核对直接上游与下游调查范围")
        with database(folder, p["asset"]) as db:
            # Preflight receipt bounds before potentially expensive downstream traversal.
            direct = direct_receipts(db, p) if p["mode"] == "address" and not p.get("event_id") else None
        result = trace(folder, p, progress)
        result["outgoing_message"] = result["message"] if not result["seeds"] else ""
        original = result["original_case"]
        roots = direct if direct is not None else result["seeds"]
        with database(folder, p["asset"]) as db, readonly(label_path(folder)) as lab:
            upstream, flows = reverse(db, lab, p, roots, progress)
        result.update(
            upstream=upstream,
            original_case=original and p["upstream_hops"] == 1,
            original_downstream=original,
        )
        _combine(result, flows)
        result["transaction_fees"] = get_fees(folder, result["events"])
        return _project(folder, result)


def verify_investigation(folder, result, progress=None):
    """Reconstruct each layer against its immutable event/label snapshot.

    Issuance is independent from cached trace IDs and does not rely on client
    node scores or view-only risk highlighting. Original case snapshots still
    receive row-by-row verification against SQLite.
    """
    try:
        return _verify_investigation(folder, result, progress or (lambda _: None))
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        raise JobError("追踪快照字段不完整，请重新追踪") from exc


def _verify_investigation(folder, result, progress):
    def check(ok):
        if not ok:
            raise JobError("当前交易、金额或方向与单币种双向追踪快照不一致，请重新追踪")

    with localcontext() as ctx:
        ctx.prec = 50
        p = result["params"]
        check(result["address"] == p["address"] and result["asset"] == p["asset"])
        expected = investigate(folder, p, progress)
        for k in ("events", "ledger", "endpoints", "seeds", "upstream", "transaction_fees", "original_case"):
            check(expected[k] == result[k])
        for k, v in expected["summary"].items():
            check(result["summary"].get(k) == v)
        for k in ("nodes", "edges"):
            check(len(expected[k]) == len(result[k]))
            for gold, row in zip(expected[k], result[k]):
                check(all(row.get(col) == val for col, val in gold.items() if col != "label"))
        if expected["original_downstream"]:
            with database(folder, p["asset"]) as db:
                for ev in expected["events"]:
                    row = db.execute(
                        "SELECT * FROM events WHERE tx=? AND idx=?", (ev["tx_hash"], ev["event_order"])
                    ).fetchone()
                    check(all(ev[k] == v for k, v in describe(transfer(db, row)).items()))
    return True
