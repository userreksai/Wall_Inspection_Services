"""检测结果留存到 MySQL。

只操作 config.yaml 里 database.database 指定的库（默认 wall_inspection）：
  * 库不存在时 CREATE DATABASE IF NOT EXISTS 创建；已存在则直接使用；
  * 只建表 / 插入 / 按 retention_days 删除本服务自己表里的过期行；
  * 不会 DROP 任何库或表，也不会访问其它库。

表结构：
  sheet_tables      Lark 工作表名 -> MySQL 表名 的对照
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
from typing import Any, Dict, Iterable, List, Optional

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
    def ensure_sheet_table(self, sconf: Dict[str, Any], token: str = "") -> str:
        table = table_name_for(sconf)
        if table not in self._ready:
            self._exec(SHEET_TABLE_SQL.format(table=table), (f"Lark 工作表: {sconf['name']}"[:1024],))
            self._exec("INSERT INTO `sheet_tables` (sheet_name, table_name, spreadsheet_token) VALUES (%s,%s,%s) "
                       "ON DUPLICATE KEY UPDATE table_name=VALUES(table_name), "
                       "spreadsheet_token=VALUES(spreadsheet_token)",
                       (sconf["name"], table, token or None))
            self._ready.add(table)
        return table

    def insert_rows(self, sconf: Dict[str, Any], token: str, rows: Iterable[Dict[str, Any]]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        table = self.ensure_sheet_table(sconf, token)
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
