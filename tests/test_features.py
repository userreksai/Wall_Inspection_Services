"""按工作表检测周期、MySQL 留存、周报 PDF、邮件 的离线测试。

MySQL 集成测试默认跳过；本机有可用的测试库时：
  WALL_TEST_MYSQL="user:password@127.0.0.1:3306" python -m unittest discover -s tests
会在库 wall_inspection_unittest 中建表测试，结束后删除这个测试库（只删它自己）。
"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import boce  # noqa: E402
import mailer  # noqa: E402
import main  # noqa: E402
import report  # noqa: E402
import storage  # noqa: E402
from test_service import FakeLark, FakeSession, load_cfg  # noqa: E402


class MemStore:
    """内存版 Storage，接口与 storage.Storage 相同。"""

    def __init__(self):
        self.rows = {}
        self.runs = {}
        self.reports = []

    def start_run(self, started, sheets, domain_count, carried, points):
        rid = len(self.runs) + 1
        self.runs[rid] = {"sheets": sheets, "domains": domain_count, "status": "running"}
        return rid

    def finish_run(self, run_id, status, boce_calls=0, error="", finished=None):
        self.runs[run_id].update(status=status, calls=boce_calls, error=error)

    def insert_rows(self, sconf, token, rows):
        self.rows.setdefault(sconf["name"], []).extend(rows)
        return len(rows)

    def fetch_rows(self, sconf, start, end):
        return [r for r in self.rows.get(sconf["name"], []) if start <= r["check_date"] <= end]

    def abnormal_before(self, sconf, start):
        return {r["domain"] for r in self.rows.get(sconf["name"], []) if r["check_date"] < start and r["is_abnormal"]}

    def record_report(self, *a):
        self.reports.append(a)

    def purge(self, sheets, keep, today):
        self.purged = getattr(self, "purged", []) + [(keep, today)]
        cutoff = today - dt.timedelta(days=keep)
        for k in self.rows:
            self.rows[k] = [r for r in self.rows[k] if r["check_date"] >= cutoff]
        return 0


def client():
    return boce.BoceClient("k", sleep=lambda s: None, session=FakeSession())


class TestSchedule(unittest.TestCase):
    def test_sheet_schedule_override(self):
        cfg = load_cfg()
        z = main.tz(cfg)
        now = dt.datetime(2026, 12, 7, 10, 0, tzinfo=z)
        s15, s22, vty = cfg["spreadsheet"]["sheets"]
        self.assertEqual(main.next_run(cfg, now, main.sheet_schedule(cfg, s15)), dt.datetime(2026, 12, 7, 21, 0, tzinfo=z))
        self.assertEqual(main.next_run(cfg, now, main.sheet_schedule(cfg, vty)), dt.datetime(2026, 12, 7, 14, 0, tzinfo=z))
        vty["schedule"] = {"interval_minutes": 240}
        self.assertEqual(main.next_run(cfg, now, main.sheet_schedule(cfg, vty)), now + dt.timedelta(hours=4))
        # 全局是 interval、工作表写了 times：工作表按 times
        cfg["schedule"]["interval_minutes"] = 60
        vty["schedule"] = {"times": ["23:30"]}
        self.assertEqual(main.next_run(cfg, now, main.sheet_schedule(cfg, vty)), dt.datetime(2026, 12, 7, 23, 30, tzinfo=z))

    def test_jobs_and_report_time(self):
        cfg = load_cfg()
        cfg["database"]["enabled"] = True
        z = main.tz(cfg)
        now = dt.datetime(2026, 12, 19, 16, 0, tzinfo=z)   # 周六
        jobs = main.initial_jobs(cfg, now)
        self.assertEqual(jobs["report"], dt.datetime(2026, 12, 21, 9, 0, tzinfo=z))  # 下周一 09:00
        self.assertEqual(jobs["sheet:VTY"], dt.datetime(2026, 12, 19, 20, 0, tzinfo=z))
        self.assertEqual(jobs["sheet:20261115购买"], dt.datetime(2026, 12, 19, 21, 0, tzinfo=z))
        cfg["spreadsheet"]["sheets"][2]["enabled"] = False
        self.assertNotIn("sheet:VTY", main.initial_jobs(cfg, now))

    def test_only_selected_sheets_read(self):
        cfg = load_cfg()
        lark = FakeLark({"VTY": [["域名", "检测结果"], ["bad-wall.com"], ["ok.com"]]})
        read = []
        orig = lark.read_range
        lark.read_range = lambda t, rng: read.append(rng) or orig(t, rng)
        with mock.patch.object(main, "send_notify", lambda *a: None):
            text = main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"])
        self.assertEqual([r.split("!")[0] for r in read], ["id_VTY"])
        self.assertEqual(read[0], "id_VTY!A1:B100")
        w = dict(lark.writes["id_VTY"])
        self.assertEqual(set(w), {"B2", "B3"})                  # VTY 结果写在 B 列
        self.assertTrue(w["B2"].startswith("被墙:被墙"))
        self.assertIn("【VTY】异常 1 个", text)
        self.assertNotIn("20261115购买", text)

    def test_config_validation(self):
        cfg = load_cfg()
        with self.assertRaises(SystemExit):
            main.select_sheets(cfg, ["不存在"])
        self.assertEqual(storage.default_table_name("VTY"), "sheet_vty")
        self.assertRegex(storage.default_table_name("20261115购买"), r"^sheet_20261115_[0-9a-f]{6}$")
        self.assertRegex(storage.default_table_name("BTY-中国站"), r"^sheet_bty_[0-9a-f]{6}$")
        self.assertNotEqual(storage.default_table_name("BTY-中国站"), storage.default_table_name("BTY-美国站"))
        with self.assertRaises(ValueError):
            storage.table_name_for({"name": "x", "db_table": "a;drop"})


class TestStoreRecords(unittest.TestCase):
    def test_records_written(self):
        cfg = load_cfg()
        lark = FakeLark({
            "VTY": [["域名", "检测结果"], ["bad-wall.com"], ["bad-pol.com"], ["ok.com"],
                    ["old.com", "被墙:正常 | 污染:被污染 | 2026-12-01 09:00"], ["备注"]],
        })
        st = MemStore()
        with mock.patch.object(main, "send_notify", lambda *a: None):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"], store=st)
        rows = {r["domain"]: r for r in st.rows["VTY"]}
        self.assertEqual(set(rows), {"bad-wall.com", "bad-pol.com", "ok.com", "old.com"})
        self.assertEqual((rows["bad-wall.com"]["is_walled"], rows["bad-wall.com"]["is_abnormal"]), (1, 1))
        self.assertEqual(rows["bad-pol.com"]["is_polluted"], 1)
        self.assertEqual(rows["ok.com"]["is_abnormal"], 0)
        self.assertEqual(rows["ok.com"]["source"], "checked")
        self.assertTrue(rows["ok.com"]["result_text"].startswith("被墙:正常 | 污染:正常"))
        self.assertEqual(rows["old.com"]["source"], "carried")      # 已异常未复测，沿用结果
        self.assertEqual((rows["old.com"]["is_polluted"], rows["old.com"]["is_walled"]), (1, 0))
        self.assertEqual(st.runs[1]["status"], "ok")
        self.assertEqual(st.runs[1]["domains"], 3)

    def test_retention_60_days_once_per_day(self):
        cfg = load_cfg()
        self.assertEqual(main.retention_days(cfg), 60)
        main._PURGED["date"] = None
        st = MemStore()
        today = dt.datetime.now(main.tz(cfg)).date()
        st.rows["VTY"] = [rec(1, "old.com")]
        st.rows["VTY"][0]["check_date"] = today - dt.timedelta(days=61)
        lark = FakeLark({"VTY": [["域名"], ["ok.com"]]})
        with mock.patch.object(main, "send_notify", lambda *a: None):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"], store=st)
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"], store=st)
        self.assertEqual(st.purged, [(60, today)])                # 每天只清理一次
        self.assertEqual({r["domain"] for r in st.rows["VTY"]}, {"ok.com"})
        cfg["database"]["retention_days"] = 0
        main._PURGED["date"] = None
        with mock.patch.object(main, "send_notify", lambda *a: None):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"], store=st)
        self.assertEqual(len(st.purged), 1)                       # 0 = 永久保留

    def test_db_error_does_not_block(self):
        cfg = load_cfg()
        lark = FakeLark({"VTY": [["域名"], ["ok.com"]]})

        class Broken(MemStore):
            def insert_rows(self, *a):
                raise RuntimeError("db down")
        errs, sent = [], []
        with mock.patch.object(main, "send_notify", lambda *a: sent.append(1)), \
                mock.patch.object(main, "notify_error", lambda c, m, s="": errs.append((s, m))):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"], store=Broken())
        self.assertEqual(sent, [1])
        self.assertIn("B2", dict(lark.writes["id_VTY"]))
        self.assertEqual(errs[0][0], "MySQL 写入[VTY]")

    def test_failed_run_marked(self):
        cfg = load_cfg()
        cfg["boce"]["max_domains_per_run"] = 0
        cfg["lock_file"] = os.path.join(tempfile.gettempdir(), "_wall_test3.lock")
        st = MemStore()
        lark = FakeLark({"VTY": [["域名"], ["a.com"]]})
        with mock.patch.object(main, "make_lark", lambda c: lark), mock.patch.object(main, "make_storage", lambda c: st):
            main.safe_run(cfg, error_notify=False, sheet_names=["VTY"])
        self.assertEqual(st.runs[1]["status"], "error")
        self.assertIn("max_domains_per_run", st.runs[1]["error"])


def rec(day, domain, walled=0, suspected=0, polluted=0, failed=0, source="checked", hour=9):
    d = dt.date(2026, 12, day)
    return {"check_date": d, "check_time": dt.datetime(2026, 12, day, hour), "domain": domain, "raw_value": domain,
            "is_walled": walled, "is_suspected": suspected, "is_polluted": polluted,
            "is_abnormal": int(bool(walled or suspected or polluted)), "is_failed": failed, "source": source,
            "extras": None}


class TestReport(unittest.TestCase):
    def sample(self):
        return [
            rec(14, "a.com"), rec(14, "b.com", walled=1), rec(14, "c.com", polluted=1),
            rec(14, "a.com", walled=1, polluted=1, hour=21),           # 当天最后一次：被墙+被污染
            rec(15, "a.com", walled=1, polluted=1, source="carried"), rec(15, "b.com", failed=1),
            rec(15, "c.com", polluted=1), rec(15, "b.com", walled=1, hour=21),
            rec(16, "a.com", failed=1), rec(16, "b.com", failed=1), rec(16, "c.com"),
        ]

    def test_summarize(self):
        s = report.summarize("VTY", sorted(self.sample(), key=lambda r: r["check_time"]), {"c.com"},
                             dt.date(2026, 12, 14), dt.date(2026, 12, 20))
        d14, d15, d16 = s.days[:3]
        self.assertEqual((d14.domains, d14.checks, d14.walled, d14.polluted, d14.both, d14.abnormal),
                         (3, 4, 2, 2, 1, 3))
        self.assertEqual((d15.domains, d15.checks, d15.carried, d15.walled, d15.abnormal, d15.failed),
                         (3, 3, 1, 2, 3, 0))                     # b 当天 21 点拿到结果，不算失败
        self.assertEqual((d16.failed, d16.abnormal), (2, 0))
        self.assertEqual(s.days[4].domains, 0)
        self.assertEqual((s.domains, s.abnormal_domains, s.new_abnormal), (3, 3, 2))
        bad = {b.domain: b for b in s.bad_list}
        self.assertEqual(bad["a.com"].status, "被墙+被污染")   # 16 日超时，取最后一次有结果的
        self.assertFalse(bad["c.com"].new)
        self.assertEqual(d14.rate, "100.0%")

    def test_period(self):
        self.assertEqual(report.period_for(dt.date(2026, 12, 21), 7), (dt.date(2026, 12, 14), dt.date(2026, 12, 20)))
        self.assertEqual(report.period_for(dt.date(2026, 12, 21), 7, dt.date(2026, 12, 1)),
                         (dt.date(2026, 12, 1), dt.date(2026, 12, 7)))

    def test_run_report_pdf_and_mail(self):
        cfg = load_cfg()
        st = MemStore()
        st.rows["VTY"] = self.sample()
        tmp = tempfile.mkdtemp()
        cfg["report"]["output_dir"] = tmp
        cfg["mail"].update(SMTP_HOST="smtp.x.com", SMTP_USERNAME="a@x.com", MAIL_RECIPIENTS=["b@x.com"])
        sent = []
        path = main.run_report(cfg, start=dt.date(2026, 12, 14), store=st,
                               mail_fn=lambda m, subj, body, att: sent.append((subj, body, att)) or ["b@x.com"])
        self.assertTrue(path.endswith("检测周报_20261214-20261220.pdf"))
        with open(path, "rb") as f:
            self.assertEqual(f.read(5), b"%PDF-")
        self.assertIn("2026-12-14~2026-12-20", sent[0][0])
        self.assertIn("【VTY】检测域名 3 个", sent[0][1])
        self.assertEqual(sent[0][2], [path])
        self.assertEqual(st.reports[0][4], "ok")


class TestMail(unittest.TestCase):
    def test_send(self):
        calls = {}

        class FakeSMTP:
            def __init__(self, host, port, timeout):
                calls["conn"] = (host, port, timeout)

            def login(self, u, p):
                calls["login"] = (u, p)

            def send_message(self, msg, from_addr, to_addrs):
                calls["msg"] = msg
                calls["to"] = to_addrs

            def quit(self):
                pass
        f = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False, prefix="周报")
        f.write(b"%PDF-1.4")
        f.close()
        cfg = {"SMTP_HOST": "smtp.x.com", "SMTP_PORT": "", "SMTP_SECURITY": "ssl", "SMTP_USERNAME": "a@x.com",
               "SMTP_AUTH_CODE": "code", "MAIL_RECIPIENTS": ["b@x.com", ""], "MAIL_CC": ["c@x.com"],
               "MAIL_SENDER_NAME": "域名检测"}
        to = mailer.send_mail(cfg, "主题", "正文", [f.name], smtp_factory=FakeSMTP)
        self.assertEqual(to, ["b@x.com", "c@x.com"])
        self.assertEqual(calls["conn"], ("smtp.x.com", 465, 30))
        self.assertEqual(calls["login"], ("a@x.com", "code"))
        self.assertIn("域名检测", str(calls["msg"]["From"]))
        self.assertEqual(len(list(calls["msg"].iter_attachments())), 1)


class TestFastRequests(unittest.TestCase):
    def test_no_wait_when_interval_zero(self):
        sleeps = []
        c = boce.BoceClient("k", sleep=sleeps.append, session=FakeSession(), batch_size=1, min_interval_seconds=0)
        c.check(boce.WALL, ["a.com", "b.com", "c.com"])
        self.assertEqual(sleeps, [])                              # 拿到返回值就发下一批

    def test_missing_result_retried_after_wait(self):
        class S(FakeSession):
            n = 0

            def get(self, url, params=None, timeout=None):
                self.calls.append((url, dict(params or {})))
                S.n += 1
                hosts = params["host"].split(",")
                data = {h: 0 for h in hosts if not (h == "b.com" and S.n == 1)}   # 第一次缺 b.com
                return __import__("test_service").Resp({"error_code": 0, "data": data})
        sess, sleeps = S(), []
        c = boce.BoceClient("k", sleep=sleeps.append, session=sess, min_interval_seconds=0,
                            no_result_retries=1, no_result_retry_delay=30)
        r = c.check(boce.POLLUTE, ["a.com", "b.com"])
        self.assertEqual([x[1]["host"] for x in sess.calls], ["a.com,b.com", "b.com"])  # 只重试缺的
        self.assertEqual(sleeps, [30])
        self.assertEqual(r["b.com"].text(boce.POLLUTE), "正常")

    def test_timeout_retry_only_when_enabled(self):
        sess = FakeSession(timeout_hosts={"a.com"})
        c = boce.BoceClient("k", sleep=lambda s: None, session=sess, retry_on_network_error=True,
                            no_result_retries=2)
        c.check(boce.POLLUTE, ["a.com"])
        self.assertEqual(len(sess.calls), 3)                       # 1 次 + 重试 2 次


class TestDeferredNotify(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.cfg["notify"]["send_times"] = ["10:00"]
        self.cfg["notify"]["pending_file"] = os.path.join(tempfile.mkdtemp(), "pending.json")

    def test_queue_then_flush(self):
        cfg = self.cfg
        sent = []
        lark = FakeLark({"VTY": [["域名"], ["bad-wall.com"]]})
        with mock.patch.object(main, "send_notify", lambda c, lk, t, lines, target=None: sent.append(t)):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"])
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"])
            self.assertEqual(sent, [])                              # 检测完不立即发
            self.assertEqual(len(main._load_pending(cfg)), 2)
            self.assertEqual(main.flush_pending(cfg), 2)
            self.assertEqual(len(sent), 2)
            self.assertFalse(os.path.exists(cfg["notify"]["pending_file"]))
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"], notify_now=True)
            self.assertEqual(len(sent), 3)                          # 手动 --once 立即发

    def test_flush_keeps_unsent_on_failure(self):
        cfg = self.cfg
        main._save_pending(cfg, [{"title": "a", "lines": []}, {"title": "b", "lines": []}])
        calls = []

        def fail_second(c, lk, t, lines, target=None):
            calls.append(t)
            if t == "b":
                raise RuntimeError("webhook down")
        with mock.patch.object(main, "send_notify", fail_second):
            with self.assertRaises(RuntimeError):
                main.flush_pending(cfg)
        self.assertEqual([x["title"] for x in main._load_pending(cfg)], ["b"])

    def test_notify_job(self):
        cfg = self.cfg
        cfg["schedule"]["times"] = ["04:00"]
        z = main.tz(cfg)
        now = dt.datetime(2026, 12, 19, 16, 0, tzinfo=z)
        jobs = main.initial_jobs(cfg, now)
        self.assertEqual(jobs["notify"], dt.datetime(2026, 12, 20, 10, 0, tzinfo=z))
        self.assertEqual(jobs["sheet:20261115购买"], dt.datetime(2026, 12, 20, 4, 0, tzinfo=z))


class TestPerSheetNotify(unittest.TestCase):
    def test_sheets_go_to_own_groups(self):
        cfg = load_cfg()
        cfg["notify"]["webhook_url"] = "https://hook/main"
        sheets = cfg["spreadsheet"]["sheets"]
        sheets[2]["notify"] = {"webhook_url": "https://hook/vty", "title": "VTY 检测"}
        sent = []
        lark = FakeLark({"20261115购买": [["域名"], ["bad-wall.com"]], "20261122购买": [["域名"], ["ok.com"]],
                         "VTY": [["域名"], ["bad-pol.com"]]})
        with mock.patch.object(main, "send_notify",
                               lambda c, lk, t, lines, target=None: sent.append((main.webhooks_of(target)[0][0], t, lines))):
            main.run_once(cfg, lark=lark, client=client())
        self.assertEqual([x[0] for x in sent], ["https://hook/main", "https://hook/vty"])
        main_body = "\n".join(l[0]["text"] for l in sent[0][2])
        vty_body = "\n".join(l[0]["text"] for l in sent[1][2])
        self.assertIn("【20261115购买】异常 1 个", main_body)
        self.assertIn("【20261122购买】空", main_body)
        self.assertNotIn("VTY", main_body)
        self.assertIn("【VTY】异常 1 个", vty_body)
        self.assertNotIn("20261115购买", vty_body)
        self.assertTrue(sent[1][1].startswith("VTY 检测 "))
        self.assertTrue(sent[0][1].startswith("被墙/污染检测结果 "))

    def test_queued_keeps_target(self):
        cfg = load_cfg()
        cfg["notify"]["send_times"] = ["10:00"]
        cfg["notify"]["pending_file"] = os.path.join(tempfile.mkdtemp(), "p.json")
        cfg["spreadsheet"]["sheets"][2]["notify"] = {"chat_id": "oc_vty"}
        lark = FakeLark({"VTY": [["域名"], ["bad-pol.com"]]})
        with mock.patch.object(main, "send_notify", lambda *a: None):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"])
        sent = []
        with mock.patch.object(main, "_send_to", lambda c, lk, target, t, lines: sent.append(target) or True):
            main.flush_pending(cfg)
        self.assertEqual(main.chats_of(sent[0]), ["oc_vty"])

    def test_targets_listing(self):
        cfg = load_cfg()
        cfg["spreadsheet"]["sheets"][1]["notify"] = {"webhook_url": "https://hook/22"}
        cfg["spreadsheet"]["sheets"][2]["notify"] = {"webhook_url": "https://hook/22"}
        ts = main.all_result_targets(cfg)
        self.assertEqual(sorted(t["sheets"] for t in ts), [["20261115购买"], ["20261122购买", "VTY"]])


class TestMultiWebhook(unittest.TestCase):
    def test_parse_forms(self):
        self.assertEqual(main.webhooks_of({"webhook_url": "https://a", "webhook_secret": "s"}), [("https://a", "s")])
        self.assertEqual(main.webhooks_of({"webhook_url": ["https://a", "", {"url": "https://b", "secret": "x"}],
                                           "webhook_secret": "s"}), [("https://a", "s"), ("https://b", "x")])
        self.assertEqual(main.chats_of({"chat_id": ["oc_1", "oc_2", "oc_1"]}), ["oc_1", "oc_2"])
        self.assertFalse(main._configured({"webhook_url": ["", ""], "chat_id": []}))

    def test_sends_to_all_and_reports_partial_failure(self):
        calls = []

        def fake_hook(url, title, lines, secret=""):
            calls.append((url, secret))
            if url == "https://bad":
                raise RuntimeError("down")
        target = {"webhook_url": ["https://a", "https://bad", {"url": "https://c", "secret": "k"}],
                  "webhook_secret": "s"}
        with mock.patch.object(main, "send_webhook", fake_hook):
            with self.assertRaises(main.LarkError) as cm:
                main._send_to({}, None, target, "t", [])
        self.assertEqual(calls, [("https://a", "s"), ("https://bad", "s"), ("https://c", "k")])  # 坏的不影响其它
        self.assertIn("1 个群发送失败", str(cm.exception))

    def test_sheet_multi_hooks_end_to_end(self):
        cfg = load_cfg()
        cfg["notify"]["webhook_url"] = "https://main"
        cfg["spreadsheet"]["sheets"][2]["notify"] = {"webhook_url": ["https://v1", "https://v2"], "webhook_secret": "s"}
        calls = []
        lark = FakeLark({"VTY": [["域名"], ["bad-pol.com"]]})
        with mock.patch.object(main, "send_webhook", lambda url, title, lines, secret="": calls.append((url, secret))):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY"])
        self.assertEqual(calls, [("https://v1", "s"), ("https://v2", "s")])


class TestConfirmBad(unittest.TestCase):
    def test_false_positive_cleared_by_recheck(self):
        sess, sleeps = FakeSession(wall_override={"x.vip": [1, 0], "y.vip": [1, 1]}), []
        c = boce.BoceClient("k", sleep=sleeps.append, session=sess, min_interval_seconds=0,
                            confirm_bad=True, confirm_delay=60)
        r = c.check(boce.WALL, ["x.vip", "y.vip", "ok.vip"])
        self.assertEqual(r["x.vip"].text(boce.WALL), "正常")      # 复核正常 -> 不算被墙
        self.assertEqual(r["y.vip"].text(boce.WALL), "被墙")      # 两次都被墙 -> 被墙
        self.assertEqual(sess.calls[-1][1]["host"], "x.vip,y.vip")  # 只复核异常的
        self.assertIn(60, sleeps)

    def test_recheck_timeout_keeps_first(self):
        class S(FakeSession):
            n = 0

            def get(self, url, params=None, timeout=None):
                S.n += 1
                if S.n == 2:
                    self.calls.append(url)
                    raise __import__("requests").Timeout("t")
                return super().get(url, params, timeout)
        c = boce.BoceClient("k", sleep=lambda s: None, session=S(), confirm_bad=True)
        r = c.check(boce.POLLUTE, ["bad-pol.com"])
        self.assertEqual(r["bad-pol.com"].text(boce.POLLUTE), "被污染")

    def test_config_enables_confirm(self):
        cfg = load_cfg()
        c = main.make_boce(cfg)
        self.assertTrue(c.confirm_bad)
        cfg["boce"]["confirm_bad"] = False
        self.assertFalse(main.make_boce(cfg).confirm_bad)


@unittest.skipUnless(os.environ.get("WALL_TEST_MYSQL"), "设置 WALL_TEST_MYSQL=user:pass@host:port 才运行")
class TestMySQL(unittest.TestCase):
    DB = "wall_inspection_unittest"

    def setUp(self):
        cred, _, hp = os.environ["WALL_TEST_MYSQL"].rpartition("@")
        user, _, pw = cred.partition(":")
        host, _, port = hp.partition(":")
        self.dbcfg = {"host": host, "port": int(port or 3306), "user": user, "password": pw, "database": self.DB}
        self.st = storage.Storage(self.dbcfg)

    def tearDown(self):
        c = self.st.conn()
        with c.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{self.DB}`")   # 只删测试库
        self.st.close()

    def test_roundtrip(self):
        cfg = load_cfg()
        cfg["database"] = dict(self.dbcfg, enabled=True)
        lark = FakeLark({"VTY": [["域名", "检测结果"], ["bad-wall.com"], ["ok.com"]],
                         "20261115购买": [["域名"], ["bad-pol.com", "cdn"]]})
        with mock.patch.object(main, "send_notify", lambda *a: None):
            main.run_once(cfg, lark=lark, client=client(), sheet_names=["VTY", "20261115购买"], store=self.st)
        vty, s15 = cfg["spreadsheet"]["sheets"][2], cfg["spreadsheet"]["sheets"][0]
        today = main.dt.datetime.now(main.tz(cfg)).date()
        rows = self.st.fetch_rows(vty, today, today)
        self.assertEqual(sorted(r["domain"] for r in rows), ["bad-wall.com", "ok.com"])
        self.assertEqual([r["domain"] for r in self.st.fetch_rows(s15, today, today)], ["bad-pol.com"])
        tables = {r["sheet_name"]: r["table_name"] for r in self.st._query("SELECT * FROM sheet_tables")}
        self.assertEqual(tables["VTY"], "sheet_vty")
        self.assertEqual(self.st._query("SELECT status FROM check_runs")[0]["status"], "ok")
        self.assertEqual(self.st.abnormal_before(vty, today + dt.timedelta(days=1)), {"bad-wall.com"})
        old = dict(rows[0], check_date=today - dt.timedelta(days=61))
        self.st.insert_rows(vty, "", [old])
        self.st.purge(cfg["spreadsheet"]["sheets"], 60, today)
        self.assertEqual(len(self.st.fetch_rows(vty, today - dt.timedelta(days=90), today)), 2)


if __name__ == "__main__":
    unittest.main()
