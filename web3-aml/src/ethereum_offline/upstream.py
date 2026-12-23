"""Source attribution for a single asset.

Replay each payer's observable balance in ascending event order. Then traverse
the resulting (strictly time-ordered) source relationship in reverse. No funds
are inferred across assets or provider boundaries.
"""

from collections import defaultdict
from decimal import Decimal as D
import heapq

from .config import JobError
from .engine import ZERO, judge_sp_relay
from .eth_input import WETH9
from .labels import policy
from .service import ALGORITHM, fixed
from .storage import TOKENS, LabelIndex, describe, transfer
from .timeline import Timeline

EPS = D(ALGORITHM["arithmetic"]["absolute_tolerance"])
MAX_LINKS = 150_000
MAX_HISTORY = 300_000
MAX_EXPANSIONS = 25_000


def order(event):
    return event["block"], event["event_order"]


def direct_receipts(db, p):
    """Select the first upstream layer using the same window as the outbound seeds."""
    lo, hi = D(p["min_amount"] or 0), D(p["max_amount"] or "Infinity")
    found = []
    for row in db.execute(
        "SELECT * FROM events INDEXED BY events_in WHERE dst=? AND token=? "
        "AND raw!='0' AND src!=dst AND ts>=? AND ts<? ORDER BY block,idx",
        (p["address"], TOKENS[p["asset"]], p["start"], p["seed_end"]),
    ):
        value = D(row[7]).scaleb(-18 if p["asset"] == "ETH" else -6)
        if (
            value < lo
            or value > hi
            or (value == lo and not p["min_inclusive"])
            or (value == hi and not p["max_inclusive"])
        ):
            continue
        if len(found) >= ALGORITHM["resources"]["max_seeds"]:
            raise JobError("直接入账数量超过单次上限，请缩小起点窗口、提高最低金额或分批调查")
        found.append(dict(describe(transfer(db, row)), seed_id=f"U{len(found)+1:04d}"))
    return found


class PayerHistory:
    """Snapshots of balances immediately before expenses, without a quadratic lot matrix.

    Every payment scales all extant lots by the same surviving fraction. Capture
    that cumulative factor when each lot arrives. The ratio of two such factors
    reconstructs the remaining amount for any prior lot at a queried payment.
    """

    def __init__(self, db, p, account, latest, progress):
        self.inflows, self.expenses = [], {}
        token = TOKENS[p["asset"]]

        def rows(side, index):
            # Native gaps are stored as zero-value self-entries. Read them once
            # on the expense side, while skipping ordinary self-transfers.
            keep = "(src!=dst OR raw='0')" if side == "src" and p["asset"] == "ETH" else "src!=dst"
            return db.execute(
                f"SELECT * FROM events INDEXED BY {index} WHERE {side}=? AND token=? "
                f"AND ts>=? AND (block,idx)<=(?,?) AND {keep} ORDER BY block,idx",
                (account, token, p["observation_start"], *latest),
            )

        balance, factor, start, gap = 0, D(1), 0, False
        for n, row in enumerate(heapq.merge(rows("src", "events_out"), rows("dst", "events_in"))):
            if n and n % 2000 == 0:
                progress(f"反向溯源已核对当前付款方 {n:,} 个资金动作")
            if n >= MAX_HISTORY:
                raise JobError("单地址历史记录过多，无法完整溯源，请缩小数据观察范围")
            raw = int(row[7])
            if raw == 0:
                if p["asset"] == "ETH" and row[5] == account and transfer(db, row).action == "data_gap":
                    # Any balance preceding a gap may already have been spent.
                    gap = True
                    balance, factor, start = 0, D(1), len(self.inflows)
                continue
            if row[6] == account:
                self.inflows.append((row, factor))
                balance += raw
            else:
                self.expenses[row[:2]] = (start, len(self.inflows), balance, factor, gap)
                if raw >= balance:
                    balance, factor, start = 0, D(1), len(self.inflows)
                else:
                    factor *= D(balance - raw) / balance
                    balance -= raw

    def portions(self, event, cap):
        start, end, balance, factor, gap = self.expenses[order(event)]
        if gap:
            # Match the forward engine's persistent native-gap barrier.
            return D(0), [], True, False
        decimals = -18 if event["asset"] == "ETH" else -6
        observed = D(balance).scaleb(decimals)
        target = D(event["amount"])
        scale = target / max(observed, target)
        # A capped result never silently treats unexpanded history as resolved.
        portions = []
        covered = D(0)
        for index in range(end - 1, max(start - 1, end - 1 - cap), -1):
            row, initial = self.inflows[index]
            remaining = D(row[7]).scaleb(decimals) * factor / initial
            value = remaining * scale
            if index == start:
                value = min(observed, target) - covered
            if value > 0:
                portions.append((row, remaining, value))
                covered += value
        return observed, portions, gap, end - start > cap


def relay_permitted(db, p, label, target):
    """Match only evidence-supported same-transaction Router paths."""
    if p["strict_services"]:
        return set()
    tx = target["tx_hash"]
    rows = [
        transfer(db, row)
        for row in db.execute(
            "SELECT * FROM events WHERE tx=? AND +token=? ORDER BY idx", (tx, TOKENS[p["asset"]])
        )
    ]
    relay_rows = [tr.relay_row() for tr in rows]
    allowed = set()
    for row in relay_rows:
        if row["to_address"] == target["src"] and row["log_index"] < target["event_order"]:
            decision, exits = judge_sp_relay(
                row,
                label,
                relay_rows,
                ALGORITHM["sp_relay"],
                dict(native_call_tree_validated=True, transaction_log_completeness=False),
            )
            if decision["r"] == 1 and any(e["event_id"] == target["event_id"] for e in exits):
                allowed.add(row["event_id"])
    return allowed


def reverse(db, label_db, p, roots, progress):
    """Attribute roots jointly. Repeated addresses may recur, but an event is processed once."""
    asset = p["asset"]
    labels = LabelIndex(label_db)
    high = Timeline(db, dict(p, start=p["observation_start"]), [], progress)
    level = p["upstream_hops"]
    minimum = D(p["min_tracked_amount"])
    cap = p["max_outgoing_per_node"]
    account_history = {}
    events = {r["event_id"]: r for r in roots}
    targets = set(events)
    queue = []
    requests = defaultdict(lambda: defaultdict(D))
    flows = {}
    links, stops = [], []
    settled = defaultdict(D)
    missing = defaultdict(D)
    # A selected outgoing event is the target spend (depth 0), not its own prior receipt.
    root_depth = 0 if p["mode"] == "event" or (p.get("event_id") and p["mode"] != "case") else 1
    for root in roots:
        key = root["event_id"]
        requests[key][key, root_depth] = D(root["amount"])
        heapq.heappush(queue, (-root["block"], -root["event_order"], key))

    def stop(event, root, depth, amount, reason, known):
        if amount <= 0:
            return
        (settled if known else missing)[root] += amount
        stops.append(
            dict(
                event_id=event["event_id"],
                root_event_id=root,
                address=event["src"],
                asset=asset,
                amount=fixed(amount),
                reason=reason,
                hops=depth,
                known=known,
            )
        )

    processed = 0
    while queue:
        _, _, key = heapq.heappop(queue)
        ev = events[key]
        parts = requests.pop(key)
        processed += 1
        if processed % 100 == 1:
            progress(f"{asset} 正在复核上游来源，已核对 {processed:,} 个事件")
        if processed > MAX_EXPANSIONS:
            raise JobError("上游关联事件超过资源限制，请降低上游深度或提高归因门槛后重试")
        total = sum(parts.values(), D(0))
        if total > D(ev["amount"]) + EPS:
            raise JobError("上游来源金额超过事件可用额度，已停止追踪")
        hops = min(depth for root, depth in parts)
        if hops:
            flows[key] = dict(event=ev, amount=fixed(total), hops=hops)
        active = {}
        for (root, depth), quantity in parts.items():
            if level is not None and depth >= level:
                stop(ev, root, depth, quantity, "depth_limit", True)
            elif total < minimum and depth:
                stop(ev, root, depth, quantity, "below_min_tracked_amount", False)
            else:
                active[root, depth] = quantity
        if not active:
            continue
        payer = ev["src"]
        label = labels.get(("ethereum", payer)) or {}
        service = policy(label)
        reason = None
        allowed = None
        if payer == ZERO:
            reason = "zero_address"
        elif ev["src"] == ev["dst"]:
            reason = "self_transfer"
        elif service["action"] == "stop":
            reason = service["reason"]
        elif asset == "ETH" and payer == WETH9:
            # Deposits mint WETH, withdrawals burn WETH. Never connect two
            # users across the wrapping contract as if it were a wallet.
            reason = "eth_wrap"
        elif service["action"] == "relay":
            allowed = relay_permitted(db, p, label, ev)
            if not allowed:
                reason = "router_relay_disabled" if p["strict_services"] else "INSUFFICIENT_EVIDENCE"
        elif (TOKENS[asset], payer) in high:
            reason = "unknown_aggregator"
        if reason:
            for (root, depth), quantity in active.items():
                stop(
                    ev,
                    root,
                    depth,
                    quantity,
                    reason,
                    depth > 0
                    and reason
                    not in (
                        "unknown_aggregator",
                        "INSUFFICIENT_EVIDENCE",
                        "router_relay_disabled",
                        "self_transfer",
                    ),
                )
            continue

        # Processing latest payments first makes every earlier queried expense
        # of this address available from the same forward replay.
        if payer not in account_history:
            account_history[payer] = PayerHistory(db, p, payer, order(ev), progress)
        observed, portions, gap, limited = account_history[payer].portions(ev, cap)
        attributed = defaultdict(D)
        for row, remaining, share in portions:
            source = describe(transfer(db, row))
            parent = source["event_id"]
            if allowed is not None and parent not in allowed:
                continue
            if order(source) >= order(ev) or source["dst"] != payer or source["asset"] != asset:
                raise JobError("上游事件与当前支出方向或先后次序不匹配")
            if parent not in events:
                events[parent] = source
                heapq.heappush(queue, (-source["block"], -source["event_order"], parent))
            for (root, depth), quantity in active.items():
                value = share * quantity / D(ev["amount"])
                if value <= 0:
                    continue
                if len(links) >= MAX_LINKS:
                    raise JobError("上游分配记录超过资源限制，请缩小追踪范围")
                attributed[root, depth] += value
                links.append(
                    dict(
                        parent_event_id=parent,
                        child_event_id=key,
                        asset=asset,
                        root_event_id=root,
                        direction="upstream",
                        source_address=source["src"],
                        payer_address=payer,
                        amount=fixed(value),
                        hops=depth + 1,
                        observed_balance=fixed(observed),
                        available_amount=fixed(remaining),
                        target_share=fixed(quantity),
                    )
                )
                if parent in targets:
                    # This credit has already been requested as an independent
                    # observation. Do not consume its parents a second time.
                    stop(source, root, depth + 1, value, "shared_root", True)
                else:
                    requests[parent][root, depth + 1] += value

        for (root, depth), quantity in active.items():
            delta = quantity - attributed[root, depth]
            if delta < -EPS:
                raise JobError("反向分配超过待核对金额")
            if delta > EPS or (delta > 0 and not attributed[root, depth]):
                reason = (
                    "upstream_limit"
                    if limited
                    else (
                        "native_data_gap"
                        if gap
                        else "INSUFFICIENT_EVIDENCE" if allowed is not None else "unobserved_source"
                    )
                )
                stop(ev, root, depth, delta, reason, False)

    ledger = []
    for root in roots:
        k = root["event_id"]
        value = D(root["amount"])
        if abs(value - settled[k] - missing[k]) > EPS:
            raise JobError("上游实际金额与分配来源、未确定来源核对失败")
        ledger.append(
            dict(
                event_id=k,
                asset=asset,
                target_amount=fixed(value),
                known_amount=fixed(settled[k]),
                unknown_amount=fixed(missing[k]),
            )
        )
    summary = {
        k: fixed(sum((D(r[k]) for r in ledger), D(0)))
        for k in ("target_amount", "known_amount", "unknown_amount")
    }
    summary.update(
        root_count=len(roots),
        max_hops=max((s["hops"] for s in stops), default=0),
        event_count=len(flows),
        reconciled=True,
    )
    return dict(roots=roots, allocations=links, ledger=ledger, stops=stops, summary=summary), flows
