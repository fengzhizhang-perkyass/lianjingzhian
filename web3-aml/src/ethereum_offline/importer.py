"""Verified import into an unpublished, fresh project-local batch."""

from contextlib import nullcontext
import csv
from decimal import localcontext
import hashlib
from pathlib import Path
from .config import JobError, write_json
from .labels import build_index, stream_array
from .native_eth import FIELDS, NativeEthStore, native_source
from .service import ALGORITHM
from .sources import CsvStore, sha256
from .storage import ASSETS, BUILTIN, TOKENS, PROJECT, add_indexes, database, meta


def map_columns(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        cols = next(csv.reader(f), [])
    keys = {
        "event_time": ("event_time", "b.block_epoch_s", "block_epoch_s"),
        "block_number": ("block_number", "t.block_number"),
        "tx_hash": ("tx_hash", "transaction_hash", "t.transaction_hash", "t.tx_hash"),
        **{
            k: (k, "t." + k)
            for k in ("token_address", "from_address", "to_address", "amount_raw", "log_index")
        },
    }
    result = {}
    for name, aliases in keys.items():
        found = [column for column in aliases if column in cols]
        if len(found) != 1:
            raise JobError(f"代币表必须有唯一的 {name} 映射列")
        result[name] = found[0]
    return result


def fingerprint(path, progress):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for i, chunk in enumerate(iter(lambda: f.read(2**20), b"")):
            if i % 256 == 0:
                progress(f"正在核对输入文件 · {i:,} MiB")
            digest.update(chunk)
    return digest.hexdigest()


def prepare_import(folder, sources, progress=None):
    progress = progress or (lambda _: None)
    folder = Path(folder).resolve()
    if (
        not folder.is_relative_to(PROJECT.parent)
        or folder == BUILTIN
        or (folder.exists() and any(folder.iterdir()))
    ):
        raise JobError("请选择项目中的空白导入目录，不能覆盖现有批次")
    folder.mkdir(exist_ok=True, parents=True)
    sources = {k: Path(v).resolve(strict=True) for k, v in sources.items() if v}
    eth = {"transactions", "receipts", "traces"}
    tokens = "tokens" in sources
    native = eth <= sources.keys()
    if not tokens and not native:
        raise JobError("未找到代币转账，ETH 缺少 " + "、".join(sorted(eth - sources.keys())))
    notes = []
    if not native:
        if eth.intersection(sources):
            notes.append("ETH 缺少 " + "、".join(sorted(eth - sources.keys())) + "，仅处理代币表")
        notes.append("未提供完整 ETH 三表，手续费不可用")
    if not tokens:
        notes.append("未提供代币表，无法核实代币输出")
    included = {k: v for k, v in sources.items() if k in {"tokens", "labels"} or (native and k in eth)}
    identities = {k: (f.stat().st_size, f.stat().st_mtime_ns) for k, f in included.items()}
    hashes = {k: fingerprint(path, progress) for k, path in included.items()}
    progress("校验字段与交易顺序")
    default = dict(
        ALGORITHM,
        _window={"start": 0, "end": 253402300800},
        _input_hashes=hashes,
        resources=dict(
            ALGORITHM["resources"],
            max_raw_traces=100_000_000,
            max_traces_per_transaction=1_000_000,
            max_csv_field_chars=64 * 1024**2,
            min_free_disk_bytes=64 * 1024**2,
        ),
    )
    stats, spans, mappings, files = {}, {}, {}, {}
    with (folder / "rejected.csv").open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerow(["source", "source_row", "reason"])
    with localcontext() as context:
        context.prec = ALGORITHM["arithmetic"]["precision"]
        for kind, enabled in [("tokens", tokens), ("native", native)]:
            if not enabled:
                continue
            if kind == "tokens":
                mappings[kind] = map_columns(sources[kind])
                src = dict(path=str(sources[kind]), time_encoding="unix_seconds", field_map=mappings[kind])
                assets = [
                    dict(asset_id=asset, kind="erc20", symbol=s, decimals=6, contract=asset.split(":")[1])
                    for s, asset in TOKENS.items()
                    if s != "ETH"
                ]
                store = CsvStore(dict(default, source=src, assets=assets), folder, progress)
            else:
                src = native_source(
                    dict(
                        adapter="csv",
                        path=str(sources["transactions"]),
                        receipts_path=str(sources["receipts"]),
                        traces_path=str(sources["traces"]),
                    ),
                    str,
                )
                mappings.update({k: {col: col for col in FIELDS[k]} for k in eth})
                assets = [dict(asset_id=TOKENS["ETH"], kind="native", symbol="ETH", decimals=18)]
                store = NativeEthStore(dict(default, source=src, assets=assets), folder, progress)
            try:
                store.db.execute("PRAGMA temp_store=MEMORY")
                with database(folder, "USDT") if kind == "native" and tokens else nullcontext() as aux:
                    store.token_db = aux
                    counts = store.import_events()
                progress("构建事件索引")
                add_indexes(store.db)
                for token, start, end, count in store.db.execute(
                    "SELECT token,min(ts),max(ts),count(*) FROM events GROUP BY token"
                ):
                    spans[ASSETS[token]] = dict(start=start, end=end + 1, events=count)
                stats[store.db_path.name] = counts
            finally:
                store.db.close()
            files[store.db_path.name] = dict(
                sha256=sha256(store.db_path), size=store.db_path.stat().st_size
            )
    if not spans:
        raise JobError("没有可供分析的有效以太坊资金事件")
    if "labels" in sources:
        progress("校验自定义标签并绑定批次")
        label_hash = hashes["labels"]
        build_index(stream_array(sources["labels"]), folder / "labels.sqlite", label_hash, progress)
    else:
        progress("绑定内置标签快照")
        label_hash = meta(BUILTIN)["labels_sha256"]
    if any((f.stat().st_size, f.stat().st_mtime_ns) != identities[k] for k, f in included.items()):
        raise JobError("导入期间源文件发生变化，请重新导入")
    rejected = sum(c.get("rejected_rows", 0) for c in stats.values())
    if rejected:
        notes.append(f"已隔离 {rejected} 条异常输入，相关 ETH 交易整体排除")
    info = dict(
        assets=[a for a in TOKENS if a in spans],
        asset_ranges=spans,
        start=min(v["start"] for v in spans.values()),
        end=max(v["end"] for v in spans.values()),
        source_hashes=hashes,
        fields=mappings,
        field_map=mappings,
        files=files,
        contracts={a: TOKENS[a].split(":")[1] for a in spans if a != "ETH"},
        counts=stats,
        rejected_rows=rejected,
        warnings=notes,
        labels_sha256=label_hash,
        label_source="custom" if "labels" in hashes else "builtin",
    )
    write_json(folder / "offline_meta.json", info)
    return info
