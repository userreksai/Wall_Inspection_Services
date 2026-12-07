"""表格单元格里的域名归一化。"""
from __future__ import annotations

import re
from typing import Optional

_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)


def normalize_domain(raw: str) -> Optional[str]:
    """'https://WWW.Abc.com/path?x' -> 'www.abc.com'；不是合法域名返回 None。"""
    s = (raw or "").strip().strip("\"'“”‘’").replace("​", "").replace("﻿", "")
    if not s:
        return None
    s = s.split()[0]                      # 单元格里带备注时只取第一段
    s = _SCHEME.sub("", s)
    s = re.split(r"[/?#\\]", s, maxsplit=1)[0]
    if "@" in s:
        s = s.rsplit("@", 1)[1]
    s = s.split(":", 1)[0].strip(".").lower()
    if not s:
        return None
    try:
        s = s.encode("idna").decode("ascii")  # 中文域名 -> punycode
    except UnicodeError:
        return None
    labels = s.split(".")
    if len(labels) < 2 or len(s) > 253:
        return None
    if not all(_LABEL.match(x) for x in labels):
        return None
    if labels[-1].isdigit():               # 纯 IP 不当作域名
        return None
    return s
