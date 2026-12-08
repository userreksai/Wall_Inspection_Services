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
"""
from __future__ import annotations

import argparse
import datetime as dt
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

log = logging.getLogger("main")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ======================= 配置 =======================
def load_config(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    for k in ("boce", "lark", "spreadsheet", "schedule", "notify"):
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
    for s in sp["sheets"]:
        if not s.get("name") or not s.get("result_column"):
            raise SystemExit(f"spreadsheet.sheets 每项必须有 name 和 result_column: {s}")
        s.setdefault("domain_column", "A")
        s["notify_columns"] = list(s.get("notify_columns") or [])
        for c in [s["domain_column"], s["result_column"], *s["notify_columns"]]:
            col_index(str(c))  # 校验列名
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

    @property
    def name(self) -> str:
        return self.conf["name"]


def read_sheet(lark: LarkAPI, token: str, sconf: Dict[str, Any], header_rows: int,
               max_rows: int, skip_keywords: Optional[List[str]] = None) -> SheetData:
    sh = lark.find_sheet(token, sconf["name"])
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
    return SheetData(sconf, sh["sheet_id"], rows)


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
                       now: dt.datetime) -> Tuple[str, List[List[Dict[str, Any]]], str]:
    ncfg = cfg["notify"]
    empty = ncfg.get("empty_text", "空")
    checks = cfg["boce"]["checks"]
    title = f"{ncfg.get('title') or '被墙/污染检测结果'} {now:%Y-%m-%d %H:%M}"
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


def _configured(target: Dict[str, Any]) -> bool:
    url = target.get("webhook_url") or ""
    return bool((url and "xxxxxxxx" not in url) or target.get("chat_id"))


def _send_to(cfg, lark: Optional[LarkAPI], target: Dict[str, Any], title: str,
             lines: List[List[Dict[str, Any]]]) -> bool:
    sent = False
    url = target.get("webhook_url") or ""
    if url and "xxxxxxxx" not in url:
        send_webhook(url, title, lines, target.get("webhook_secret") or "")
        sent = True
    if target.get("chat_id"):
        (lark or make_lark(cfg)).send_post(target["chat_id"], title, lines)
        sent = True
    return sent


def send_notify(cfg, lark: Optional[LarkAPI], title: str, lines: List[List[Dict[str, Any]]]) -> None:
    """检测结果 -> 结果通知群（notify.webhook_url / notify.chat_id）"""
    if not _send_to(cfg, lark, cfg["notify"], title, lines):
        log.warning("notify.webhook_url 和 notify.chat_id 都没配置，未发送通知")


def error_target(cfg) -> Tuple[Optional[Dict[str, Any]], str]:
    """异常通知发到哪里：优先 notify.error；没配置时按 fallback_to_main 决定是否发到结果通知群。"""
    err = cfg["notify"].get("error") or {}
    if _configured(err):
        return err, "异常通知群"
    if err.get("fallback_to_main", True) and _configured(cfg["notify"]):
        return cfg["notify"], "结果通知群"
    return None, ""


def notify_error(cfg, msg: str, stage: str = "") -> None:
    target, where = error_target(cfg)
    if not target:
        log.warning("未配置异常通知群，异常未推送：%s", msg)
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
        min_interval_seconds=float(b.get("min_interval_seconds", 15)),
        batch_size=int(b.get("batch_size", 10)),
        no_resource_retries=int(b.get("no_resource_retries", 1)),
        no_resource_retry_delay=float(b.get("no_resource_retry_delay", 60)),
        retry_on_network_error=bool(b.get("retry_on_network_error", False)),
    )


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


def _stage(name: str) -> None:
    STAGE["name"] = name


def run_once(cfg, dry_run: bool = False, write: bool = True, notify: bool = True,
             lark: Optional[LarkAPI] = None, client: Optional[BoceClient] = None) -> str:
    _stage("读取 Lark 表格")
    now = dt.datetime.now(tz(cfg))
    lark = lark or make_lark(cfg)
    sp = cfg["spreadsheet"]
    sk = cfg.get("skip_known_bad") or {}
    kws = [str(k) for k in (sk.get("keywords") or DEFAULT_SKIP_KEYWORDS)] if sk.get("enabled", True) else None
    sheets = [read_sheet(lark, sp["token"], s, int(sp.get("header_rows", 1)), int(sp.get("max_rows", 5000)), kws)
              for s in sp["sheets"]]

    hosts: List[str] = []
    for sd in sheets:
        for r in sd.rows:
            if r.active and r.host not in hosts:
                hosts.append(r.host)
    b = cfg["boce"]
    checks = b["checks"]
    cost = len(hosts) * len(checks) * int(b.get("points_per_domain", 10))
    log.info("本轮去重后域名 %d 个，检测项 %s，预计消耗约 %d 波点", len(hosts), checks, cost)

    if dry_run:
        for sd in sheets:
            print(f"\n== {sd.name} (sheet_id={sd.sheet_id}) 结果写入 {sd.conf['result_column']} 列 ==")
            for r in sd.rows:
                extra = "  " + " | ".join(f"{t}: {v}" for t, v in r.extras) if r.extras else ""
                tag = r.host or '【非法域名，跳过】'
                if r.skipped:
                    tag += f"  【上次已异常，不检测：{r.prev}】"
                print(f"  第{r.row}行  {r.raw}  ->  {tag}{extra}")
        print(f"\n去重后共 {len(hosts)} 个域名，检测 {checks}，预计消耗约 {cost} 波点")
        return ""

    _stage("检测前安全检查（域名数上限）")
    limit = int(b.get("max_domains_per_run", 1000))
    if len(hosts) > limit:
        raise BoceFatal(f"本轮域名 {len(hosts)} 个，超过 max_domains_per_run={limit}，为防止误扣费已取消检测")
    if not hosts:
        log.info("没有需要检测的域名")

    _stage("查询 boce 波点余额")
    client = client or make_boce(cfg)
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
    _stage("回写检测结果到表格")
    if write and cfg.get("write_back", True):
        for sd in sheets:
            cells = []
            for r in sd.rows:
                if not r.active:
                    continue
                w = res.get(WALL, {}).get(r.host, NOT_RUN) if WALL in checks else NOT_RUN
                p = res.get(POLLUTE, {}).get(r.host, NOT_RUN) if POLLUTE in checks else NOT_RUN
                text = cfg["result_template"].format(
                    wall=w.text(WALL) if WALL in checks else "未检测",
                    pollute=p.text(POLLUTE) if POLLUTE in checks else "未检测",
                    time=stamp)
                cells.append((f"{sd.conf['result_column']}{r.row}", text))
            if cells:
                lark.write_cells(sp["token"], sd.sheet_id, cells)
                log.info("[%s] 已回写 %d 个单元格到 %s 列", sd.name, len(cells), sd.conf["result_column"])

    _stage("发送结果通知")
    title, lines, text = build_notification(cfg, sheets, res, now)
    log.info("通知内容：\n%s\n%s", title, text)
    if notify and cfg["notify"].get("send_results", True):
        send_notify(cfg, lark, title, lines)
        log.info("结果通知已发送")
    else:
        log.info("结果通知未发送（--no-notify 或 notify.send_results=false），内容见上方日志")
    log.info("本轮完成，boce 请求 %d 次", client.calls)
    return text


def safe_run(cfg, error_notify: bool = True, **kw) -> None:
    """error_notify=False 时出错也不发异常通知（--silent）；--no-notify 只关闭结果通知，异常照发。"""
    send_err = error_notify and not kw.get("dry_run")
    try:
        with FileLock(resolve_path(cfg.get("lock_file") or "wall_inspection.lock")):
            run_once(cfg, **kw)
    except RuntimeError as e:  # 含 BoceFatal / LarkError / 锁冲突
        log.error("%s", e)
        if send_err:
            notify_error(cfg, str(e), STAGE["name"])
    except Exception as e:  # noqa: BLE001
        log.exception("检测出错")
        if send_err:
            notify_error(cfg, f"{type(e).__name__}: {e}", STAGE["name"])


# ======================= 调度 =======================
def next_run(cfg, now: dt.datetime) -> dt.datetime:
    s = cfg["schedule"]
    iv = int(s.get("interval_minutes") or 0)
    if iv > 0:
        return now + dt.timedelta(minutes=iv)
    times = sorted(dt.datetime.strptime(t, "%H:%M").time() for t in (s.get("times") or ["09:00"]))
    weekdays = set(s.get("weekdays") or range(1, 8))
    for add in range(0, 8):
        day = (now + dt.timedelta(days=add)).date()
        if day.isoweekday() not in weekdays:
            continue
        for t in times:
            cand = dt.datetime.combine(day, t, tzinfo=now.tzinfo)
            if cand > now:
                return cand
    raise SystemExit("schedule 配置无法得到下次运行时间，请检查 times / weekdays")


def serve(cfg) -> None:
    z = tz(cfg)
    if cfg["schedule"].get("run_on_start"):
        safe_run(cfg)
    while True:
        nxt = next_run(cfg, dt.datetime.now(z))
        log.info("下次检测时间：%s", nxt.strftime("%Y-%m-%d %H:%M"))
        while True:
            left = (nxt - dt.datetime.now(z)).total_seconds()
            if left <= 0:
                break
            time.sleep(min(left, 60))
        safe_run(cfg)


# ======================= 入口 =======================
def main() -> None:
    ap = argparse.ArgumentParser(description="Lark 表格域名 被墙/污染 检测")
    ap.add_argument("-c", "--config", default=os.path.join(BASE_DIR, "config.yaml"))
    ap.add_argument("--once", action="store_true", help="立即检测一轮后退出")
    ap.add_argument("--dry-run", action="store_true", help="只读表格，不调用 boce、不回写、不通知")
    ap.add_argument("--no-write", action="store_true", help="不回写表格")
    ap.add_argument("--no-notify", action="store_true", help="不发送结果通知（出错时仍发异常通知）")
    ap.add_argument("--silent", action="store_true", help="结果通知和异常通知都不发")
    ap.add_argument("--balance", action="store_true", help="查询 boce 波点余额")
    ap.add_argument("--list-chats", action="store_true", help="列出机器人所在的群")
    ap.add_argument("--test-notify", action="store_true", help="发送测试通知（结果群 + 异常群）")
    ap.add_argument("--test-error-notify", action="store_true", help="只向异常通知群发送一条测试消息")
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
    if a.test_notify:
        send_notify(cfg, None, "被墙/污染检测 测试通知", [[{"tag": "text", "text": "结果通知群配置正常 ✅"}]])
        print("结果通知群：已发送")
        target, where = error_target(cfg)
        if target is cfg["notify"]:
            print("未配置 notify.error，异常会发到结果通知群")
        elif target:
            _send_to(cfg, None, target, "被墙/污染检测 测试通知",
                     [[{"tag": "text", "text": "异常通知群配置正常 ✅"}]])
            print("异常通知群：已发送")
        else:
            print("未配置异常通知群，且 fallback_to_main=false，异常不会推送")
        return
    if a.test_error_notify:
        target, where = error_target(cfg)
        if not target:
            print("未配置异常通知群（notify.error），且 fallback_to_main=false，没有可发送的地方")
            return
        _send_to(cfg, None, target, "被墙/污染检测 异常群测试",
                 [[{"tag": "text", "text": "异常通知群配置正常 ✅（这是测试消息，不是真实异常）"}]])
        print(f"已发送到{where}")
        return
    if a.dry_run or a.once:
        safe_run(cfg, error_notify=not a.silent, dry_run=a.dry_run, write=not a.no_write,
                 notify=not (a.no_notify or a.silent))
        return
    log.info("服务启动，配置文件 %s", a.config)
    serve(cfg)


if __name__ == "__main__":
    main()
