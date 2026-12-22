#!/usr/bin/env python3
"""Lark 表格域名 被墙 / 污染 检测服务。

流程：应用机器人读取表格 -> boce 被墙检测 + 污染检测 -> 结果回写到每行对应的结果列 -> Lark 群通知。

用法：
  python main.py                 常驻运行，按 config.yaml 的 schedule 定时检测（systemd 用这个）
  python main.py --once          立即检测一轮后退出
  python main.py --dry-run       只读表格，列出将要检测的域名和预计消耗，不调用 boce、不回写、不通知
  python main.py --once --no-write --no-notify   只检测并打印结果
  python main.py --balance       查询 boce 波点余额
  python main.py --list-chats    列出应用机器人所在的群及 chat_id
  python main.py --test-notify   发送一条测试通知
  python main.py --once --sheet VTY          只检测指定工作表（可重复 --sheet）
  python main.py --show-schedule             列出每个工作表和周报的下次运行时间
  python main.py --init-db                   连接 MySQL，创建本服务的库和表
  python main.py --report [--no-mail]        立即生成上一周期的周报 PDF（默认发送邮件）
  python main.py --report --report-start 2026-12-14   生成从指定日期开始的周报
  python main.py --test-mail                 发送一封测试邮件
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import logging
import logging.handlers
import os
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import yaml

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.8
    from backports.zoneinfo import ZoneInfo  # type: ignore

import boce
from boce import POLLUTE, WALL, BoceClient, BoceFatal, CheckResult
from domains import normalize_domain
from lark_api import LarkAPI, LarkError, cell_text, col_index, col_letter, send_webhook
from storage import Storage, table_name_for

log = logging.getLogger("main")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ======================= 配置 =======================
def load_config(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    for k in ("boce", "lark", "spreadsheet", "schedule", "notify", "database", "report", "mail"):
        if not isinstance(cfg.get(k), dict):
            cfg[k] = {}
    b = cfg["boce"]
    b["key"] = os.environ.get("BOCE_KEY") or b.get("key", "")
    b.setdefault("checks", [WALL, POLLUTE])
    for c in b["checks"]:
        if c not in (WALL, POLLUTE):
            raise SystemExit(f"boce.checks 只能是 wall / pollute，收到: {c}")
    sp = cfg["spreadsheet"]
    if not sp.get("sheets"):
        raise SystemExit("spreadsheet.sheets 未配置")
    names = set()
    for s in sp["sheets"]:
        if not s.get("name") or not s.get("result_column"):
            raise SystemExit(f"spreadsheet.sheets 每项必须有 name 和 result_column: {s}")
        s["name"] = str(s["name"])
        if s["name"] in names:
            raise SystemExit(f"spreadsheet.sheets 中工作表重复: {s['name']}")
        names.add(s["name"])
        s.setdefault("domain_column", "A")
        s.setdefault("enabled", True)
        s["notify_columns"] = list(s.get("notify_columns") or [])
        for c in [s["domain_column"], s["result_column"], *s["notify_columns"]]:
            col_index(str(c))  # 校验列名
        if s.get("notify") is not None and not isinstance(s["notify"], dict):
            raise SystemExit(f"工作表 {s['name']} 的 notify 必须是一组配置（webhook_url / webhook_secret / chat_id / title）")
        if s.get("sheet_id") is not None:
            s["sheet_id"] = str(s["sheet_id"]).strip()
        if s.get("schedule") is not None and not isinstance(s["schedule"], dict):
            raise SystemExit(f"工作表 {s['name']} 的 schedule 必须是一组配置（times / weekdays / interval_minutes）")
        try:
            table_name_for(s)
        except ValueError as e:
            raise SystemExit(str(e))
    rcfg = cfg["report"]
    for n in rcfg.get("sheets") or []:
        if n not in names:
            raise SystemExit(f"report.sheets 里的 {n} 不在 spreadsheet.sheets 中")
    cfg.setdefault("result_template", "被墙:{wall} | 污染:{pollute} | {time}")
    cfg.setdefault("write_back", True)
    return cfg


def resolve_path(p: str) -> str:
    return p if os.path.isabs(p) else os.path.join(BASE_DIR, p)


def setup_logging(cfg: Dict[str, Any]) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if cfg.get("log_file"):
        fh = logging.handlers.RotatingFileHandler(resolve_path(cfg["log_file"]), maxBytes=10 * 1024 * 1024,
                                                  backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


def tz(cfg) -> ZoneInfo:
    return ZoneInfo(cfg["schedule"].get("timezone") or "Asia/Shanghai")


def sheet_token(cfg, sconf: Dict[str, Any]) -> str:
    """工作表可单独写 token（在另一个表格文件里），不写则用 spreadsheet.token"""
    return str(sconf.get("token") or cfg["spreadsheet"]["token"])


def select_sheets(cfg, names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """names 为空时返回所有 enabled 的工作表；指定 names 时按名字选（忽略 enabled）。"""
    all_sheets = cfg["spreadsheet"]["sheets"]
    if not names:
        return [s for s in all_sheets if s.get("enabled", True)]
    norm = lambda x: "".join(str(x).split())  # noqa: E731
    out = []
    for n in names:
        hit = [s for s in all_sheets if norm(s["name"]) == norm(n)]
        if not hit:
            raise SystemExit(f"配置里没有工作表 {n}，现有：{', '.join(s['name'] for s in all_sheets)}")
        if hit[0] not in out:
            out.append(hit[0])
    return out


# ======================= 读表 =======================
@dataclass
class Row:
    row: int                         # 表格中的行号（从 1 开始）
    raw: str                         # 域名单元格原文
    host: Optional[str]              # 归一化后的域名；None 表示不是合法域名
    extras: List[Tuple[str, str]] = field(default_factory=list)  # [(表头, 值)] 有值的通知列
    prev: str = ""                   # 结果列里已有的内容
    skipped: bool = False            # 上次已判定被墙/被污染，本轮不再检测

    @property
    def active(self) -> bool:
        """本轮需要检测并回写"""
        return bool(self.host) and not self.skipped


@dataclass
class SheetData:
    conf: Dict[str, Any]
    sheet_id: str
    rows: List[Row]
    token: str = ""
    title: str = ""                  # Lark 里当前的工作表名称（改名后可能和 config 的 name 不同）

    @property
    def name(self) -> str:
        return self.conf["name"]


class SheetNotFound(LarkError):
    pass


SHEET_NOTICES: List[str] = []     # 本轮发现的工作表变化（改名 / 删除 / 新增），由 safe_run 发到异常通知群


def _norm(s: Any) -> str:
    return "".join(str(s or "").split())


def sheet_state_path(cfg) -> str:
    return resolve_path(cfg.get("sheet_state_file") or "sheet_ids.json")


def load_sheet_state(cfg) -> Dict[str, Any]:
    """本地记录：config 里每个工作表对应的 Lark 工作表 ID 和上次看到的名称，以及已提醒过的未配置工作表。"""
    p = sheet_state_path(cfg)
    st: Dict[str, Any] = {}
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                st = json.load(f) or {}
        except Exception:  # noqa: BLE001
            log.exception("读取 %s 失败，按空记录处理", p)
    st.setdefault("sheets", {})
    st.setdefault("known", {})
    return st


def save_sheet_state(cfg, st: Dict[str, Any]) -> None:
    p = sheet_state_path(cfg)
    try:
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        log.exception("保存 %s 失败", p)


def _lark_sheets(lark: LarkAPI, token: str, cache: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if token not in cache:
        cache[token] = lark.list_sheets(token)
    return cache[token]


def locate_sheet(lark: LarkAPI, token: str, sconf: Dict[str, Any], state: Dict[str, Any],
                 cache: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """按工作表 ID 找工作表，改名后照样找得到：
    config 写了 sheet_id 用它；否则用上次记下的 ID；都没有（首次）时按名称找，找到后记下 ID。"""
    sheets = _lark_sheets(lark, token, cache)
    by_id = {str(x.get("sheet_id")): x for x in sheets}
    name = sconf["name"]
    key = f"{token}|{name}"
    rec = state["sheets"].get(key) or {}
    fixed = str(sconf.get("sheet_id") or "").strip()
    want = fixed or rec.get("sheet_id")
    sh = by_id.get(want) if want else None
    names = ", ".join(x.get("title", "") for x in sheets)
    if sh is None and fixed:
        raise SheetNotFound(f"工作表 “{name}” 配置的 sheet_id={fixed} 在表格中不存在（可能已被删除）。现有工作表: {names}")
    if sh is None:
        sh = next((x for x in sheets if _norm(x.get("title")) == _norm(name)), None)
    if sh is None:
        gone = f"（之前对应的工作表 ID {want} 已不存在，可能已被删除）" if want else ""
        if not rec.get("missing"):
            rec["missing"] = True
            state["sheets"][key] = rec
            SHEET_NOTICES.append(f"表格中找不到工作表 “{name}”{gone}，本轮跳过这个工作表，数据库里的历史数据保留。"
                                 f"现有工作表: {names}")
        raise SheetNotFound(f"表格中找不到工作表 “{name}”{gone}。现有工作表: {names}")
    title = str(sh.get("title") or "")
    if _norm(title) != _norm(name) and _norm(rec.get("title")) != _norm(title):
        log.warning("工作表 “%s” 已在 Lark 中改名为 “%s”（ID %s），按 ID 继续检测", name, title, sh.get("sheet_id"))
        SHEET_NOTICES.append(f"工作表 “{name}” 在 Lark 中已改名为 “{title}”。已按工作表 ID 继续检测、回写，"
                             f"数据库继续使用原来的数据表。config.yaml 里的 name 可以改成 “{title}”，不改也不影响。")
    state["sheets"][key] = {"sheet_id": str(sh.get("sheet_id")), "title": title}
    return sh


def check_new_sheets(cfg, lark: LarkAPI, state: Dict[str, Any], cache: Dict[str, List[Dict[str, Any]]]) -> None:
    """表格里新出现的、config 没有配置的工作表：只提醒一次，不自动检测。"""
    for token in dict.fromkeys(sheet_token(cfg, s) for s in cfg["spreadsheet"]["sheets"]):
        try:
            sheets = _lark_sheets(lark, token, cache)
        except Exception:  # noqa: BLE001
            continue
        bound = {v.get("sheet_id") for k, v in state["sheets"].items() if k.startswith(token + "|")}
        bound |= {str(s.get("sheet_id")) for s in cfg["spreadsheet"]["sheets"] if s.get("sheet_id")}
        names = {_norm(s["name"]) for s in cfg["spreadsheet"]["sheets"]}
        known = set(state["known"].get(token) or [])
        new = [x for x in sheets if str(x.get("sheet_id")) not in bound | known
               and _norm(x.get("title")) not in names]
        if new:
            SHEET_NOTICES.append("表格中有以下工作表没有配置检测（只提醒一次，不会自动检测）："
                                 + "、".join(str(x.get("title")) for x in new)
                                 + "。需要检测的话，在 config.yaml 的 spreadsheet.sheets 里加上并重启服务。")
        state["known"][token] = sorted(known | {str(x.get("sheet_id")) for x in sheets})


def read_sheet(lark: LarkAPI, token: str, sconf: Dict[str, Any], header_rows: int,
               max_rows: int, skip_keywords: Optional[List[str]] = None,
               sh: Optional[Dict[str, Any]] = None) -> SheetData:
    sh = sh or lark.find_sheet(token, sconf["name"])
    grid = sh.get("grid_properties") or {}
    nrows = min(int(grid.get("row_count") or max_rows), max_rows)
    cols = [sconf["domain_column"], sconf["result_column"], *sconf["notify_columns"]]
    last_col = max(col_index(c) for c in cols)
    values = lark.read_range(token, f"{sh['sheet_id']}!A1:{col_letter(last_col)}{nrows}")

    def get(r: List[Any], col: str) -> str:
        i = col_index(col) - 1
        return cell_text(r[i]) if i < len(r) else ""

    header = values[0] if values else []
    titles = {c: (get(header, c) or c) for c in sconf["notify_columns"]}
    rows: List[Row] = []
    for idx, r in enumerate(values[header_rows:], start=header_rows + 1):
        r = r or []
        raw = get(r, sconf["domain_column"])
        if not raw:
            continue
        host = normalize_domain(raw)
        if host is None:
            log.warning("[%s] 第 %d 行 “%s” 不是合法域名，跳过", sconf["name"], idx, raw)
        extras = [(titles[c], v) for c in sconf["notify_columns"] if (v := get(r, c))]
        prev = get(r, sconf["result_column"])
        skipped = bool(host and skip_keywords and any(k and k in prev for k in skip_keywords))
        rows.append(Row(idx, raw, host, extras, prev, skipped))
    log.info("[%s] 读取到 %d 行域名（合法 %d，上次已判定异常不再检测 %d）", sconf["name"], len(rows),
             sum(1 for x in rows if x.host), sum(1 for x in rows if x.skipped))
    return SheetData(sconf, sh["sheet_id"], rows, token, str(sh.get("title") or sconf["name"]))


# ======================= 结果文字 =======================
NOT_RUN = CheckResult(None, "未检测")
# 结果列包含这些文字即视为“上次已判定异常”（对应默认 result_template 的写法）
GROUP_ORDER = ["被墙+被污染", "疑似被墙+被污染", "仅被墙", "仅疑似被墙", "仅被污染"]
DEFAULT_SKIP_KEYWORDS = ["被墙:被墙", "被墙:疑似被墙", "污染:被污染"]


def status_words(wall: Optional[CheckResult], pol: Optional[CheckResult]) -> List[str]:
    out = []
    if wall and wall.is_bad(WALL):
        out.append(wall.text(WALL))          # 被墙 / 疑似被墙
    if pol and pol.is_bad(POLLUTE):
        out.append(pol.text(POLLUTE))        # 被污染
    return out


def build_notification(cfg, sheets: List[SheetData], res: Dict[str, Dict[str, CheckResult]],
                       now: dt.datetime, title_text: str = "") -> Tuple[str, List[List[Dict[str, Any]]], str]:
    ncfg = cfg["notify"]
    empty = ncfg.get("empty_text", "空")
    checks = cfg["boce"]["checks"]
    title = f"{title_text or ncfg.get('title') or '被墙/污染检测结果'} {now:%Y-%m-%d %H:%M}"
    lines: List[str] = []
    total_bad = 0
    for sd in sheets:
        bad, failed = [], []
        seen = set()
        for r in sd.rows:
            if not r.active:
                continue
            w = res.get(WALL, {}).get(r.host) if WALL in checks else None
            p = res.get(POLLUTE, {}).get(r.host) if POLLUTE in checks else None
            words = status_words(w, p)
            if words:
                bad.append((r, words))
            else:
                errs = [f"{boce.KIND_NAME[k]}{x.text(k)}" for k, x in ((WALL, w), (POLLUTE, p))
                        if x is not None and x.failed]
                if WALL in checks and w and w.code == 3:
                    errs.append("被墙检测暂无资源")
                if errs and r.host not in seen:
                    failed.append(f"{r.raw}（{'，'.join(errs)}）")
                    seen.add(r.host)
        total_bad += len(bad)
        if not bad:
            lines.append(f"【{sd.name}】{empty}")
        else:
            lines.append(f"【{sd.name}】异常 {len(bad)} 个")
            # 按状态分组：被墙+被污染 / 疑似被墙+被污染 / 仅被墙 / 仅疑似被墙 / 仅被污染，组内按域名排序
            groups: Dict[str, List[Row]] = {}
            for r, words in bad:
                key = "+".join(words) if len(words) > 1 else "仅" + words[0]
                groups.setdefault(key, []).append(r)
            for key in sorted(groups, key=lambda k: (GROUP_ORDER.index(k) if k in GROUP_ORDER else 99, k)):
                rows = sorted(groups[key], key=lambda r: (r.host or "", r.row))
                fmt = lambda ex: " | ".join(f"{t}: {v}" for t, v in ex)  # noqa: E731
                common = rows[0].extras if len(rows) > 1 and all(r.extras == rows[0].extras for r in rows) else None
                head = f"▌{key}  {len(rows)} 个"
                if common:
                    head += f"｜{fmt(common)}"
                lines.append(head)
                for r in rows:
                    extra = "" if common is not None or not r.extras else f"｜{fmt(r.extras)}"
                    lines.append(f"    {r.raw}{extra}")
        skipped = [r for r in sd.rows if r.skipped]
        if skipped:
            if ncfg.get("notify_skipped", False):
                lines.append(f"▌之前已判定异常、本轮未检测  {len(skipped)} 个")
                lines.extend(f"    {r.raw}（{r.prev}）" for r in sorted(skipped, key=lambda r: r.host or ""))
            else:
                lines.append(f"（另有 {len(skipped)} 个之前已判定被墙/被污染的域名，本轮未检测）")
        if failed and ncfg.get("notify_failed", True):
            lines.append(f"▌未取得结果（下轮再测）  {len(failed)} 个")
            lines.extend("    " + x for x in sorted(failed))
        lines.append("")
    n = len({r.host for sd in sheets for r in sd.rows if r.active})
    lines.append(f"本轮检测域名 {n} 个，异常 {total_bad} 个。")
    text = "\n".join(lines)
    return title, [[{"tag": "text", "text": ln}] for ln in lines], text


def webhooks_of(target: Dict[str, Any]) -> List[Tuple[str, str]]:
    """webhook_url 可写一个字符串，也可写列表；列表里每项可以是地址字符串，或 {url: ..., secret: ...}。
    字符串项使用同级的 webhook_secret。返回 [(url, secret)]，跳过空的和模板占位地址。"""
    raw = target.get("webhook_url") or []
    default_secret = str(target.get("webhook_secret") or "")
    items = raw if isinstance(raw, list) else [raw]
    out: List[Tuple[str, str]] = []
    for it in items:
        if isinstance(it, dict):
            url, secret = str(it.get("url") or it.get("webhook_url") or ""), str(it.get("secret") or it.get("webhook_secret") or "")
        else:
            url, secret = str(it or ""), default_secret
        url = url.strip()
        if url and "xxxxxxxx" not in url and (url, secret) not in out:
            out.append((url, secret))
    return out


def chats_of(target: Dict[str, Any]) -> List[str]:
    raw = target.get("chat_id") or []
    items = raw if isinstance(raw, list) else [raw]
    out: List[str] = []
    for c in items:
        c = str(c or "").strip()
        if c and c not in out:
            out.append(c)
    return out


def _configured(target: Dict[str, Any]) -> bool:
    return bool(webhooks_of(target) or chats_of(target))


# 发送失败时值得自动重试的错误：11232 限流、19006 Lark 内部错误、99991400/90217 应用接口限流，
# 以及网络错误和非 JSON 返回。地址错误、签名错误等重试也不会好，直接报错。
RETRY_CODES = {11232, 19006, 99991400, 90217, "network", "http"}
_LAST_SEND: Dict[str, float] = {}   # 每个机器人/群上次发送的时间（time.monotonic）
_sleep = time.sleep


def _retryable(e: Exception) -> bool:
    return getattr(e, "code", None) in RETRY_CODES


def send_interval(cfg) -> float:
    return max(0.0, float((cfg.get("notify") or {}).get("send_interval_seconds", 5) or 0))


def retry_delays(cfg) -> List[float]:
    raw = (cfg.get("notify") or {}).get("send_retry_delays", [5, 15, 30])
    return [max(0.0, float(x)) for x in (raw if isinstance(raw, list) else [raw]) if x is not None]


def _throttle(cfg, key: str) -> None:
    """同一个机器人/群两次发送之间至少隔 send_interval_seconds 秒，不同的群互不等待。"""
    last = _LAST_SEND.get(key)
    if last is not None:
        wait = last + send_interval(cfg) - time.monotonic()
        if wait > 0:
            _sleep(wait)


def _dests(cfg, lark: Optional[LarkAPI], target: Dict[str, Any], title: str,
           lines: List[List[Dict[str, Any]]]):
    """target 里的每个群：(唯一标识, 日志里显示的名字, 发送函数)"""
    out = []
    for url, secret in webhooks_of(target):
        out.append(("hook:" + url, f"webhook …{url[-12:]}",
                    lambda url=url, secret=secret: send_webhook(url, title, lines, secret)))
    holder = {"lark": lark}

    def by_app(chat):
        holder["lark"] = holder["lark"] or make_lark(cfg)
        holder["lark"].send_post(chat, title, lines)
    for chat in chats_of(target):
        out.append(("chat:" + chat, f"群 {chat}", lambda chat=chat: by_app(chat)))
    return out


def _deliver(cfg, lark: Optional[LarkAPI], target: Dict[str, Any], title: str,
             lines: List[List[Dict[str, Any]]], skip=()) -> Tuple[List[str], List[Tuple[str, str, str]]]:
    """逐个群发送（跳过 skip 里已发成功的群），可重试的错误按 send_retry_delays 等待后重试。
    返回 (发成功的群标识, [(群标识, 名字, 错误)])；某个群失败不影响其它群。"""
    ok: List[str] = []
    errors: List[Tuple[str, str, str]] = []
    delays = retry_delays(cfg)
    for key, desc, fn in _dests(cfg, lark, target, title, lines):
        if key in skip:
            continue
        attempt = 0
        while True:
            _throttle(cfg, key)
            try:
                fn()
                _LAST_SEND[key] = time.monotonic()
                ok.append(key)
                break
            except Exception as e:  # noqa: BLE001
                _LAST_SEND[key] = time.monotonic()
                if attempt < len(delays) and _retryable(e):
                    log.warning("%s 发送失败（%s），%g 秒后第 %d 次重试", desc, e, delays[attempt], attempt + 1)
                    _sleep(delays[attempt])
                    attempt += 1
                    continue
                log.error("%s 发送失败：%s", desc, e)
                errors.append((key, desc, str(e)))
                break
    return ok, errors


def _errors_text(errors: List[Tuple[str, str, str]]) -> str:
    return "；".join(f"{desc}: {msg}" for _, desc, msg in errors)


def _send_to(cfg, lark: Optional[LarkAPI], target: Dict[str, Any], title: str,
             lines: List[List[Dict[str, Any]]]) -> bool:
    """发到 target 里配置的所有 webhook 和 chat_id。某一个失败不影响其它，全部发完后再报错。"""
    ok, errors = _deliver(cfg, lark, target, title, lines)
    if errors:
        raise LarkError(f"{len(errors)} 个群发送失败（其余已发送）：" + _errors_text(errors))
    return bool(ok)


def sheet_target(cfg, sconf: Dict[str, Any]) -> Dict[str, Any]:
    """工作表的结果通知发到哪个群：工作表里写了 notify（webhook_url 或 chat_id）就只发到那里，否则发全局结果群。"""
    own = sconf.get("notify") or {}
    if _configured(own):
        return {"webhook_url": [{"url": u, "secret": sec} for u, sec in webhooks_of(own)],
                "chat_id": chats_of(own), "title": own.get("title") or cfg["notify"].get("title") or ""}
    g = cfg["notify"]
    return {"webhook_url": [{"url": u, "secret": sec} for u, sec in webhooks_of(g)],
            "chat_id": chats_of(g), "title": g.get("title") or ""}


def _target_key(t: Dict[str, Any]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    return (tuple(sorted(u for u, _ in webhooks_of(t))), tuple(sorted(chats_of(t))))


def _target_desc(t: Dict[str, Any]) -> str:
    parts = [f"webhook…{u[-12:]}" for u, _ in webhooks_of(t)] + chats_of(t)
    return "、".join(parts) or "未配置"


def all_result_targets(cfg) -> List[Dict[str, Any]]:
    out: Dict[Any, Dict[str, Any]] = {}
    for s in select_sheets(cfg):
        t = sheet_target(cfg, s)
        out.setdefault(_target_key(t), dict(t, sheets=[]))["sheets"].append(s["name"])
    return list(out.values())


def notify_times(cfg) -> List[str]:
    """notify.send_times 不为空时，检测结果先存起来，到这些时间点统一发到结果群。"""
    return [str(t) for t in (cfg["notify"].get("send_times") or []) if str(t).strip()]


def pending_path(cfg) -> str:
    return resolve_path(cfg["notify"].get("pending_file") or "pending_notify.json")


def retry_minutes(cfg) -> int:
    return max(0, int(cfg["notify"].get("retry_pending_minutes", 10) or 0))


def expire_hours(cfg) -> float:
    return max(0.0, float(cfg["notify"].get("pending_expire_hours", 48) or 0))


def _load_pending(cfg) -> List[Dict[str, Any]]:
    """读取暂存通知。兼容旧版本写的文件：旧条目没有 created/tries，视为之前已发送失败、需要补发的通知。"""
    p = pending_path(cfg)
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        items = json.load(f) or []
    now = time.time()
    for it in items:
        if "created" not in it:
            it["created"] = now
            it["retry"] = True
        it.setdefault("done", [])
        it.setdefault("tries", 0)
    return items


def _save_pending(cfg, items: List[Dict[str, Any]]) -> None:
    p = pending_path(cfg)
    if not items:
        if os.path.exists(p):
            os.remove(p)
        return
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    os.replace(tmp, p)


def queue_notify(cfg, title: str, lines: List[List[Dict[str, Any]]],
                 target: Optional[Dict[str, Any]] = None, done: Optional[List[str]] = None,
                 retry: bool = False) -> None:
    """结果通知先存到 pending 文件（服务重启也不会丢），到 notify.send_times 再发。
    retry=True 表示这条已经发过但有群失败（done 是已发成功的群），由定时补发只补没收到的群。"""
    items = _load_pending(cfg)
    items.append({"title": title, "lines": lines, "target": target, "created": time.time(),
                  "done": list(done or []), "tries": 1 if retry else 0, "retry": retry})
    _save_pending(cfg, items)
    if retry:
        log.info("有群发送失败，已暂存，每 %d 分钟补发一次（当前待发 %d 条）", retry_minutes(cfg), len(items))
    else:
        log.info("结果通知已暂存，将在 %s 发送（当前待发 %d 条）", "/".join(notify_times(cfg)), len(items))


def _needs_retry(it: Dict[str, Any]) -> bool:
    return bool(it.get("retry") or it.get("tries"))


@dataclass
class FlushResult:
    sent: int = 0                                     # 全部群都已发成功的条数
    failed: List[str] = field(default_factory=list)   # 仍有群没发成功、留待补发的（首次失败才列出）
    still: int = 0                                    # 仍留在暂存里待补发的条数
    expired: List[str] = field(default_factory=list)  # 超过 pending_expire_hours 放弃补发的


def flush_pending(cfg, lark: Optional[LarkAPI] = None, retry_only: bool = False) -> FlushResult:
    """把暂存的结果通知按检测先后逐条发出。
    某条有群发送失败时只把这条留下（记住哪些群已发成功），继续发后面的，不会卡住整个队列；
    retry_only=True（定时补发）时只处理之前发送失败的条目，还没到发送时间的不动。"""
    items = _load_pending(cfg)
    res = FlushResult()
    keep: List[Dict[str, Any]] = []
    limit = expire_hours(cfg) * 3600
    now = time.time()
    done_n = 0                                        # 已处理完的条数（出意外时其余原样保留）
    try:
        for it in items:
            if retry_only and not _needs_retry(it):
                keep.append(it)
            elif limit and now - float(it.get("created", now)) > limit:
                log.error("暂存通知超过 %g 小时仍未发出，放弃：%s", expire_hours(cfg), it["title"])
                res.expired.append(it["title"])
            else:
                target = it.get("target") or cfg["notify"]
                ok, errors = _deliver(cfg, lark, target, it["title"], it["lines"], skip=set(it["done"]))
                it["done"] = list(it["done"]) + ok
                it["tries"] = int(it.get("tries") or 0) + 1
                if errors:
                    it["last_error"] = _errors_text(errors)
                    keep.append(it)
                    if it["tries"] == 1:              # 只在第一次失败时报到异常群，补发失败不重复刷屏
                        res.failed.append(f"{it['title']}（{it['last_error']}）")
                else:
                    if not it["done"]:
                        log.warning("结果通知群的 webhook_url 和 chat_id 都没配置，未发送通知：%s", it["title"])
                    res.sent += 1
            done_n += 1
    finally:
        _save_pending(cfg, keep + items[done_n:])
    res.still = sum(1 for x in keep if _needs_retry(x))
    if items:
        log.info("暂存的结果通知：发送 %d 条，待补发 %d 条，放弃 %d 条", res.sent, res.still, len(res.expired))
    return res


def safe_flush(cfg, retry_only: bool = False) -> None:
    try:
        r = flush_pending(cfg, retry_only=retry_only)
    except Exception as e:  # noqa: BLE001
        log.exception("发送暂存的结果通知失败")
        notify_error(cfg, f"{type(e).__name__}: {e}", "定时发送结果通知")
        return
    msgs = []
    if r.failed:
        msgs.append("以下结果通知有群发送失败（已自动重试），每 %d 分钟补发一次，只补没收到的群：\n"
                    % retry_minutes(cfg) + "\n".join(r.failed))
    if r.expired:
        msgs.append("以下结果通知超过 %g 小时仍未发出，已放弃：\n" % expire_hours(cfg) + "\n".join(r.expired))
    if msgs:
        notify_error(cfg, "\n".join(msgs), "发送结果通知")


def send_notify(cfg, lark: Optional[LarkAPI], title: str, lines: List[List[Dict[str, Any]]],
                target: Optional[Dict[str, Any]] = None) -> None:
    """检测结果 -> 结果通知群（target 为空时用全局 notify.webhook_url / notify.chat_id）。
    有群发送失败时，把这条存起来由定时补发只补这些群，然后报错。"""
    target = target or cfg["notify"]
    ok, errors = _deliver(cfg, lark, target, title, lines)
    if errors:
        queue_notify(cfg, title, lines, target, done=ok, retry=True)
        raise LarkError(f"{len(errors)} 个群发送失败（其余已发送，失败的每 {retry_minutes(cfg)} 分钟自动补发）："
                        + _errors_text(errors))
    if not ok:
        log.warning("结果通知群的 webhook_url 和 chat_id 都没配置，未发送通知：%s", title)


def error_target(cfg) -> Tuple[Optional[Dict[str, Any]], str]:
    """异常通知只发到 notify.error 配置的异常群；结果通知群只发检测结果，绝不发异常。"""
    err = cfg["notify"].get("error") or {}
    if _configured(err):
        return err, "异常通知群"
    return None, ""


def notify_error(cfg, msg: str, stage: str = "") -> None:
    target, where = error_target(cfg)
    if not target:
        log.warning("未配置异常通知群 notify.error，异常只写日志未推送：%s", msg)
        return
    err = cfg["notify"].get("error") or {}
    now = dt.datetime.now(tz(cfg))
    title = f"{err.get('title') or '⚠️ 被墙/污染检测异常'} {now:%Y-%m-%d %H:%M}"
    text = [f"时间：{now:%Y-%m-%d %H:%M:%S}", f"主机：{socket.gethostname()}"]
    if stage:
        text.append(f"阶段：{stage}")
    text.append(f"错误：{msg}")
    text.append("处理：查看日志 sudo journalctl -u wall-inspection -n 200")
    try:
        _send_to(cfg, None, target, title, [[{"tag": "text", "text": t}] for t in text])
        log.info("异常已推送到%s", where)
    except Exception:  # noqa: BLE001
        log.exception("发送异常通知失败")


def make_lark(cfg) -> LarkAPI:
    lk = cfg["lark"]
    api = LarkAPI(str(lk.get("app_id") or "").strip(), str(lk.get("app_secret") or "").strip(),
                  lk.get("base_url") or "https://open.larksuite.com")
    log.info("Lark 接口地址: %s/open-apis/...  app_id=%s", api.base, api.app_id)
    return api


def make_boce(cfg) -> BoceClient:
    b = cfg["boce"]
    return BoceClient(
        key=b.get("key", ""), base_url=b.get("base_url") or "https://api.boce.com/v3",
        timeout=int(b.get("timeout_seconds", 180)),
        min_interval_seconds=float(b.get("min_interval_seconds", 1)),
        batch_size=int(b.get("batch_size", 10)),
        no_resource_retries=int(b.get("no_resource_retries", 1)),
        no_resource_retry_delay=float(b.get("no_resource_retry_delay", 60)),
        retry_on_network_error=bool(b.get("retry_on_network_error", False)),
        no_result_retries=int(b.get("no_result_retries", 1)),
        no_result_retry_delay=float(b.get("no_result_retry_delay", 30)),
    )


_PURGED = {"date": None}


def retention_days(cfg) -> int:
    v = (cfg.get("database") or {}).get("retention_days")
    return 60 if v is None or v == "" else int(v)


def purge_old(cfg, store: Storage, today: dt.date) -> None:
    """删除超过 database.retention_days 天的数据（默认 60 天≈两个月），每天最多执行一次。"""
    keep = retention_days(cfg)
    if keep <= 0 or _PURGED["date"] == today:
        return
    if _db_try(cfg, "清理过期数据", store.purge, cfg["spreadsheet"]["sheets"], keep, today) is not None:
        _PURGED["date"] = today


# ======================= 一轮检测 =======================
class FileLock:
    def __init__(self, path: str):
        self.path = path
        self.f = None

    def __enter__(self):
        import fcntl
        self.f = open(self.path, "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise RuntimeError(f"另一个检测进程正在运行（锁文件 {self.path}），本次跳过")
        return self

    def __exit__(self, *a):
        import fcntl
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


STAGE = {"name": ""}
CURRENT_RUN: Dict[str, Any] = {"store": None, "id": None, "client": None}


def _stage(name: str) -> None:
    STAGE["name"] = name


# ======================= MySQL 留存 =======================
def db_enabled(cfg) -> bool:
    d = cfg.get("database") or {}
    return bool(d.get("enabled", False))


def make_storage(cfg) -> Optional[Storage]:
    return Storage(cfg["database"]) if db_enabled(cfg) else None


_WALLED = re.compile(r"被墙\s*[:：]\s*被墙")
_POLLUTED = re.compile(r"污染\s*[:：]\s*被污染")


def db_records(cfg, sd: SheetData, res: Dict[str, Dict[str, CheckResult]], now: dt.datetime,
               results_text: Dict[int, str], run_id: Optional[int]) -> List[Dict[str, Any]]:
    """把本轮一个工作表的结果转成数据库行：实测的行 source=checked；上次已异常未复测的行 source=carried。"""
    checks = cfg["boce"]["checks"]
    out = []
    base = {"run_id": run_id, "check_time": now.replace(tzinfo=None, microsecond=0), "check_date": now.date()}
    for r in sd.rows:
        if not r.host:
            continue
        rec = dict(base, sheet_row=r.row, domain=r.host, raw_value=r.raw[:512],
                   extras=r.extras or None)
        if r.active:
            w = res.get(WALL, {}).get(r.host) if WALL in checks else None
            p = res.get(POLLUTE, {}).get(r.host) if POLLUTE in checks else None
            walled = bool(w and w.code == 1)
            suspected = bool(w and w.code == 2)
            polluted = bool(p and p.is_bad(POLLUTE))
            failed = any(x is not None and (x.failed or (k == WALL and x.code == 3))
                         for k, x in ((WALL, w), (POLLUTE, p)))
            if w is None and p is None:
                failed = True
            rec.update(wall_code=w.code if w else None, wall_text=w.text(WALL) if w else None,
                       pollute_code=p.code if p else None, pollute_text=p.text(POLLUTE) if p else None,
                       source="checked", result_text=results_text.get(r.row))
        elif r.skipped:
            prev = r.prev
            suspected = "疑似被墙" in prev
            walled = bool(_WALLED.search(prev))
            polluted = bool(_POLLUTED.search(prev)) or "被污染" in prev
            if not (walled or suspected or polluted):
                walled = True  # 命中了自定义 skip 关键字但看不出具体类型，按被墙计
            failed = False
            rec.update(wall_code=1 if walled else (2 if suspected else None),
                       wall_text="被墙" if walled else ("疑似被墙" if suspected else None),
                       pollute_code=1 if polluted else None, pollute_text="被污染" if polluted else None,
                       source="carried", result_text=prev[:255])
        else:
            continue
        rec.update(is_walled=int(walled), is_suspected=int(suspected), is_polluted=int(polluted),
                   is_abnormal=int(walled or suspected or polluted),
                   is_failed=int(failed and not (walled or suspected or polluted)))
        out.append(rec)
    return out


def _db_try(cfg, what: str, fn, *a, **kw):
    """数据库出错不影响检测、回写和通知：记日志 + 发异常通知后继续。"""
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        log.exception("MySQL %s失败", what)
        notify_error(cfg, f"{type(e).__name__}: {e}", f"MySQL {what}")
        return None


# ======================= 一轮检测 =======================
def run_once(cfg, dry_run: bool = False, write: bool = True, notify: bool = True,
             lark: Optional[LarkAPI] = None, client: Optional[BoceClient] = None,
             sheet_names: Optional[List[str]] = None, store: Optional[Storage] = None,
             notify_now: bool = False) -> str:
    _stage("读取 Lark 表格")
    now = dt.datetime.now(tz(cfg))
    lark = lark or make_lark(cfg)
    sp = cfg["spreadsheet"]
    sk = cfg.get("skip_known_bad") or {}
    kws = [str(k) for k in (sk.get("keywords") or DEFAULT_SKIP_KEYWORDS)] if sk.get("enabled", True) else None
    confs = select_sheets(cfg, sheet_names)
    state = load_sheet_state(cfg)
    cache: Dict[str, List[Dict[str, Any]]] = {}
    sheets: List[SheetData] = []
    missing: List[str] = []
    for s in confs:
        token = sheet_token(cfg, s)
        try:
            sh = locate_sheet(lark, token, s, state, cache)
        except SheetNotFound as e:          # 找不到的工作表跳过，不影响同一轮的其它工作表
            log.error("%s", e)
            missing.append(str(e))
            continue
        sheets.append(read_sheet(lark, token, s, int(sp.get("header_rows", 1)),
                                 int(sp.get("max_rows", 5000)), kws, sh))
    check_new_sheets(cfg, lark, state, cache)
    if dry_run:
        for msg in SHEET_NOTICES:
            print("【工作表变化】" + msg)
        SHEET_NOTICES.clear()
    else:
        save_sheet_state(cfg, state)
    if not sheets:
        log.error("本轮没有可检测的工作表，跳过：%s", "；".join(missing))
        return ""

    hosts: List[str] = []
    for sd in sheets:
        for r in sd.rows:
            if r.active and r.host not in hosts:
                hosts.append(r.host)
    b = cfg["boce"]
    checks = b["checks"]
    cost = len(hosts) * len(checks) * int(b.get("points_per_domain", 10))
    log.info("本轮工作表 %s，去重后域名 %d 个，检测项 %s，预计消耗约 %d 波点",
             [sd.name for sd in sheets], len(hosts), checks, cost)

    if dry_run:
        for sd in sheets:
            print(f"\n== {sd.name} (sheet_id={sd.sheet_id}) 域名 {sd.conf['domain_column']} 列，"
                  f"结果写入 {sd.conf['result_column']} 列 ==")
            for r in sd.rows:
                extra = "  " + " | ".join(f"{t}: {v}" for t, v in r.extras) if r.extras else ""
                tag = r.host or '【非法域名，跳过】'
                if r.skipped:
                    tag += f"  【上次已异常，不检测：{r.prev}】"
                print(f"  第{r.row}行  {r.raw}  ->  {tag}{extra}")
        print(f"\n去重后共 {len(hosts)} 个域名，检测 {checks}，预计消耗约 {cost} 波点")
        return ""

    store = store if store is not None else make_storage(cfg)
    run_id = None
    if store is not None:
        _stage("MySQL 记录检测批次")
        run_id = _db_try(cfg, "记录检测批次", store.start_run, now, [sd.name for sd in sheets], len(hosts),
                         sum(1 for sd in sheets for r in sd.rows if r.skipped), cost)
        CURRENT_RUN.update(store=store, id=run_id)

    _stage("检测前安全检查（域名数上限）")
    limit = int(b.get("max_domains_per_run", 1000))
    if len(hosts) > limit:
        raise BoceFatal(f"本轮域名 {len(hosts)} 个，超过 max_domains_per_run={limit}，为防止误扣费已取消检测")
    if not hosts:
        log.info("没有需要检测的域名")

    _stage("查询 boce 波点余额")
    client = client or make_boce(cfg)
    CURRENT_RUN["client"] = client
    if hosts and b.get("check_balance", True):
        bal = client.balance()
        point = int(float(bal.get("point") or 0))
        log.info("boce 余额：%s 元，%s 波点", bal.get("balance"), point)
        if point < cost:
            raise BoceFatal(f"波点不足：剩余 {point}，本轮预计需要 {cost}，已取消检测，请充值")

    res: Dict[str, Dict[str, CheckResult]] = {}
    for kind in checks:
        if not hosts:
            break
        _stage(f"boce {boce.KIND_NAME[kind]}")
        log.info("开始%s，共 %d 个域名", boce.KIND_NAME[kind], len(hosts))
        res[kind] = client.check(kind, hosts, progress=lambda d, t, k=kind: log.info(
            "%s进度 %d/%d", boce.KIND_NAME[k], d, t))

    stamp = f"{now:%Y-%m-%d %H:%M}"
    texts: Dict[str, Dict[int, str]] = {}
    for sd in sheets:
        texts[sd.name] = {}
        for r in sd.rows:
            if not r.active:
                continue
            w = res.get(WALL, {}).get(r.host, NOT_RUN) if WALL in checks else NOT_RUN
            p = res.get(POLLUTE, {}).get(r.host, NOT_RUN) if POLLUTE in checks else NOT_RUN
            texts[sd.name][r.row] = cfg["result_template"].format(
                wall=w.text(WALL) if WALL in checks else "未检测",
                pollute=p.text(POLLUTE) if POLLUTE in checks else "未检测",
                time=stamp)

    _stage("回写检测结果到表格")
    if write and cfg.get("write_back", True):
        for sd in sheets:
            cells = [(f"{sd.conf['result_column']}{row}", text) for row, text in texts[sd.name].items()]
            if cells:
                lark.write_cells(sd.token or sp["token"], sd.sheet_id, cells)
                log.info("[%s] 已回写 %d 个单元格到 %s 列", sd.name, len(cells), sd.conf["result_column"])

    if store is not None:
        _stage("写入 MySQL")
        for sd in sheets:
            recs = db_records(cfg, sd, res, now, texts[sd.name], run_id)
            n = _db_try(cfg, f"写入[{sd.name}]", store.insert_rows, sd.conf, sd.token, recs, sd.sheet_id, sd.title,
                         [str(x.get("title") or "") for x in cache.get(sd.token, [])])
            if n is not None:
                log.info("[%s] 已写入 MySQL %d 行", sd.name, n)

        SHEET_NOTICES.extend(getattr(store, "notices", None) or [])
        if getattr(store, "notices", None):
            store.notices.clear()
        purge_old(cfg, store, now.date())

    _stage("发送结果通知")
    # 按通知群分组：工作表单独配置了 notify 的发到自己的群，其余的合在一条发到全局结果群
    groups: Dict[Any, Tuple[Dict[str, Any], List[SheetData]]] = {}
    for sd in sheets:
        t = sheet_target(cfg, sd.conf)
        groups.setdefault(_target_key(t), (t, []))[1].append(sd)
    texts_out = []
    notify_errors: List[str] = []
    for target, group in groups.values():
        title, lines, text = build_notification(cfg, group, res, now, target.get("title") or "")
        texts_out.append(text)
        log.info("通知内容（%s -> %s）：\n%s\n%s", ",".join(sd.name for sd in group), _target_desc(target), title, text)
        if notify and cfg["notify"].get("send_results", True):
            if notify_times(cfg) and not notify_now:
                queue_notify(cfg, title, lines, target)
            else:
                try:
                    send_notify(cfg, lark, title, lines, target)
                    log.info("结果通知已发送：%s", ",".join(sd.name for sd in group))
                except Exception as e:  # noqa: BLE001  一个群失败不影响其它群，本轮结束后再报错
                    notify_errors.append(f"{','.join(sd.name for sd in group)}: {e}")
    if not (notify and cfg["notify"].get("send_results", True)):
        log.info("结果通知未发送（--no-notify 或 notify.send_results=false），内容见上方日志")
    text = "\n\n".join(texts_out)
    if store is not None and run_id:
        _db_try(cfg, "更新检测批次", store.finish_run, run_id, "ok", client.calls,
                finished=dt.datetime.now(tz(cfg)))
    CURRENT_RUN.update(store=None, id=None, client=None)
    log.info("本轮完成，boce 请求 %d 次", client.calls)
    if notify_errors:
        _stage("发送结果通知")
        raise LarkError("检测已完成，但结果通知发送失败：" + "；".join(notify_errors))
    return text


def _mark_run_failed(msg: str) -> None:
    store, run_id, client = CURRENT_RUN.get("store"), CURRENT_RUN.get("id"), CURRENT_RUN.get("client")
    CURRENT_RUN.update(store=None, id=None, client=None)
    if store is not None and run_id:
        try:
            store.finish_run(run_id, "error", getattr(client, "calls", 0), msg[:2000])
        except Exception:  # noqa: BLE001
            log.exception("更新检测批次状态失败")


def _send_sheet_notices(cfg, send: bool) -> None:
    msgs = list(SHEET_NOTICES)
    SHEET_NOTICES.clear()
    if msgs and send:
        notify_error(cfg, "\n".join(msgs), "工作表变化")


def safe_run(cfg, error_notify: bool = True, **kw) -> None:
    """error_notify=False 时出错也不发异常通知（--silent）；--no-notify 只关闭结果通知，异常照发。"""
    send_err = error_notify and not kw.get("dry_run")
    try:
        with FileLock(resolve_path(cfg.get("lock_file") or "wall_inspection.lock")):
            try:
                run_once(cfg, **kw)
            finally:
                _send_sheet_notices(cfg, send_err)
    except RuntimeError as e:  # 含 BoceFatal / LarkError / 锁冲突
        log.error("%s", e)
        _mark_run_failed(str(e))
        if send_err:
            notify_error(cfg, str(e), STAGE["name"])
    except Exception as e:  # noqa: BLE001
        log.exception("检测出错")
        _mark_run_failed(f"{type(e).__name__}: {e}")
        if send_err:
            notify_error(cfg, f"{type(e).__name__}: {e}", STAGE["name"])


# ======================= 周报 =======================
def report_sheets(cfg) -> List[Dict[str, Any]]:
    names = cfg["report"].get("sheets") or []
    return select_sheets(cfg, names) if names else select_sheets(cfg)


def run_report(cfg, start: Optional[dt.date] = None, send_mail: bool = True,
               store: Optional[Storage] = None, mail_fn=None) -> str:
    """生成周报 PDF（可选发送邮件），返回 PDF 路径。"""
    import mailer
    import report as rpt
    rc = cfg["report"]
    now = dt.datetime.now(tz(cfg))
    begin, end = rpt.period_for(now.date(), int(rc.get("days") or 7), start)
    store = store if store is not None else Storage(cfg["database"])
    title = rc.get("title") or "域名被墙/污染检测周报"
    sums = []
    for s in report_sheets(cfg):
        try:
            rows = store.fetch_rows(s, begin, end)
            before = store.abnormal_before(s, begin)
            sums.append(rpt.summarize(s["name"], rows, before, begin, end))
        except Exception as e:  # noqa: BLE001
            log.exception("[%s] 读取周报数据失败", s["name"])
            sums.append(rpt.SheetSummary(s["name"], [], error=f"{type(e).__name__}: {e}"))
    out_dir = resolve_path(rc.get("output_dir") or "reports")
    fname = f"{rc.get('file_prefix') or '检测周报'}_{begin:%Y%m%d}-{end:%Y%m%d}.pdf"
    path = os.path.join(out_dir, fname)
    rpt.build_pdf(path, title, begin, end, sums, now, rc.get("font_path") or "",
                  int(rc.get("max_domain_list") or 300))
    log.info("周报已生成：%s", path)

    mcfg = cfg.get("mail") or {}
    status, err, to = "ok", "", ""
    if send_mail and rc.get("send_mail", True):
        if not mailer.configured(mcfg):
            status, err = "mail_failed", "mail 未配置（SMTP_HOST / SMTP_USERNAME / MAIL_RECIPIENTS）"
            log.warning("周报未发送邮件：%s", err)
        else:
            subject = (mcfg.get("MAIL_SUBJECT") or title) + f" {begin:%Y-%m-%d}~{end:%Y-%m-%d}"
            body = rpt.text_summary(title, begin, end, sums)
            try:
                to = ", ".join((mail_fn or mailer.send_mail)(mcfg, subject, body, [path]))
            except Exception as e:  # noqa: BLE001
                log.exception("周报邮件发送失败")
                status, err = "mail_failed", f"{type(e).__name__}: {e}"
                notify_error(cfg, err, "发送周报邮件")
    try:
        store.record_report(begin, end, path, to, status, err)
    except Exception:  # noqa: BLE001
        log.exception("记录周报生成结果失败")
    purge_old(cfg, store, now.date())
    return path


def safe_report(cfg, **kw) -> None:
    try:
        run_report(cfg, **kw)
    except Exception as e:  # noqa: BLE001
        log.exception("生成周报出错")
        notify_error(cfg, f"{type(e).__name__}: {e}", "生成周报")


# ======================= 调度 =======================
def sheet_schedule(cfg, sconf: Dict[str, Any]) -> Dict[str, Any]:
    """工作表自己的 schedule 覆盖全局 schedule 中写到的项，没写的项沿用全局。"""
    sched = dict(cfg["schedule"])
    own = sconf.get("schedule") or {}
    if own:
        # 单独配置了 times 时不再继承全局的 interval_minutes，反之亦然，避免两种方式混用
        if "times" in own and "interval_minutes" not in own:
            sched["interval_minutes"] = 0
        sched.update(own)
    return sched


def next_run(cfg, now: dt.datetime, sched: Optional[Dict[str, Any]] = None) -> dt.datetime:
    s = sched if sched is not None else cfg["schedule"]
    iv = int(s.get("interval_minutes") or 0)
    if iv > 0:
        return now + dt.timedelta(minutes=iv)
    times = sorted(dt.datetime.strptime(str(t), "%H:%M").time() for t in (s.get("times") or ["09:00"]))
    weekdays = set(int(x) for x in (s.get("weekdays") or range(1, 8)))
    for add in range(0, 8):
        day = (now + dt.timedelta(days=add)).date()
        if day.isoweekday() not in weekdays:
            continue
        for t in times:
            cand = dt.datetime.combine(day, t, tzinfo=now.tzinfo)
            if cand > now:
                return cand
    raise SystemExit("schedule 配置无法得到下次运行时间，请检查 times / weekdays")


def report_enabled(cfg) -> bool:
    return bool(cfg["report"].get("enabled", False)) and db_enabled(cfg)


def next_report(cfg, now: dt.datetime) -> dt.datetime:
    rc = cfg["report"]
    return next_run(cfg, now, {"times": [rc.get("time") or "09:00"], "weekdays": [int(rc.get("weekday") or 1)]})


def initial_jobs(cfg, now: dt.datetime) -> Dict[str, dt.datetime]:
    jobs = {"sheet:" + s["name"]: next_run(cfg, now, sheet_schedule(cfg, s)) for s in select_sheets(cfg)}
    if report_enabled(cfg):
        jobs["report"] = next_report(cfg, now)
    if notify_times(cfg):
        jobs["notify"] = next_notify(cfg, now)
    r = next_retry(cfg, now)
    if r:
        jobs["retry"] = r
    return jobs


def next_retry(cfg, now: dt.datetime) -> Optional[dt.datetime]:
    """暂存里有发送失败待补发的通知时，retry_pending_minutes 分钟后补发；没有则不安排。"""
    mins = retry_minutes(cfg)
    if mins <= 0:
        return None
    try:
        pending = [x for x in _load_pending(cfg) if _needs_retry(x)]
    except Exception:  # noqa: BLE001
        log.exception("读取暂存通知失败")
        return None
    return now + dt.timedelta(minutes=mins) if pending else None


def next_notify(cfg, now: dt.datetime) -> dt.datetime:
    return next_run(cfg, now, {"times": notify_times(cfg), "weekdays": cfg["notify"].get("send_weekdays")})


def show_schedule(cfg) -> None:
    now = dt.datetime.now(tz(cfg))
    for s in cfg["spreadsheet"]["sheets"]:
        if not s.get("enabled", True):
            print(f"{s['name']}: 已停用 (enabled: false)")
            continue
        sc = sheet_schedule(cfg, s)
        how = (f"每 {sc['interval_minutes']} 分钟" if int(sc.get("interval_minutes") or 0) > 0
               else f"每周 {sc.get('weekdays') or '1-7'} 的 {sc.get('times') or ['09:00']}")
        src = "单独配置" if s.get("schedule") else "全局 schedule"
        print(f"{s['name']}: {how}（{src}），下次 {next_run(cfg, now, sc):%Y-%m-%d %H:%M}")
    if report_enabled(cfg):
        print(f"周报: 每周{cfg['report'].get('weekday', 1)} {cfg['report'].get('time', '09:00')}，"
              f"下次 {next_report(cfg, now):%Y-%m-%d %H:%M}")
    else:
        print("周报: 未启用（需要 report.enabled 和 database.enabled 都为 true）")
    for t in all_result_targets(cfg):
        print(f"结果通知群 [{_target_desc(t)}]: {'、'.join(t['sheets'])}")
    if notify_times(cfg):
        print(f"结果通知: 检测完暂存，每天 {notify_times(cfg)} 统一发送，下次 {next_notify(cfg, now):%Y-%m-%d %H:%M}"
              f"（当前待发 {len(_load_pending(cfg))} 条）")
    else:
        print("结果通知: 每轮检测完立即发送")
    print(f"发送节奏: 同一个群至少间隔 {send_interval(cfg):g} 秒；限流/Lark 内部错误/网络错误时等待 "
          f"{'、'.join(f'{d:g}' for d in retry_delays(cfg)) or '（不重试）'} 秒重试")
    retry = [x for x in _load_pending(cfg) if _needs_retry(x)]
    if retry:
        r = next_retry(cfg, now)
        print(f"待补发（之前发送失败）{len(retry)} 条，"
              + (f"下次补发 {r:%Y-%m-%d %H:%M}" if r else "retry_pending_minutes=0，不自动补发，可手动 --send-pending"))
        for x in retry:
            print(f"  - {x['title']}  已发 {len(x.get('done') or [])} 个群  上次错误：{x.get('last_error', '（旧版本遗留）')}")


def list_sheets_cmd(cfg) -> None:
    lark = make_lark(cfg)
    state = load_sheet_state(cfg)
    cache: Dict[str, List[Dict[str, Any]]] = {}
    store = None
    if db_enabled(cfg):
        try:
            store = Storage(cfg["database"])
            store.conn()
        except Exception as e:  # noqa: BLE001
            print(f"（连不上 MySQL，不显示数据表：{e}）")
            store = None
    used = {}
    for s in cfg["spreadsheet"]["sheets"]:
        token = sheet_token(cfg, s)
        try:
            sh = locate_sheet(lark, token, s, state, cache)
            used[(token, str(sh["sheet_id"]))] = s
        except SheetNotFound as e:
            print(f"[config] {s['name']}: {e}")
    SHEET_NOTICES.clear()
    for token in dict.fromkeys(sheet_token(cfg, s) for s in cfg["spreadsheet"]["sheets"]):
        print(f"\n表格 {token}：")
        for sh in _lark_sheets(lark, token, cache):
            sid = str(sh.get("sheet_id"))
            s = used.get((token, sid))
            line = f"  {sh.get('title')}  (sheet_id={sid})"
            if s is None:
                line += "  -> 未配置检测"
            else:
                line += f"  -> config: {s['name']}" + ("（已停用）" if not s.get("enabled", True) else "")
                if store is not None:
                    try:
                        r = store._query("SELECT table_name FROM `sheet_bindings` "
                                         "WHERE spreadsheet_token=%s AND sheet_id=%s", (token, sid))
                        line += f"  数据表: {r[0]['table_name'] if r else '（首次检测时绑定）'}"
                    except Exception:  # noqa: BLE001
                        pass
            print(line)


def sync_tables(cfg, lark: Optional[LarkAPI] = None, store: Optional[Storage] = None) -> List[str]:
    """按 Lark 当前的工作表，把 MySQL 里的数据表对应好（绑定 ID、改名、认领/合并旧表、新建空表）。
    只读 Lark 表格、只写本服务自己的库，不调用 boce、不扣波点。返回每个工作表的结果说明。"""
    lark = lark or make_lark(cfg)
    store = store if store is not None else Storage(cfg["database"])
    sp = cfg["spreadsheet"]
    state = load_sheet_state(cfg)
    cache: Dict[str, List[Dict[str, Any]]] = {}
    out: List[str] = []
    for s in select_sheets(cfg):
        token = sheet_token(cfg, s)
        try:
            sh = locate_sheet(lark, token, s, state, cache)
            sd = read_sheet(lark, token, s, int(sp.get("header_rows", 1)), int(sp.get("max_rows", 5000)), None, sh)
            table = store.ensure_sheet_table(s, token, sd.sheet_id, sd.title, {r.host for r in sd.rows if r.host},
                                             [str(x.get("title") or "") for x in cache.get(token, [])])
            out.append(f"{s['name']}（Lark: {sd.title}，ID {sd.sheet_id}）-> {store.db}.{table}")
        except SheetNotFound as e:
            out.append(f"{s['name']}: {e}")
    check_new_sheets(cfg, lark, state, cache)
    save_sheet_state(cfg, state)
    SHEET_NOTICES.extend(store.notices)
    store.notices.clear()
    return out


def safe_sync(cfg, send: bool = True) -> None:
    """服务启动时对应一次数据表；Lark 或 MySQL 暂时不可用只记日志，不影响启动，检测写库时会再补做。"""
    if not db_enabled(cfg):
        return
    try:
        for line in sync_tables(cfg):
            log.info("数据表对应：%s", line)
    except Exception:  # noqa: BLE001
        log.exception("启动时对应数据表失败（不影响服务运行，检测写库时会再处理）")
    finally:
        _send_sheet_notices(cfg, send)


def serve(cfg) -> None:
    z = tz(cfg)
    safe_sync(cfg)
    if cfg["schedule"].get("run_on_start"):
        safe_run(cfg)
    jobs = initial_jobs(cfg, dt.datetime.now(z))
    while True:
        due_at = min(jobs.values())
        log.info("下次任务：%s", "；".join(f"{k.replace('sheet:', '')} {v:%m-%d %H:%M}"
                                         for k, v in sorted(jobs.items(), key=lambda x: x[1])))
        while True:
            left = (due_at - dt.datetime.now(z)).total_seconds()
            if left <= 0:
                break
            time.sleep(min(left, 60))
        now = dt.datetime.now(z)
        due = [k for k, v in jobs.items() if v <= now]
        names = [k[6:] for k in due if k.startswith("sheet:")]
        if names:
            # 同一时刻到点的工作表合并为一轮（共用余额检查、去重和一条通知）
            safe_run(cfg, sheet_names=names)
        if "report" in due:
            safe_report(cfg)
        if "notify" in due:
            safe_flush(cfg)
        elif "retry" in due:
            safe_flush(cfg, retry_only=True)
        after = dt.datetime.now(z)
        for k in due:
            if k == "report":
                jobs[k] = next_report(cfg, after)
            elif k == "notify":
                jobs[k] = next_notify(cfg, after)
            elif k == "retry":
                continue
            else:
                s = select_sheets(cfg, [k[6:]])[0]
                jobs[k] = next_run(cfg, after, sheet_schedule(cfg, s))
        if "retry" in due or "retry" not in jobs:
            # 发送失败待补发的通知：每 retry_pending_minutes 分钟补发一次，全部发完就不再安排
            r = next_retry(cfg, after)
            if r:
                jobs["retry"] = r
            else:
                jobs.pop("retry", None)


# ======================= 入口 =======================
def main() -> None:
    ap = argparse.ArgumentParser(description="Lark 表格域名 被墙/污染 检测")
    ap.add_argument("-c", "--config", default=os.path.join(BASE_DIR, "config.yaml"))
    ap.add_argument("--once", action="store_true", help="立即检测一轮后退出")
    ap.add_argument("--sheet", action="append", help="只处理指定工作表，可重复（配合 --once / --dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="只读表格，不调用 boce、不回写、不通知")
    ap.add_argument("--no-write", action="store_true", help="不回写表格")
    ap.add_argument("--no-notify", action="store_true", help="不发送结果通知（出错时仍发异常通知）")
    ap.add_argument("--silent", action="store_true", help="结果通知和异常通知都不发")
    ap.add_argument("--balance", action="store_true", help="查询 boce 波点余额")
    ap.add_argument("--list-chats", action="store_true", help="列出机器人所在的群")
    ap.add_argument("--test-notify", "--test-error-notify", dest="test_notify", action="store_true",
                    help="向异常通知群发送一条测试消息（不会发到结果通知群）")
    ap.add_argument("--test-result-notify", action="store_true",
                    help="向结果通知群发送一条测试消息（仅在需要验证结果群时使用）")
    ap.add_argument("--list-sheets", action="store_true",
                    help="列出表格里所有工作表的名称和 ID，以及对应 config 的哪一项（不扣波点、不发消息）")
    ap.add_argument("--show-schedule", action="store_true", help="显示每个工作表和周报的下次运行时间")
    ap.add_argument("--init-db", "--sync-tables", dest="init_db", action="store_true",
                    help="按 Lark 当前工作表对应 MySQL 数据表（建库建表、改名、认领/合并旧表），只读 Lark，不扣波点")
    ap.add_argument("--report", action="store_true", help="立即生成周报 PDF")
    ap.add_argument("--report-start", help="周报开始日期 YYYY-MM-DD，默认为今天往前 report.days 天")
    ap.add_argument("--no-mail", action="store_true", help="生成周报但不发邮件")
    ap.add_argument("--test-mail", action="store_true", help="发送一封测试邮件")
    ap.add_argument("--queue-notify", action="store_true",
                    help="配合 --once：结果通知也按 notify.send_times 暂存（默认手动 --once 立即发送）")
    ap.add_argument("--send-pending", action="store_true", help="立即发送暂存的结果通知")
    a = ap.parse_args()

    cfg = load_config(a.config)
    setup_logging(cfg)

    if a.balance:
        print(make_boce(cfg).balance())
        return
    if a.list_chats:
        for c in make_lark(cfg).list_my_chats():
            print(c.get("chat_id"), c.get("name"))
        return
    if a.show_schedule:
        show_schedule(cfg)
        return
    if a.init_db:
        st = Storage(cfg["database"])
        st.conn()
        for line in sync_tables(cfg, store=st):
            print(line)
        for msg in SHEET_NOTICES:
            print("【变化】" + msg)
        _send_sheet_notices(cfg, False)
        print(f"库 {st.db} 已就绪（含 sheet_bindings / sheet_tables / check_runs / weekly_reports）")
        return
    if a.test_mail:
        import mailer
        to = mailer.send_mail(cfg.get("mail") or {}, "被墙/污染检测 测试邮件", "邮件配置正常 ✅（这是测试邮件）")
        print("测试邮件已发送：" + ", ".join(to))
        return
    if a.list_sheets:
        list_sheets_cmd(cfg)
        return
    if a.send_pending:
        r = flush_pending(cfg)
        print(f"已发送 {r.sent} 条暂存的结果通知，仍待补发 {r.still} 条，超时放弃 {len(r.expired)} 条")
        for f in r.failed:
            print("发送失败：" + f)
        return
    if a.report:
        start = dt.datetime.strptime(a.report_start, "%Y-%m-%d").date() if a.report_start else None
        print(run_report(cfg, start=start, send_mail=not a.no_mail))
        return
    if a.test_result_notify:
        for t in all_result_targets(cfg):
            names = "、".join(t["sheets"])
            _send_to(cfg, None, t, "被墙/污染检测 测试通知",
                     [[{"tag": "text", "text": f"结果通知群配置正常 ✅ 本群接收：{names}"}]])
            print(f"结果通知群（{names}）：已发送")
        return
    if a.test_notify:
        target, where = error_target(cfg)
        if not target:
            print("未配置异常通知群 notify.error（webhook_url 或 chat_id），未发送")
            return
        _send_to(cfg, None, target, "被墙/污染检测 异常群测试",
                 [[{"tag": "text", "text": "异常通知群配置正常 ✅（这是测试消息，不是真实异常）"}]])
        print(f"已发送到{where}")
        return
    if a.dry_run or a.once:
        safe_run(cfg, error_notify=not a.silent, dry_run=a.dry_run, write=not a.no_write,
                 notify=not (a.no_notify or a.silent), sheet_names=a.sheet, notify_now=not a.queue_notify)
        return
    log.info("服务启动，配置文件 %s", a.config)
    serve(cfg)


if __name__ == "__main__":
    main()
