"""任务配置是唯一参数入口；不在算法和导出模块中保存案件条件。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ADDRESS = re.compile(r"0x[0-9a-f]{40}")
HASH = re.compile(r"0x[0-9a-f]{64}")


class JobError(ValueError):
    """可直接向用户说明的配置或数据错误。"""


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    """原子写入，网页轮询不会读到半份状态文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def epoch(value):
    """要求显式时区和整秒，避免本机时区或时间单位造成隐式偏移。"""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.microsecond:
            raise ValueError()
        return int(dt.timestamp())
    except (ValueError, TypeError, OverflowError) as exc:
        raise JobError(f"时间必须包含时区且精确到整秒：{value}") from exc


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def decimal_amount(value, name, positive=False):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or (positive and result == 0):
            raise ValueError()
        return result
    except (InvalidOperation, ValueError) as exc:
        raise JobError(f"{name} 必须是{'正' if positive else '非负'}十进制数") from exc


def integer(value, name, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise JobError(f"{name} 必须是大于等于 {minimum} 的整数")
    return value
