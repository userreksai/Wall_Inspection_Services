"""Lark / 飞书 开放平台接口的最小封装：读写电子表格、发群消息、自定义机器人 webhook。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlparse

import requests

log = logging.getLogger("lark")


class LarkError(RuntimeError):
    """code: Lark 返回的错误码；"network" = 网络错误/超时；"http" = 返回的不是 JSON（如 5xx 网关错误）"""

    def __init__(self, msg: str, code: Any = None):
        super().__init__(msg)
        self.code = code


def col_letter(n: int) -> str:
    """1 -> A, 27 -> AA"""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def col_index(letter: str) -> int:
    """A -> 1, AA -> 27"""
    n = 0
    for ch in letter.strip().upper():
        if not "A" <= ch <= "Z":
            raise ValueError(f"非法列名: {letter!r}")
        n = n * 26 + (ord(ch) - 64)
    return n


def cell_text(v: Any) -> str:
    """把单元格值转成纯文本。链接 / @人 / 富文本单元格返回的是 dict 或 list。"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        return str(v)
    if isinstance(v, dict):
        for k in ("text", "link", "name", "value"):
            if v.get(k):
                return str(v[k]).strip()
        return ""
    if isinstance(v, list):
        return "".join(cell_text(x) for x in v).strip()
    return str(v).strip()


def normalize_base_url(url: str) -> str:
    """只保留 协议+域名，并把企业租户域名换成开放平台域名：
    https://xxx.larksuite.com/sheets/abc   -> https://open.larksuite.com
    https://open.larksuite.com/open-apis/  -> https://open.larksuite.com
    open.feishu.cn                         -> https://open.feishu.cn
    """
    url = (url or "").strip() or "https://open.larksuite.com"
    if "://" not in url:
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower()
    if host == "larksuite.com" or host.endswith(".larksuite.com"):
        host = "open.larksuite.com"
    elif host == "feishu.cn" or host.endswith(".feishu.cn"):
        host = "open.feishu.cn"
    elif host == "larkoffice.com" or host.endswith(".larkoffice.com"):
        host = "open.larkoffice.com"
    if not host:
        raise LarkError(f"lark.base_url 配置不正确: {url!r}")
    return f"https://{host}"


class LarkAPI:
    def __init__(self, app_id: str, app_secret: str,
                 base_url: str = "https://open.larksuite.com", timeout: int = 30):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base = normalize_base_url(base_url)
        if self.base.rstrip("/") != (base_url or "").strip().rstrip("/"):
            log.info("lark.base_url %r 已规范为 %s", base_url, self.base)
        if not app_id or app_id.startswith("cli_xxx") or not app_secret or app_secret.startswith("xxx"):
            raise LarkError("lark.app_id / lark.app_secret 未配置")
        self.timeout = timeout
        self._token: Optional[str] = None
        self._token_exp = 0.0
        self.s = requests.Session()

    # ---------- 鉴权 ----------
    def token(self) -> str:
        if self._token and time.time() < self._token_exp - 120:
            return self._token
        url = f"{self.base}/open-apis/auth/v3/tenant_access_token/internal"
        try:
            r = self.s.post(url, json={"app_id": self.app_id, "app_secret": self.app_secret},
                            timeout=self.timeout)
        except requests.RequestException as e:
            raise LarkError(f"获取 tenant_access_token 失败: 无法连接 {url}: {e}") from e
        try:
            data = r.json()
        except ValueError:
            raise LarkError(f"获取 tenant_access_token 失败: POST {url} 返回 HTTP {r.status_code}，"
                            f"内容: {r.text[:200]!r}。请检查 lark.base_url（Lark 国际版 "
                            f"https://open.larksuite.com，飞书 https://open.feishu.cn）以及服务器能否访问该地址")
        if data.get("code") != 0:
            raise LarkError(f"获取 tenant_access_token 失败: POST {url} 返回 {data}。"
                            f"请检查 lark.app_id / lark.app_secret 是否正确、应用是否已发布")
        self._token = data["tenant_access_token"]
        self._token_exp = time.time() + int(data.get("expire", 7200))
        return self._token

    def _req(self, method: str, path: str, **kw) -> Dict[str, Any]:
        last = ""
        for attempt in range(3):
            headers = {"Authorization": f"Bearer {self.token()}",
                       "Content-Type": "application/json; charset=utf-8"}
            try:
                r = self.s.request(method, f"{self.base}{path}", headers=headers,
                                   timeout=self.timeout, **kw)
                data = r.json()
            except (requests.RequestException, ValueError) as e:
                last = str(e)
                time.sleep(2 * (attempt + 1))
                continue
            code = data.get("code")
            if code == 0:
                return data
            last = f"code={code} msg={data.get('msg')}"
            if code in (99991663, 99991664, 99991661, 99991668):  # token 失效，刷新重试
                self._token = None
                continue
            if code in (99991400, 90217) and attempt < 2:  # 频率限制
                time.sleep(3 * (attempt + 1))
                continue
            raise LarkError(f"{method} {path} 返回错误: {last}", code)
        raise LarkError(f"{method} {path} 多次重试失败: {last}", "network")

    # ---------- 表格 ----------
    def list_sheets(self, spreadsheet_token: str) -> List[Dict[str, Any]]:
        data = self._req("GET", f"/open-apis/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query")
        return data.get("data", {}).get("sheets", [])

    def find_sheet(self, spreadsheet_token: str, title: str) -> Dict[str, Any]:
        sheets = self.list_sheets(spreadsheet_token)
        norm = lambda s: "".join((s or "").split())  # noqa: E731  忽略空格
        for sh in sheets:
            if norm(sh.get("title")) == norm(title):
                return sh
        names = ", ".join(sh.get("title", "") for sh in sheets)
        raise LarkError(f"表格中找不到工作表 “{title}”。现有工作表: {names}")

    def read_range(self, spreadsheet_token: str, rng: str) -> List[List[Any]]:
        data = self._req(
            "GET",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values/{quote(rng, safe='!:')}",
            params={"valueRenderOption": "FormattedValue",
                    "dateTimeRenderOption": "FormattedString"},
        )
        return data.get("data", {}).get("valueRange", {}).get("values") or []

    def write_cells(self, spreadsheet_token: str, sheet_id: str,
                    cells: Sequence[Tuple[str, str]], chunk: int = 100) -> None:
        """cells: [("G5", "文本"), ...]，每个单元格单独一个 range，不会碰到其它行。"""
        cells = list(cells)
        for i in range(0, len(cells), chunk):
            part = cells[i:i + chunk]
            body = {"valueRanges": [
                {"range": f"{sheet_id}!{ref}:{ref}", "values": [[text]]} for ref, text in part
            ]}
            self._req("POST", f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values_batch_update",
                      json=body)

    # ---------- 群消息 ----------
    def send_post(self, chat_id: str, title: str, lines: List[List[Dict[str, Any]]]) -> None:
        content = {"zh_cn": {"title": title, "content": lines}}
        body = {"receive_id": chat_id, "msg_type": "post",
                "content": json.dumps(content, ensure_ascii=False)}
        self._req("POST", "/open-apis/im/v1/messages",
                  params={"receive_id_type": "chat_id"}, json=body)

    def list_my_chats(self) -> List[Dict[str, Any]]:
        """机器人所在的群列表，用来查 chat_id"""
        out: List[Dict[str, Any]] = []
        token = None
        while True:
            params: Dict[str, Any] = {"page_size": 100}
            if token:
                params["page_token"] = token
            data = self._req("GET", "/open-apis/im/v1/chats", params=params).get("data", {})
            out.extend(data.get("items") or [])
            token = data.get("page_token")
            if not data.get("has_more") or not token:
                return out


# ---------- 自定义机器人 webhook ----------
def send_webhook(url: str, title: str, lines: List[List[Dict[str, Any]]],
                 secret: str = "", timeout: int = 15) -> None:
    body: Dict[str, Any] = {
        "msg_type": "post",
        "content": {"post": {"zh_cn": {"title": title, "content": lines}}},
    }
    if secret:
        ts = str(int(time.time()))
        key = f"{ts}\n{secret}".encode("utf-8")
        body["timestamp"] = ts
        body["sign"] = base64.b64encode(hmac.new(key, b"", digestmod=hashlib.sha256).digest()).decode()
    try:
        r = requests.post(url, json=body, timeout=timeout)
    except requests.RequestException as e:
        raise LarkError(f"webhook 网络错误: {e}", "network")
    try:
        data = r.json()
    except ValueError:
        raise LarkError(f"webhook 返回非 JSON: HTTP {r.status_code}", "http")
    code = data.get("code", data.get("StatusCode", 0))
    if code not in (0, None):
        raise LarkError(f"webhook 发送失败: {data}", code)
