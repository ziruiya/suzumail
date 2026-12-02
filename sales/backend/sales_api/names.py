"""地址名规范化与校验（契约 §B）。

规则：长度 1–32；ASCII a-z（统一小写）、0-9、分隔符 `.` `-`；
首尾须字母或数字；禁止连续分隔符；不支持 Unicode；拒绝 URL 编码残留。
"""

from __future__ import annotations

import re

NAME_RE = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$")
MAX_LEN = 32


def normalize_name(raw: str) -> str:
    """去首尾空格并转小写。不做合法性判断。"""
    return raw.strip().lower()


def validate_name(name: str) -> bool:
    """对已规范化的名字做合法性校验。"""
    if not name or len(name) > MAX_LEN:
        return False
    if not name.isascii():
        return False
    if "%" in name:  # URL 编码绕过残留
        return False
    return NAME_RE.match(name) is not None


def normalize_and_validate(raw: str) -> str | None:
    """规范化＋校验，一步到位；非法返回 None。

    先验原始输入的 ASCII 性再小写归一（M-06）：若先 lower，像开尔文符号
    K(U+212A) 这类字符会被转成 ASCII 的 k 而绕过校验。
    """
    if not raw.isascii():
        return None
    name = normalize_name(raw)
    return name if validate_name(name) else None
