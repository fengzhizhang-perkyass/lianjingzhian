"""Restore the small public Ethereum sample without installing prebuilt caches."""
import gzip
import json
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from .sources import sha256
from .storage import BUILTIN, PROJECT, add_indexes, cases

EVENTS = """CREATE TABLE events(
    block INTEGER, idx INTEGER, ts INTEGER, tx TEXT, token TEXT,
    src TEXT, dst TEXT, raw TEXT, line INTEGER, UNIQUE(block,idx), UNIQUE(tx,idx)
)"""
NATIVE = (
    "CREATE TABLE fees(tx TEXT PRIMARY KEY,payer TEXT,gas_price TEXT,gas_used TEXT) WITHOUT ROWID",
    "CREATE TABLE details(tx TEXT,idx INTEGER,path TEXT,action TEXT,business TEXT,evidence TEXT,PRIMARY KEY(tx,idx))",
    "CREATE TABLE contracts(address TEXT PRIMARY KEY) WITHOUT ROWID",
    "CREATE INDEX events_sender ON events(token,src,block,idx)",
)


def ensure_builtin():
    """Leave user batches and a preinstalled full dataset untouched."""
    from src.eth_scoring import prepare

    if (BUILTIN / "offline_meta.json").exists():
        prepare(BUILTIN)
        return
    if BUILTIN.exists() and any(BUILTIN.iterdir()):
        raise RuntimeError("内置数据目录不完整。请先备份和检查该目录，程序不会覆盖现有数据。")
    sample = PROJECT / "sample"
    meta = json.loads((sample / "offline_meta.json").read_text(encoding="utf-8"))
    BUILTIN.parent.mkdir(exist_ok=True, parents=True)
    print("初次运行，正在本地展开案件样本并生成查询索引…", flush=True)

    def fill(db, table, name, width):
        path = sample / (name + ".json.gz")
        if sha256(path) != meta["source_hashes"][path.name]:
            raise ValueError(f"样本校验失败，请重新下载 {path.name}")
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            rows = json.load(stream)
        db.executemany(f"INSERT INTO {table} VALUES ({','.join(['?'] * width)})", rows)

    (BUILTIN.parent.parent / "tmp").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=BUILTIN.parent.parent / "tmp") as tmp:
        stage = Path(tmp) / "builtin"
        stage.mkdir()
        for item in ("cases.json", "offline_meta.json"):
            shutil.copyfile(sample / item, stage / item)
        shutil.copytree(sample / "cases", stage / "cases")
        for asset, batch in cases(stage)["assets"].items():
            for seed in batch:
                path = stage / "cases" / (asset + "_" + seed["seed_id"] + ".json")
                if sha256(path) != seed["snapshot_sha256"]:
                    raise ValueError("案件账本校验失败")
        for native, name in [(False, "prepared.sqlite"), (True, "native_prepared.sqlite")]:
            with closing(sqlite3.connect(stage / name)) as db:
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute(EVENTS)
                fill(db, "events", "native" if native else "tokens", 9)
                if native:
                    for sql in NATIVE:
                        db.execute(sql)
                    for table, width in (("details", 6), ("fees", 4), ("contracts", 1)):
                        fill(db, table, table, width)
                add_indexes(db)
        with closing(sqlite3.connect(stage / "labels.sqlite")) as db:
            db.execute("CREATE TABLE labels(address TEXT PRIMARY KEY,payload TEXT NOT NULL) WITHOUT ROWID")
            fill(db, "labels", "labels", 2)
            db.commit()
        prepare(stage, progress=lambda msg: print(msg, flush=True))
        if BUILTIN.exists() and not any(BUILTIN.iterdir()):
            BUILTIN.rmdir()
        stage.rename(BUILTIN)

