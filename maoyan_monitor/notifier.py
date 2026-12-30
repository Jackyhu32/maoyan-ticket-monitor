"""Notification dispatcher centered on iPhone Bark urgent push alerts."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from .config import AppConfig, ProjectPaths


logger = logging.getLogger("maoyan_monitor")
CALLMEBOT_ENDPOINT = "https://api.callmebot.com/start.php"


def build_bark_payload(
    config: AppConfig,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
) -> Dict[str, Any]:
    """Build Bark POST JSON payload."""
    payload: Dict[str, Any] = {
        "title": title,
        "body": body,
        "group": config.bark_group or "猫眼电影监控",
        "isArchive": "1",
    }
    if urgent:
        payload["level"] = config.bark_level or "timeSensitive"
        if config.bark_call:
            payload["call"] = "1"
        if config.bark_sound:
            payload["sound"] = config.bark_sound
    else:
        payload["level"] = "timeSensitive"

    if url:
        payload["url"] = url
    return payload


def send_bark(
    config: AppConfig,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
    timeout: float = 10.0,
    retries: int = 1,
    retry_delay: float = 2.0,
) -> Tuple[bool, str]:
    """Send a push notification to Bark and validate JSON code == 200."""
    base = (config.bark_url or "").strip().rstrip("/")
    if not base:
        return False, "bark_url is not configured."

    payload = build_bark_payload(config, title, body, url=url, urgent=urgent)
    attempts = 1 + max(0, retries)
    last_err = "unknown error"

    for attempt in range(attempts):
        try:
            resp = requests.post(base, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            last_err = str(exc)
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)
            continue

        body_preview = (resp.text or "").strip().replace("\r", " ").replace("\n", " ")[:200]
        if not resp.ok:
            last_err = f"HTTP {resp.status_code}: {body_preview}"
            if resp.status_code >= 500 and attempt + 1 < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay)
                continue
            return False, last_err

        try:
            data = resp.json()
        except ValueError:
            return False, f"HTTP {resp.status_code} non-JSON response: {body_preview}"

        if isinstance(data, dict) and data.get("code") == 200:
            msg = str(data.get("message") or "").strip()
            ts = data.get("timestamp")
            ts_part = f", ts={ts}" if ts is not None else ""
            return True, f"HTTP {resp.status_code} code=200 ({msg or 'success'}{ts_part})"

        code = data.get("code") if isinstance(data, dict) else None
        msg = str(data.get("message") or "").strip() if isinstance(data, dict) else ""
        return False, f"HTTP {resp.status_code} bark_code={code}: {msg or body_preview}"

    return False, last_err


def append_alert_event(
    paths: ProjectPaths,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
    channels: Optional[List[str]] = None,
) -> bool:
    """Append a structured UTF-8 alert record to logs/alerts.jsonl for AI polling."""
    try:
        paths.ensure_dirs()
        record = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "title": title,
            "body": body,
            "url": url or "",
            "urgent": bool(urgent),
            "channels": list(channels or []),
        }
        with paths.alerts_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def _escape_applescript_str(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def maybe_desktop_notify(config: AppConfig, title: str, body: str) -> bool:
    if not config.desktop_notify:
        return False
    try:
        if os.name == "nt":
            escaped_title = title.replace("'", "''")
            escaped_body = body.replace("'", "''").replace("\n", " ")
            ps = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] > $null;"
                "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1);"
                "$nodes = $t.GetElementsByTagName('text');"
                f"$nodes.Item(0).AppendChild($t.CreateTextNode('{escaped_title}')) > $null;"
                f"$nodes.Item(1).AppendChild($t.CreateTextNode('{escaped_body}')) > $null;"
                "$n = [Windows.UI.Notifications.ToastNotification]::new($t);"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('MaoyanMonitor').Show($n)"
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        if sys.platform == "darwin":
            mac_title = _escape_applescript_str(title)
            mac_body = _escape_applescript_str(body)
            script = f'display notification "{mac_body}" with title "{mac_title}" sound name "Glass"'
            subprocess.Popen(
                ["osascript", "-e", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def maybe_open_browser(config: AppConfig, url: Optional[str]) -> bool:
    if not config.auto_open_browser or not url:
        return False
    try:
        webbrowser.open(url)
        return True
    except Exception:  # noqa: BLE001
        return False


def build_callmebot_params(config: AppConfig, text: str) -> Dict[str, Any]:
    """Build sanitized CallMeBot GET query parameters (<=220 chars spoken text)."""
    cleaned = re.sub(r"[\r\n]+", "，", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 220:
        cleaned = cleaned[:217] + "..."
    return {
        "user": (config.callmebot_user or "").strip(),
        "text": cleaned,
        "lang": config.callmebot_lang or "cmn-CN-Standard-A",
        "rpt": str(max(1, min(5, int(config.callmebot_rpt)))),
        "timeout": str(max(10, min(60, int(config.callmebot_timeout)))),
        "cc": "no",
    }


def _strip_html(raw: str) -> str:
    """Strip scripts, styles, comments, and HTML tags into readable plain text."""
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", raw or "")
    text = re.sub(r"(?s)<!--.*?-->", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


_CALLMEBOT_FAILURE_TOKENS = (
    "error",
    "not authorized",
    "too many requests",
    "cannot find",
    "not found",
    "failed",
    "result: line is busy",
    "call rejected",
)


def build_callmebot_url(config: AppConfig, text: str) -> str:
    """Build CallMeBot GET URL preserving literal '@' and '+' in user parameter."""
    params = build_callmebot_params(config, text)
    return (
        f"{CALLMEBOT_ENDPOINT}"
        f"?user={quote(params['user'], safe='@+')}"
        f"&text={quote(params['text'], safe='')}"
        f"&lang={quote(params['lang'], safe='')}"
        f"&rpt={params['rpt']}"
        f"&timeout={params['timeout']}"
        f"&cc={params['cc']}"
    )


def send_callmebot_call(
    config: AppConfig,
    text: str,
    *,
    timeout: float = 40.0,
) -> Tuple[bool, str]:
    """Place a Telegram voice call via CallMeBot (direct first, proxy fallback on network error)."""
    user = (config.callmebot_user or "").strip()
    if not user:
        return False, "callmebot_user is not configured."

    full_url = build_callmebot_url(config, text)
    proxy = (config.callmebot_proxy_url or "").strip()
    attempts: list[Optional[Dict[str, str]]] = [None]
    if proxy:
        attempts.append({"http": proxy, "https": proxy})

    last_err = "unknown error"
    for proxies in attempts:
        try:
            resp = requests.get(
                full_url,
                proxies=proxies,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            last_err = str(exc)
            continue

        clean = _strip_html(resp.text or "")
        clean_lower = clean.lower()
        if not resp.ok:
            return False, f"HTTP {resp.status_code}: {clean[:240]}"
        if any(tok in clean_lower for tok in _CALLMEBOT_FAILURE_TOKENS):
            return False, clean[:240]
        return True, clean[:240] or "HTTP 200"

    return False, last_err


def _format_spoken_alert(title: str, body: str) -> str:
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    summary = "，".join(lines[:2])
    if summary:
        return f"{title}，{summary}"
    return title


def maybe_callmebot_async(
    config: AppConfig,
    title: str,
    body: str,
    *,
    urgent: bool,
) -> None:
    if not (config.callmebot_user or "").strip():
        return
    if config.callmebot_urgent_only and not urgent:
        return

    spoken = _format_spoken_alert(title, body)

    def _worker() -> None:
        ok, msg = send_callmebot_call(config, spoken)
        logger.info("CallMeBot Telegram voice call (%s): %s", ok, msg)
        if not ok and ("busy" in msg.lower() or "503" in msg):
            time.sleep(25)
            ok2, msg2 = send_callmebot_call(config, spoken)
            logger.info("CallMeBot Telegram voice call retry (%s): %s", ok2, msg2)

    threading.Thread(target=_worker, name="callmebot-voice", daemon=True).start()


def build_webhook_payload(
    webhook_url: str,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
) -> Dict[str, Any]:
    """Build payload matching WeCom, Feishu/Lark, DingTalk, or generic JSON webhooks."""
    parts = [title]
    if body:
        parts.append(body)
    if url:
        parts.append(f"直达链接：{url}")
    text = "\n".join(parts)
    low = (webhook_url or "").lower()
    if "qyapi.weixin.qq.com" in low or "oapi.dingtalk.com" in low:
        return {"msgtype": "text", "text": {"content": text}}
    if "open.feishu.cn" in low or "open.larksuite.com" in low:
        return {"msg_type": "text", "content": {"text": text}}
    return {
        "title": title,
        "body": body,
        "url": url or "",
        "urgent": bool(urgent),
        "text": text,
    }


def send_webhook(
    config: AppConfig,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
    timeout: float = 10.0,
) -> Tuple[bool, str]:
    """Send alert event to configured WeCom / Feishu / DingTalk / generic webhook."""
    webhook_url = (config.alert_webhook_url or "").strip()
    if not webhook_url:
        return False, "alert_webhook_url is not configured."
    payload = build_webhook_payload(webhook_url, title, body, url=url, urgent=urgent)
    try:
        resp = requests.post(webhook_url, json=payload, timeout=timeout)
    except requests.RequestException as exc:
        return False, str(exc)

    body_preview = (resp.text or "").strip().replace("\r", " ").replace("\n", " ")[:200]
    if not resp.ok:
        return False, f"HTTP {resp.status_code}: {body_preview}"
    try:
        data = resp.json()
    except ValueError:
        return True, f"HTTP {resp.status_code}"
    if isinstance(data, dict):
        errcode = data.get("errcode")
        if isinstance(errcode, int) and errcode != 0:
            return False, f"webhook errcode={errcode}: {data.get('errmsg') or body_preview}"
        code = data.get("code")
        if isinstance(code, int) and code not in (0, 200):
            return False, f"webhook code={code}: {data.get('msg') or body_preview}"
    return True, f"HTTP {resp.status_code}"


def run_on_alert_command(
    config: AppConfig,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
) -> bool:
    """Spawn user-configured local wakeup command on alert (zero-token event hook)."""
    cmd = (config.on_alert_command or "").strip()
    if not cmd:
        return False
    env = os.environ.copy()
    env["MAOYAN_ALERT_TITLE"] = title or ""
    env["MAOYAN_ALERT_BODY"] = body or ""
    env["MAOYAN_ALERT_URL"] = url or ""
    env["MAOYAN_ALERT_URGENT"] = "1" if urgent else "0"
    try:
        subprocess.Popen(
            cmd,
            shell=True,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def wait_for_alert(
    paths: ProjectPaths,
    *,
    urgent_only: bool = False,
    timeout_sec: float = 0.0,
    poll_interval: float = 0.5,
) -> Optional[Dict[str, Any]]:
    """Block efficiently (0 token, local file watch) until a new alert line arrives."""
    paths.ensure_dirs()
    alert_file = paths.alerts_file
    offset = alert_file.stat().st_size if alert_file.exists() else 0
    deadline = (time.monotonic() + timeout_sec) if timeout_sec > 0 else None
    step = max(0.05, float(poll_interval))

    while True:
        if alert_file.exists():
            try:
                size = alert_file.stat().st_size
                if size < offset:
                    offset = 0
                if size > offset:
                    with alert_file.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                        offset = fh.tell()
                    for raw in chunk.splitlines():
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        if urgent_only and not rec.get("urgent"):
                            continue
                        return rec
            except OSError:
                pass
        if deadline is not None and time.monotonic() >= deadline:
            return None
        time.sleep(step)


def dispatch_alert(
    config: AppConfig,
    title: str,
    body: str,
    *,
    url: Optional[str] = None,
    urgent: bool = True,
    paths: Optional[ProjectPaths] = None,
) -> Tuple[bool, str]:
    channels: List[str] = []
    bark_configured = bool((config.bark_url or "").strip())
    if bark_configured:
        bark_ok, bark_msg = send_bark(config, title, body, url=url, urgent=urgent)
        if bark_ok:
            channels.append("bark")
    else:
        bark_ok, bark_msg = False, "bark_not_configured"

    if (config.alert_webhook_url or "").strip():
        wh_ok, wh_msg = send_webhook(config, title, body, url=url, urgent=urgent)
        logger.info("Webhook alert (%s): %s", wh_ok, wh_msg)
        if wh_ok:
            channels.append("webhook")

    if run_on_alert_command(config, title, body, url=url, urgent=urgent):
        channels.append("hook")

    maybe_callmebot_async(config, title, body, urgent=urgent)
    if maybe_desktop_notify(config, title, body):
        channels.append("desktop")
    if urgent and maybe_open_browser(config, url):
        channels.append("browser")

    target_paths = paths or ProjectPaths()
    if append_alert_event(
        target_paths,
        title,
        body,
        url=url,
        urgent=urgent,
        channels=channels,
    ):
        channels.append("alerts_jsonl")

    logger.info(
        "[ALERT] urgent=%s title=%s url=%s channels=%s",
        urgent,
        title,
        url or "",
        ",".join(channels) or "none",
    )

    if bark_configured:
        return bark_ok, bark_msg
    if channels:
        return True, "local_alert:" + ",".join(channels)
    return False, "no alert channel succeeded"
