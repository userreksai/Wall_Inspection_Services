"""检测结果留存到 MySQL。

只操作 config.yaml 里 database.database 指定的库（默认 wall_inspection）：
  * 库不存在时 CREATE DATABASE IF NOT EXISTS 创建；已存在则直接使用；
  * 只建表 / 插入 / 按 retention_days 删除本服务自己表里的过期行；
  * Lark 工作表改名时，把本库里对应的数据表 RENAME 成新名字对应的表名；认出改名前的旧表时把数据合并过来，
    旧表改名为 *_merged 留作备份；
  * 不会 DROP 任何库或表，也不会访问其它库。

表结构：
  sheet_tables      Lark 工作表名 -> MySQL 表名 的对照（旧版本使用，仍会更新，便于查看）
  sheet_bindings    Lark 工作表 ID -> MySQL 表名 的绑定。工作表改名 ID 不变，数据继续写同一张表
  check_runs        每一轮检测的记录（开始/结束时间、工作表、域名数、boce 请求数、成功/失败及原因）
  weekly_reports    每次生成周报的记录（统计区间、PDF 路径、收件人、发送结果）
  <每个工作表一张>  每个域名每次检测一行（见 SHEET_TABLE_SQL）
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("storage")

_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")

SHEET_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS `{table}` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `run_id`        BIGINT UNSIGNED NULL COMMENT '检测批次ID，对应 check_runs.id',
  `check_time`    DATETIME NOT NULL COMMENT '检测时间（schedule.timezone 本地时间）',
  `check_date`    DATE NOT NULL COMMENT '检测日期，周报按天统计用',
  `sheet_row`     INT NOT NULL COMMENT '域名在工作表中的行号',
  `domain`        VARCHAR(255) NOT NULL COMMENT '归一化后的域名',
  `raw_value`     VARCHAR(512) NULL COMMENT '域名单元格原文',
  `wall_code`     SMALLINT NULL COMMENT '被墙检测状态码：0正常 1被墙 2疑似被墙 3暂无资源 4域名格式错误；NULL=未取得结果',
  `wall_text`     VARCHAR(32) NULL COMMENT '被墙检测结果文字',
  `pollute_code`  SMALLINT NULL COMMENT '污染检测状态码：-1未注册 0正常 1被污染；NULL=未取得结果',
  `pollute_text`  VARCHAR(32) NULL COMMENT '污染检测结果文字',
  `is_walled`     TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=被墙',
  `is_suspected`  TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=疑似被墙',
  `is_polluted`   TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=被污染',
  `is_abnormal`   TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=被墙/疑似被墙/被污染任一',
  `is_failed`     TINYINT(1) NOT NULL DEFAULT 0 COMMENT '1=本次没拿到结果（超时、平台错误等）',
  `source`        VARCHAR(16) NOT NULL DEFAULT 'checked' COMMENT 'checked=本轮实测；carried=之前已判定异常、本轮未复测，沿用表格里的结果',
  `result_text`   VARCHAR(255) NULL COMMENT '回写到表格的结果文字（carried 时为表格原有内容）',
  `extras`        TEXT NULL COMMENT '通知列内容(JSON)，如 原cdn',
  `created_at`    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_check_date` (`check_date`),
  KEY `idx_domain_time` (`domain`, `check_time`),
  KEY `idx_run` (`run_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT=%s
"""

META_SQL = [
    """
CREATE TABLE IF NOT EXISTS `sheet_tables` (
  `sheet_name`        VARCHAR(191) NOT NULL COMMENT 'Lark 工作表名称',
  `table_name`        VARCHAR(64)  NOT NULL COMMENT '本库中对应的数据表',
  `spreadsheet_token` VARCHAR(128) NULL COMMENT '所在表格 token',
  `created_at`        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`sheet_name`),
  UNIQUE KEY `uk_table` (`table_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='工作表与数据表对照'
""",
    """
CREATE TABLE IF NOT EXISTS `sheet_bindings` (
  `spreadsheet_token` VARCHAR(128) NOT NULL COMMENT '所在表格 token',
  `sheet_id`          VARCHAR(64)  NOT NULL COMMENT 'Lark 工作表 ID（改名不变）',
  `table_name`        VARCHAR(64)  NOT NULL COMMENT '本库中对应的数据表',
  `sheet_title`       VARCHAR(191) NULL COMMENT 'Lark 里当前的工作表名称',
  `config_name`       VARCHAR(191) NULL COMMENT 'config.yaml 里写的 name',
  `created_at`        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`spreadsheet_token`, `sheet_id`),
  KEY `idx_config_name` (`config_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Lark 工作表 ID 与数据表绑定'
""",
    """
CREATE TABLE IF NOT EXISTS `check_runs` (
  `id`              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `started_at`      DATETIME NOT NULL COMMENT '开始时间',
  `finished_at`     DATETIME NULL COMMENT '结束时间',
  `sheets`          VARCHAR(1024) NULL COMMENT '本轮检测的工作表',
  `domain_count`    INT NOT NULL DEFAULT 0 COMMENT '去重后实际检测的域名数',
  `carried_count`   INT NOT NULL DEFAULT 0 COMMENT '之前已异常、本轮未复测的行数',
  `boce_calls`      INT NOT NULL DEFAULT 0 COMMENT 'boce 检测请求次数',
  `points_estimate` INT NOT NULL DEFAULT 0 COMMENT '预计消耗波点',
  `status`          VARCHAR(16) NOT NULL DEFAULT 'running' COMMENT 'running / ok / error',
  `error_msg`       TEXT NULL COMMENT '失败原因',
  PRIMARY KEY (`id`),
  KEY `idx_started` (`started_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='每轮检测记录'
""",
    """
CREATE TABLE IF NOT EXISTS `weekly_reports` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `period_start` DATE NOT NULL COMMENT '统计开始日期',
  `period_end`   DATE NOT NULL COMMENT '统计结束日期（含）',
  `file_path`    VARCHAR(512) NULL COMMENT 'PDF 文件路径',
  `mail_to`      VARCHAR(1024) NULL COMMENT '收件人',
  `status`       VARCHAR(16) NOT NULL COMMENT 'ok / mail_failed / error',
  `error_msg`    TEXT NULL,
  `created_at`   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='周报生成记录'
""",
]

ROW_COLUMNS = ["run_id", "check_time", "check_date", "sheet_row", "domain", "raw_value",
               "wall_code", "wall_text", "pollute_code", "pollute_text",
               "is_walled", "is_suspected", "is_polluted", "is_abnormal", "is_failed",
               "source", "result_text", "extras"]


def default_table_name(sheet_name: str) -> str:
    """VTY -> sheet_vty；20261115购买 -> sheet_20261115_<hash6>（含中文等字符时加哈希避免重名）"""
    base = (sheet_name or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
    name = "sheet_" + (slug or "x")
    if slug != base:
        name += "_" + hashlib.md5(base.encode("utf-8")).hexdigest()[:6]
    return name[:64]


def table_name_for(sconf: Dict[str, Any]) -> str:
    t = str(sconf.get("db_table") or "").strip() or default_table_name(sconf["name"])
    if not _NAME.match(t):
        raise ValueError(f"工作表 {sconf['name']} 的 db_table 只能包含字母、数字、下划线，最长 64：{t!r}")
    return t


class Storage:
    def __init__(self, dbcfg: Dict[str, Any]):
        self.cfg = dbcfg
        self.db = str(dbcfg.get("database") or "wall_inspection")
        if not _NAME.match(self.db):
            raise ValueError(f"database.database 只能包含字母、数字、下划线：{self.db!r}")
        self._conn = None
        self._ready = set()
        self._resolved: Dict[Any, str] = {}
        self.notices: List[str] = []     # 改名 / 迁移等需要告诉用户的变化，由 main 发到异常通知群

    # ---------- 连接 ----------
    def conn(self):
        if self._conn is not None:
            try:
                self._conn.ping(False)
                return self._conn
            except Exception:  # noqa: BLE001
                self._conn = None
        import pymysql
        c = self.cfg
        kw = dict(host=c.get("host") or "127.0.0.1", port=int(c.get("port") or 3306),
                  user=str(c.get("user") or "root"), password=str(c.get("password") or ""),
                  charset=c.get("charset") or "utf8mb4", autocommit=True,
                  connect_timeout=int(c.get("connect_timeout") or 10))
        if c.get("unix_socket"):
            kw["unix_socket"] = c["unix_socket"]
        conn = pymysql.connect(**kw)
        with conn.cursor() as cur:
            # 只创建本服务自己的库，已存在则不做任何改动
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{self.db}` "
                        f"DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        conn.select_db(self.db)
        if "__meta__" not in self._ready:
            with conn.cursor() as cur:
                for sql in META_SQL:
                    cur.execute(sql)
            self._ready.add("__meta__")
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def _exec(self, sql: str, args: Any = None) -> int:
        with self.conn().cursor() as cur:
            cur.execute(sql, args)
            return cur.lastrowid

    def _query(self, sql: str, args: Any = None) -> List[Dict[str, Any]]:
        import pymysql
        with self.conn().cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute(sql, args)
            return list(cur.fetchall())

    # ---------- 工作表数据表 ----------
    def resolve_table(self, sconf: Dict[str, Any], token: str = "", sheet_id: Optional[str] = None,
                      title: Optional[str] = None, domains: Optional[Iterable[str]] = None,
                      live_titles: Optional[Iterable[str]] = None) -> str:
        """找出这个工作表的数据表。以 Lark 工作表 ID 为准：
        1. config 里写了 db_table：就用它（同时把工作表 ID 绑定到它，不自动改名）
        2. 工作表 ID 已绑定过的表；Lark 里改了名，就把表改成新名字对应的表名（新名字已被占用则保持原名）
        3. 首次绑定（升级后第一次写库）：
           a. 旧版本按名称建的表（sheet_tables 中名字等于 config name 或 Lark 当前名称）
           b. 旧版本留下、在 Lark 里已找不到名字的表（工作表改名前的旧表），按域名重合度认领：
              重合度足够高且唯一时接过来；a 也存在时把 b 的数据合并进 a（不重复），b 改名为 *_merged 备份
           c. 都没有：按 Lark 当前名称新建
        4. 没有工作表 ID 时（如生成周报）：按 config name / Lark 名称找最近绑定的表
        只操作本库，不删除任何表。"""
        name = sconf["name"]
        title = title or name
        explicit = str(sconf.get("db_table") or "").strip()
        if explicit:
            table = explicit
        elif sheet_id:
            r = self._query("SELECT table_name, sheet_title FROM `sheet_bindings` "
                            "WHERE spreadsheet_token=%s AND sheet_id=%s", (token or "", sheet_id))
            if r:
                table = r[0]["table_name"]
            else:
                table = self._first_bind(name, title, token, sheet_id, set(domains or []), set(live_titles or []))
            table = self._follow_rename(table, title, token, sheet_id)
        else:
            r = self._query("SELECT table_name FROM `sheet_bindings` WHERE config_name=%s OR sheet_title=%s "
                            "ORDER BY config_name=%s DESC, updated_at DESC LIMIT 1", (name, name, name))
            table = r[0]["table_name"] if r else (self._legacy(name, title, token, sheet_id) or default_table_name(name))
        if not _NAME.match(table):
            raise ValueError(f"工作表 {name} 的 db_table 只能包含字母、数字、下划线，最长 64：{table!r}")
        if sheet_id:
            self._exec("INSERT INTO `sheet_bindings` (spreadsheet_token, sheet_id, table_name, sheet_title, config_name) "
                       "VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE table_name=VALUES(table_name), "
                       "sheet_title=VALUES(sheet_title), config_name=VALUES(config_name)",
                       (token or "", sheet_id, table, title, name))
        return table

    # ---- 绑定 / 迁移的辅助方法 ----
    def table_exists(self, table: str) -> bool:
        return bool(self._query("SELECT 1 FROM information_schema.tables WHERE table_schema=%s AND table_name=%s",
                                (self.db, table)))

    def _bound(self, table: str) -> List[Dict[str, Any]]:
        return self._query("SELECT spreadsheet_token, sheet_id FROM `sheet_bindings` WHERE table_name=%s", (table,))

    def _taken(self, table: str, token: str, sheet_id: Optional[str]) -> bool:
        """table 是否已绑定给了另一个工作表 ID"""
        return any((x["spreadsheet_token"], x["sheet_id"]) != (token or "", sheet_id) for x in self._bound(table))

    def _legacy(self, name: str, title: str, token: str, sheet_id: Optional[str]) -> Optional[str]:
        for n in dict.fromkeys(x for x in (title, name) if x):
            r = self._query("SELECT table_name FROM `sheet_tables` WHERE sheet_name=%s", (n,))
            if r and not self._taken(r[0]["table_name"], token, sheet_id) and self.table_exists(r[0]["table_name"]):
                return r[0]["table_name"]
        return None

    def _first_bind(self, name: str, title: str, token: str, sheet_id: str, domains: set, live: set) -> str:
        primary = self._legacy(name, title, token, sheet_id)
        live_n = {"".join(str(t).split()) for t in live | {title, name}}
        orphans = []
        for r in self._query("SELECT sheet_name, table_name FROM `sheet_tables`"):
            t = r["table_name"]
            if t == primary or "".join(str(r["sheet_name"]).split()) in live_n or self._bound(t) \
                    or not self.table_exists(t):
                continue
            orphans.append((r["sheet_name"], t))
        if primary and orphans:
            # 工作表已有自己的表时，只有“旧表数据全部早于这张表的第一条数据”（即这张表是改名之后才建的）才可能合并，
            # 防止把别的工作表的旧表（时间上重叠）误并进来
            first = self._query(f"SELECT MIN(check_date) AS d FROM `{primary}`")[0]["d"]
            keep = []
            for old_name, t in orphans:
                last = self._query(f"SELECT MAX(check_date) AS d FROM `{t}`")[0]["d"]
                if first is None or (last is not None and last < first):
                    keep.append((old_name, t))
            orphans = keep
        best = None
        if orphans and domains:
            scored = []
            for old_name, t in orphans:
                old = {x["domain"] for x in self._query(f"SELECT DISTINCT domain FROM `{t}`")}
                hit = len(old & domains)
                ratio = hit / max(1, min(len(old), len(domains)))
                scored.append((ratio, hit, old_name, t))
            scored.sort(reverse=True)
            top = scored[0]
            second = scored[1][0] if len(scored) > 1 else 0
            if top[1] >= 1 and top[0] >= 0.5 and second < top[0] / 2:
                best = top
            log.info("[%s] 旧表域名重合度：%s", title, [(x[3], round(x[0], 2), x[1]) for x in scored])
        if best:
            ratio, hit, old_name, old_t = best
            if primary:
                n, bak = self.merge_table(old_t, primary)
                self.notices.append(f"工作表 “{title}” 是由 “{old_name}” 改名而来（域名重合 {hit} 个，{ratio:.0%}），"
                                    f"已把旧表 {old_t} 的 {n} 行历史数据合并到 {primary}；"
                                    f"旧表已改名为 {bak} 作为备份，确认无误后可自行删除。")
                return primary
            self._exec("DELETE FROM `sheet_tables` WHERE sheet_name=%s", (old_name,))
            self.notices.append(f"工作表 “{title}” 是由 “{old_name}” 改名而来（域名重合 {hit} 个，{ratio:.0%}），"
                                f"已接上原来的数据表 {old_t}，历史数据保留。")
            return old_t
        if primary:
            return primary
        if orphans:
            self.notices.append(f"工作表 “{title}” 在数据库里没有找到对应的旧表，已新建数据表。"
                                f"库里有这些旧表认不准是否属于它，没有自动合并："
                                + "、".join(f"{t}（原工作表 {n}）" for n, t in orphans)
                                + f"。如果其中某张就是它，可在 config.yaml 里给这个工作表写 db_table。")
        table = default_table_name(title)
        if self._taken(table, token, sheet_id):
            table = table[:56] + "_" + hashlib.md5(f"{token}|{sheet_id}".encode()).hexdigest()[:6]
        return table

    @staticmethod
    def _backup_name(table: str) -> str:
        return (table[:56] + "_merged")[:64]

    def merge_table(self, src: str, dst: str) -> Tuple[int, str]:
        """把 src 的行复制到 dst（同一时间、同一行号、同一域名已存在的跳过，不重复），然后把 src 改名为备份。"""
        self._exec(SHEET_TABLE_SQL.format(table=dst), (f"Lark 工作表数据",))
        self._ready.add(dst)
        cols = ", ".join(f"`{c}`" for c in ROW_COLUMNS)
        same = ("d.check_time=s.check_time AND d.domain=s.domain AND d.sheet_row=s.sheet_row "
                "AND d.run_id<=>s.run_id")
        with self.conn().cursor() as cur:
            n = cur.execute(f"INSERT INTO `{dst}` ({cols}) SELECT {cols} FROM `{src}` s "
                            f"WHERE NOT EXISTS (SELECT 1 FROM `{dst}` d WHERE {same})")
            # 核对：旧表每一行在新表里都能找到，才把旧表改名为备份；否则保留旧表并报错
            cur.execute(f"SELECT COUNT(*) FROM `{src}` s WHERE NOT EXISTS (SELECT 1 FROM `{dst}` d WHERE {same})")
            missing = cur.fetchone()[0]
            if missing:
                raise RuntimeError(f"合并 {src} -> {dst} 后核对发现 {missing} 行没有复制过去，旧表保持不动")
            bak = self._backup_name(src)
            if self.table_exists(bak):
                bak = (src[:48] + "_merged_" + dt.datetime.now().strftime("%m%d%H%M"))[:64]
            cur.execute(f"RENAME TABLE `{src}` TO `{bak}`")
            cur.execute("DELETE FROM `sheet_tables` WHERE table_name=%s", (src,))
        self._ready.discard(src)
        log.info("已把 %s 的 %d 行合并到 %s，原表改名为 %s", src, n, dst, bak)
        return n, bak

    def _follow_rename(self, table: str, title: str, token: str, sheet_id: str) -> str:
        """Lark 工作表改名后，把数据表改成新名字对应的表名；目标名已存在或被占用时保持原名。"""
        want = default_table_name(title)
        if table == want or not self.table_exists(table) or self.table_exists(want) or self._taken(want, token, sheet_id):
            return table
        try:
            self._exec(f"RENAME TABLE `{table}` TO `{want}`")
        except Exception:  # noqa: BLE001
            log.exception("数据表 %s 改名为 %s 失败，继续使用原表名", table, want)
            return table
        self._exec("UPDATE `sheet_bindings` SET table_name=%s WHERE table_name=%s", (want, table))
        self._exec("DELETE FROM `sheet_tables` WHERE table_name=%s", (table,))
        self._ready.discard(table)
        self._resolved = {k: v for k, v in self._resolved.items() if v != table}
        log.info("工作表已改名为 “%s”，数据表 %s 改名为 %s", title, table, want)
        self.notices.append(f"数据表 {table} 已改名为 {want}，对应 Lark 工作表 “{title}”，数据不变。")
        return want

    def ensure_sheet_table(self, sconf: Dict[str, Any], token: str = "", sheet_id: Optional[str] = None,
                           title: Optional[str] = None, domains: Optional[Iterable[str]] = None,
                           live_titles: Optional[Iterable[str]] = None) -> str:
        key = (token or "", sheet_id or "", sconf["name"], str(sconf.get("db_table") or ""), title or "")
        table = self._resolved.get(key)
        if table is None:
            table = self.resolve_table(sconf, token, sheet_id, title, domains, live_titles)
            self._resolved[key] = table
        if table not in self._ready:
            self._exec(SHEET_TABLE_SQL.format(table=table), (f"Lark 工作表: {title or sconf['name']}"[:1024],))
            self._ready.add(table)
            if not self._query("SELECT 1 FROM `sheet_tables` WHERE table_name=%s", (table,)):
                self._exec("INSERT INTO `sheet_tables` (sheet_name, table_name, spreadsheet_token) VALUES (%s,%s,%s) "
                           "ON DUPLICATE KEY UPDATE table_name=VALUES(table_name), "
                           "spreadsheet_token=VALUES(spreadsheet_token)",
                           (title or sconf["name"], table, token or None))
        return table

    def insert_rows(self, sconf: Dict[str, Any], token: str, rows: Iterable[Dict[str, Any]],
                    sheet_id: Optional[str] = None, title: Optional[str] = None,
                    live_titles: Optional[Iterable[str]] = None) -> int:
        rows = list(rows)
        if not rows:
            return 0
        table = self.ensure_sheet_table(sconf, token, sheet_id, title,
                                        {r.get("domain") for r in rows if r.get("domain")}, live_titles)
        cols = ", ".join(f"`{c}`" for c in ROW_COLUMNS)
        ph = ", ".join(["%s"] * len(ROW_COLUMNS))
        data = []
        for r in rows:
            r = dict(r)
            if isinstance(r.get("extras"), (list, dict)):
                r["extras"] = json.dumps(r["extras"], ensure_ascii=False)
            data.append(tuple(r.get(c) for c in ROW_COLUMNS))
        with self.conn().cursor() as cur:
            cur.executemany(f"INSERT INTO `{table}` ({cols}) VALUES ({ph})", data)
        return len(data)

    def fetch_rows(self, sconf: Dict[str, Any], start: dt.date, end: dt.date) -> List[Dict[str, Any]]:
        table = self.ensure_sheet_table(sconf)
        return self._query(f"SELECT * FROM `{table}` WHERE check_date BETWEEN %s AND %s "
                           f"ORDER BY check_time, id", (start, end))

    def abnormal_before(self, sconf: Dict[str, Any], start: dt.date) -> set:
        table = self.ensure_sheet_table(sconf)
        rows = self._query(f"SELECT DISTINCT domain FROM `{table}` WHERE check_date < %s AND is_abnormal = 1",
                           (start,))
        return {r["domain"] for r in rows}

    # ---------- 检测批次 ----------
    def start_run(self, started: dt.datetime, sheets: List[str], domain_count: int,
                  carried: int, points: int) -> int:
        return self._exec("INSERT INTO `check_runs` (started_at, sheets, domain_count, carried_count, "
                          "points_estimate) VALUES (%s,%s,%s,%s,%s)",
                          (started.replace(tzinfo=None), ",".join(sheets)[:1024], domain_count, carried, points))

    def finish_run(self, run_id: int, status: str, boce_calls: int = 0, error: str = "",
                   finished: Optional[dt.datetime] = None) -> None:
        finished = (finished or dt.datetime.now()).replace(tzinfo=None)
        self._exec("UPDATE `check_runs` SET finished_at=%s, status=%s, boce_calls=%s, error_msg=%s WHERE id=%s",
                   (finished, status, boce_calls, error or None, run_id))

    def record_report(self, start: dt.date, end: dt.date, path: str, mail_to: str,
                      status: str, error: str = "") -> None:
        self._exec("INSERT INTO `weekly_reports` (period_start, period_end, file_path, mail_to, status, error_msg) "
                   "VALUES (%s,%s,%s,%s,%s,%s)", (start, end, path, mail_to[:1024], status, error or None))

    # ---------- 过期清理 ----------
    # 只删本库里 每个工作表的数据表 / check_runs / weekly_reports 中早于 today-keep_days 的行
    def purge(self, sheets: List[Dict[str, Any]], keep_days: int, today: dt.date) -> int:
        if keep_days <= 0:
            return 0
        cutoff = today - dt.timedelta(days=keep_days)
        n = 0
        with self.conn().cursor() as cur:
            for s in sheets:
                table = self.ensure_sheet_table(s)
                n += cur.execute(f"DELETE FROM `{table}` WHERE check_date < %s", (cutoff,))
            cur.execute("DELETE FROM `check_runs` WHERE started_at < %s", (cutoff,))
            cur.execute("DELETE FROM `weekly_reports` WHERE period_end < %s", (cutoff,))
        log.info("已清理 %s 之前的数据：检测明细 %d 行", cutoff, n)
        return n
