"""Single-asset event selection, joint attribution and auditable graph views."""

from collections import defaultdict
from decimal import Decimal, localcontext
from pathlib import Path

from .config import ADDRESS, HASH, JobError, decimal_amount, integer, read_json
from .engine import ZERO, trace_seed_batch
from .fees import fee_record
from .sources import sha256
from .storage import (
    TOKENS,
    LabelIndex,
    cases,
    database,
    describe,
    label_path,
    meta,
    readonly,
    transfer,
)
from .timeline import Timeline

ALGORITHM = read_json(Path(__file__).with_name("algorithm.json"))
D = Decimal


def fixed(value):
    return format(value, "f")


def normalize(folder, params):
    info = meta(folder)
    asset, mode = params.get("asset"), params.get("mode", "address")
    if asset not in TOKENS or asset not in info["assets"]:
        raise JobError("本批次未导入该币种")
    if mode not in ("case", "address", "event"):
        raise JobError("请选择案件、地址或单笔事件")
    preset = cases(folder) if mode == "case" else {}
    address = (params.get("address") or preset.get("address") or "").strip().lower()
    if not ADDRESS.fullmatch(address):
        raise JobError("请输入有效的以太坊地址")
    if mode == "case" and address != preset.get("address"):
        raise JobError("案件地址或批次不匹配，请使用内置案件预设")
    default = "100" if asset != "ETH" else ("1" if mode == "case" else "0.001")
    p = dict(params, mode=mode, address=address, asset=asset)
    for key in ("start", "end", "seed_end"):
        fallback = info["start"] if key == "start" else info["end"]
        if key == "seed_end":
            fallback = min(p["end"], preset.get(key, p["end"]))
        p[key] = integer(fallback if params.get(key) is None else params[key], key)
    if not info["start"] <= p["start"] < p["seed_end"] <= p["end"] <= info["end"]:
        raise JobError("起点时间和追踪截止须在批次范围内，起点截止不得晚于追踪截止")
    for key in ("max_outgoing_per_node", "supernode_tx_threshold", "max_hops"):
        val = p.get(key, ALGORITHM["trace"][key])
        p[key] = None if val is None and key == "max_hops" else integer(val, key, 1)
    for key in ("min_amount", "max_amount", "display_min", "min_tracked_amount"):
        val = p.get(key)
        if val is None or val == "":
            if key in ("min_amount", "max_amount"):
                p[key] = None
                continue
            val = default
        amount = decimal_amount(val, key)
        if abs(amount.as_tuple().exponent) > 80 or amount.adjusted() > 80:
            raise JobError("金额超出可用范围")
        p[key] = fixed(amount)
    if p["max_amount"] and p["min_amount"] and D(p["min_amount"]) > D(p["max_amount"]):
        raise JobError("最低金额不能高于最高金额")
    for key in ("min_inclusive", "max_inclusive", "strict_services"):
        if not isinstance(p.setdefault(key, key != "strict_services"), bool):
            raise JobError("请选择合法的边界与服务商策略")
    original = (
        mode == "case"
        and all(p[k] == preset[k] for k in ("start", "seed_end", "end"))
        and not p["strict_services"]
        and D(p["min_tracked_amount"]) == D(default)
        and all(
            p[k] == ALGORITHM["trace"][k]
            for k in ("max_hops", "max_outgoing_per_node", "supernode_tx_threshold")
        )
    )
    return p, original, preset


def matching(db, p, preset):
    asset, start, seed_end = p["asset"], p["start"], p["seed_end"]
    event_id = p.get("event_id")
    if p["mode"] == "case":
        choices = preset["assets"][asset]
        selected = [s for s in choices if not event_id or s["event_id"] == event_id]
        if not selected:
            raise JobError("案件起点与所选币种不一致，请重新选择")
        if any(not start <= s["time"] < seed_end for s in selected):
            raise JobError("选定案件事件不在起点时间内")
        for s in selected:
            row = db.execute(
                "SELECT * FROM events WHERE tx=? AND idx=?", (s["tx_hash"], s["event_order"])
            ).fetchone()
            if any(s[k] != v for k, v in describe(transfer(db, row)).items()):
                raise JobError("案件起点与当前事件库不一致")
        return selected, ""
    if p["mode"] == "event" or event_id:
        tx = str(event_id).split(":")
        if len(tx) < 3 or tx[0] != "ethereum" or not HASH.fullmatch(tx[1]):
            raise JobError("请指定交易哈希及完整事件位置")
        for row in db.execute("SELECT * FROM events WHERE tx=? AND +token=?", (tx[1], TOKENS[asset])):
            t = transfer(db, row)
            if t.event_id == event_id:
                if not start <= t.epoch < seed_end or not int(t.raw):
                    raise JobError("选中事件不在起点时间内或金额为零")
                if p["address"] not in (t.sender, t.recipient) or (
                    p["mode"] == "address" and t.sender != p["address"]
                ):
                    raise JobError("选中事件与当前地址或转出方向不一致")
                return [dict(describe(t), seed_id="S0001")], ""
        raise JobError("当前资产中不存在该事件，请核对哈希、币种及事件位置")
    choices, has_out, in_window = [], False, False
    low = D(p["min_amount"] or 0)
    high = D(p["max_amount"] or "Infinity")
    for row in db.execute(
        "SELECT * FROM events INDEXED BY events_out "
        "WHERE src=? AND token=? AND raw!='0' ORDER BY block,idx",
        (p["address"], TOKENS[asset]),
    ):
        has_out = True
        if not start <= row[2] < seed_end:
            continue
        in_window = True
        value = D(row[7]).scaleb(-18 if asset == "ETH" else -6)
        if (
            value < low
            or value > high
            or (value == low and not p["min_inclusive"])
            or (value == high and not p["max_inclusive"])
        ):
            continue
        if len(choices) >= ALGORITHM["resources"]["max_seeds"]:
            raise JobError(f"起点数量超过 {len(choices):,} 笔，请缩小时间、金额范围或分批追踪")
        choices.append(dict(describe(transfer(db, row)), seed_id=f"S{len(choices)+1:04d}"))
    reason = (
        "当前币种无正金额转出"
        if not has_out
        else "所选起点时间内无转出" if not in_window else "金额筛选范围内无合格转出"
    )
    return choices, "" if choices else reason


def preview(folder, params):
    with localcontext() as ctx:
        ctx.prec = 50
        p, _, preset = normalize(folder, params)
        with database(folder, p["asset"]) as db:
            seeds, message = matching(db, p, preset)
        return dict(
            total=len(seeds),
            amount=fixed(sum((D(s["amount"]) for s in seeds), D(0))),
            items=seeds,
            message=message,
        )


def snapshot(folder, p, seeds):
    merged, ends, ledger = {}, [], []
    for seed in seeds:
        key = seed["seed_id"]
        path = Path(folder) / "cases" / f"{p['asset']}_{key}.json"
        if sha256(path) != seed["snapshot_sha256"]:
            raise JobError("案件归因快照核验失败，请恢复内置数据")
        doc = read_json(path)
        ledger.append(
            {
                k: seed[k]
                for k in ("event_id", "seed_id", "amount", "added", "covered", "wallet", "source_task")
            }
        )
        ends.extend(doc["endpoints"])
        for row in doc["events"]:
            ev = merged.setdefault(
                row["event_id"], dict(row, attributed_amount="0", parents=[], contributions={})
            )
            value = D(row["attributed_amount"])
            ev["attributed_amount"] = fixed(D(ev["attributed_amount"]) + value)
            ev["contributions"][key] = fixed(value)
            ev["hops"] = max(ev["hops"], row["hops"])
            ev["parents"].extend(row["parents"])
            if row["seed_id"]:
                ev["seed_id"] = row["seed_id"]
    return sorted(merged.values(), key=lambda x: (x["block"], x["event_order"])), ends, ledger


def calculate(db, label_db, p, seeds, progress):
    cfg = dict(
        ALGORITHM,
        trace={k: p[k] for k in ALGORITHM["trace"]},
        sp_relay=dict(ALGORITHM["sp_relay"], enabled=not p["strict_services"]),
    )
    stream = Timeline(db, dict(p, start=p.get("observation_start", p["start"])), seeds, progress)
    keys = {(s["tx_hash"], s["event_order"]): s["seed_id"] for s in seeds}
    data = dict(transaction_log_completeness=False, native_call_tree_validated=True)
    raw, links, additions, stops, _ = trace_seed_batch(
        stream, keys, LabelIndex(label_db), cfg, data, stream, progress
    )
    events, ledger, ends = [], [], []
    for datum in raw:
        tr = datum["transfer"]
        # Protocol interpretation can add evidence to a native transfer. Keep
        # the original source columns unchanged for independent report checks.
        row = describe(tr)
        if tr.kind == "native":
            source = db.execute("SELECT * FROM events WHERE tx=? AND idx=?", (tr.tx, tr.log)).fetchone()
            original = describe(transfer(db, source))
            if original != row:
                original.update(resolved_business=tr.business, resolved_business_evidence=tr.evidence)
            row = original
        events.append(
            dict(
                row,
                seed_id=datum["seed"],
                attributed_amount=fixed(datum["tracked"]),
                parents=[],
                contributions={},
                hops=datum["hops"],
                reasons=datum["reasons"],
                decision=datum["decision"],
            )
        )
    for key, ix, amount, covered, added in additions:
        ev = events[ix]
        ev["contributions"][key] = fixed(added)
        ledger.append(
            dict(
                seed_id=key,
                event_id=ev["event_id"],
                amount=fixed(amount),
                covered=fixed(covered),
                added=fixed(added),
            )
        )
    if len(ledger) != len(seeds):
        raise JobError("起点未能完整核对，追踪已中止")
    for parent, child, key, value, hops in links:
        ev = events[child]
        ev["parents"].append(
            dict(event_id=events[parent]["event_id"], seed_id=key, amount=fixed(value), hops=hops)
        )
        c = ev["contributions"]
        c[key] = fixed(D(c.get(key, "0")) + value)
    for ix, key, token, address, amount, reason, trigger in stops:
        ends.append(
            dict(
                seed_id=key,
                event_id=events[ix]["event_id"],
                address=address,
                amount=fixed(amount),
                reason=reason,
                trigger_event_id=trigger,
            )
        )
    return events, ends, ledger


def reconcile(ledger, ends):
    totals = defaultdict(Decimal)
    for stop in ends:
        totals[stop["seed_id"]] += D(stop["amount"])
    if set(totals) - {row["seed_id"] for row in ledger}:
        raise JobError("出现未匹配起点的终点资金")
    for source in ledger:
        amt = totals[source["seed_id"]]
        if abs(D(source["added"]) - amt) > D(ALGORITHM["arithmetic"]["absolute_tolerance"]):
            raise JobError("来源金额未通过终点账本核验，追踪已中止")
        source["endpoint"] = fixed(amt)
    return (fixed(sum((D(s["added"]) for s in ledger), D(0))), fixed(sum(totals.values(), D(0))))


def get_fees(folder, events):
    charges = {}
    if (Path(folder) / "native_prepared.sqlite").exists():
        with database(folder, "ETH") as db:
            for tx in dict.fromkeys(e["tx_hash"] for e in events):
                row = db.execute("SELECT payer,gas_price,gas_used FROM fees WHERE tx=?", (tx,)).fetchone()
                if row and row[1] is not None and row[2] is not None:
                    charges[tx] = fee_record(tx, *row)
    for ev in events:
        ev["fee"] = charges.get(ev["tx_hash"])
    return charges


def graph(events, stops, seeds, p, label_db):
    lookup = LabelIndex(label_db)
    minimum = D(p["display_min"])
    senders = {s["src"] for s in seeds}
    reasons = defaultdict(set)
    for stop in stops:
        reasons[stop["address"]].add(stop["reason"])
    nodes, edges = {}, {}
    for ev in events:
        src, dst = ev["src"], ev["dst"]
        ev["visible"] = D(ev["attributed_amount"]) >= minimum and D(ev["attributed_amount"]) > 0
        if not ev["visible"]:
            continue
        for address, hop in ((src, ev["hops"] - 1), (dst, ev["hops"])):
            if address not in nodes:
                nodes[address] = dict(
                    address=address,
                    label=lookup.get(("ethereum", address)),
                    is_seed=address in senders,
                    is_current=address == p["address"],
                    is_zero=address == ZERO,
                    hop=hop,
                    reasons=sorted(reasons[address]),
                )
            nodes[address]["hop"] = min(nodes[address]["hop"], hop)
        edge = edges.setdefault(
            (src, dst),
            dict(src=src, dst=dst, asset=p["asset"], amount="0", attributed_amount="0", event_ids=[]),
        )
        edge["event_ids"].append(ev["event_id"])
        for key in ("amount", "attributed_amount"):
            edge[key] = fixed(D(edge[key]) + D(ev[key]))
    return list(nodes.values()), list(edges.values())


def trace(folder, params, progress=None):
    progress = progress or (lambda _: None)
    with localcontext() as ctx:
        ctx.prec = ALGORITHM["arithmetic"]["precision"]
        p, original, preset = normalize(folder, params)
        progress("核对资产、起点与时间范围")
        with database(folder, p["asset"]) as db, readonly(label_path(folder)) as label_db:
            seeds, message = matching(db, p, preset)
            if not seeds:
                events, ends, ledger = [], [], []
            elif original:
                progress("核对原任务中的逐笔归因与终点账本")
                events, ends, ledger = snapshot(folder, p, seeds)
            else:
                progress("按区块和事件顺序分配各起点的资金")
                events, ends, ledger = calculate(db, label_db, p, seeds, progress)
            progress("复核终点账本并合并展示连线")
            added, endpoint = reconcile(ledger, ends)
            nodes, edges = graph(events, ends, seeds, p, label_db)
        fees = get_fees(folder, events)
        if events and not edges:
            message = "已完成归因，当前展示门槛下没有可见连线，请调低图中最低展示金额"
        summary = dict(
            event_count=len(events),
            visible_count=sum(e["visible"] for e in events),
            max_hops=max((e["hops"] for e in events), default=0),
            seed_count=len(seeds),
            node_count=len(nodes),
            edge_count=len(edges),
            endpoint_count=len(ends),
            added=added,
            endpoint=endpoint,
            reconciled=True,
            fee_count=len(fees),
            fee_eth=fixed(sum((D(r["fee_eth"]) for r in fees.values()), D(0))) if fees else None,
        )
        return dict(
            params=p,
            address=p["address"],
            asset=p["asset"],
            nodes=nodes,
            edges=edges,
            events=events,
            endpoints=ends,
            seeds=seeds,
            ledger=ledger,
            transaction_fees=fees,
            summary=summary,
            original_case=original,
            message=message,
        )
