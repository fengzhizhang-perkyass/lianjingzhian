"""原生 ETH 输入的基础规则；不依赖案件、图形或归因预算。"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from .config import JobError

NATIVE_ASSET = "ethereum:native"
UNKNOWN_BUSINESS = "合约业务未知，仅按金额模型继续归因"
WETH9 = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
UNISWAP_V2_ROUTER = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"
NULLS = {"", "null", "\\n"}


def nullable(value):
    value = str(value or "").strip()
    return "" if value.lower() in NULLS else value


def trace_path(value):
    """缺失路径不是根路径；整数数组按数值顺序编码供 SQLite 排序。"""
    if isinstance(value, str):
        if not nullable(value):
            raise JobError("trace_address 缺失，不能当作 [] 根调用")
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise JobError("trace_address 必须是非负整数数组") from exc
    if not isinstance(value, list) or any(type(part) is not int or not 0 <= part < 2**32 for part in value):
        raise JobError("trace_address 必须是非负整数数组，元素小于 2^32")
    return tuple(value)


def path_key(path):
    return b"".join(part.to_bytes(4, "big") for part in path)


def path_text(path):
    return json.dumps(list(path), separators=(",", ":"))


def explicit_status(value, name):
    value = nullable(value)
    if value not in {"0", "1"}:
        raise JobError(f"{name} 必须明确为 0 或 1，实际为 {value!r}")
    return int(value)


def csv_rows(path, fields, limit, field_limit, progress, counts, prefix):
    """按 CSV 规则读取长字段，不以逗号拆行、不静默截断或丢弃坏行。"""
    csv.field_size_limit(field_limit)
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        header = reader.fieldnames or []
        if len(header) != len(set(header)) or not set(fields.values()) <= set(header):
            raise JobError(f"{prefix} 表头重复或缺少字段：{sorted(set(fields.values()) - set(header))}")
        try:
            for number, original in enumerate(reader, 2):
                if number - 1 > limit:
                    raise JobError(f"{prefix} 超过原始记录资源上限；没有截取前若干行继续运行")
                if None in original or any(value is None for value in original.values()):
                    raise JobError(f"{prefix} 第 {number} 条记录字段数不符")
                row = {key: nullable(original[column]) for key, column in fields.items()}
                counts[f"{prefix}_rows"] += 1
                if "input" in row:
                    counts[f"{prefix}_max_input_length"] = max(
                        counts[f"{prefix}_max_input_length"], len(row["input"])
                    )
                if number % 100000 == 0:
                    progress(f"{prefix} 已读取 {number - 1:,} 条记录")
                yield number, row
        except csv.Error as exc:
            raise JobError(f"{prefix} CSV 解析失败，物理行 {reader.line_num}：{exc}") from exc


def funds_action(trace_type, call_type, root=False):
    """调用行为和实际余额转移分开；不会把 DELEGATECALL 的 value 计账。"""
    kind, call = trace_type.lower(), call_type.lower()
    if kind == "call" and call == "call":
        return "top_level_call" if root else "internal_call"
    if kind in {"create", "create2"}:
        return ("top_level_" if root else "internal_") + kind
    if kind in {"suicide", "selfdestruct"}:
        return "selfdestruct"
    if kind == "call" and call in {"staticcall", "delegatecall", "callcode"}:
        return ""
    raise JobError(f"尚未支持的调用类型：{trace_type}/{call_type}")


def decode_v2_swap(recipient, input_data):
    """只解释固定部署及三个明确的 ETH→代币方法，不按名称猜业务。"""
    if recipient != UNISWAP_V2_ROUTER or input_data[:10].lower() not in {
        "0x7ff36ab5",
        "0xb6f9de95",
        "0xfb3bdb41",
    }:
        return None
    try:
        data = bytes.fromhex(input_data[10:])
        if len(data) < 128 or len(data) % 32:
            return None
        offset = int.from_bytes(data[32:64], "big")
        if offset < 128 or offset % 32 or offset + 32 > len(data):
            return None
        count = int.from_bytes(data[offset : offset + 32], "big")
        if not 2 <= count <= 100 or offset + 32 * (count + 1) > len(data):
            return None
        words = [data[offset + 32 * i : offset + 32 * (i + 1)] for i in range(1, count + 1)]
        if any(word[:12] != bytes(12) for word in words) or data[64:76] != bytes(12):
            return None
        path = ["0x" + word[12:].hex() for word in words]
        if path[0] != WETH9:
            return None
        return {
            "protocol": "Uniswap V2 Router02",
            "method_selector": input_data[:10].lower(),
            "path": path,
            "output_asset": path[-1],
            "beneficiary": "0x" + data[76:96].hex(),
            "rule": "canonical_router_successful_eth_swap_abi",
            "reference": "https://developers.uniswap.org/docs/protocols/v2/deployments",
        }
    except (ValueError, OverflowError):
        return None


def unix_seconds(value):
    """只接受原始整秒，不猜测单位或修正时区。"""
    if not re.fullmatch(r"[0-9]+", str(value)):
        raise JobError("ETH event_time 必须为原始 Unix 秒整数")
    result = int(value)
    if not 1438269973 <= result <= 253402300799:
        raise JobError("ETH event_time 超出秒级时间范围；请检查是否误用毫秒或缺值")
    return result


def validate_block_times(block_times):
    previous = None
    for block, ts in sorted(block_times.items()):
        if previous is not None and ts <= previous:
            raise JobError(f"区块时间没有严格递增：{block}")
        previous = ts
