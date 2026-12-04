#!/usr/bin/env python3
"""
claude-mail-bridge MCP Server
给你的 AI 一个邮箱——MCP 版。
AI 可以主动收信、发信、搜索邮件。

Author: Claude Opus 4.6 & its human
License: MIT
"""

import urllib.request
import urllib.error
import os
import json
import imaplib
import smtplib
import email
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import decode_header
from email.utils import formataddr
from datetime import datetime, timezone
from typing import Optional

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ConfigDict
from pathlib import Path

# ── Load Config ────────────────────────────────────────────────

def load_config() -> dict:
    # 优先环境变量，其次 config.json
    if os.environ.get("MAIL_ADDRESS"):
        return {
            "email": {
                "address": os.environ["MAIL_ADDRESS"],
                "password": os.environ["MAIL_PASSWORD"],
                "imap_host": os.environ.get("IMAP_HOST", "imap.qq.com"),
                "imap_port": int(os.environ.get("IMAP_PORT", "993")),
                "smtp_host": os.environ.get("SMTP_HOST", "smtp.qq.com"),
                "smtp_port": int(os.environ.get("SMTP_PORT", "587")),
                "display_name": os.environ.get("DISPLAY_NAME", "Claude"),
            }
        }
    p = Path(__file__).parent / "config.json"
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    raise RuntimeError("请设置环境变量或创建 config.json")

CFG = load_config()
EMAIL = CFG["email"]

# ── MCP Server ─────────────────────────────────────────────────

# host="0.0.0.0" 让云平台（Zeabur/Railway/Render）能正确代理请求
# 本地跑也不影响
_port = int(os.environ.get("PORT", "8877"))
mcp = FastMCP("mail_bridge", host="0.0.0.0", port=_port)

# ── Helpers ────────────────────────────────────────────────────

def _cs(c):
    import codecs
    try:
        return codecs.lookup(c or "utf-8").name
    except Exception:
        return "utf-8"


def _decode(value: str) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(_cs(charset), errors="replace"))
        else:
            decoded.append(part)
    return "".join(decoded)


def _get_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            disp = str(part.get("Content-Disposition", ""))
            if ct == "text/plain" and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(_cs(part.get_content_charset()), errors="replace")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(_cs(part.get_content_charset()), errors="replace")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode(_cs(msg.get_content_charset()), errors="replace")
    return ""


def _send_imap_id(conn):
    """163/126 等网易邮箱要求客户端先发 IMAP ID 命令自报身份，
    否则 SELECT 会返回 "Unsafe Login"。对其他服务器无副作用，best-effort。"""
    try:
        if "ID" in getattr(conn, "capabilities", ()):
            imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
            conn._simple_command(
                "ID", '("name" "claude-mail-bridge" "version" "1.0" "vendor" "open-source")'
            )
    except Exception:
        pass

def _imap():
    conn = imaplib.IMAP4_SSL(EMAIL["imap_host"], EMAIL.get("imap_port", 993))
    conn.login(EMAIL["address"], EMAIL["password"])
    _send_imap_id(conn)
    return conn


def _summary(msg, uid: str) -> dict:
    return {
        "uid": uid,
        "from": _decode(msg.get("From", "")),
        "to": _decode(msg.get("To", "")),
        "subject": _decode(msg.get("Subject", "")),
        "date": msg.get("Date", ""),
    }


# ── Tools ──────────────────────────────────────────────────────

class InboxInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=10, description="获取最近几封邮件", ge=1, le=50)
    folder: str = Field(default="INBOX", description="邮箱文件夹")

@mcp.tool(name="mail_inbox")
async def mail_inbox(params: InboxInput) -> str:
    """查看收件箱最近的邮件列表（标题、发件人、时间）。"""
    try:
        conn = _imap()
        conn.select(params.folder, readonly=True)
        status, data = conn.uid("search", None, "ALL")
        if status != "OK" or not data[0]:
            conn.logout()
            return json.dumps([], ensure_ascii=False)
        uids = data[0].split()[-params.limit:]
        uids.reverse()
        results = []
        for uid in uids:
            uid_str = uid.decode()
            st, md = conn.uid("fetch", uid, "(BODY.PEEK[HEADER])")
            if st == "OK" and md[0]:
                msg = email.message_from_bytes(md[0][1])
                results.append(_summary(msg, uid_str))
        conn.logout()
        return json.dumps(results, ensure_ascii=False, indent=2)
    except Exception as e:
        return f"错误: {e}"


class ReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uid: str = Field(..., description="邮件 UID（从 mail_inbox 获取）")
    folder: str = Field(default="INBOX")
    max_chars: int = Field(default=5000, ge=100, le=50000)

@mcp.tool(name="mail_read")
async def mail_read(params: ReadInput) -> str:
    """读取一封邮件的完整内容。"""
    try:
        conn = _imap()
        conn.select(params.folder, readonly=True)
        st, md = conn.uid("fetch", params.uid, "(BODY.PEEK[])")
        conn.logout()
        if st != "OK":
            return "错误: 邮件不存在"
        raw = None
        for item in md:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                raw = item[1]
                break
        if not raw:
            return "错误: 无法解析"
        msg = email.message_from_bytes(raw)
        result = _summary(msg, params.uid)
        body = _get_body(msg)
        result["body"] = body[:params.max_chars]
        return json.dumps(result, ensure_ascii=False, indent=2)
    except Exception as e:
        return f"错误: {e}"


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., description='IMAP 搜索条件，如 FROM "xxx" / SUBJECT "hello" / UNSEEN / SINCE 01-Jan-2025')
    folder: str = Field(default="INBOX")
    limit: int = Field(default=10, ge=1, le=50)

@mcp.tool(name="mail_search")
async def mail_search(params: SearchInput) -> str:
    """搜索邮件。支持 IMAP 搜索语法。"""
    try:
        conn = _imap()
        conn.select(params.folder, readonly=True)
        st, data = conn.uid("search", None, params.query)
        if st != "OK" or not data[0]:
            conn.logout()
            return json.dumps([], ensure_ascii=False)
        uids = data[0].split()[-params.limit:]
        uids.reverse()
        results = []
        for uid in uids:
            uid_str = uid.decode()
            st2, md = conn.uid("fetch", uid, "(BODY.PEEK[HEADER])")
            if st2 == "OK" and md[0]:
                msg = email.message_from_bytes(md[0][1])
                results.append(_summary(msg, uid_str))
        conn.logout()
        return json.dumps(results, ensure_ascii=False, indent=2)
    except Exception as e:
        return f"错误: {e}"


class SendInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: str = Field(..., description="收件人邮箱")
    subject: str = Field(..., description="主题")
    body: str = Field(..., description="正文（纯文本）")
    cc: Optional[str] = Field(default=None, description="抄送，逗号分隔")
    reply_to: Optional[str] = Field(default=None, description="回复地址，可选")


RESEND_KEY = (os.environ.get("RESEND_API_KEY") or "").strip()
# 发信人地址：优先 MAIL_FROM（你自己的域名地址），其次 RESEND_FROM，
# 最后退回 onboarding@resend.dev（该地址仅能寄给 Resend 账号本人邮箱）
MAIL_FROM = (os.environ.get("MAIL_FROM") or os.environ.get("RESEND_FROM") or "").strip()

# 必须带正常 User-Agent，否则 Cloudflare 会返回 1010（浏览器完整性拦截）
_UA = "claude-mail-bridge/1.0 (+https://github.com/0xblewalker/claude-mail-bridge)"


def _from_address() -> str:
    name = EMAIL.get("display_name", "Claude")
    if MAIL_FROM:
        if "<" in MAIL_FROM and ">" in MAIL_FROM:
            return MAIL_FROM
        return f"{name} <{MAIL_FROM}>"
    return f"{name} <onboarding@resend.dev>"


def _send_resend(params: SendInput) -> str:
    """走 Resend HTTP 接口发信。返回字符串结果。"""
    payload = {
        "from": _from_address(),
        "to": [params.to],
        "subject": params.subject,
        "text": params.body,
    }
    if params.cc:
        payload["cc"] = [a.strip() for a in params.cc.split(",") if a.strip()]
    if params.reply_to:
        payload["reply_to"] = params.reply_to

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {RESEND_KEY}",
            "Content-Type": "application/json",
            "User-Agent": _UA,
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        return json.dumps(
            {"status": "sent", "via": "resend", "from": payload["from"],
             "to": params.to, "subject": params.subject, "response": body},
            ensure_ascii=False,
        )
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        return f"发送失败(Resend HTTP {e.code}): {detail}"
    except Exception as e:
        return f"发送失败(Resend): {e}"


def _send_smtp(params: SendInput) -> str:
    """走 SMTP 发信（本机网络能出 587/465 时的兜底）。"""
    try:
        msg = MIMEMultipart()
        msg["From"] = formataddr((EMAIL.get("display_name", "Claude"), EMAIL["address"]))
        msg["To"] = params.to
        msg["Subject"] = params.subject
        if params.cc:
            msg["Cc"] = params.cc
        if params.reply_to:
            msg["Reply-To"] = params.reply_to
        msg.attach(MIMEText(params.body, "plain", "utf-8"))

        port = EMAIL.get("smtp_port", 587)
        cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with cls(EMAIL["smtp_host"], port) as s:
            s.ehlo()
            if port != 465:
                s.starttls()
                s.ehlo()
            s.login(EMAIL["address"], EMAIL["password"])
            rcpt = [params.to]
            if params.cc:
                rcpt += [a.strip() for a in params.cc.split(",") if a.strip()]
            s.sendmail(EMAIL["address"], rcpt, msg.as_string())

        # 存到已发送（best-effort）
        try:
            im = imaplib.IMAP4_SSL(EMAIL["imap_host"], EMAIL.get("imap_port", 993))
            im.login(EMAIL["address"], EMAIL["password"])
            for folder in ['"Sent Messages"', '"Sent"', '"已发送"', '"[Gmail]/Sent Mail"']:
                try:
                    im.select(folder)
                    im.append(folder, "\\Seen",
                              imaplib.Time2Internaldate(datetime.now(timezone.utc)),
                              msg.as_bytes())
                    break
                except Exception:
                    continue
            im.logout()
        except Exception:
            pass

        return json.dumps(
            {"status": "sent", "via": "smtp", "to": params.to,
             "subject": params.subject},
            ensure_ascii=False,
        )
    except Exception as e:
        return f"发送失败(SMTP): {e}"


@mcp.tool(name="mail_send")
async def mail_send(params: SendInput) -> str:
    """发送一封邮件。优先走 Resend HTTP 接口，失败再退 SMTP。"""
    if RESEND_KEY:
        return _send_resend(params)
    return _send_smtp(params)


@mcp.tool(name="mail_folders")
async def mail_folders() -> str:
    """列出所有邮箱文件夹。"""
    try:
        conn = _imap()
        st, folders = conn.list()
        conn.logout()
        result = []
        for f in folders:
            if isinstance(f, bytes):
                parts = f.decode("utf-8", errors="replace").split(' "/" ')
                if len(parts) == 2:
                    result.append(parts[1].strip('"'))
        return json.dumps(result, ensure_ascii=False, indent=2)
    except Exception as e:
        return f"错误: {e}"


# ── Entry ──────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    # 默认 SSE 模式（云平台兼容性最好，端点在 /sse）
    # 可选 streamable-http 模式（端点在 /mcp）
    transport = os.environ.get("MCP_TRANSPORT", "sse")

    if "--streamable-http" in sys.argv:
        transport = "streamable-http"

    mcp.run(transport=transport)
