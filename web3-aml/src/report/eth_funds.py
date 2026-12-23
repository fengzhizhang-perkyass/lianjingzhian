"""Evidence-bound Ethereum narrative. All numbers and references render locally."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext
import json

from src.ethereum_offline.storage import labels
from decimal import ROUND_HALF_UP
from api.portfolio import combine
from src.ethereum_offline import verify_investigation
from api.eth_runtime import digest

EPS = D("1e-30")
REASONS = dict(
    unknown_aggregator="高频地址",
    business_boundary="业务合约",
    defi_role_unknown="业务角色待确认",
    service_cex="交易所",
    window_end_or_no_visible_outgoing="窗口结束或无后续转出",
    below_min_tracked_amount="低于传播门槛",
    depth_limit="达到跳数上限",
    INSUFFICIENT_EVIDENCE="中继证据不足",
    outgoing_limit="达到展开上限",
    zero_address="零地址",
    native_data_gap="原生币记录缺失",
    router_same_tx_residual="路由交易结束",
)


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def short(addr):
    return addr[:8] + "…" + addr[-6:]


def require(condition):
    if not condition:
        raise ValueError("报告引用与原始事件、金额或当前对象不一致，已停止出具")


def organize(parts, mode, progress):
    """Only closed choices leave the renderer. No address, hash or custom label enters the prompt."""
    if mode == "template":
        return parts, "template", None, {}
    progress("正在组织已核验的研判段落")
    from api.reporting import WebReportGenerator, failure_code, MESSAGES
    from src.report.audited_reporter import parse_json

    generator = None
    try:
        generator = WebReportGenerator()
        if not generator.config.get("api_key"):
            return parts, "template", "本机未配置模型密钥，已使用核验模板。", {}
        catalog = [
            dict(id=i, heading=p["title"], facts=p["evidence_ids"], context=p.get("context", ""))
            for i, p in enumerate(parts)
        ]
        messages = [
            dict(
                role="system",
                content=(
                    "你负责组织研判报告，按调查阅读顺序安排全部段落，地址风险放在开头，建议放在最后。"
                    "根据风险等级、规则和停止原因安排核查优先级。保持起点先于流向，流向先于停止原因。"
                    "每个段落只能用一次，保留原证据顺序。只输出 JSON 对象，键为 order，值为段落整数 id 数组，"
                    "以及键 focus，值为最值得优先核查的一段的整数 id。不得输出其他内容。"
                ),
            ),
            dict(role="user", content=json.dumps(catalog, ensure_ascii=False)),
        ]
        raw, usage = generator._request(messages)
        obj = parse_json(raw, 4096)
        require(isinstance(obj, dict) and set(obj) == {"order", "focus"} and type(obj["focus"]) is int)
        order = obj["order"]
        require(
            isinstance(order, list)
            and all(type(i) is int for i in order)
            and sorted(order) == list(range(len(parts)))
            and obj["focus"] in order
        )
        require(order[0] == 0 and order[-1] == len(parts) - 1)
        for asset in ("USDT", "USDC", "ETH"):
            steps = [parts[i]["step"] for i in order if parts[i].get("coin") == asset]
            require(steps == sorted(steps))
        return (
            [dict(parts[i], focus=i == obj["focus"]) for i in order],
            "llm",
            None,
            dict(order=order, focus=obj["focus"], usage=usage),
        )
    except Exception as ex:
        reason = (
            MESSAGES[failure_code(ex)]
            if generator and generator.request_failures
            else "模型返回的段落安排未通过核验，已按原始证据生成。"
        )
        return parts, "template", reason, {"failure_type": type(ex).__name__}


def amount(value):
    v = D(str(value))
    if not v:
        return "0"
    if v < 0:
        return "−" + amount(-v)
    if v < D("0.000001"):
        return "<0.000001"
    with localcontext() as ctx:
        ctx.prec = max(50, v.adjusted() + 10)
        if v < 1:
            return format(v.quantize(D(".000001"), rounding=ROUND_HALF_UP), "f").rstrip("0").rstrip(".")
        return format(v.quantize(D(".01"), rounding=ROUND_HALF_UP), ",f")


def verify(analysis, t, scorer, progress, parts=None):
    """Replay each direction before checking its exact projection onto the shared graph."""
    p = t["params"]
    require(t["address"] == p["address"] == analysis["address"] and analysis == scorer.analyze(t["address"]))
    require(t["assets"] == p["assets"] and t["asset"] == p["asset"] and t["scope"] == p["scope"])
    if parts is None:
        require(p["scope"] == "single")
        standalone = dict(
            t, summary={k: v for k, v in t["summary"].items() if k not in ("by_asset", "anchor_count")}
        )
        parts = {p["asset"]: standalone}
    require(list(parts) == p["assets"])
    for coin, d in parts.items():
        require(coin == d["asset"] and d["address"] == p["address"])
        require(all(d["params"][k] == v for k, v in p["asset_params"][coin].items()))
        for k in (
            "mode",
            "observation_start",
            "start",
            "end",
            "seed_end",
            "upstream_hops",
            "downstream_hops",
            "event_id",
        ):
            require(d["params"].get(k) == p.get(k))
        require(verify_investigation(scorer.folder, d, progress))
    gold = combine(p, parts)
    for k in (
        "events",
        "seeds",
        "ledger",
        "endpoints",
        "edges",
        "upstream",
        "transaction_fees",
        "original_case",
        "message",
    ):
        require(gold[k] == t[k])
    require(all(t["summary"].get(k) == v for k, v in gold["summary"].items()))
    nodes = t["nodes"]
    require(len(gold["nodes"]) == len(nodes))
    scores = scorer.scores([n["address"] for n in nodes]) if nodes else {}
    for expected, actual in zip(gold["nodes"], nodes):
        require(all(actual.get(k) == v for k, v in expected.items() if k not in ("label", "score")))
        require(actual["score"] == scores.get(actual["address"]))
    require(t["summary"]["reconciled"] and (t["scope"] == "single" or not t["groups"]))
    events = {e["event_id"]: e for e in t["events"]}
    require(len(events) == len(t["events"]))
    return events


def build_report(analysis, t, meta, scorer, mode, progress, ledgers):
    require(meta["batch_id"] == t["batch_id"] and set(t["assets"]) <= set(meta["assets"]))
    events = verify(analysis, t, scorer, progress, ledgers)
    subject, asset, p, summary = t["address"], t["asset"], t["params"], t["summary"]
    evidence, parts = {}, []
    key_events = []
    peers = defaultdict(lambda: defaultdict(list))

    def cite(title, kind, data, ids=(), addresses=(), coin=None, direction="both"):
        key = f"E{len(evidence)+1:02d}"
        ids = list(dict.fromkeys(ids))
        require(all(x in events and (coin is None or events[x]["asset"] == coin) for x in ids))
        evidence[key] = dict(
            title=title,
            type=kind,
            data=data,
            event_ids=ids,
            addresses=list(dict.fromkeys(addresses)),
            batch_id=t["batch_id"],
            asset=coin or asset,
            assets=[coin] if coin else t["assets"],
            direction=direction,
            trace_id=t["trace_id"],
        )
        return key

    def paragraph(title, text, *refs, coin=None, step=0, context=""):
        require(refs and all(r in evidence for r in refs))
        parts.append(
            dict(
                title=title,
                text=text,
                evidence_ids=list(dict.fromkeys(refs)),
                coin=coin,
                step=step,
                context=context,
            )
        )

    def score(v):
        return ">99.99" if 99.995 <= v < 100 else f"{v:.2f}"

    risk = cite(
        "地址评分、排名与核查范围",
        "risk",
        dict(
            analysis={k: v for k, v in analysis.items() if k != "groups"},
            params=p,
            score=analysis["score"],
            address=subject,
            assets=meta["assets"],
        ),
        addresses=[subject],
        direction="address",
    )
    features = cite(
        "模型贡献与统计依据",
        "features",
        {
            k: analysis.get(k)
            for k in (
                "groups",
                "base_value",
                "raw_margin",
                "additivity_residual",
                "statistics",
                "confidence_detail",
            )
        },
        addresses=[subject],
        direction="address",
    )
    feature = max(
        (v for g in analysis["groups"] for v in g["features"]), key=lambda v: abs(v["contribution"])
    )
    sign = "推高" if feature["contribution"] > 0 else "降低" if feature["contribution"] < 0 else "未改变"
    rank = f'，在本批次排名第 {analysis["rank"]:,} 位' if analysis.get("rank") else ""
    paragraph(
        "地址风险",
        f'综合本批次 {"、".join(meta["assets"])} 的交易活动，地址综合分为 {score(analysis["score"])}，属于{analysis["level"]}{rank}。'
        f'模型分为 {score(analysis["model_score"])}，证据置信度 {analysis["confidence"]:.1%}，修正后为 {score(analysis["adjusted_score"])}。'
        f'重大行为异常分为 {score(analysis["behavior_score"])}，综合分取两路较高值。'
        f'「{feature["name"]}」对模型原始输出影响最大，{sign}了该输出。',
        risk,
        features,
        context=analysis["level"],
    )
    if analysis["risk_label"]:
        label_ref = cite(
            "独立风险标签与来源", "label", analysis["label"], addresses=[subject], direction="address"
        )
        paragraph(
            "风险标签核查",
            "标签库对该地址保留了风险标记。请结合标签来源、有效时间和交易角色单独复核。",
            label_ref,
            risk,
        )
    for coin, d in ledgers.items():
        rows = d["events"]
        up = d["upstream"]
        stat = d["summary"]
        seeds = d["seeds"]
        if not rows:
            ref = cite(
                coin + " 筛选记录",
                "query",
                dict(params=d["params"], summary=stat, message=d["message"]),
                addresses=[subject],
                coin=coin,
            )
            paragraph(
                coin + " · 筛选结果", d["message"] or "本观察范围内没有符合条件的资金转移。", ref, coin=coin
            )
            continue
        first = events[(seeds or up["roots"])[0]["event_id"]]
        # In case mode the seed is the incoming transfer. A selected payment is an outgoing root.
        seed_ids = [s["event_id"] for s in (seeds or up["roots"])]
        ref = cite(
            coin + " · 起点与原始转移",
            "seed",
            dict(event=first, seeds=seeds, roots=up["roots"]),
            seed_ids,
            [first["src"], first["dst"]],
            coin,
            first["direction"],
        )
        key_events.append(first)
        source_labels = labels(scorer.folder, [r["src"] for r in up["roots"]] + [first["src"]])
        label = (source_labels.get(first["src"]) or {}).get("entity_name")
        evidence[ref]["data"]["labels"] = source_labels
        origin = short(first["src"]) + (f"（{label}）" if label else "")
        paragraph(
            coin + " · 资金起点",
            f'{utc(first["time"])} UTC，{origin} 向 {short(first["dst"])} 转入 {amount(first["amount"])} {coin}。'
            + (f"下游核算采用 {len(seeds)} 笔起点。" if seeds else d["message"] + "。"),
            ref,
            coin=coin,
        )
        for e in rows:
            if subject in (e["src"], e["dst"]) and e["src"] != e["dst"]:
                peer = e["dst"] if subject == e["src"] else e["src"]
                peers[peer][coin].append(e["event_id"])
        if up["roots"]:
            u = up["summary"]
            inrows = [e for e in rows if e["upstream_hops"] is not None]
            upstream = cite(
                coin + " · 历史余额、来源分摊与缺口",
                "upstream",
                up,
                [e["event_id"] for e in inrows] or seed_ids,
                [subject],
                coin,
                "upstream",
            )
            payers = list(dict.fromkeys(short(e["src"]) for e in inrows if e["dst"] == subject))
            source_text = "直接付款方包括 " + "、".join(payers[:3]) + "。" if payers else ""
            earlier = list(dict.fromkeys(short(e["src"]) for e in inrows if e["upstream_hops"] > 1))
            if earlier:
                source_text += "更早的来源涉及 " + "、".join(earlier[:3]) + "。"
            paragraph(
                coin + " · 上游来源",
                source_text + f'在本次观察深度内，目标金额 {amount(u["target_amount"])} {coin}，'
                f'可核对来源约 {amount(u["known_amount"])} {coin}，未确定来源约 {amount(u["unknown_amount"])} {coin}。',
                upstream,
                coin=coin,
                step=1,
            )
        if not seeds:
            continue
        children = defaultdict(list)
        merges = []
        for e in rows:
            parents = {r["event_id"] for r in e["parents"]}
            if len(parents) > 1:
                merges.append(e["event_id"])
            for key in parents:
                children[key].append(e)
        splits = [k for k, v in children.items() if len(v) > 1]
        # All case seeds are receipts. Only actual child payments can describe a downstream transfer.
        branch = list({ev["event_id"]: ev for key in seed_ids for ev in children[key]}.values())
        if not branch and p["mode"] == "address" and not p.get("event_id"):
            branch = [events[k] for k in seed_ids[1:]]
        chosen = sorted(branch, key=lambda e: D(e["downstream_amount"]), reverse=True)[:2]
        flow = []
        if not chosen and p["mode"] == "case":
            flow.append(f"本次核对了 {len(seeds)} 笔 {coin} 入账，当前范围内未追踪到可归因的后续转出。")
        for ev in chosen:
            key_events.append(ev)
            raw = ev["amount"]
            credited = ev["downstream_amount"]
            text = f'{short(ev["src"])} 向 {short(ev["dst"])} 转出 {amount(raw)} {coin}'
            if D(raw) != D(credited):
                text += f"，其中归因约 {amount(credited)} {coin}"
            flow.append(text + "。")
        flow_ref = cite(
            coin + " · 父子事件与资金分配",
            "allocation",
            dict(transfers=chosen, split_events=splits, merge_events=merges),
            seed_ids + [e["event_id"] for e in chosen],
            [subject],
            coin,
            "downstream",
        )
        counts = Counter(e["reason"] for e in d["endpoints"])
        causes = "、".join(REASONS.get(r, "其他边界") for r, _ in counts.most_common(3))
        balance = cite(
            coin + " · 终点与逐来源核对",
            "accounting",
            dict(ledger=d["ledger"], endpoints=d["endpoints"], summary=stat),
            [e["event_id"] for e in d["endpoints"]],
            (),
            coin,
            "downstream",
        )
        paragraph(
            coin + " · 下游流向与对账",
            "".join(flow) + f"共发现 {len(splits)} 处拆分和 {len(merges)} 处汇合。"
            f'新增归因约 {amount(stat["added"])} {coin}，与终点账本核对一致。'
            + (f"主要停止原因包括{causes}。" if causes else ""),
            flow_ref,
            balance,
            coin=coin,
            step=2,
        )

    alert_position = 1
    for coin in t["assets"]:
        signals = [r for r in analysis.get("anomalies", []) if r.get("asset") == coin and r.get("event_ids")]
        if not signals:
            continue
        signal = max(signals, key=lambda r: r["points"])
        ids = list(dict.fromkeys([signal["first_event_id"], *signal["event_ids"]]))
        records = [scorer.event(coin, key) for key in ids]
        require(all(e["asset"] == coin and subject in (e["src"], e["dst"]) for e in records))
        linked = [k for k in ids if k in events]
        if p.get("event_id") and not linked:
            continue
        alert = cite(
            coin + " · 行为依据及批次原始事件",
            "rules",
            dict(signal=signal, transfers=records),
            linked,
            [subject],
            coin,
        )
        text = f'{utc(signal["time"])} UTC，触发「{signal["name"]}」。' + signal.get("detail", "")
        if signal["first_detected_time"] < signal["time"]:
            side = "转入" if signal["first_direction"] == "in" else "转出"
            text = (
                f'{utc(signal["first_detected_time"])} UTC 首次发现显著大额{side}，'
                f'金额为 {amount(signal["first_amount"])} {coin}。'
            ) + text
        dust = [
            e
            for e in records
            if e["dst"] == subject and 0 < D(e["amount"]) < D("0.1") and coin in ("USDT", "USDC")
        ]
        if dust and signal.get("window_out"):
            text += f"窗口内还包含 {len(dust)} 笔不足 0.1 {coin} 的小额入账，仅按实际可用余额分摊。"
        if len(linked) < len(ids):
            text += "此项取自批次地址评分，部分依据在本次链路范围之外。"
        paragraph(coin + " · 重大异常事件", text, alert, risk, context=signal["name"])
        parts.insert(alert_position, parts.pop())
        alert_position += 1
    shared = {k: v for k, v in peers.items() if len(v) > 1}
    if t["scope"] == "all" and shared:
        linked = [k for v in shared.values() for ids in v.values() for k in ids]
        ref = cite(
            "分币种方向与直接对手",
            "counterparties",
            dict(
                peers=shared,
                transfers=[
                    {k: events[x][k] for k in ("event_id", "asset", "src", "dst", "amount")} for x in linked
                ],
            ),
            linked,
            shared.keys(),
        )
        paragraph(
            "共同交易对手",
            f"共有 {len(shared)} 个地址与关注对象发生多币种直接转移，包括"
            + "、".join(short(k) + "（" + "、".join(v) + "）" for k, v in list(shared.items())[:3])
            + "。各币种独立归因。",
            ref,
        )
    chart = cite(
        "资产关系与核对统计",
        "graph",
        dict(summary=summary, params=p, edges=t["edges"]),
        [e["event_id"] for e in events.values() if e["visible"]],
        [subject],
    )
    paragraph(
        "资金链路",
        f'本次核对 {len(events)} 条转移，其中 {summary["visible_count"]} 条达到展示门槛，'
        f'涉及 {len(t["nodes"])} 个可见地址和 {len(t["edges"])} 组有向资产关系。'
        f'已取得的手续费按外层交易去重，覆盖 {summary["fee_count"]} 笔。',
        chart,
    )
    local = [g for g in t["groups"] if g["scope"] == "当前资金图"]
    if local:
        g = local[0]
        ref = cite("群组内部关系", "group", g, addresses=g["member_addresses"])
        paragraph(
            "关联群组",
            f'当前资金图有 {len(local)} 个候选群组，结构分最高的一组含 {g["member_count"]} 个成员，'
            f'内部有 {g["edge_count"]} 组有向关系。',
            ref,
            chart,
        )
    missing = [a for a, d in ledgers.items() if D(d["upstream"]["summary"]["unknown_amount"]) > 0]
    advice = (
        "优先补查" + "、".join(missing) + " 在观察期前的余额和来源。"
        if missing
        else (
            "建议核对主要交易对手的业务身份，并复查追踪停止位置之后的流水。"
            if events
            else "可调整起点时间与金额范围，复查其他已导入资产。"
        )
    )
    paragraph("核查建议", advice, risk, chart)
    parts, source_name, fallback, selection = organize(parts, mode, progress)
    mapping = {}
    for par in parts:
        for old in par["evidence_ids"]:
            mapping.setdefault(old, f"E{len(mapping)+1:02d}")
        par["evidence_ids"] = [mapping[old] for old in par["evidence_ids"]]
    require(set(mapping) == set(evidence))
    evidence = {new: evidence[old] for old, new in mapping.items()}
    scope = (
        ("原始复盘" if t["original_case"] else "自定义追踪")
        if p["mode"] == "case"
        else ("指定转移" if p.get("event_id") else "普通地址")
    )
    if len(t["seeds"]) == 1 and p["mode"] == "case":
        scope += " · " + t["seeds"][0]["seed_id"]
    title = "链境智安 · " + "、".join(t["assets"]) + " 资金研判"

    def depth(k):
        return "不限" if p[k] is None else f"{p[k]} 跳"

    subtitle = (
        f'{subject} ｜ {meta["name"]} ｜ {scope} ｜ SA-DCF ｜ 观察期 {utc(p["observation_start"])} 至 {utc(p["end"])} UTC'
        f' ｜ 起点 {utc(p["start"])} 至 {utc(p["seed_end"])} UTC ｜ 上游{depth("upstream_hops")}、下游{depth("downstream_hops")}'
    )
    graph = {
        k: t[k]
        for k in (
            "events",
            "trace_id",
            "asset",
            "assets",
            "scope",
            "address",
            "summary",
            "params",
            "seeds",
            "message",
        )
    }
    important = {e["event_id"] for e in key_events}
    shown = [e for e in t["edges"] if important.intersection(e["event_ids"])]
    for coin in t["assets"]:
        if not any(e["asset"] == coin for e in shown):
            candidate = next((e for e in t["edges"] if e["asset"] == coin), None)
            if candidate:
                shown.append(candidate)
    members = {e[k] for e in shown for k in ("src", "dst")}
    while len(shown) < min(9, len(t["edges"])):
        choice = next(
            (e for e in t["edges"] if e not in shown and (e["src"] in members or e["dst"] in members)), None
        )
        if not choice:
            break
        members.update((choice["src"], choice["dst"]))
        shown.append(choice)
    graph["upstream"] = {"roots": t["upstream"]["roots"]}
    graph.update(edges=shown, nodes=[n for n in t["nodes"] if n["address"] in members])

    graph["key_event_ids"] = [e["event_id"] for e in key_events]
    md = ["# " + title, subtitle]
    txt = [title, subtitle]
    if key_events:
        md.extend(["## 关键资金转移", "~~~mermaid\nflowchart LR"])
        txt.append("关键资金转移")
        for ev in key_events:
            a, b = ev["src"], ev["dst"]
            v = amount(ev["amount"]) + " " + ev["asset"]
            md.append(f'  n{a}["{short(a)}"] -->|"{v}"| n{b}["{short(b)}"]')
            txt.append(f'{a} → {b} · {v} · {ev["event_id"]}')
        md.append("~~~")
        md.append(f"图示为 {len(key_events)} 条真实转移，边上为实际金额。完整归因明细见审计包。")
    for par in parts:
        body = par["text"] + " " + "".join("〔" + x + "〕" for x in par["evidence_ids"])
        md.extend(["## " + par["title"], body])
        txt.extend([par["title"], body])
    md.append("## 证据附录")
    txt.append("证据附录")
    for key, entry in evidence.items():
        label = key + " · " + entry["title"]
        detail = json.dumps(entry["data"], ensure_ascii=False, indent=2).replace("~~~", r"\u007e\u007e\u007e")
        md.extend(["### " + label, "~~~json\n" + detail + "\n~~~"])
        txt.extend([label, detail])
    return dict(
        batch_id=t["batch_id"],
        address=subject,
        asset=asset,
        trace_id=t["trace_id"],
        params=p,
        title=title,
        subtitle=subtitle,
        scope=scope,
        assets=t["assets"],
        trace_scope=t["scope"],
        source=source_name,
        fallback_reason=fallback,
        paragraphs=parts,
        evidence=evidence,
        graph=graph,
        markdown="\n\n".join(md),
        text="\n\n".join(txt),
        audit=dict(
            trace_sha256=digest(t),
            part_hashes={a: digest(v) for a, v in ledgers.items()},
            model_id=analysis["model_id"],
            rule_id=analysis["rule_id"],
            source_hashes=meta.get("source_hashes", {}),
            selection=selection,
            evidence_sha256=digest(evidence),
            verified_events=len(events),
        ),
    )
