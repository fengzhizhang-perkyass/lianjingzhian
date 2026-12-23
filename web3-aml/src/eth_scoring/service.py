"""Memory-mapped risk, contribution and transaction pages for a single immutable batch."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from decimal import Decimal, localcontext
from functools import lru_cache
from pathlib import Path
from threading import RLock
import json
import re
import numpy as np
from .events import ASSETS, TOKENS, ZERO, event_source, ro
from .features import F, GROUPS, schema
from .training import load_model, MODEL, ROOT


def level(score):
    if score is None:
        return "协议地址"
    return "极高风险" if score >= 80 else "高风险" if score >= 60 else "中风险" if score >= 30 else "低风险"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def finite(value):
    return float(value) if np.isfinite(value) else None


def amount_text(raw, asset):
    text = str(int(raw)).zfill((18 if asset == "ETH" else 6) + 1)
    k = 18 if asset == "ETH" else 6
    return text[:-k] + "." + text[-k:]


def select_equal(values, order, needle):
    # np.searchsorted copies non-contiguous event columns and int32 sorters.
    # Use O(log n) scalar reads here, including for the multi-million-row indexes.
    lo, hi = 0, len(order)
    while lo < hi:
        mid = (lo + hi) // 2
        if values[order[mid]] < needle:
            lo = mid + 1
        else:
            hi = mid
    left, hi = lo, len(order)
    while left < hi:
        mid = (left + hi) // 2
        if values[order[mid]] <= needle:
            left = mid + 1
        else:
            hi = mid
    return order[lo:hi]


class ScoreService:
    def __init__(self, folder, model_folder=MODEL):
        self.folder = Path(folder).resolve()
        model_folder = Path(model_folder).resolve()
        self.data = self.folder / "scoring"
        if model_folder.parent.name == "scoring_candidate" and self.folder.parent == ROOT / "batches":
            self.data = model_folder.parent / self.folder.name / "scoring"
        self.assets = read(self.data / "assets.json")
        self.rules = read(self.data / "rules.json")
        self.model, self.manifest = load_model(model_folder)
        self.model_id = self.manifest["model_id"]
        if self.rules["model_id"] != self.model_id or read(self.data / "schema.json") != schema():
            raise ValueError("此数据批次的评分与当前模型或特征不一致")
        self.rule_id = self.rules["rule_id"]
        rule_snapshot = {k: v for k, v in self.rules.items() if k != "rule_id"}
        if sha256(json.dumps(rule_snapshot, sort_keys=True).encode()).hexdigest() != self.rule_id:
            raise ValueError("交易规则快照校验失败")
        self.labels = self.folder / "labels.sqlite"
        if not self.labels.is_file():
            self.labels = ROOT / "batches/builtin/labels.sqlite"
        self.cache = {}
        self.lock = RLock()
        self.addresses = self._arr("addresses")
        self.order = self._arr("address_order")
        self.features = self._arr("features")
        self.values = self._arr("scores")
        self.flags = self._arr("labels")
        self.model_values = self._arr("model_scores")
        self.signals = {a: read(self.data / (a + "_signals.json")) for a in self.assets}
        self.references = {a: read(self.data / (a + "_cohort.json")) for a in self.assets}
        self.limits = {a: read(self.data / (a + "_limits.json")) for a in self.assets}
        self._balances = lru_cache(maxsize=16)(self._balances)
        self._find = lru_cache(maxsize=8192)(self._find)
        self._label = lru_cache(maxsize=4096)(self._label)
        self._explain = lru_cache(maxsize=256)(self._explain)

    def _arr(self, name):
        with self.lock:
            if name not in self.cache:
                self.cache[name] = np.load(self.data / (name + ".npy"), mmap_mode="r", allow_pickle=False)
            return self.cache[name]

    def _find(self, address):
        if not isinstance(address, str) or not re.fullmatch("0x[a-fA-F0-9]{40}", address):
            return None
        matches = select_equal(self.addresses, self.order, address.lower().encode())
        return int(matches[0]) if len(matches) else None

    def scores(self, addresses):
        out = {}
        for a in addresses:
            i = self._find(a)
            if i is not None and np.isfinite(self.values[i]):
                out[a] = float(self.values[i])
        return out

    def _label(self, address):
        if not self.labels.is_file():
            return None
        with closing(ro(self.labels)) as db:
            row = db.execute("SELECT payload FROM labels WHERE address=?", (address,)).fetchone()
        return json.loads(row[0]) if row else None

    def _row(self, i):
        address = self.addresses[i].decode()
        score = finite(self.values[i])
        activity = {}
        x = self.features[i]
        for a in self.assets:
            k = ASSETS.index(a) * len(F)
            activity[a] = {
                key: int(x[k + F[key2]])
                for key, key2 in [("in_count", "in_n"), ("out_count", "out_n"), ("zero_count", "zero")]
            }
            for side in ("in", "out"):
                activity[a][side + "_amount"] = amount_text(self._arr(a + "_" + side + "_raw")[i], a)
        return dict(
            address=address,
            model_score=finite(self.model_values[i]),
            adjusted_score=finite(self._arr("adjusted")[i]),
            behavior_score=finite(self._arr("behavior")[i]),
            confidence=float(self._arr("reliability")[i, 0]),
            risk_label=bool(self.flags[i, 0]),
            overall_rank=int(self._arr("ranks")[i]),
            score=score,
            level=level(score),
            activity=activity,
            label=self._label(address) if self.flags[i, 5] else None,
        )

    def _components(self, i):
        anomalies = []
        statistics = []
        obs = self._arr("observations")[i]
        c, quality, support, coverage = self._arr("reliability")[i]
        for a in self.assets:
            item = self.signals[a].get(str(i))
            if item:
                item = dict(item)
                with closing(ro(event_source(self.folder, a))) as db:
                    records = [self._record(a, j, db) for j in item.pop("events")]
                    # A single material receipt can precede the later, stronger split alert.
                    first = []
                    e = self._arr(a)
                    zero = self._find(ZERO)
                    for side, peer in [("in", "src"), ("out", "dst")]:
                        ix = self._indexes(a, self.addresses[i].decode(), side)
                        floor = self.limits[a][side][str(int(self.flags[i, 2]))]["value"]
                        match = (e["value"][ix] >= floor) & (e[peer][ix] != i)
                        if zero is not None:
                            match &= e[peer][ix] != zero
                        if np.any(match):
                            first.append(int(ix[np.argmax(match)]))
                    earliest = self._record(a, min(first), db) if first else records[0]
                item["first_detected_time"] = earliest["time"]
                item["first_event_id"] = earliest["event_id"]
                item["first_amount"] = earliest["amount"]
                item["first_direction"] = "in" if earliest["dst"] == self.addresses[i].decode() else "out"
                item["event_ids"] = [r["event_id"] for r in records]
                item["tx_count"] = len({r["tx_hash"] for r in records})
                actor = self.addresses[i].decode()
                item["counterparties"] = sorted(
                    {r["src"] if r["dst"] == actor else r["dst"] for r in records}
                )
                item["actor"] = actor
                item["role"] = "服务类" if self.flags[i, 2] else "其他地址"
                item["aggregation"] = "每种资产保留最高独立异常分，跨资产取最大值，重叠窗口不重复加分。"
                item["event_details"] = [
                    {k: r[k] for k in ("event_id", "amount", "time", "src", "dst")} for r in records
                ]
                anomalies.append(item)
            j = ASSETS.index(a) * len(F)
            group = str(self._arr(a + "_cohort")[i])
            for side, label in [("in", "转入"), ("out", "转出")]:
                v = finite(self.features[i, j + F[side + "_max"]])
                if not v:
                    continue
                ref = self.references[a][side][group]
                percentile = finite(self.features[i, j + F[side + "_percentile"]])
                note = f"参照样本 {ref['n']:,} 个，样本较少，未估算分位。"
                if percentile is not None:
                    note = f"在{ref['scope']}的 {ref['n']:,} 个地址中，最大单笔{label}处于 {percentile:.2%} 分位，为 99.5% 分位值的 {v/ref['p995']:,.2f} 倍。"
                statistics.append(
                    dict(
                        name=a + " 最大单笔" + label,
                        asset=a,
                        detail=note,
                        percentile=percentile,
                        maximum=v,
                        **ref,
                    )
                )
        return dict(
            rank=int(self._arr("ranks")[i]),
            statistics=statistics,
            anomalies=sorted(anomalies, key=lambda r: -r["points"]),
            confidence_detail=dict(
                action_count=int(obs[0]),
                tx_count=int(obs[1]),
                peer_count=int(obs[2]),
                span_seconds=int(obs[3]),
                feature_coverage=float(quality),
                reference_support=float(support),
                window_coverage=float(coverage),
                baseline=self.rules["behavior_policy"]["baseline"],
            ),
        )

    def _contrib(self, ids):
        with self.lock:
            return self.model.predict(np.asarray(self.features[ids]), pred_contrib=True, num_threads=1)

    def _explain(self, i):
        if not np.isfinite(self.values[i]):
            raise ValueError("零地址为协议占位，不能生成地址风险评分")
        shap = self._contrib([i])[0]
        with self.lock:
            margin = float(self.model.predict(self.features[i : i + 1], raw_score=True, num_threads=1)[0])
        if not np.isclose(shap.sum(), margin, rtol=0, atol=1e-5) or not np.isclose(
            100 / (1 + np.exp(-margin)), self.model_values[i], rtol=0, atol=1e-7
        ):
            raise ValueError("评分与原始特征贡献核对失败")
        groups = []
        for g, label in enumerate(GROUPS):
            items = []
            for j, col in enumerate(self.manifest["schema"]):
                if col["group"] != g:
                    continue
                value = finite(self.features[i, j])
                items.append(dict(name=col["name"], key=col["key"], value=value, contribution=float(shap[j])))
            items.sort(key=lambda row: -abs(row["contribution"]))
            groups.append(
                dict(
                    label=label,
                    contribution=sum(x["contribution"] for x in items),
                    absolute_share=sum(abs(x["contribution"]) for x in items)
                    / max(float(np.abs(shap[:-1]).sum()), 1e-12),
                    features=items,
                )
            )
        return dict(
            **self._row(i),
            **self._components(i),
            groups=groups,
            base_value=float(shap[-1]),
            raw_margin=margin,
            model_id=self.model_id,
            rule_id=self.rule_id,
            feature_count=len(shap) - 1,
            observed_start=min(v["start"] for v in self.assets.values()),
            observed_end=max(v["end"] for v in self.assets.values()),
            attribution_target="tree_raw_margin",
            additivity_residual=float(shap.sum() - margin),
        )

    def analyze(self, address):
        i = self._find(address)
        if i is None:
            raise KeyError("当前数据批次未找到该地址")
        return deepcopy(self._explain(i))

    def queue(self, kind, asset=None, offset=0, limit=50, **filters):
        if asset is not None and asset not in self.assets:
            raise ValueError("当前批次不支持所选币种")
        if kind == "transfer":
            return self.transfers(asset, offset=offset, limit=limit, **filters)
        if kind != "address":
            raise ValueError("不支持的调查对象")
        ids = self._arr("ranked")
        if filters.get("q"):
            i = self._find(filters["q"].strip())
            ids = ids[ids == i] if i is not None else ids[:0]
        if filters.get("min_score") is not None and float(filters["min_score"]) > 0:
            ids = ids[self.values[ids] >= float(filters["min_score"])]
        if filters.get("max_score") is not None and float(filters["max_score"]) < 100:
            ids = ids[self.values[ids] <= float(filters["max_score"])]
        page = ids[offset : offset + limit]
        items = []
        for i in page:
            row = self._row(i)
            row["rank"] = offset + len(items) + 1
            items.append(row)
        return dict(total=len(ids), items=items)

    def _indexes(self, asset, address, direction="all"):
        j = self._find(address)
        if j is None:
            return np.empty(0, dtype=np.int32)
        events = self._arr(asset)

        def rows(side):
            return select_equal(events[side], self._arr(asset + "_" + side), j)

        if direction in ("in", "incoming"):
            return rows("dst")
        if direction in ("out", "outgoing"):
            return rows("src")
        return np.union1d(rows("src"), rows("dst"))

    def _tx_indices(self, asset, tx_hash):
        e = self._arr(asset)
        order = self._arr(asset + "_row")
        with closing(ro(event_source(self.folder, asset))) as db:
            # Unary + prevents SQLite from scanning the entire ETH sender index by token.
            rows = [
                r[0]
                for r in db.execute(
                    "select rowid from events where tx=? and +token=?",
                    (tx_hash.lower(), TOKENS[ASSETS.index(asset)]),
                )
            ]
        if not rows:
            return order[:0]
        match = np.concatenate([select_equal(e["row"], order, row) for row in rows])
        if len(match) != len(rows):
            raise ValueError("事件与批次索引不符")
        return match

    def _amount_filter(self, asset, ix, op, amount):
        # Exact boundary comparisons for large ERC-20 amounts and fractional wei.
        # The float index is only a prefilter. Equal floats may represent distinct raws.
        amount = Decimal(str(amount))
        boundary = float(amount)
        values = self._arr(asset)["value"][ix]
        keep = op(values, boundary)
        ties = np.flatnonzero(values == boundary)
        if len(ties) and boundary > 0:
            events = self._arr(asset)
            with closing(ro(event_source(self.folder, asset))) as db:
                for j in ties:
                    row = int(events["row"][ix[j]])
                    raw = db.execute("SELECT raw FROM events WHERE rowid=?", (row,)).fetchone()[0]
                    keep[j] = op(Decimal(amount_text(raw, asset)), amount)
        return ix[keep]

    def transfers(self, asset, address=None, tx_hash=None, offset=0, limit=50, **filters):
        if asset not in self.assets:
            raise ValueError("本批次不包含此币种")
        e = self._arr(asset)
        r = self._arr(asset + "_rules")
        q = (filters.get("q") or "").strip()
        if q:
            if len(q) == 66:
                tx_hash = q
            else:
                address = q
        event_id = filters.get("event_id")
        if event_id:
            row = self.event(asset, event_id)
            return dict(total=1, items=[row][offset : offset + limit])
        ordered = False
        positive = filters.get("positive_only", True)
        if tx_hash:
            ix = self._tx_indices(asset, tx_hash)
            if address:
                ix = np.intersect1d(ix, self._indexes(asset, address, filters.get("direction")))
        elif address:
            ix = self._indexes(asset, address, filters.get("direction"))
        elif positive:
            ix = self._arr(asset + "_ranked")
            ordered = True
        else:
            ix = np.arange(len(e), dtype=np.int32)
        if positive and not ordered:
            ix = ix[e["value"][ix] > 0]
        for key, arr, op, bound in [
            ("min_score", r["score"], np.greater_equal, 0),
            ("max_score", r["score"], np.less_equal, 100),
            ("start", e["ts"], np.greater_equal, None),
            ("end", e["ts"], np.less, None),
            ("min_amount", e["value"], np.greater_equal, None),
            ("max_amount", e["value"], np.less_equal, None),
        ]:
            val = filters.get(key)
            if val is None or val == "" or float(val) == bound:
                continue
            if key.endswith("_amount"):
                ix = self._amount_filter(asset, ix, op, val)
            else:
                ix = ix[op(arr[ix], float(val))]
        if not ordered:
            ix = ix[np.lexsort((-ix, -e["ts"][ix], -e["value"][ix], -r["score"][ix].astype(np.int16)))]
        page = ix[offset : offset + limit]
        with closing(ro(event_source(self.folder, asset))) as db:
            items = [self._transfer(asset, int(i), db) for i in page]
        return dict(total=len(ix), items=items)

    def event(self, asset, event_id):
        if asset not in self.assets:
            raise ValueError("本批次不包含此币种")
        parts = event_id.split(":", 2)
        if len(parts) != 3 or parts[0] != "ethereum" or not re.fullmatch("0x[a-fA-F0-9]{64}", parts[1]):
            raise KeyError("无法识别资金事件编号")
        with closing(ro(event_source(self.folder, asset))) as db:
            for i in self._tx_indices(asset, parts[1]):
                row = self._transfer(asset, int(i), db)
                if row["event_id"] == event_id:
                    return self._evidence(row, int(i), db)
        raise KeyError("本批次当前币种中未找到指定资金事件")

    def _balances(self, a, address):
        """Pre-transfer balances in exact smallest units, computed only for source drills."""
        e = self._arr(a)
        rows = self._indexes(a, address)
        ix = rows[(e["src"][rows] != e["dst"][rows]) & (e["value"][rows] > 0)]
        party = self._find(address)
        zero = self._find(ZERO)
        if zero is not None:
            ix = ix[(e["src"][ix] != zero) & (e["dst"][ix] != zero)]
        amounts = []
        balances = []
        pre = 0
        with closing(ro(event_source(self.folder, a))) as db:
            for k in ix:
                raw = int(
                    db.execute("SELECT raw FROM events WHERE rowid=?", (int(e["row"][k]),)).fetchone()[0]
                )
                balances.append(pre)
                delta = raw if e["dst"][k] == party else -raw
                amounts.append(delta)
                pre = max(0, pre + delta)
        return ix, balances, amounts

    def _funding(self, row, i, db):
        """Reconstruct multiple surviving receipts, using the trace engine's balance convention."""
        a = row["asset"]
        e = self._arr(a)
        ix, balances, deltas = self._balances(a, row["src"])
        at = int(ix.searchsorted(i))
        start = row["time"] - self.rules["config"]["seconds"]
        with localcontext() as ctx:
            ctx.prec = 50
            units = Decimal(10) ** (18 if a == "ETH" else 6)
            value = Decimal(row["amount"])
            ratio = Decimal(-deltas[at]) / max(balances[at], -deltas[at])
            multiplier = Decimal(1)
            sources = []
            for p in range(at - 1, -1, -1):
                j = int(ix[p])
                if e["ts"][j] < start:
                    break
                if deltas[p] < 0:
                    if balances[p] <= -deltas[p]:
                        break
                    multiplier *= Decimal(balances[p] + deltas[p]) / balances[p]
                else:
                    left = Decimal(deltas[p]) * multiplier / units
                    sources.append((left, j))
            sources.sort(reverse=True)
            items = []
            covered = Decimal(0)
            for left, j in sources:
                contribution = min(left * ratio, value - covered)
                if contribution <= 0:
                    continue
                covered += contribution
                receipt = self._record(a, j, db)
                items.append(
                    dict(
                        event_id=receipt["event_id"],
                        src=receipt["src"],
                        amount=receipt["amount"],
                        remaining=format(left, "f"),
                        contribution=format(contribution, "f"),
                        seconds=row["time"] - receipt["time"],
                    )
                )
            # A complete match can leave a sub-wei Decimal residual. Allocate
            # only arithmetic noise, never hide a genuine uncovered amount.
            if items and 0 < value - covered < Decimal("1e-30"):
                items[0]["contribution"] = format(Decimal(items[0]["contribution"]) + (value - covered), "f")
                covered = value
            return dict(
                sources=items,
                covered=format(covered, "f"),
                uncovered=format(value - covered, "f"),
                observed_balance=format(Decimal(balances[at]) / units, "f"),
                actual=row["amount"],
            )

    def _evidence(self, row, i, db):
        """Attach reproducible, bounded samples for grouping rules on a single event."""
        a = row["asset"]
        e = self._arr(a)
        sec = self.rules["config"]["seconds"]
        for rule in row["rules"]:
            name = rule["name"]
            if name in ("快速转移", "重大资金行为") and "funding" not in row:
                row["funding"] = self._funding(row, i, db)
            if name == "快速转移":
                rule.update(row["funding"])
                if rule["sources"]:
                    rule["previous_event"] = rule["sources"][0]["event_id"]
            if name == "风险地址交互":
                rule["label_sources"] = {
                    side: self._label(row[side]) for side in ("src", "dst") if self.flags[e[side][i], 0]
                }
                rule["score_window"] = [
                    min(d["start"] for d in self.assets.values()),
                    max(d["end"] for d in self.assets.values()),
                ]
            if name not in ("短时多方转出", "多方入账后集中转出"):
                continue
            incoming = name == "多方入账后集中转出"
            side, peer = ("dst", "src") if incoming else ("src", "dst")
            order = select_equal(e[side], self._arr(a + "_" + side), e["src"][i])
            stop = order.searchsorted(i, side="left" if incoming else "right")
            # Event indexes follow block and log/trace order. Do not use later actions
            # at the same timestamp to explain an earlier one.
            start = e["ts"].searchsorted(row["time"] - sec)
            ix = order[order.searchsorted(start) : stop]
            ix = ix[
                (e["value"][ix] > 0)
                & (e[peer][ix] != e["src"][i])
                & (self.addresses[e[peer][ix]] != b"0x0000000000000000000000000000000000000000")
            ]
            unique, first = np.unique(e[peer][ix], return_index=True)
            if len(unique) != rule["incoming" if incoming else "actual"]:
                raise ValueError("窗口内交易对手数量与规则索引不一致")
            rule.update(
                window_start=row["time"] - sec,
                through_event=row["event_id"],
                direction="in" if incoming else "out",
                event_count=len(ix),
                window_amount_approx=float(e["value"][ix].sum()),
                peer_count=len(unique),
                examples=[self._record(a, int(ix[j]), db) for j in sorted(first)[:6]],
            )
        return row

    def _record(self, asset, i, db):
        e = self._arr(asset)[i]
        b, idx, t, tx, token, src, dst, raw, line = db.execute(
            "select block,idx,ts,tx,token,src,dst,raw,line from events where rowid=?", (int(e["row"]),)
        ).fetchone()
        if (
            token != TOKENS[ASSETS.index(asset)]
            or src != self.addresses[e["src"]].decode()
            or dst != self.addresses[e["dst"]].decode()
            or int(e["ts"]) != t
            or float(e["value"]) != int(raw) / 10 ** (18 if asset == "ETH" else 6)
        ):
            raise ValueError("资金事件与评分索引不一致")
        path = None
        action = "transfer"
        if asset == "ETH":
            path, action = db.execute(
                "select path,action from details where tx=? and idx=?", (tx, idx)
            ).fetchone()
            pos = "root" if path == "[]" else "trace:" + path
        else:
            pos = str(idx)
        return dict(
            event_id=f"ethereum:{tx}:{pos}",
            tx_hash=tx,
            asset=asset,
            src=src,
            dst=dst,
            amount=amount_text(raw, asset),
            raw_amount=str(raw),
            time=t,
            block=b,
            action=action,
            source_row=line,
            log_index=idx if asset != "ETH" else None,
            trace_address=path,
            event_order=idx,
            asset_id=token,
        )

    def _transfer(self, asset, i, db):
        row = self._record(asset, i, db)
        ev = self._arr(asset)
        e = ev[i]
        stat = self._arr(asset + "_rules")[i]
        s = int(e["src"])
        d = int(e["dst"])
        bits = int(stat["flags"])
        config = self.rules["config"]
        src_score = finite(self.values[s])
        dst_score = finite(self.values[d])
        stats = self.rules["by_asset"][asset]["large"][int(self.flags[s, 2])]
        minutes = config["seconds"] // 60
        items = []

        def add(name, detail, points, **more):
            items.append(dict(name=name, detail=detail, points=int(points), **more))

        if bits & 1:
            add(
                "同币种异常大额",
                f"超过或达到同类发送方 {stats['n']:,} 笔样本的 {config['large_quantile']*100:g}% 分位线 {stats['value']:,.8g} {asset}",
                int(stat["large_points"]),
                cohort="服务类" if self.flags[s, 2] else "其他地址",
                multiple=float(e["value"]) / stats["value"],
                threshold=stats["value"],
                sample_count=stats["n"],
                actual=row["amount"],
            )
        if bits & 2:
            add(
                "短时多方转出",
                f"{minutes} 分钟内向 {stat['outgoing']} 个地址转出，门槛 {config['fan_out']} 个",
                config["fan_points"],
                threshold=config["fan_out"],
                actual=int(stat["outgoing"]),
                seconds=config["seconds"],
            )
        if bits & 4:
            add(
                "多方入账后集中转出",
                f"{minutes} 分钟内收到 {stat['incoming']} 方约 {stat['received']:,.8g} {asset}，向 {stat['outgoing']} 方转出，本笔达到入账的 {config['in_out_ratio']:.0%} 以上",
                config["collection_points"],
                threshold=config["in_out_ratio"],
                incoming=int(stat["incoming"]),
                received=float(stat["received"]),
                outgoing=int(stat["outgoing"]),
                seconds=config["seconds"],
            )
        if bits & 8:
            pts = config["rapid_points"] if not bits & 6 else 0
            suffix = "，与同窗规则合并计分" if not pts else ""
            add(
                "快速转移",
                f"{minutes} 分钟内尚有约 {stat['recent']:,.6f} {asset} 有效入账，按转出前余额比例核对来源"
                + suffix,
                pts,
                threshold=config["rapid_ratio"],
                seconds=config["seconds"],
                recent=float(stat["recent"]),
            )
        if int(stat["boost"]):
            add(
                "重大资金行为",
                "同币种显著入账后发生快速中转、归集或拆分，重叠证据仅补足更高的异常分。",
                int(stat["boost"]),
                trigger_score=int(stat["score"]),
            )
        if bits & 16:
            notes = []
            for direction, idx, score in [
                ("转出方", s, finite(self.model_values[s])),
                ("接收方", d, finite(self.model_values[d])),
            ]:
                if self.flags[idx, 0]:
                    notes.append(direction + "命中风险标签")
                if score is not None and score >= config["risk_threshold"]:
                    notes.append(direction + f"基础模型评分 {score:.2f}")
            add(
                "风险地址交互",
                "，".join(notes) + f"（基础模型分门槛 {config['risk_threshold']}）",
                config["risk_points"],
                threshold=config["risk_threshold"],
                source_label_risk=bool(self.flags[s, 0]),
                target_label_risk=bool(self.flags[d, 0]),
            )
        if sum(r["points"] for r in items) != int(stat["score"]):
            raise ValueError("规则分核验失败")
        return dict(
            **row,
            score=int(stat["score"]),
            level=level(int(stat["score"])),
            rules=items,
            rule_id=self.rule_id,
            src_score=src_score,
            dst_score=dst_score,
        )
