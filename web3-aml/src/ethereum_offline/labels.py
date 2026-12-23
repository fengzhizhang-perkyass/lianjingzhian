"""九字段标签契约、业务策略和按地址查询的磁盘索引。

名称与 overview 只用于展示，业务决策仅取结构化 category/address_role。
百万级标签以流式 JSON 数组导入 SQLite；运行时不将整库载入内存。
"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import os

from .config import JobError, write_json

FIELDS = (
    "chain_id",
    "address",
    "address_type",
    "entity_name",
    "category",
    "address_role",
    "source",
    "label_version",
    "label",
)
CATEGORIES = frozenset(("cex", "defi", "bridge", "mixer", "risk", "other", "unknown"))
# 仅用于主色；停止策略取全部类别与角色，不能只查主色。
BUSINESS_PRIORITY = ("cex", "mixer", "bridge", "defi", "other", "unknown")
BOUNDARY_ROLES = frozenset(
    (
        "dex_pool",
        "liquidity_pool",
        "lending_pool",
        "defi_vault",
        "staking_contract",
        "staking_pool",
        "staking_minipool",
        "yield_token",
        "lending_receipt_token",
        "yield_wrapped_token",
        "liquid_staking_token",
        "dex_position_manager",
        "governance_contract",
        "bridge_contract",
        "bridge_router",
        "bridge_destination",
        "bridge_source",
        "bridge_liquidity_pool",
        "oft_contract",
        "bridged_token",
        "mixer_deposit",
    )
)
RISK_ROLES = frozenset(("phishing_address", "address_poisoning", "sanctioned_address"))
POLICY_VERSION = "labels9-structured-policy-20261217"


def validate_label(row):
    """不补猜、不丢弃字段；旧标量 category/is_sp 结构必须经过映射后导入。"""
    if not isinstance(row, dict) or set(row) != set(FIELDS):
        raise JobError("标签必须严格包含九字段：" + ", ".join(FIELDS))
    if (
        row["chain_id"] != "ethereum"
        or not isinstance(row["address"], str)
        or not re.fullmatch(r"0x[0-9a-f]{40}", row["address"])
    ):
        raise JobError("标签 chain_id 必须为 ethereum，address 必须为小写以太坊地址")
    if row["address_type"] not in {"address", "contract"}:
        raise JobError("标签 address_type 必须为 address 或 contract")
    for name in ("entity_name", "source", "label_version", "label"):
        if row[name] is not None and not isinstance(row[name], str):
            raise JobError("标签文本字段类型错误：" + name)
    if not row["source"] or not row["source"].strip():
        raise JobError("九字段库 source 必须保留真实来源")
    categories, roles = row["category"], row["address_role"]
    if (
        not isinstance(categories, list)
        or not categories
        or any(c not in CATEGORIES for c in categories)
        or len(categories) != len(set(categories))
    ):
        raise JobError("category 必须是非空、无重复的七大类数组")
    if (
        not isinstance(roles, list)
        or any(not isinstance(r, str) or not r for r in roles)
        or len(roles) != len(set(roles))
    ):
        raise JobError("address_role 必须是无重复的字符串数组")
    return row


def display_name(label):
    name = label.get("entity_name")
    return name if name and name != "unknown_entity" else ""


def policy(label):
    """缺失字段逐项生效，强停止优先于 Router 中继，风险标记独立。"""
    categories, roles = set(label.get("category", [])), set(label.get("address_role", []))
    matches = []
    for cat in ("cex", "mixer", "bridge"):
        if cat in categories:
            matches.append("service_" + cat)
    if roles & {"custody_wallet", "otc_desk"}:
        matches.append("custody_otc")
    if roles & BOUNDARY_ROLES:
        matches.append("business_boundary")
    if "defi" in categories and "dex_router" not in roles and not roles & BOUNDARY_ROLES:
        matches.append("defi_role_unknown")
    return {
        "action": "stop" if matches else ("relay" if "dex_router" in roles else "continue"),
        "reason": matches[0] if matches else "",
        "matched_rules": matches,
        "primary_category": next((c for c in BUSINESS_PRIORITY if c in categories), "unknown"),
        "risk": "risk" in categories or bool(roles & RISK_ROLES),
    }


def label_lookup(rows):
    if hasattr(rows, "lookup_labels"):
        return rows
    result = {}
    for row in rows:
        validate_label(row)
        key = (row["chain_id"], row["address"])
        if key in result and result[key] != row:
            raise JobError("同一地址出现冲突的九字段标签：" + row["address"])
        result[key] = row
    return result


def file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def stream_array(path):
    """标准 JSON 数组的增量读取器，内存仅保留当前块及单条记录。"""
    decoder = json.JSONDecoder()
    with open(path, encoding="utf-8-sig") as stream:
        buf, pos, eof, first = "", 0, False, True

        def fill():
            nonlocal buf, pos, eof
            chunk = stream.read(1024 * 1024)
            buf, pos = buf[pos:] + chunk, 0
            eof = not chunk

        fill()

        def skip():
            nonlocal pos
            while True:
                while pos < len(buf) and buf[pos].isspace():
                    pos += 1
                if pos < len(buf) or eof:
                    return
                fill()

        skip()
        if pos >= len(buf) or buf[pos] != "[":
            raise JobError("标签文件必须是九字段对象的 JSON 数组")
        pos += 1
        while True:
            skip()
            if pos < len(buf) and buf[pos] == "]":
                pos += 1
                skip()
                if pos < len(buf):
                    raise JobError("标签数组之后存在多余内容")
                return
            if not first:
                if pos >= len(buf) or buf[pos] != ",":
                    raise JobError("标签 JSON 数组缺少逗号")
                pos += 1
                skip()
            while True:
                try:
                    row, end = decoder.raw_decode(buf, pos)
                    pos = end
                    break
                except json.JSONDecodeError as exc:
                    if eof:
                        raise JobError("标签 JSON 不完整：" + str(exc))
                    fill()
            yield validate_label(row)
            first = False


def build_index(rows, target, fingerprint, progress=lambda message: None):
    """在临时文件中分批构建索引；冲突记录拒绝发布，不覆盖现有索引。"""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=target.parent)
    os.close(fd)
    db = sqlite3.connect(temporary)
    counts, versions, roles, cats = Counter(), Counter(), Counter(), Counter()
    try:
        db.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-65536; "
            "CREATE TABLE labels(address TEXT PRIMARY KEY,payload TEXT NOT NULL) WITHOUT ROWID; "
            "CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);"
        )
        batch = []

        def flush():
            if not batch:
                return
            try:
                db.executemany("INSERT INTO labels VALUES (?,?)", batch)
            except sqlite3.IntegrityError as exc:
                raise JobError("标签库存在重复地址，请在映射阶段解决，索引未发布") from exc
            db.commit()
            batch.clear()

        for row in rows:
            validate_label(row)
            batch.append((row["address"], json.dumps(row, ensure_ascii=False, separators=(",", ":"))))
            counts["records"] += 1
            counts["meaningful_entity_name"] += bool(display_name(row))
            counts["identified_category"] += bool(set(row["category"]) - {"unknown"})
            counts["identified_role"] += bool(row["address_role"])
            versions[row["label_version"]] += 1
            roles.update(row["address_role"])
            cats.update(row["category"])
            if len(batch) >= 10000:
                flush()
            if counts["records"] % 500000 == 0:
                progress(f"标签索引已导入 {counts['records']:,} 条")
        flush()
        info = dict(
            schema="labels9",
            policy_version=POLICY_VERSION,
            library_sha256=fingerprint,
            counts=dict(counts),
            label_versions=dict(versions),
            categories=dict(cats),
            roles=dict(roles),
        )
        db.execute("INSERT INTO metadata VALUES (?,?)", ("library", json.dumps(info, ensure_ascii=False)))
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise JobError("标签索引完整性检查失败")
        db.close()
        os.replace(temporary, target)
        write_json(
            target.with_suffix(".manifest.json"),
            {"library_sha256": fingerprint, "database_sha256": file_hash(target), "schema": "labels9"},
        )
        return info
    finally:
        db.close()
        if os.path.exists(temporary):
            os.unlink(temporary)
