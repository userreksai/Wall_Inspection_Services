"""离线单元测试：python -m unittest discover -s tests"""
import copy
import datetime as dt
import os
import tempfile
import sys
import unittest
from unittest import mock

import requests
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import boce  # noqa: E402
import main  # noqa: E402

main._sleep = lambda s: None   # 测试里不真的等待发送间隔/重试
from domains import normalize_domain  # noqa: E402
from lark_api import cell_text, col_index, col_letter, normalize_base_url  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Resp:
    def __init__(self, data):
        self.data = data
        self.status_code = 200

    def json(self):
        return self.data


class FakeSession:
    """模拟 boce：wall 把 bad-wall.* 判为被墙，pollute 把 bad-pol.* 判为污染。"""

    def __init__(self, wall_override=None, timeout_hosts=()):
        self.calls = []
        self.wall_override = wall_override or {}
        self.timeout_hosts = set(timeout_hosts)

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/balance"):
            return Resp({"error_code": 0, "error": "", "data": {"balance": 1.0, "point": 999999}})
        hosts = params["host"].split(",")
        if self.timeout_hosts & set(hosts):
            raise requests.Timeout("timeout")
        data = {}
        for h in hosts:
            if url.endswith("/wall"):
                if h in self.wall_override:
                    v = self.wall_override[h]
                    data[h] = v.pop(0) if isinstance(v, list) else v
                else:
                    data[h] = 1 if h.startswith("bad-wall") else 0
            else:
                data[h] = 1 if h.startswith("bad-pol") else 0
        return Resp({"error_code": 0, "error": "", "data": data})


class FakeLark:
    def __init__(self, sheets):
        self.sheets = sheets  # name -> values
        self.writes = {}

    def find_sheet(self, token, title):
        return {"sheet_id": "id_" + title, "title": title,
                "grid_properties": {"row_count": 100, "column_count": 10}}

    def list_sheets(self, token):
        names = list(dict.fromkeys(list(self.sheets) + ["20261115购买", "20261122购买", "VTY"]))
        return [self.find_sheet(token, n) for n in names]

    def read_range(self, token, rng):
        sid = rng.split("!")[0]
        return self.sheets.get(sid[3:], [["域名", "检测结果"]])

    def write_cells(self, token, sheet_id, cells, chunk=100):
        self.writes.setdefault(sheet_id, []).extend(cells)


def load_cfg():
    with open(os.path.join(ROOT, "config.example.yaml"), encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    p = os.path.join(ROOT, "tests", "_tmp_cfg.yaml")
    raw["boce"]["key"] = "testkey"
    raw["database"]["enabled"] = False      # 单元测试不连数据库（MySQL 测试见 test_storage.py）
    with open(p, "w", encoding="utf-8") as f:
        yaml.safe_dump(raw, f, allow_unicode=True)
    try:
        cfg = main.load_config(p)
        cfg["sheet_state_file"] = os.path.join(tempfile.mkdtemp(), "sheet_ids.json")
        return cfg
    finally:
        os.remove(p)


class TestHelpers(unittest.TestCase):
    def test_cols(self):
        self.assertEqual(col_index("A"), 1)
        self.assertEqual(col_index("h"), 8)
        self.assertEqual(col_index("AA"), 27)
        self.assertEqual(col_letter(27), "AA")

    def test_cell_text(self):
        self.assertEqual(cell_text([{"type": "url", "text": "a.com", "link": "http://a.com"}]), "a.com")
        self.assertEqual(cell_text(20261123.0), "20261123")
        self.assertEqual(cell_text(None), "")

    def test_base_url(self):
        for u in ["https://open.larksuite.com", "https://open.larksuite.com/", "open.larksuite.com",
                  "https://open.larksuite.com/open-apis/", "https://abc.larksuite.com/sheets/shtX", ""]:
            self.assertEqual(normalize_base_url(u), "https://open.larksuite.com", u)
        self.assertEqual(normalize_base_url("https://xx.feishu.cn/sheets/a"), "https://open.feishu.cn")

    def test_normalize(self):
        self.assertEqual(normalize_domain(" https://WWW.Abc.com/x?y=1 "), "www.abc.com")
        self.assertEqual(normalize_domain("abc.com:8080"), "abc.com")
        self.assertEqual(normalize_domain("中国.com"), "xn--fiqs8s.com")
        self.assertIsNone(normalize_domain("域名"))
        self.assertIsNone(normalize_domain("1.2.3.4"))
        self.assertIsNone(normalize_domain("abc"))


class TestBoce(unittest.TestCase):
    def make(self, sess, **kw):
        sleeps = []
        c = boce.BoceClient("k", sleep=sleeps.append, session=sess, **kw)
        return c, sleeps

    def test_batch_and_throttle(self):
        sess = FakeSession()
        c, sleeps = self.make(sess, batch_size=2, min_interval_seconds=15)
        hosts = ["a.com", "bad-wall.com", "c.com", "d.com", "e.com"]
        r = c.check(boce.WALL, hosts)
        self.assertEqual(len(sess.calls), 3)          # 5 个域名 / 每批 2 个
        self.assertTrue(all(0 < s <= 15 for s in sleeps))
        self.assertEqual(len(sleeps), 2)              # 每两次请求之间都等待
        self.assertEqual(r["bad-wall.com"].text(boce.WALL), "被墙")
        self.assertEqual(r["a.com"].text(boce.WALL), "正常")

    def test_timeout_not_retried(self):
        sess = FakeSession(timeout_hosts={"a.com"})
        c, _ = self.make(sess, batch_size=10)
        r = c.check(boce.POLLUTE, ["a.com", "b.com"])
        self.assertEqual(len(sess.calls), 1)          # 超时不重发
        self.assertEqual(r["a.com"].text(boce.POLLUTE), "检测超时")
        self.assertTrue(r["b.com"].failed)

    def test_no_resource_retry(self):
        sess = FakeSession(wall_override={"a.com": [3, 1]})
        c, sleeps = self.make(sess, no_resource_retries=1, no_resource_retry_delay=60)
        r = c.check(boce.WALL, ["a.com", "b.com"])
        self.assertEqual(len(sess.calls), 2)
        self.assertEqual(sess.calls[1][1]["host"], "a.com")   # 只重试暂无资源的域名
        self.assertIn(60, sleeps)
        self.assertEqual(r["a.com"].text(boce.WALL), "被墙")

    def test_fatal(self):
        class S(FakeSession):
            def get(self, url, params=None, timeout=None):
                self.calls.append(url)
                return Resp({"error_code": 3, "error": "波点不足", "data": None})
        sess = S()
        c, _ = self.make(sess, batch_size=1)
        with self.assertRaises(boce.BoceFatal):
            c.check(boce.WALL, ["a.com", "b.com"])
        self.assertEqual(len(sess.calls), 1)          # 立刻停止

    def test_www_lookup(self):
        self.assertEqual(boce._lookup({"www.a.com": 1}, "a.com"), 1)
        self.assertEqual(boce._lookup({"A.com": 0}, "a.com"), 0)


class TestRun(unittest.TestCase):
    def test_full_run(self):
        cfg = load_cfg()
        lark = FakeLark({
            "20261115购买": [
                ["域名", "原cdn", "中转cname-1", "归属", "cname-2", "归属", "检测结果"],
                ["bad-wall.com", "cdn-x"],
                ["ok.com"],
                [],
                ["备注"],
            ],
            "20261122购买": [
                ["域名", "买之前拦截检测", 20261123, 202611022, 20261123, 20261124, "检测", "检测结果"],
                ["bad-pol.com", "", "", "d值", "e值", "", "g值"],
                ["https://ok.com/path"],
                ["bad-wall.com"],
            ],
        })
        sess = FakeSession()
        client = boce.BoceClient("k", sleep=lambda s: None, session=sess)
        sent = []
        with mock.patch.object(main, "send_notify", lambda cfg, lk, t, lines, target=None: sent.append((t, lines))):
            text = main.run_once(cfg, lark=lark, client=client)

        # 去重：bad-wall.com / ok.com / bad-pol.com 共 3 个域名，2 项检测 -> 2 次请求 + 1 次余额
        self.assertEqual(len(sess.calls), 3)

        w15 = dict(lark.writes["id_20261115购买"])
        self.assertEqual(set(w15), {"G2", "G3"})       # 非法域名行 “备注” 不写
        self.assertTrue(w15["G2"].startswith("被墙:被墙 | 污染:正常"))
        w22 = dict(lark.writes["id_20261122购买"])
        self.assertEqual(set(w22), {"H2", "H3", "H4"})
        self.assertTrue(w22["H2"].startswith("被墙:正常 | 污染:被污染"))

        self.assertEqual(len(sent), 1)
        self.assertIn("【20261115购买】异常 1 个\n▌仅被墙  1 个\n    bad-wall.com｜原cdn: cdn-x", text)
        self.assertIn("【20261122购买】异常 2 个\n▌仅被墙  1 个\n    bad-wall.com\n"
                      "▌仅被污染  1 个\n    bad-pol.com｜202611022: d值 | 20261123: e值 | 检测: g值", text)

    def test_skip_known_bad(self):
        cfg = load_cfg()
        lark = FakeLark({
            "20261115购买": [["域名"],
                           ["bad-wall.com", "", "", "", "", "", "被墙:被墙 | 污染:正常 | 2026-12-06 09:00"],
                           ["ok.com", "", "", "", "", "", "被墙:正常 | 污染:正常 | 2026-12-06 09:00"]],
            "20261122购买": [["域名"],
                           ["bad-pol.com", "", "", "", "", "", "", "被墙:正常 | 污染:被污染 | 2026-12-06"],
                           ["x.com", "", "", "", "", "", "", "被墙:疑似被墙 | 污染:正常"]],
        })
        sess = FakeSession()
        client = boce.BoceClient("k", sleep=lambda s: None, session=sess)
        with mock.patch.object(main, "send_notify", lambda *a: None):
            text = main.run_once(cfg, lark=lark, client=client)
        checked = [c[1]["host"] for c in sess.calls if "host" in c[1]]
        self.assertEqual(checked, ["ok.com", "ok.com"])          # 只检测上次正常的域名
        self.assertEqual([c for c, _ in lark.writes["id_20261115购买"]], ["G3"])
        self.assertNotIn("id_20261122购买", lark.writes)          # 已异常的行不改写
        self.assertIn("另有 1 个之前已判定被墙/被污染的域名", text)
        self.assertIn("另有 2 个", text)

        cfg["skip_known_bad"] = {"enabled": False}
        sess2 = FakeSession()
        with mock.patch.object(main, "send_notify", lambda *a: None):
            main.run_once(cfg, lark=lark, client=boce.BoceClient("k", sleep=lambda s: None, session=sess2))
        self.assertEqual(len({c[1]["host"] for c in sess2.calls if "host" in c[1]}), 1)  # 一批 4 个
        self.assertIn("x.com", sess2.calls[-1][1]["host"])

    def test_grouped_sorted(self):
        cfg = load_cfg()
        cdn = "国际-TOFFS"
        lark = FakeLark({
            # 被墙+被污染: bad-pol-zz / bad-pol-aa；仅被墙: bad-wall-x；仅被污染: bad-pol-y
            "20261115购买": [["域名", "原cdn"], ["bad-pol-zz.com", cdn], ["bad-wall-x.com", cdn],
                           ["bad-pol-aa.com", cdn], ["bad-pol-y.com", cdn]],
            "20261122购买": [["域名"]],
        })
        sess = FakeSession(wall_override={"bad-pol-zz.com": 1, "bad-pol-aa.com": 1})
        with mock.patch.object(main, "send_notify", lambda *a: None):
            text = main.run_once(cfg, lark=lark, client=boce.BoceClient("k", sleep=lambda s: None, session=sess))
        self.assertIn("【20261115购买】异常 4 个\n"
                      "▌被墙+被污染  2 个｜原cdn: 国际-TOFFS\n    bad-pol-aa.com\n    bad-pol-zz.com\n"
                      "▌仅被墙  1 个\n    bad-wall-x.com｜原cdn: 国际-TOFFS\n"
                      "▌仅被污染  1 个\n    bad-pol-y.com｜原cdn: 国际-TOFFS\n", text)

    def test_empty_shows_kong(self):
        cfg = load_cfg()
        lark = FakeLark({"20261115购买": [["域名"], ["ok.com"]], "20261122购买": [["域名"]]})
        client = boce.BoceClient("k", sleep=lambda s: None, session=FakeSession())
        with mock.patch.object(main, "send_notify", lambda *a: None):
            text = main.run_once(cfg, lark=lark, client=client)
        self.assertIn("【20261115购买】空", text)
        self.assertIn("【20261122购买】空", text)

    def test_limit(self):
        cfg = copy.deepcopy(load_cfg())
        cfg["boce"]["max_domains_per_run"] = 1
        lark = FakeLark({"20261115购买": [["域名"], ["a.com"], ["b.com"]], "20261122购买": [["域名"]]})
        sess = FakeSession()
        client = boce.BoceClient("k", sleep=lambda s: None, session=sess)
        with self.assertRaises(boce.BoceFatal):
            main.run_once(cfg, lark=lark, client=client, notify=False)
        self.assertEqual(sess.calls, [])

    def test_error_notify_routing(self):
        cfg = load_cfg()
        sent = []
        fake = lambda cfg, lk, target, title, lines: sent.append((target.get("webhook_url"), title, lines)) or True  # noqa: E731
        lark = FakeLark({"20261115购买": [["域名"], ["a.com"], ["b.com"]], "20261122购买": [["域名"]]})
        cfg["boce"]["max_domains_per_run"] = 1
        cfg["notify"]["webhook_url"] = "https://main-hook"
        cfg["lock_file"] = os.path.join(ROOT, "tests", "_test.lock")
        self.addCleanup(lambda: os.path.exists(cfg["lock_file"]) and os.remove(cfg["lock_file"]))
        with mock.patch.object(main, "_send_to", fake), mock.patch.object(main, "make_lark", lambda c: lark):
            # 未配置异常群 -> 不发到任何群（绝不发到结果群），即使旧配置写了 fallback_to_main: true
            cfg["notify"]["error"] = {"webhook_url": "", "fallback_to_main": True}
            main.safe_run(cfg)
            self.assertEqual(sent, [])
            # 配置了异常群 -> 只发到异常群
            cfg["notify"]["error"] = {"webhook_url": "https://err-hook"}
            main.safe_run(cfg)
            self.assertEqual([x[0] for x in sent], ["https://err-hook"])
            body = "\n".join(l[0]["text"] for l in sent[-1][2])
            self.assertIn("max_domains_per_run", body)
            self.assertIn("阶段：检测前安全检查（域名数上限）", body)

    def test_send_results_off(self):
        cfg = load_cfg()
        cfg["notify"]["send_results"] = False
        lark = FakeLark({"20261115购买": [["域名"], ["bad-wall.com"]], "20261122购买": [["域名"]]})
        sent = []
        with mock.patch.object(main, "send_notify", lambda *a: sent.append(a)):
            main.run_once(cfg, lark=lark, client=boce.BoceClient("k", sleep=lambda s: None, session=FakeSession()))
        self.assertEqual(sent, [])
        self.assertIn("G2", dict(lark.writes["id_20261115购买"]))   # 照常回写

    def test_no_notify_still_sends_error(self):
        cfg = load_cfg()
        cfg["boce"]["max_domains_per_run"] = 0
        cfg["notify"]["error"] = {"webhook_url": "https://err-hook"}
        cfg["lock_file"] = os.path.join(ROOT, "tests", "_test2.lock")
        self.addCleanup(lambda: os.path.exists(cfg["lock_file"]) and os.remove(cfg["lock_file"]))
        lark = FakeLark({"20261115购买": [["域名"], ["a.com"]], "20261122购买": [["域名"]]})
        sent = []
        fake = lambda cfg, lk, target, title, lines: sent.append(target.get("webhook_url")) or True  # noqa: E731
        with mock.patch.object(main, "_send_to", fake), mock.patch.object(main, "make_lark", lambda c: lark):
            main.safe_run(cfg, notify=False)                       # --no-notify
            self.assertEqual(sent, ["https://err-hook"])
            main.safe_run(cfg, error_notify=False, notify=False)   # --silent
            self.assertEqual(sent, ["https://err-hook"])

    def test_next_run(self):
        cfg = load_cfg()
        z = main.tz(cfg)
        now = dt.datetime(2026, 12, 7, 10, 0, tzinfo=z)
        self.assertEqual(main.next_run(cfg, now), dt.datetime(2026, 12, 7, 21, 0, tzinfo=z))
        now = dt.datetime(2026, 12, 7, 22, 0, tzinfo=z)
        self.assertEqual(main.next_run(cfg, now), dt.datetime(2026, 12, 8, 9, 0, tzinfo=z))
        cfg["schedule"]["interval_minutes"] = 120
        self.assertEqual(main.next_run(cfg, now), now + dt.timedelta(hours=2))


if __name__ == "__main__":
    unittest.main()
