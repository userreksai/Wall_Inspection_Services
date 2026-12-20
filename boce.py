"""boce.com 拨测 API 封装：被墙检测(wall)、污染检测(pollute)、波点余额(balance)。

接口文档：
  被墙(拦截)检测  https://www.boce.com/document/api/146/136   GET /v3/task/create/wall?key=&host=a.com,b.com
  污染检测        https://www.boce.com/document/api/144/134   GET /v3/task/create/pollute?key=&host=a.com,b.com
  波点查询        https://www.boce.com/document/api/154/155   GET /v3/balance?key=
  公共错误码      https://www.boce.com/document/api/70/73

这两个接口是“同步”接口：一次请求直接返回 {"error_code":0,"data":{"a.com":1}}，没有 task_id，
不需要也无法轮询。因此“防止吃额度”的关键是：
  * 所有请求串行，两次请求之间至少间隔 min_interval_seconds 秒；
  * 每次最多 batch_size 个域名；
  * 拿到返回值就立刻发下一批，不额外等待；
  * 只有拿不到结果的域名（平台返回里缺这个域名 / 被墙检测“暂无资源”(状态 3)）才等待后单独重试，次数有上限；
  * 超时 / 网络错误默认**不重发**（请求可能已经被平台受理并扣费），retry_on_network_error=true 时按上一条一起等待重试；
  * 波点不足 / 鉴权失败立即停止整轮检测。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

import requests

log = logging.getLogger("boce")

WALL = "wall"
POLLUTE = "pollute"

KIND_NAME = {WALL: "被墙检测", POLLUTE: "污染检测"}

# 状态码 -> 文字
WALL_STATUS = {0: "正常", 1: "被墙", 2: "疑似被墙", 3: "暂无资源", 4: "域名格式错误"}
POLLUTE_STATUS = {-1: "未注册", 0: "正常", 1: "被污染"}

# 判定为“有问题、需要通知”的状态
WALL_BAD = {1, 2}
POLLUTE_BAD = {1}

ERROR_CODES = {
    -1: "节点异常",
    1: "鉴权失败（BOCE_KEY 错误）",
    2: "参数错误",
    3: "波点不足或波点未配置",
    4: "生成任务id失败或任务id失效",
}


class BoceFatal(RuntimeError):
    """必须立即停止整轮检测的错误（鉴权失败、波点不足）。"""


@dataclass
class CheckResult:
    code: Optional[int] = None      # 平台返回的状态码；None 表示没拿到结果
    error: str = ""                 # 没拿到结果的原因

    def text(self, kind: str) -> str:
        if self.code is None:
            return self.error or "检测失败"
        table = WALL_STATUS if kind == WALL else POLLUTE_STATUS
        return table.get(self.code, f"未知状态({self.code})")

    def is_bad(self, kind: str) -> bool:
        if self.code is None:
            return False
        return self.code in (WALL_BAD if kind == WALL else POLLUTE_BAD)

    @property
    def failed(self) -> bool:
        return self.code is None


def _lookup(data: Dict[str, int], host: str) -> Optional[int]:
    if not isinstance(data, dict):
        return None
    low = {str(k).strip().lower(): v for k, v in data.items()}
    for k in (host, "www." + host, host[4:] if host.startswith("www.") else None):
        if k and k in low:
            try:
                return int(low[k])
            except (TypeError, ValueError):
                return None
    return None


class BoceClient:
    def __init__(self, key: str, base_url: str = "https://api.boce.com/v3",
                 timeout: int = 180, min_interval_seconds: float = 15,
                 batch_size: int = 10, no_resource_retries: int = 1,
                 no_resource_retry_delay: float = 60,
                 retry_on_network_error: bool = False,
                 no_result_retries: int = 1, no_result_retry_delay: float = 30,
                 confirm_bad: bool = False, confirm_delay: float = 60,
                 sleep: Callable[[float], None] = time.sleep,
                 session: Optional[requests.Session] = None):
        if not key or key.startswith("xxx"):
            raise BoceFatal("未配置 boce.key (BOCE_KEY)")
        self.key = key
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval = max(float(min_interval_seconds), 0.0)
        self.batch_size = max(1, min(int(batch_size), 20))
        self.no_resource_retries = max(0, int(no_resource_retries))
        self.no_resource_retry_delay = float(no_resource_retry_delay)
        self.retry_on_network_error = retry_on_network_error
        self.no_result_retries = max(0, int(no_result_retries))
        self.no_result_retry_delay = float(no_result_retry_delay)
        self.confirm_bad = bool(confirm_bad)
        self.confirm_delay = float(confirm_delay)
        self._sleep = sleep
        self._last = 0.0
        self.s = session or requests.Session()
        self.calls = 0  # 本进程发出的检测请求数（便于日志里核对扣费）

    # ---------- 节流 ----------
    def _throttle(self) -> None:
        wait = self._last + self.min_interval - time.monotonic()
        if wait > 0:
            self._sleep(wait)

    def _get(self, path: str, params: Dict[str, str]) -> Dict:
        self._throttle()
        try:
            r = self.s.get(f"{self.base}/{path}", params=params, timeout=self.timeout)
        finally:
            self._last = time.monotonic()  # 以请求结束时间为准再间隔，避免平台积压
        try:
            return r.json()
        except ValueError:
            raise requests.RequestException(f"HTTP {r.status_code} 非 JSON 响应")

    # ---------- 余额 ----------
    def balance(self) -> Dict:
        data = self._get("balance", {"key": self.key})
        code = data.get("error_code")
        if code != 0:
            msg = data.get("error") or ERROR_CODES.get(code, "")
            raise BoceFatal(f"查询波点失败: error_code={code} {msg}")
        return data.get("data") or {}

    # ---------- 检测 ----------
    def _call(self, kind: str, hosts: List[str]) -> Dict[str, CheckResult]:
        """发一次请求。网络错误/超时在这里不重发，是否重试由 check() 统一决定。"""
        self.calls += 1
        log.info("boce %s 请求 #%d：%d 个域名 %s", kind, self.calls, len(hosts), ",".join(hosts))
        try:
            data = self._get(f"task/create/{kind}", {"key": self.key, "host": ",".join(hosts)})
        except requests.Timeout:
            log.warning("boce %s 请求超时(%ss)：%s", kind, self.timeout, hosts)
            return {h: CheckResult(None, "检测超时") for h in hosts}
        except requests.RequestException as e:
            log.warning("boce %s 请求失败：%s", kind, e)
            return {h: CheckResult(None, "请求失败") for h in hosts}
        code = data.get("error_code")
        log.info("boce %s 返回：error_code=%s data=%s", kind, code, data.get("data"))  # 原始返回，便于核对误报
        if code == 0:
            payload = data.get("data")
            if isinstance(payload, list):  # 兼容文档中写的“数组”格式
                merged: Dict[str, int] = {}
                for it in payload:
                    if isinstance(it, dict):
                        merged.update(it)
                payload = merged
            out = {}
            for h in hosts:
                c = _lookup(payload or {}, h)
                out[h] = CheckResult(c, "" if c is not None else "无返回结果")
            return out
        msg = data.get("error") or ERROR_CODES.get(code, "")
        if code in (1, 3):
            raise BoceFatal(f"boce 返回 error_code={code} {msg}")
        if code == 2 and len(hosts) > 1:
            # 参数错误多半是某个域名格式不对，拆开逐个检测，找出是哪个
            log.warning("boce %s 参数错误，拆分为单个域名重试：%s", kind, msg)
            out = {}
            for h in hosts:
                out.update(self._call(kind, [h]))
            return out
        log.warning("boce %s 返回 error_code=%s %s", kind, code, msg)
        return {h: CheckResult(None, f"平台错误({code}{' ' + msg if msg else ''})") for h in hosts}

    def check(self, kind: str, hosts: List[str],
              progress: Optional[Callable[[int, int], None]] = None) -> Dict[str, CheckResult]:
        assert kind in (WALL, POLLUTE)
        results: Dict[str, CheckResult] = {}
        for i in range(0, len(hosts), self.batch_size):
            batch = hosts[i:i + self.batch_size]
            results.update(self._call(kind, batch))
            if progress:
                progress(min(i + self.batch_size, len(hosts)), len(hosts))

        # 被墙检测状态 3 = 暂无资源，请重试：等一会儿只重试这些域名
        if kind == WALL:
            self._retry(kind, results, lambda r: r.code == 3, self.no_resource_retries,
                        self.no_resource_retry_delay, "暂无资源")

        # 拿不到返回值的域名：平台返回里缺这个域名；以及（retry_on_network_error=true 时）超时/请求失败
        def missing(r: CheckResult) -> bool:
            if r.code is not None:
                return False
            if r.error == "无返回结果":
                return True
            return self.retry_on_network_error and r.error in ("检测超时", "请求失败")
        self._retry(kind, results, missing, self.no_result_retries, self.no_result_retry_delay, "未拿到结果")

        # 复核：判为 被墙/疑似被墙/被污染 的域名，等一会儿再单独测一次，以复核结果为准，减少偶发误报。
        # 复核没拿到结果（超时等）时保留第一次的结论。只对异常域名多扣一次波点。
        if self.confirm_bad:
            bad = [h for h, r in results.items() if r.is_bad(kind)]
            if bad:
                log.info("%s：%d 个域名判为异常，%ss 后复核：%s", KIND_NAME[kind], len(bad), self.confirm_delay,
                         ",".join(bad))
                self._sleep(self.confirm_delay)
                again: Dict[str, CheckResult] = {}
                for i in range(0, len(bad), self.batch_size):
                    again.update(self._call(kind, bad[i:i + self.batch_size]))
                for h in bad:
                    r2 = again.get(h)
                    if r2 is None or r2.code is None:
                        log.info("%s 复核 %s 未拿到结果，保留首次结论：%s", KIND_NAME[kind], h, results[h].text(kind))
                        continue
                    if r2.code != results[h].code:
                        log.warning("%s 复核 %s：首次 %s，复核 %s，以复核为准", KIND_NAME[kind], h,
                                    results[h].text(kind), r2.text(kind))
                    results[h] = r2
        return results

    def _retry(self, kind: str, results: Dict[str, CheckResult], need: Callable[[CheckResult], bool],
               times: int, delay: float, why: str) -> None:
        for n in range(times):
            pending = [h for h, r in results.items() if need(r)]
            if not pending:
                return
            log.info("%s：%d 个域名%s，%ss 后第 %d 次重试", KIND_NAME[kind], len(pending), why, delay, n + 1)
            self._sleep(delay)
            for i in range(0, len(pending), self.batch_size):
                results.update(self._call(kind, pending[i:i + self.batch_size]))
