"""从原 Trace 复制并整合的共享金额归因核心；不含 TPP 和旧案件入口。

归因总额使用样本观察余额比例，再按来源到达顺序消费预算。
资产键使用 chain:contract 或 ethereum:native，金额精度由 Transfer.decimals 提供。
"""

from __future__ import annotations
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import groupby
from .config import JobError
from .eth_input import UNISWAP_V2_ROUTER, WETH9

ZERO = "0x" + "0" * 40


# 对外保留名称，查询实现支持小型快照及百万级磁盘索引。
from .labels import label_lookup, policy


def sp_category(label, relay_cfg):
    """返回结构化服务分支：停止原因、dex_router 或空值，不重映射原始类别。"""
    selected = policy(label)
    return (
        selected["reason"]
        if selected["action"] == "stop"
        else ("dex_router" if selected["action"] == "relay" else "")
    )


def judge_sp_relay(entry, label, rows, relay_cfg, metadata):
    """R 只判定明确 DEX Router 的同交易、同资产后继，不解析兑换业务。"""
    selected = policy(label)
    category = label.get("category", [])
    key = (entry["chain_id"], entry["tx_hash"], entry["token_address"])
    exits = [
        row
        for row in rows
        if row["from_address"] == entry["to_address"]
        and row["log_index"] > entry["log_index"]
        and row["amount"] > 0
        and (
            entry.get("kind") != "native"
            or (
                len(row.get("trace_path", [])) > len(entry.get("trace_path", []))
                and row.get("trace_path", [])[: len(entry.get("trace_path", []))]
                == entry.get("trace_path", [])
            )
        )
    ]
    incoming = [row for row in rows if row["to_address"] == entry["to_address"]]
    outgoing = [row for row in rows if row["from_address"] == entry["to_address"]]
    in_amount = sum((row["amount"] for row in incoming), Decimal(0))
    out_amount = sum((row["amount"] for row in outgoing), Decimal(0))
    # 每交易完整性清单可覆盖全局声明；调用方不能因为样本中有两行就推断完整。
    complete = metadata.get("transaction_log_completeness") is True
    manifest = metadata.get("complete_transactions")
    if manifest is not None:
        complete = any(
            (item.get("chain_id"), item.get("transaction_hash"), item.get("token_address")) == key
            for item in manifest
        )
    if entry.get("kind") == "native":
        complete = metadata.get("native_call_tree_validated") is True and not any(
            row.get("action") == "data_gap" for row in rows
        )
    ordered_chains = metadata.get("ordered_log_chains", ["ethereum"])
    ordered = entry["chain_id"] in ordered_chains and all(row.get("log_index_valid", False) for row in rows)
    consistent = len({(row["block_number"], row["event_time_epoch"]) for row in rows}) == 1
    decision = {
        "chain_id": key[0],
        "transaction_hash": key[1],
        "token_address": key[2],
        "sp_address": entry["to_address"],
        "entity_name": label.get("entity_name", ""),
        "category": category,
        "address_role": label.get("address_role", []),
        "matched_rules": selected["matched_rules"],
        "entry_event_id": entry["event_id"],
        "r": 0,
        "decision_reason": "",
        "evidence_scope": "same_tx_same_asset_router_only",
        "incoming_event_ids": [row["event_id"] for row in incoming],
        "outgoing_event_ids": [row["event_id"] for row in outgoing],
        "reachable_event_ids": [],
        "incoming_amount": str(in_amount),
        "outgoing_amount": str(out_amount),
        "visible_net_inflow": str(in_amount - out_amount),
        "amount_relation": (
            "out_gt_in" if out_amount > in_amount else ("out_lt_in" if out_amount < in_amount else "equal")
        ),
        "label_version": label.get("label_version", "BACKEND_SUPPLIED"),
    }
    if selected["action"] == "continue":
        decision.update({"r": None, "decision_reason": "NOT_ROUTER"})
        return decision, []
    if selected["action"] == "stop":
        decision.update(r=None, decision_reason=selected["reason"])
    elif not relay_cfg.get("enabled", True):
        decision["decision_reason"] = "router_relay_disabled"
    elif not complete or not ordered or not consistent or metadata.get("rejected_rows", 0):
        decision["decision_reason"] = "INSUFFICIENT_EVIDENCE"
        decision["missing_evidence"] = [
            name
            for name, present in [
                (
                    (
                        "complete_native_calls"
                        if entry.get("kind") == "native"
                        else "complete_target_token_logs"
                    ),
                    complete,
                ),
                ("ordered_logs", ordered),
                ("consistent_block_time", consistent),
                ("no_rejected_input_rows", not metadata.get("rejected_rows", 0)),
            ]
            if not present
        ]
    elif len(rows) > int(relay_cfg.get("max_tx_edges", 10000)):
        decision.update({"r": None, "decision_reason": "BUDGET_EXCEEDED"})
    elif exits:
        decision.update(
            {
                "r": 1,
                "decision_reason": "SAME_TX_ASSET_ROUTER_RELAY",
                "reachable_event_ids": [row["event_id"] for row in exits],
            }
        )
        return decision, exits
    else:
        earlier = [row for row in outgoing if row["amount"] > 0]
        decision["decision_reason"] = "NO_ELIGIBLE_SAME_TX_EXIT" if earlier else "TOKEN_SCOPE_TERMINAL"
    return decision, []


def trace_attributed_amount(available, amount, observed_balance):
    """按样本余额比例分配当前转出，归因量同时受可用预算和实际转账额约束。"""
    return min(available, amount * min(Decimal(1), available / max(amount, observed_balance)))


@dataclass(frozen=True)
class Transfer:
    block: int
    log: int
    epoch: int
    tx: str
    token: str
    sender: str
    recipient: str
    raw: str
    source_row: int
    symbol: str
    contract: str
    decimals: int
    kind: str = "erc20"
    trace_address: str = ""
    action: str = ""
    business: str = ""
    evidence: dict | None = None

    @property
    def amount(self):
        return Decimal(self.raw).scaleb(-self.decimals)

    @property
    def event_id(self):
        if self.kind == "native":
            return f"ethereum:{self.tx}:" + (
                "root" if self.trace_address == "[]" else "trace:" + self.trace_address
            )
        return f"ethereum:{self.tx}:{self.log}"

    def relay_row(self):
        import json

        return {
            "kind": self.kind,
            "trace_path": json.loads(self.trace_address or "[]"),
            "action": self.action,
            "chain_id": "ethereum",
            "token_address": self.contract,
            "tx_hash": self.tx,
            "from_address": self.sender,
            "to_address": self.recipient,
            "log_index": self.log,
            "log_index_valid": True,
            "block_number": self.block,
            "event_time_epoch": self.epoch,
            "event_id": self.event_id,
            "amount": self.amount,
        }


@dataclass
class Lot:
    event: int
    root: str
    amount: Decimal
    hops: int
    relay_steps: int
    allowed: frozenset | None


def trace_seed_batch(transfers, seeds, labels, config, metadata, high_degree, progress=None):
    """返回事件、父事件分配、种子注资与期末余额。顺序由调用方验证。

    保留原 Trace 的比例公式和到达顺序消费。每份余额另携带来源种子，
    因而归集和分支统计不需要重跑或叠加互相竞争的单种子结果。
    """
    cfg, relay = config["trace"], config["sp_relay"]
    labels_map = label_lookup(labels)
    balances = defaultdict(int)
    inventory = defaultdict(deque)
    used = defaultdict(int)
    events, links, ledger, endpoints, limits = [], [], [], [], []
    total_hops = None if cfg["max_hops"] is None else int(cfg["max_hops"])
    outgoing_cap = int(cfg["max_outgoing_per_node"])
    minimum = Decimal(cfg.get("min_tracked_amount", "0"))
    blocked_native = set()

    def stop(lot, token, address, reason, trigger=None):
        endpoints.append((lot.event, lot.root, token, address, lot.amount, reason, trigger))

    # A lazy event source may discover later addresses during propagation.
    # groupby would prefetch the next transaction before these are scheduled.
    batches = (
        transfers.transactions()
        if hasattr(transfers, "transactions")
        else groupby(transfers, key=lambda row: (row.block, row.tx))
    )
    for _, tx_rows in batches:
        tx_rows = list(tx_rows)
        if len(tx_rows) > config["resources"]["max_logs_per_transaction"]:
            raise JobError("同交易日志超过资源上限，追踪未完成")
        relay_rows = {}
        router_keys = set()
        for transfer in tx_rows:
            if (
                transfer.kind == "native"
                and transfer.recipient == WETH9
                and transfer.action in {"top_level_call", "internal_call"}
                and int(transfer.raw) > 0
                and transfer.business not in {"eth_wrap", "eth_swap"}
            ):
                # 固定 WETH9 的成功、正金额 CALL 只能经 payable deposit/fallback
                # 入账；也覆盖带额外 calldata 的调用。SELFDESTRUCT 不走此规则。
                transfer = replace(
                    transfer,
                    business="eth_wrap",
                    evidence={
                        "protocol": "Ethereum WETH9",
                        "output_asset": WETH9,
                        "rule": "successful_positive_call_to_canonical_weth9",
                        "reference": "https://repo.sourcify.dev/1/0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
                    },
                )
            if (
                transfer.kind == "native"
                and transfer.business == "eth_swap"
                and transfer.sender != UNISWAP_V2_ROUTER
            ):
                # 同一兑换调用中的其他合约也可能花自己的 ETH 封装；
                # 只有 Router 自己的封装支出才归入已确认的该笔兑换。
                transfer = replace(
                    transfer,
                    business="eth_wrap",
                    evidence={
                        "protocol": "Ethereum WETH9",
                        "output_asset": WETH9,
                        "method": "deposit/fallback",
                        "candidate_context_rejected": "different_eth_payer",
                    },
                )
            if transfer.kind == "native" and transfer.business == "eth_swap":
                transfer = replace(
                    transfer,
                    evidence={
                        **(transfer.evidence or {}),
                        "auxiliary_scope": "same_tx_asset_recipient_candidate_records",
                        "auxiliary_note": "辅助记录按同哈希、代币和接收方匹配，未逐笔对应兑换，也未跨币种归因",
                    },
                )
            key = (transfer.token, transfer.sender)
            receiver = (transfer.token, transfer.recipient)
            if transfer.kind == "native" and transfer.action == "data_gap":
                blocked_native.add(key)
                for lot in inventory.pop(key, []):
                    stop(lot, *key, "native_data_gap", transfer.event_id)
                continue
            raw = int(transfer.raw)
            amount = transfer.amount
            seed_id = seeds.get((transfer.tx, transfer.log))
            lots = inventory.get(key)
            portions = []
            if raw > 0 and lots:
                # 仍在 R 允许范围内的存量才可参与这笔转出。
                active = [lot for lot in lots if lot.allowed is None or transfer.event_id in lot.allowed]
                if active and used[key] >= outgoing_cap:
                    limits.append((transfer, "outgoing_limit", len(active)))
                    for lot in active:
                        stop(lot, *key, "outgoing_limit", transfer.event_id)
                        lot.amount = Decimal(0)
                    active = []
                if active:
                    available = sum((lot.amount for lot in active), Decimal(0))
                    tracked = trace_attributed_amount(
                        available, amount, Decimal(balances[key]).scaleb(-transfer.decimals)
                    )
                    if tracked > 0:
                        used[key] += 1
                    pending = tracked
                    for lot in active:
                        if pending <= 0:
                            break
                        take = min(lot.amount, pending)
                        if take > 0:
                            lot.amount -= take
                            pending -= take
                            portions.append((lot.event, lot.root, take, lot.hops + 1, lot.relay_steps))
                left = deque(lot for lot in lots if lot.amount > 0)
                if left:
                    inventory[key] = left
                else:
                    inventory.pop(key, None)

            covered = sum((part[2] for part in portions), Decimal(0))
            added = amount - covered if seed_id else Decimal(0)
            attributed = covered + added
            # 先正常分配并扣除上游预算，再决定接收方是否继续传播。
            # 使用整笔合计（包含种子新增），不能按每份 Lot 单独截断。
            below_minimum = minimum > 0 and 0 < attributed < minimum
            if portions or seed_id:
                if len(events) >= config["resources"]["max_tracked_events"]:
                    raise JobError("归因事件超过资源上限，追踪未完成")
                if progress and len(events) % 10000 == 0:
                    progress(f"已归因 {len(events):,} 条转账")
                event = len(events)
                if seed_id:
                    ledger.append((seed_id, event, amount, covered, added))
                if added > 0:
                    portions.append((None, seed_id, added, 1, 0))

                address = transfer.recipient
                label = labels_map.get(("ethereum", address), {})
                service = sp_category(label, relay)
                terminal = ""
                decision = None
                exits = frozenset()
                if address == ZERO:
                    terminal = "zero_address"
                elif service:
                    if transfer.token not in relay_rows:
                        relay_rows[transfer.token] = [
                            row.relay_row() for row in tx_rows if row.token == transfer.token
                        ]
                    decision, allowed = judge_sp_relay(
                        transfer.relay_row(), label, relay_rows[transfer.token], relay, metadata
                    )
                    exits = frozenset(row["event_id"] for row in allowed)
                    if decision["r"] != 1:
                        terminal = decision["decision_reason"]
                # 结构化服务边界优先；已存在的固定协议识别不依赖标签名称。
                if not terminal and transfer.kind == "native":
                    if transfer.business in {"eth_wrap", "eth_swap"}:
                        terminal = transfer.business
                    elif receiver in blocked_native or (
                        hasattr(transfers, "prior_gap") and transfers.prior_gap(transfer)
                    ):
                        terminal = "native_data_gap"
                    elif not transfer.business and label.get("address_type") == "contract":
                        transfer = replace(transfer, business="合约业务未知，仅按金额模型继续归因")
                if not terminal and not service and receiver in high_degree:
                    terminal = "unknown_aggregator"

                reasons = set()
                for parent, origin, value, hops, relay_steps in portions:
                    reason = terminal
                    if not reason and service and relay_steps >= int(relay["max_tx_steps"]):
                        reason = "BUDGET_EXCEEDED"
                    if not reason and total_hops is not None and hops >= total_hops:
                        reason = "depth_limit"
                    if not reason and below_minimum:
                        reason = "below_min_tracked_amount"
                    if parent is not None:
                        links.append((parent, event, origin, value, hops))
                    lot = Lot(
                        event,
                        origin,
                        value,
                        hops,
                        relay_steps + 1 if service else 0,
                        exits if service and not reason else None,
                    )
                    if reason:
                        stop(lot, *receiver, reason)
                        reasons.add(reason)
                    else:
                        if hasattr(transfers, "watch"):
                            transfers.watch(transfer, balances)
                        inventory[receiver].append(lot)
                        if lot.allowed is not None:
                            router_keys.add(receiver)
                events.append(
                    {
                        "transfer": transfer,
                        "tracked": attributed,
                        "covered": covered,
                        "added": added,
                        "seed": seed_id,
                        "label": label,
                        "reasons": sorted(reasons),
                        "decision": decision,
                        "hops": max(part[3] for part in portions),
                    }
                )

            # 零地址表示发行/销毁，不积累可传递的样本余额。
            if transfer.sender != transfer.recipient and raw > 0:
                if transfer.sender != ZERO:
                    balances[key] = max(0, balances[key] - raw)
                if transfer.recipient != ZERO:
                    balances[receiver] += raw

        # Router 中继预算不能流向另一笔交易；未用尽部分仍完整记入终点对账。
        for key in router_keys:
            keep = deque()
            for lot in inventory.get(key, []):
                if lot.allowed is not None:
                    stop(lot, *key, "router_same_tx_residual")
                else:
                    keep.append(lot)
            if keep:
                inventory[key] = keep
            else:
                inventory.pop(key, None)

    for (token, address), lots in inventory.items():
        for lot in lots:
            stop(lot, token, address, "window_end_or_no_visible_outgoing")
    return events, links, ledger, endpoints, limits
