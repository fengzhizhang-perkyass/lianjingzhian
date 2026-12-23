"""Compose independent, immutable asset ledgers without converting or adding currencies."""

from decimal import Decimal, localcontext

from src.ethereum_offline.config import JobError

AMOUNTS = ("min_amount", "max_amount", "min_inclusive", "max_inclusive", "min_tracked_amount", "display_min")
LISTS = ("events", "seeds", "ledger", "endpoints", "edges")
UPSTREAM = ("roots", "allocations", "stops", "ledger")


def resolve_scope(p, available):
    asset = p.get("asset")
    scope = p.get("scope") or ("single" if asset and asset != "ALL" else "all")
    selected = p.get("assets")
    if scope == "all":
        if p.get("event_id") or p.get("mode") == "event":
            raise JobError("指定单笔转移时请选择该事件的币种")
        if asset not in (None, "ALL"):
            raise JobError("全部币种与单币种选择冲突")
        assets = list(available)
        asset = "ALL"
    else:
        if not asset and selected and len(selected) == 1:
            asset = selected[0]
        if asset not in available:
            raise JobError("当前批次未导入该币种")
        assets = [asset]
    if selected is not None and sorted(selected) != sorted(assets):
        raise JobError("所选资产与当前调查范围不一致，请刷新后重试")
    if not assets:
        raise JobError("本批次尚无可追踪资产")
    if scope == "all" and any(p.get(k) is not None for k in AMOUNTS):
        raise JobError("总图请按币种分别设置金额门槛")
    return dict(p, assets=assets, asset=asset, scope=scope)


def slices(folder, p):
    from src.ethereum_offline import normalize_investigation

    result = {}
    shared = {k: v for k, v in p.items() if k not in ("assets", "scope", "asset_params", "asset")}
    shared.setdefault("mode", "address")
    shared.setdefault("upstream_hops", 1)
    shared.setdefault("downstream_hops", shared.get("max_hops"))
    shared["risk_threshold"] = p.get("risk_threshold", 0)
    for asset in p["assets"]:
        try:
            result[asset] = normalize_investigation(
                folder, dict(shared, asset=asset) | p.get("asset_params", {}).get(asset, {})
            )
        except JobError as exc:
            raise JobError(f"{asset} · {exc}") from exc
    return result


def view_params(p, plans):
    first = next(iter(plans.values()))
    base = {k: v for k, v in first.items() if k not in AMOUNTS}
    if p["scope"] == "single":
        base.update(first)
    base.update(
        asset=p["asset"],
        assets=p["assets"],
        scope=p["scope"],
        batch_id=p["batch_id"],
        risk_threshold=p.get("risk_threshold", 0),
        upstream_hops=p.get("upstream_hops", 1),
        downstream_hops=p.get("downstream_hops", p.get("max_hops")),
        asset_params={a: {k: plan[k] for k in AMOUNTS if k in plan} for a, plan in plans.items()},
    )
    return base


def preview(folder, p):
    from src.ethereum_offline import preview_investigation

    plans = slices(folder, p)
    by_asset = {}
    for asset, plan in plans.items():
        try:
            by_asset[asset] = preview_investigation(folder, plan)
        except JobError as exc:
            raise JobError(f"{asset} · {exc}") from exc

    def joined(k):
        return [dict(item, asset=asset) for asset, doc in by_asset.items() for item in doc.get(k, ())]

    out = dict(
        total=sum(d["total"] for d in by_asset.values()),
        items=joined("items"),
        upstream_total=sum(d.get("upstream_total", 0) for d in by_asset.values()),
        upstream_items=joined("upstream_items"),
        by_asset={
            a: {k: v for k, v in d.items() if k not in ("items", "upstream_items")}
            for a, d in by_asset.items()
        },
        message=" · ".join(f'{a} {d["message"]}' for a, d in by_asset.items() if d.get("message")),
        asset=p["asset"],
        assets=p["assets"],
        scope=p["scope"],
    )
    if p["scope"] == "single":
        out.update(by_asset[p["asset"]])
    return out


def combine(p, parts):
    """Only counts are aggregated. ETH network fees use the distinct outer transaction hash."""
    if p["scope"] == "single":
        d = parts[p["asset"]]
        return dict(
            d,
            params=p,
            scope=p["scope"],
            assets=p["assets"],
            summary=dict(d["summary"], by_asset={p["asset"]: dict(d["summary"])}),
        )
    nodes = {}
    fees = {}
    msgs = []
    for asset, d in parts.items():
        if d["address"] != p["address"] or d["asset"] != asset or not d["summary"]["reconciled"]:
            raise JobError(f"{asset} 账本与调查条件不一致")
        for n in d["nodes"]:
            addr = n["address"]
            if addr not in nodes:
                nodes[addr] = dict(n, assets=[], layers={})
            node = nodes[addr]
            node["assets"].append(asset)
            layer = n.get("layer", n.get("hop", 0))
            node["layers"][asset] = layer
            if abs(layer) < abs(node.get("layer", 10**12)):
                node["layer"] = layer
                node["hop"] = abs(layer)
            node["is_seed"] = node.get("is_seed", False) or n.get("is_seed", False)
            node["reasons"] = sorted(set(node.get("reasons", ())) | set(n.get("reasons", ())))
        if d.get("message"):
            msgs.append(f'{asset} · {d["message"]}')
        for tx, fee in d["transaction_fees"].items():
            if tx in fees and Decimal(fees[tx]["fee_eth"]) != Decimal(fee["fee_eth"]):
                raise JobError("同一外层交易的手续费记录不一致")
            fees[tx] = fee
    if p["address"] in nodes:
        nodes[p["address"]]["layer"] = 0

    def flatten(field):
        return [dict(r, asset=a) for a, d in parts.items() for r in d.get(field, [])]

    data = {key: flatten(key) for key in LISTS}
    up = {a: d["upstream"] for a, d in parts.items()}
    upstream = {k: [dict(r, asset=a) for a, u in up.items() for r in u.get(k, [])] for k in UPSTREAM}
    upstream["by_asset"] = up
    data["events"].sort(key=lambda ev: (ev["block"], ev["event_order"], ev["asset"]))
    if len({ev["event_id"] for ev in data["events"]}) != len(data["events"]):
        raise JobError("合并时发现重复事件标识")
    summaries = {a: d["summary"] for a, d in parts.items()}
    with localcontext() as ctx:
        ctx.prec = 50
        fee_total = (
            format(sum((Decimal(v["fee_eth"]) for v in fees.values()), Decimal(0)), "f") if fees else None
        )
    summary = dict(
        by_asset=summaries,
        reconciled=True,
        node_count=len(nodes),
        edge_count=len(data["edges"]),
        event_count=len(data["events"]),
        visible_count=sum(e["visible"] for e in data["events"]),
        seed_count=len(data["seeds"]),
        endpoint_count=len(data["endpoints"]),
        fee_count=len(fees),
        fee_eth=fee_total,
        shared_address_count=sum(len(n["assets"]) > 1 for n in nodes.values()),
    )
    for k in ("max_hops", "upstream_hops", "downstream_hops"):
        summary[k] = max((d.get(k) or 0 for d in summaries.values()), default=0)
    for k in ("upstream_count", "downstream_count"):
        summary[k] = sum(d.get(k, 0) for d in summaries.values())
    return dict(
        **data,
        asset="ALL",
        assets=p["assets"],
        scope="all",
        params=p,
        address=p["address"],
        summary=summary,
        nodes=list(nodes.values()),
        upstream=upstream,
        transaction_fees=fees,
        groups=[],
        original_case=all(d["original_case"] for d in parts.values()),
        message="；".join(msgs),
    )
