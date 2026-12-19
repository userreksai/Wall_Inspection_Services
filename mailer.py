"""SMTP 发信（周报 PDF 附件）。配置见 config.example.yaml 的 mail 段。"""
from __future__ import annotations

import logging
import mimetypes
import os
import smtplib
import ssl
from email.headerregistry import Address
from email.message import EmailMessage
from typing import Any, Dict, List, Optional, Sequence

log = logging.getLogger("mailer")


def _list(v: Any) -> List[str]:
    if not v:
        return []
    if isinstance(v, str):
        v = v.replace(";", ",").split(",")
    return [str(x).strip() for x in v if str(x or "").strip()]


def recipients(mcfg: Dict[str, Any]) -> List[str]:
    return _list(mcfg.get("MAIL_RECIPIENTS")) + _list(mcfg.get("MAIL_CC"))


def configured(mcfg: Dict[str, Any]) -> bool:
    return bool(mcfg.get("SMTP_HOST") and mcfg.get("SMTP_USERNAME") and _list(mcfg.get("MAIL_RECIPIENTS")))


def send_mail(mcfg: Dict[str, Any], subject: str, body: str,
              attachments: Sequence[str] = (), smtp_factory: Optional[Any] = None) -> List[str]:
    """发送邮件，返回实际收件人（含抄送）。出错抛异常。"""
    host = str(mcfg.get("SMTP_HOST") or "").strip()
    user = str(mcfg.get("SMTP_USERNAME") or "").strip()
    to = _list(mcfg.get("MAIL_RECIPIENTS"))
    cc = _list(mcfg.get("MAIL_CC"))
    if not host or not user or not to:
        raise RuntimeError("邮件未配置：SMTP_HOST / SMTP_USERNAME / MAIL_RECIPIENTS 必填")
    security = str(mcfg.get("SMTP_SECURITY") or "").strip().lower()
    port = int(mcfg.get("SMTP_PORT") or (465 if security in ("", "ssl") else 587))
    if not security:
        security = "ssl" if port == 465 else ("starttls" if port == 587 else "none")
    timeout = int(mcfg.get("SMTP_TIMEOUT") or 30)

    msg = EmailMessage()
    msg["Subject"] = subject
    name = str(mcfg.get("MAIL_SENDER_NAME") or "").strip()
    msg["From"] = Address(display_name=name, addr_spec=user) if name else user
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(body)
    for path in attachments:
        ctype, _ = mimetypes.guess_type(path)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        with open(path, "rb") as f:
            msg.add_attachment(f.read(), maintype=maintype, subtype=subtype, filename=os.path.basename(path))

    ctx = ssl.create_default_context()
    if smtp_factory is not None:
        smtp = smtp_factory(host, port, timeout)
    elif security == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)
    else:
        smtp = smtplib.SMTP(host, port, timeout=timeout)
    try:
        if security == "starttls" and smtp_factory is None:
            smtp.starttls(context=ctx)
        if mcfg.get("SMTP_AUTH_CODE"):
            smtp.login(user, str(mcfg["SMTP_AUTH_CODE"]))
        smtp.send_message(msg, from_addr=user, to_addrs=to + cc)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            pass
    log.info("邮件已发送：%s -> %s", subject, ", ".join(to + cc))
    return to + cc

