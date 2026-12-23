"""Import checked read-only snapshots. All writes are isolated under web3-aml."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.ethereum_offline.sources import sha256

SOURCE = Path(os.environ.get("AML_SNAPSHOT_DIR", ROOT / "imports")).expanduser().resolve()
TARGET = ROOT / "artifacts/ethereum_offline/batches/builtin"
ADDRESS = "0x5227f603c1ee34ce3c06efe6477003bdfccb2f8c"


def read(p):
    return json.loads(p.read_text(encoding="utf-8"))


def save(p, obj):
    pending = p.with_suffix(p.suffix + ".tmp")
    pending.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(p)


def copy_checked(source, expected, name):
    p = TARGET / name
    record = p.with_suffix(".verified.json")
    if p.is_file() and record.is_file():
        audit = read(record)
        if audit["source_sha256"] == expected and sha256(p) == audit["sha256"]:
            return audit
        raise ValueError(f"本地快照与清单冲突，请检查 {p.name}")
    temp = p.with_suffix(".copying")
    print("复制并核验", name, flush=True)
    shutil.copyfile(source, temp)
    if sha256(temp) != expected:
        temp.unlink()
        raise ValueError(f"参考资产与清单不符 {name}")
    if name != "labels.sqlite":
        from src.ethereum_offline.storage import add_indexes

        db = sqlite3.connect(temp)
        try:
            add_indexes(db)
        finally:
            db.close()
    audit = {"source_sha256": expected, "sha256": sha256(temp), "size": temp.stat().st_size}
    temp.replace(p)
    save(record, audit)
    print("就绪", name, flush=True)
    return audit


def build(reference):
    if not TARGET.resolve().is_relative_to(ROOT):
        raise ValueError("项目目录越界")
    TARGET.mkdir(parents=True, exist_ok=True)
    os.environ["SQLITE_TMPDIR"] = str(TARGET)
    os.environ["TMPDIR"] = str(TARGET)
    refs = ["20261217T064058Z_e88f9d69", "20261217T065856Z_8d47a7e7"]
    snapshots = [reference / "results" / t for t in refs]
    lib_hash = read(snapshots[0] / "labels_manifest.json")["library_sha256"]
    labels = reference / "data/.label_index" / f"{lib_hash}.sqlite"
    label_meta = read(labels.with_suffix(".manifest.json"))
    files = {}
    sources = {}
    counts = {}
    for prefix, name in [("c03076126d57", "prepared.sqlite"), ("fe1a62983052", "native_prepared.sqlite")]:
        src = next((reference / ".trace_cache").glob(prefix + "*/" + name))
        cfg = read(src.parent / "cache_manifest.json")
        assert cfg["status"] == "COMPLETE"
        files[name] = copy_checked(src, cfg["database_sha256"], name)
        sources.update(cfg["identity"]["source_hashes"])
        counts[name] = cfg["counts"]
    files["labels.sqlite"] = copy_checked(labels, label_meta["database_sha256"], "labels.sqlite")
    from src.ethereum_offline.storage import save_case

    case = save_case(snapshots, TARGET, ADDRESS)
    save(TARGET / "cases.json", case)
    save(
        TARGET / "offline_meta.json",
        dict(
            batch_id="builtin",
            assets=["USDT", "USDC", "ETH"],
            start=1793305200,
            end=1793491200,
            source_hashes=sources,
            files=files,
            counts=counts,
            labels_sha256=lib_hash,
            case_sha256=sha256(TARGET / "cases.json"),
        ),
    )
    print("案件与事件已核验", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=SOURCE)
    build(parser.parse_args().reference)
