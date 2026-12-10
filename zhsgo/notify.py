"""通知：Server酱 / 钉钉 / Telegram / PushDeer / Windows 本地弹窗 / 响铃。"""
from __future__ import annotations

import base64
import subprocess
import sys
from typing import Optional

import requests
from loguru import logger

from .config import NotifyConfig


def show_windows_popup(title: str, body: str, timeout_sec: int = 45, icon: int = 48) -> bool:
    """在 Windows 上以非阻塞方式弹出系统提示框（带超时自动关闭，不卡死计划任务）。"""
    if sys.platform != "win32":
        return False
    try:
        safe_title = str(title or "智慧树学习助手")[:120].replace("'", "''")
        safe_body = str(body or "")[:800].replace("'", "''")
        ps_script = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$null = $ws.Popup('{safe_body}', {int(timeout_sec)}, '{safe_title}', {int(icon)})"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        return True
    except Exception as e:
        logger.debug(f"Windows 本地弹窗启动失败: {e}")
        return False


class Notifier:
    def __init__(self, cfg: Optional[NotifyConfig] = None):
        self.cfg = cfg or NotifyConfig()

    def send(self, title: str, body: str = "", *, level: str = "info") -> None:
        logger.info(f"[通知] {title}" + (f" | {body}" if body else ""))
        if not self.cfg.enabled:
            return
        if self.cfg.serverchan_key:
            self._post(
                f"https://sctapi.ftqq.com/{self.cfg.serverchan_key}.send",
                data={"title": title[:100], "desp": body[:2000]},
            )
        if self.cfg.dingtalk_webhook:
            self._post(
                self.cfg.dingtalk_webhook,
                json={"msgtype": "text", "text": {"content": f"{title}\n{body}"}},
            )
        if self.cfg.telegram_bot_token and self.cfg.telegram_chat_id:
            self._post(
                f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage",
                json={"chat_id": self.cfg.telegram_chat_id, "text": f"{title}\n{body}"},
            )
        if self.cfg.pushdeer_key:
            endpoint = (self.cfg.pushdeer_endpoint or "https://api2.pushdeer.com/message/push").strip()
            self._post(
                endpoint,
                data={
                    "pushkey": self.cfg.pushdeer_key,
                    "text": title[:100],
                    "desp": body[:4000],
                    "type": "markdown",
                },
            )
        if self.cfg.local_popup and (
            level == "error" or self.cfg.local_popup_on_success
        ):
            icon = 48 if level == "error" else 64
            show_windows_popup(title, body or title, icon=icon)
        if self.cfg.local_beep:
            beep()

    @staticmethod
    def _post(url: str, **kw) -> bool:
        try:
            r = requests.post(url, timeout=10, **kw)
            return r.status_code < 400
        except Exception as e:
            logger.warning(f"通知发送失败: {e}")
            return False


def beep(freq: int = 900, duration: int = 280, times: int = 3) -> None:
    try:
        if sys.platform == "win32":
            import winsound
            for _ in range(times):
                winsound.Beep(freq, duration)
        else:
            print("\a" * times, end="", flush=True)
    except Exception:
        pass
