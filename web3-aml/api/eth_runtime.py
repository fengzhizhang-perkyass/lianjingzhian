"""Local-only Ethereum batches, bounded background jobs and immutable result snapshots."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock
import hashlib
import json
import logging
import os
import re
import shutil
import uuid

from api.store import wire
from src.tracing.fund_groups import trace_groups
from src.utils.io import ROOT, read_json, save_json

BASE = ROOT / "artifacts" / "ethereum_offline"
REFERENCE = Path(os.environ.get("AML_INPUT_DIR", ROOT / "imports")).expanduser().resolve()
ASSETS = ("USDT", "USDC", "ETH")
KINDS = ("tokens", "transactions", "traces", "receipts", "labels")


def stamp():
    return datetime.now(timezone.utc).isoformat()


def digest(payload):
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def token(kind):
    return kind + "_" + uuid.uuid4().hex


class Cancelled(Exception):
    pass


class Conflict(ValueError):
    pass


def bound(path, base=BASE):
    path = Path(path)
    if not path.resolve().is_relative_to(base.resolve()) or path.is_symlink():
        raise ValueError("输出位置超出项目目录")
    return path


def identifier(name, kind):
    if not re.fullmatch(kind + r"_[a-f0-9]{32}", name or ""):
        raise KeyError("无效的记录编号")
    return name


def address(value):
    value = value.strip().lower()
    if not re.fullmatch("0x[0-9a-f]{40}", value):
        raise ValueError("请输入完整的以太坊地址")
    return value


class Runtime:
    def __init__(self):
        bound(BASE, ROOT)
        self.batches = bound(BASE / "batches")
        self.uploads = bound(BASE / "uploads")
        self.snapshots = bound(BASE / "snapshots")
        self.jobs = bound(BASE / "jobs")
        self.work = bound(BASE / "work")
        for path in (self.batches, self.uploads, self.snapshots, self.jobs, self.work):
            path.mkdir(parents=True, exist_ok=True)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="eth")
        self.import_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="intake")
        self.running = {}
        self.lock = Lock()
        self.services = {}
        self.locks = [Lock() for _ in range(32)]
        self.engine = digest(
            {
                str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                for source in ("api", "src/eth_scoring", "src/ethereum_offline", "src/tracing", "src/report")
                for p in (ROOT / source).glob("*")
                if p.suffix in (".py", ".json")
            }
        )
        self.instance = uuid.uuid4().hex

    def close(self):
        for cancel in list(self.running.values()):
            cancel.set()
        for pool in (self.pool, self.import_pool):
            pool.shutdown(wait=False, cancel_futures=True)
        for service in self.services.values():
            if hasattr(service, "close"):
                service.close()

    def folder(self, batch_id):
        if batch_id != "builtin":
            identifier(batch_id, "batch")
        folder = bound(self.batches / batch_id)
        if not folder.is_dir():
            raise KeyError("找不到所选批次，请重新选择")
        return folder

    def metadata(self, batch_id="builtin"):
        from src.ethereum_offline import meta

        folder = self.folder(batch_id)
        info = meta(folder)
        desc = folder / "batch.json"
        details = read_json(desc) if desc.is_file() else {}
        return {
            **info,
            **details,
            "batch_id": batch_id,
            "name": ("真实集群数据 · 案件样本" if info.get("sample") else "真实集群数据") if batch_id == "builtin" else details.get("name", "本地调查"),
            "dataset_id": "ethereum",
        }

    def catalog(self, batch_id=None):
        rows = []
        for folder in sorted(self.batches.iterdir(), key=lambda p: (p.name != "builtin", p.name)):
            if folder.name != "builtin" and not (folder / "batch.json").is_file():
                continue
            try:
                row = self.metadata(folder.name)
                rows.append({k: row[k] for k in ("batch_id", "name", "assets", "start", "end")})
            except (KeyError, ValueError, FileNotFoundError, ImportError):
                logging.warning("Batch not prepared: %s", folder.name)
        if not rows:
            return dict(
                batches=[],
                batch_id=None,
                assets=[],
                ready=False,
                dataset_id="ethereum",
                message="尚无可用批次，请导入交易数据。",
            )
        selected = batch_id or rows[0]["batch_id"]
        data = self.metadata(selected)
        return {**data, "batches": rows, "ready": True}

    def scorer(self, batch_id):
        from src.eth_scoring import ScoreService

        with self.lock:
            if batch_id not in self.services:
                self.services[batch_id] = ScoreService(self.folder(batch_id))
            return self.services[batch_id]

    def context(self, batch_id, asset):
        info = self.metadata(batch_id)
        if asset not in info["assets"]:
            raise Conflict("当前批次不包含所选币种，请切换币种")
        return self.folder(batch_id)

    def start(self, kind, task):
        key = token("job")
        path = self.jobs / (key + ".json")
        stop = Event()
        self.running[key] = stop
        state = dict(
            job_id=key,
            kind=kind,
            status="queued",
            message="等待处理",
            created_at=stamp(),
            instance=self.instance,
        )
        save_json(path, state)

        def progress(message, *args, **kwargs):
            if stop.is_set():
                raise Cancelled()
            if isinstance(message, dict):
                message = message.get("message", "处理中")
            state.update(status="running", message=str(message)[:300])
            save_json(path, state)

        def run():
            try:
                progress("正在准备数据")
                result = task(progress)
                if stop.is_set() and kind != "import":
                    raise Cancelled()
                if kind in ("trace", "report"):
                    state["result_id"] = result[kind + "_id"]
                else:
                    state["result"] = wire(result)
                state.update(status="completed", message="已完成")
            except Cancelled:
                state.update(status="cancelled", message="任务已取消")
            except Exception as exc:
                logging.exception("Failed offline job %s", key)
                detail = (
                    str(exc).strip("'")
                    if isinstance(exc, (ValueError, KeyError)) or type(exc).__name__ == "JobError"
                    else "处理未完成，请检查数据文件及运行日志"
                )
                state.update(
                    status="cancelled" if stop.is_set() else "failed",
                    message="任务已取消" if stop.is_set() else detail[:500],
                )
            finally:
                state["finished_at"] = stamp()
                save_json(path, state)
                self.running.pop(key, None)

        (self.import_pool if kind == "import" else self.pool).submit(run)
        return {"job_id": key, "status": "queued"}

    def job(self, key):
        path = self.jobs / (identifier(key, "job") + ".json")
        if not path.exists():
            raise KeyError("任务不存在")
        state = read_json(path)
        if state.pop("instance", None) != self.instance and state["status"] in ("queued", "running"):
            state.update(status="failed", message="服务已重启，请重新提交任务")
        if "result_id" in state:
            state["result"] = self.read(state["kind"], state["result_id"])
        return state

    def cancel(self, key):
        event = self.running.get(identifier(key, "job"))
        if event:
            event.set()
        return {"requested": bool(event)}

    def freeze(self, kind, data):
        record = wire({**data, kind + "_id": token(kind), "created_at": stamp()})
        if kind == "report":
            for item in record["evidence"].values():
                item["report_id"] = record["report_id"]
            record["audit"]["evidence_sha256"] = digest(record["evidence"])
        path = self.snapshots / (record[kind + "_id"] + ".json")
        save_json(path, dict(checksum=digest(record), record=record))
        return record

    def read(self, kind, key):
        path = bound(self.snapshots / (identifier(key, kind) + ".json"))
        if not path.is_file():
            raise KeyError("未找到对应的调查记录")
        document = read_json(path)
        record = document["record"]
        if document["checksum"] != digest(record) or record[kind + "_id"] != key:
            raise Conflict("证据与原始快照不一致，已停止读取")
        return record

    def import_batch(self, body, progress):
        from src.ethereum_offline import prepare_import, meta
        from src.eth_scoring import prepare

        key = token("batch")
        folder = bound(self.work / key)
        sources = {}
        uploads = []
        for kind, name in body["sources"].items():
            if kind not in KINDS:
                raise ValueError("不支持的数据表类型")
            if not name:
                continue
            ext = ".json" if kind == "labels" else ".csv"
            if re.fullmatch(r"upload_[a-f0-9]{32}", name):
                p = bound(self.uploads / (name + "_" + kind + ext))
                uploads.append(p)
            else:
                p = Path(name).expanduser().resolve()
                if not (p.is_relative_to(ROOT) or p.is_relative_to(REFERENCE)):
                    raise ValueError("本地路径只允许项目目录和 AML_INPUT_DIR，其他位置请直接选择文件上传")
            if p.suffix.lower() != ext or not p.is_file():
                raise ValueError("来源文件不存在或文件格式不正确")
            sources[kind] = str(p)
        if not sources.get("tokens") and not all(
            k in sources for k in ("transactions", "traces", "receipts")
        ):
            raise ValueError("请提供代币转账表或完整的 ETH 三张表")
        try:
            progress("正在核对本地输入")
            folder.mkdir()
            prepare_import(folder, sources, progress=progress)
            progress("正在计算特征并复用已训练的地址模型")
            prepare(folder, progress=progress)
            info = meta(folder)
            details = dict(name=body["name"].strip() or "本地调查", imported_at=stamp(), batch_id=key)
            save_json(folder / "batch.json", details)
            progress("正在提交新批次")
            folder.rename(self.batches / key)
            return {**info, **details}
        finally:
            if folder.exists():
                shutil.rmtree(bound(folder))
            for path in uploads:
                path.unlink(missing_ok=True)

    def identity(self, folder):
        # Batch data and model files are published atomically and never overwritten by an import.
        files = [
            *folder.glob("*.sqlite"),
            *folder.glob("*.json"),
            *(folder / "scoring").glob("*"),
            *(folder / "cases").glob("*.json"),
            *(BASE / "model").glob("*"),
        ]
        if not (folder / "labels.sqlite").exists():
            files.append(BASE / "batches/builtin/labels.sqlite")
        return digest(
            [
                self.engine,
                [(p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(files) if p.is_file()],
            ]
        )

    def resolve(self, params):
        from api.portfolio import resolve_scope

        return resolve_scope(params, self.metadata(params["batch_id"])["assets"])

    def preview(self, params):
        from api.portfolio import preview

        return preview(self.folder(params["batch_id"]), params)

    def _asset_ledger(self, folder, plan, revision, progress):
        from src.ethereum_offline import investigate, redraw

        ledger_plan = {k: v for k, v in plan.items() if k not in ("risk_threshold", "display_min")}
        key = digest([revision, ledger_plan])
        ref = self.snapshots / (key + ".ledger")
        with self.locks[int(key[:2], 16) % len(self.locks)]:
            progress("核对当前资产的账本范围")
            if ref.exists():
                part = self.read("part", ref.read_text())
                if part["params"]["display_min"] != plan["display_min"]:
                    part = redraw(folder, part, plan["display_min"])
                    part = self.freeze("part", part)
            else:
                part = investigate(folder, plan, progress=progress)
                progress("核对资金来源和终点")
                part = self.freeze("part", part)
                ref.write_text(part["part_id"])
        return part

    def trace(self, params, progress):
        from api.portfolio import slices, view_params, combine
        from src.ethereum_offline import labels

        params = self.resolve(params)
        batch = params["batch_id"]
        folder = self.folder(batch)
        plans = slices(folder, params)
        params = view_params(params, plans)
        revision = self.identity(folder)
        scorer = self.scorer(batch)
        scorer.analyze(params["address"])
        key = digest([revision, params])
        link = self.snapshots / (key + ".ref")
        if link.exists():
            return self.read("trace", link.read_text())
        # Sequential within each job bounds memory. Completed siblings survive cancellation/retry.
        parts = {}
        for idx, (asset, plan) in enumerate(plans.items(), 1):

            def step(message, *args, **kwargs):
                progress(f"{asset}（{idx}/{len(plans)}） · {message}")

            try:
                parts[asset] = self._asset_ledger(folder, plan, revision, step)
            except (KeyError, ValueError) as exc:
                raise ValueError(f"{asset} · {exc}。其余已完成的账本已保留，可重试。") from exc
        progress("正在核对多币种关系与地址分数")
        result = combine(params, parts)
        for k in ("part_id", "created_at"):
            result.pop(k, None)
        result.update(batch_id=batch, revision=revision, parts={a: d["part_id"] for a, d in parts.items()})
        addrs = [n["address"] for n in result["nodes"]]
        values = scorer.scores(addrs) if addrs else {}
        names = labels(folder, addrs) if addrs else {}
        for node in result["nodes"]:
            a = node["address"]
            node.update(score=values.get(a), label=names.get(a))
        threshold = params["risk_threshold"]
        result["summary"]["anchor_count"] = (
            sum(v >= threshold for v in values.values()) if threshold > 0 else 0
        )
        if params["scope"] == "single":
            progress("正在核对当前币种的关联群组")
            result["groups"] = trace_groups(result, scorer)
            result["group_scope"] = "当前资金图与同币种关联关系分别标记"
        if revision != self.identity(folder):
            raise Conflict("调查期间批次发生变化，请刷新后重试")
        progress("正在保存调查视图")
        with self.locks[int(key[:2], 16) % len(self.locks)]:
            if link.exists():
                return self.read("trace", link.read_text())
            record = self.freeze("trace", result)
            link.write_text(record["trace_id"])
        return record

    def report(self, body, progress):
        from src.report.eth_funds import build_report

        batch = body["batch_id"]
        folder = self.folder(batch)
        scorer = self.scorer(batch)
        target = address(body["address"])
        progress("正在核对地址评分与特征贡献")
        analysis = scorer.analyze(target)
        if body.get("trace_id"):
            trace = self.read("trace", body["trace_id"])
            if (
                trace["batch_id"] != batch
                or trace["address"] != target
                or trace["revision"] != self.identity(folder)
                or body.get("asset")
                and trace["asset"] != body["asset"]
                or body.get("scope")
                and trace.get("scope") != body["scope"]
                or body.get("assets") is not None
                and sorted(body["assets"]) != sorted(trace.get("assets", []))
            ):
                raise Conflict("追踪与当前批次、地址或币种范围不一致，请重新追踪")
        else:
            trace = self.trace(
                dict(
                    batch_id=batch,
                    address=target,
                    mode="address",
                    scope=body.get("scope"),
                    asset=body.get("asset"),
                    assets=body.get("assets"),
                ),
                progress,
            )
        progress("正在核验各币种原始事件与双向归因")
        parts = {a: self.read("part", ref) for a, ref in trace["parts"].items()}
        report = build_report(
            analysis, trace, self.metadata(batch), scorer, body.get("mode", "auto"), progress, parts
        )
        progress("正在保存经过核对的报告和图")
        return self.freeze("report", report)
