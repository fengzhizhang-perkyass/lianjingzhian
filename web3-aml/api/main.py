"""Loopback-only API for the Ethereum investigation workbench."""

import csv
import io
import json
import shutil
import zipfile
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api.eth_runtime import Runtime, Conflict, ROOT, KINDS, address as validate_address, bound, token, digest
from api.store import wire

runtime = Runtime()


@asynccontextmanager
async def lifespan(app):
    yield
    runtime.close()


app = FastAPI(title="链境智安", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])


@app.middleware("http")
async def local_only(req, call_next):
    origin = req.headers.get("origin")
    if origin and urlsplit(origin).netloc != req.headers.get("host"):
        return JSONResponse({"detail": "请从本机工作台访问"}, 403)
    if req.query_params.get("dataset_id", "ethereum") != "ethereum":
        return JSONResponse({"detail": "仅支持以太坊批次"}, 400)
    response = await call_next(req)
    response.headers["Cache-Control"] = "no-store" if req.url.path.startswith("/api/") else "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(KeyError)
@app.exception_handler(ValueError)
@app.exception_handler(FileNotFoundError)
@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    if isinstance(exc, RequestValidationError):
        error = exc.errors()[0]
        return JSONResponse({"detail": "请检查参数 " + ".".join(map(str, error["loc"]))}, 422)
    if isinstance(exc, FileNotFoundError):
        return JSONResponse({"detail": "本地批次或模型文件尚未准备好"}, 503)
    return JSONResponse(
        {"detail": str(exc).strip("'")},
        404 if isinstance(exc, KeyError) else 409 if isinstance(exc, Conflict) else 400,
    )


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Asset = Literal["USDT", "USDC", "ETH"]


class Context(Body):
    dataset_id: Literal["ethereum"] = "ethereum"
    batch_id: str = "builtin"
    asset: Literal["USDT", "USDC", "ETH", "ALL"] | None = None
    scope: Literal["all", "single"] | None = None
    assets: list[Asset] | None = None
    address: str

    def params(self):
        runtime.folder(self.batch_id)
        return {
            **self.model_dump(mode="json", exclude_none=True, exclude={"dataset_id"}),
            "address": validate_address(self.address),
        }


class AssetFilters(Body):
    min_amount: Decimal | None = Field(None, ge=0)
    max_amount: Decimal | None = Field(None, ge=0)
    min_inclusive: bool | None = None
    max_inclusive: bool | None = None
    min_tracked_amount: Decimal | None = Field(None, ge=0)
    display_min: Decimal | None = Field(None, ge=0)


class Trace(Context, AssetFilters):
    mode: Literal["address", "event", "case"] = "address"
    event_id: str | None = Field(None, max_length=512)
    observation_start: int | None = Field(None, ge=0)
    start: int | None = Field(None, ge=0)
    end: int | None = Field(None, ge=0)
    seed_end: int | None = Field(None, ge=0)
    upstream_hops: int | None = Field(1, ge=1)
    downstream_hops: int | None = Field(None, ge=1)
    max_hops: int | None = Field(None, ge=1)
    asset_params: dict[Asset, AssetFilters] = Field(default_factory=dict)
    max_outgoing_per_node: int | None = Field(None, ge=1)
    supernode_tx_threshold: int | None = Field(None, ge=1)
    strict_services: bool | None = None
    risk_threshold: float = Field(0, ge=0, le=100)

    def params(self):
        p = super().params()
        p["upstream_hops"] = self.upstream_hops
        p["downstream_hops"] = (
            self.downstream_hops if "downstream_hops" in self.model_fields_set else self.max_hops
        )
        p.pop("max_hops", None)
        if self.mode == "case":
            if self.batch_id != "builtin" or p["address"] != case()["address"]:
                raise Conflict("请选择内置案件对应的关注地址")
        if self.mode == "event" and not self.event_id:
            raise ValueError("请先选定一笔实际转移")
        if self.start is not None and any(
            t is not None and t <= self.start for t in (self.end, self.seed_end)
        ):
            raise ValueError("结束时间必须晚于起始时间")
        if self.end and self.seed_end and self.end < self.seed_end:
            raise ValueError("追踪截止不能早于起点筛选截止")
        if self.max_amount is not None and self.min_amount is not None and self.min_amount > self.max_amount:
            raise ValueError("最低金额不能大于最高金额")
        return runtime.resolve(p)


class Report(Context):
    trace_id: str | None = None
    mode: Literal["auto", "template"] = "auto"


class Intake(Body):
    name: str = Field("本地调查", max_length=100)
    sources: dict[str, str | None]


@app.get("/api/meta")
def metadata(batch_id: str | None = None):
    return runtime.catalog(batch_id)


@app.get("/api/datasets")
def datasets():
    return {"datasets": [{"id": "ethereum", "dataset_id": "ethereum", "name": "以太坊", **runtime.catalog()}]}


@app.get("/api/cases/binance")
def case():
    from src.ethereum_offline import cases

    return cases(runtime.folder("builtin"))


@app.get("/api/risk")
def risk(address: str, batch_id: str = "builtin", asset: Asset | None = None):
    if asset:
        runtime.context(batch_id, asset)
    return wire(runtime.scorer(batch_id).analyze(validate_address(address)))


def filters(
    start: int | None = None,
    end: int | None = None,
    min_amount: Decimal | None = Query(None, ge=0),
    max_amount: Decimal | None = Query(None, ge=0),
    min_score: float | None = Query(None, ge=0, le=100),
    max_score: float | None = Query(None, ge=0, le=100),
    q: str | None = Query(None, max_length=150),
    active_only: bool | None = None,
    direction: Literal["all", "in", "out"] | None = None,
    positive_only: bool | None = None,
    event_id: str | None = None,
):
    data = {k: v for k, v in locals().items() if v is not None and v != ""}
    for lower, upper in [(start, end), (min_score, max_score), (min_amount, max_amount)]:
        if lower is not None and upper is not None and lower > upper:
            raise ValueError("筛选范围的起止值有误")
    if "q" in data:
        data["q"] = q.strip().lower()
    return data


def scope(
    request: Request,
    batch_id: str = "builtin",
    asset: Asset | None = None,
    kind: Literal["address", "transfer"] = "address",
    options: dict = Depends(filters),
):
    if kind == "transfer" or request.url.path == "/api/transfers":
        asset = asset or runtime.metadata(batch_id)["assets"][0]
    if asset:
        runtime.context(batch_id, asset)
    if kind == "address" and request.url.path != "/api/transfers":
        options.pop("active_only", None)
        asset = None
    return runtime.scorer(batch_id), kind, asset, options


@app.get("/api/queue")
def queue(offset: int = Query(0, ge=0), limit: int = Query(50, gt=0, le=500), args=Depends(scope)):
    scorer, kind, asset, opts = args
    return wire(scorer.queue(kind, asset, offset, limit, **opts))


@app.get("/api/transfers")
def transfers(
    address: str | None = None,
    tx_hash: str | None = Query(None, pattern=r"^0x[0-9a-fA-F]{64}$"),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, gt=0, le=500),
    args=Depends(scope),
):
    scorer, _, asset, opts = args
    return wire(
        scorer.transfers(
            asset,
            address=validate_address(address) if address else None,
            tx_hash=tx_hash.lower() if tx_hash else None,
            offset=offset,
            limit=limit,
            **opts,
        )
    )


def attachment(filename):
    return {"Content-Disposition": f'attachment; filename="{filename}"'}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@app.get("/api/queue/export")
def export_queue(args=Depends(scope)):
    scorer, kind, asset, opts = args
    first = wire(scorer.queue(kind, asset, 0, 500, **opts))

    def cell(v):
        if isinstance(v, (dict, list)):
            return encoded(v)
        if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + v
        return v

    def generate():
        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)
        keys = (
            list(first["items"][0])
            if first["items"]
            else ["address" if kind == "address" else "event_id", "score"]
        )
        if kind == "address":
            keys = [
                "overall_rank",
                "address",
                "score",
                "level",
                "risk_label",
                *[
                    f"{coin}_{direction}_count"
                    for coin in ("USDT", "USDC", "ETH")
                    for direction in ("in", "out")
                ],
                "label",
            ]
        writer.writerow(keys)
        page = first
        pos = 0
        while True:
            for row in page["items"]:
                if kind == "address":
                    for coin, activity in row.get("activity", {}).items():
                        for direction in ("in_count", "out_count"):
                            row[f"{coin}_{direction}"] = (activity or {}).get(direction)
                writer.writerow([cell(row.get(k)) for k in keys])
            yield output.getvalue()
            output.seek(0)
            output.truncate()
            pos += len(page["items"])
            if pos >= first["total"] or not page["items"]:
                break
            page = wire(scorer.queue(kind, asset, pos, 500, **opts))

    return StreamingResponse(
        generate(), media_type="text/csv", headers=attachment(f"{asset or 'ethereum'}-{kind}.csv")
    )


@app.post("/api/traces/preview")
def preview_trace(body: Trace):
    return wire(runtime.preview(body.params()))


@app.post("/api/traces")
def create_trace(body: Trace):
    params = body.params()
    return runtime.start("trace", lambda progress: runtime.trace(params, progress))


@app.get("/api/traces/{trace_id}")
def get_trace(trace_id: str):
    t = runtime.read("trace", trace_id)
    try:
        current = runtime.identity(runtime.folder(t["batch_id"])) == t["revision"]
    except (KeyError, ValueError, FileNotFoundError):
        current = False
    return {**t, "current": current}


@app.get("/api/traces/{trace_id}/groups")
def groups(trace_id: str):
    return {"groups": get_trace(trace_id)["groups"]}


@app.get("/api/traces/{trace_id}/groups/{group_id}")
def group(trace_id: str, group_id: str):
    for row in groups(trace_id)["groups"]:
        if row["group_id"] == group_id:
            return row
    raise KeyError("该图中没有对应的群组")


@app.get("/api/traces/{trace_id}/events")
def trace_events(
    trace_id: str,
    asset: Asset | None = None,
    src: str | None = None,
    dst: str | None = None,
    event_id: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
):
    rows = [
        e
        for e in get_trace(trace_id)["events"]
        if (not src or e["src"] == src)
        and (not asset or e["asset"] == asset)
        and (not dst or e["dst"] == dst)
        and (not event_id or e["event_id"] == event_id)
    ]
    return {"total": len(rows), "items": rows[offset : offset + limit]}


@app.get("/api/traces/{trace_id}/export")
def export_trace(trace_id: str):
    return JSONResponse(runtime.read("trace", trace_id), headers=attachment(trace_id + ".json"))


@app.post("/api/reports/from-address")
@app.post("/api/reports")
def create_report(body: Report):
    params = body.params()
    return runtime.start("report", lambda progress: runtime.report(params, progress))


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    return runtime.job(job_id)


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: str):
    return runtime.cancel(job_id)


@app.get("/api/reports/{report_id}")
def report(report_id: str):
    return runtime.read("report", report_id)


@app.get("/api/reports/{report_id}/evidence/{evidence_id}")
def evidence(report_id: str, evidence_id: str):
    data = report(report_id)["evidence"]
    if evidence_id not in data:
        raise KeyError("当前报告没有此证据编号")
    return data[evidence_id]


@app.get("/api/reports/{report_id}/export")
def export_report(report_id: str, format: Literal["md", "txt", "evidence"] = "md"):
    record = report(report_id)
    if format == "evidence":
        return JSONResponse(record, headers=attachment(report_id + ".json"))
    return Response(
        record["markdown" if format == "md" else "text"],
        media_type="text/markdown" if format == "md" else "text/plain",
        headers=attachment(report_id + "." + format),
    )


@app.get("/api/reports/{report_id}/bundle")
def bundle(report_id: str):
    record = report(report_id)
    trace = runtime.read("trace", record["trace_id"])
    if digest(trace) != record["audit"]["trace_sha256"]:
        raise Conflict("追踪快照与报告不一致")
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.md", record["markdown"])
        archive.writestr("report.txt", record["text"])
        archive.writestr("report.json", encoded(record))
        archive.writestr("evidence.json", encoded(record["evidence"]))
        archive.writestr("trace.json", encoded(trace))
        for coin, ref in trace.get("parts", {}).items():
            item = runtime.read("part", ref)
            if digest(item) != record["audit"]["part_hashes"][coin]:
                raise Conflict("单币种账本与原报告不一致")
            archive.writestr(f"ledgers/{coin}.json", encoded(item))
        archive.writestr("manifest.json", encoded({"report_sha256": digest(record), **record["audit"]}))
    return Response(mem.getvalue(), media_type="application/zip", headers=attachment(report_id + ".zip"))


@app.post("/api/uploads")
async def upload(kind: str, request: Request):
    if kind not in KINDS:
        raise ValueError("请选择要导入的表格类型")
    key = token("upload")
    target = bound(runtime.uploads / (key + "_" + kind + (".json" if kind == "labels" else ".csv")))
    budget = shutil.disk_usage(runtime.uploads).free - 512 * 1024 * 1024
    if int(request.headers.get("content-length", "0")) > budget:
        raise ValueError("项目所在磁盘可用空间不足")
    size = 0
    try:
        with target.open("xb") as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > budget:
                    raise ValueError("磁盘剩余空间不足")
                stream.write(chunk)
        if not size:
            raise ValueError("文件为空")
        return {"upload_id": key, "size": size}
    except BaseException:
        target.unlink(missing_ok=True)
        raise


@app.post("/api/imports")
def create_import(body: Intake):
    return runtime.start("import", lambda progress: runtime.import_batch(body.model_dump(), progress))


@app.post("/api/batches/{batch_id}/activate")
def activate(batch_id: str):
    return runtime.catalog(batch_id)


@app.get("/api/batches/{batch_id}/rejected.csv")
def rejected(batch_id: str):
    path = bound(runtime.folder(batch_id) / "rejected.csv")
    if not path.is_file():
        raise KeyError("此批次没有隔离记录")
    return FileResponse(path, filename="rejected.csv", media_type="text/csv")


@app.get("/")
@app.get("/workspace")
@app.get("/workspace/{module}")
def home():
    return FileResponse(ROOT / "frontend/index.html")


app.mount("/assets", StaticFiles(directory=ROOT / "frontend"), name="assets")
