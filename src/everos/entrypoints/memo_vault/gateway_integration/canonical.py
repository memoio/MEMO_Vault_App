"""RFC 8785 规范化 JSON 序列化、SHA-256 摘要与 RFC 3339 时间工具。"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from typing import Any


def utc_now_rfc3339() -> str:
    """返回标准 UTC RFC 3339 秒级时间戳（例如 2026-12-22T09:15:04Z）。"""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_hex(data: bytes) -> str:
    """计算 64 位小写十六进制 SHA-256。"""
    return hashlib.sha256(data).hexdigest()


def _utf16_sort_key(key: str) -> bytes:
    """RFC 8785 要求对象键按 UTF-16 代码单元顺序排序。"""
    return key.encode("utf-16-be")


def _encode_jcs(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float is not allowed in canonical JSON")
        if value == 0.0:
            return "0"
        return json.dumps(value, allow_nan=False)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_encode_jcs(item) for item in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda pair: _utf16_sort_key(str(pair[0])))
        return (
            "{"
            + ",".join(
                f"{json.dumps(str(k), ensure_ascii=False)}:{_encode_jcs(v)}"
                for k, v in items
            )
            + "}"
        )
    raise TypeError(f"Unsupported type for canonical JSON: {type(value).__name__}")


def canonical_json_bytes(value: Any) -> bytes:
    """将 JSON 兼容对象按 RFC 8785 规范化并编码为 UTF-8 字节。"""
    return _encode_jcs(value).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    """计算规范化 JSON 字节的 64 位小写十六进制 SHA-256。"""
    return sha256_hex(canonical_json_bytes(value))
