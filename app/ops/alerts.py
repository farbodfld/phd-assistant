"""Error alerts to Farbod's Telegram, the stop flag for run_agent.bat, and a fallback listener.

Alerts go straight to the Telegram API (not through the bot loop or the database), so they still arrive when
the agent cannot start. Every error is sent, each time it happens.
When the agent cannot start, `phd serve` does not exit (run_agent.bat would start it again every minute):
it waits here for /restart or /stop from Telegram.
"""
import html
import logging
from pathlib import Path

from app.config import ROOT, get_settings

log = logging.getLogger("alerts")
LOG_FILE = "data/logs/serve.log"
EXIT_RESTART, EXIT_STOP = 3, 4


def stop_flag() -> Path:
    """run_agent.bat stops for good (no restart) when this file exists after the agent exits."""
    return ROOT / "data" / "logs" / "STOP"


def request_stop():
    path = stop_flag()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stop requested from Telegram\n", encoding="utf-8")


def _api():
    from app.telegram.api import TelegramAPI
    return TelegramAPI(get_settings().telegram_bot_token)


def notify(text: str, api=None) -> bool:
    """Send one plain message to the owner. Never raises. Lines that are commands stay tappable."""
    st = get_settings()
    if not (st.telegram_bot_token and st.telegram_owner_id):
        return False
    try:
        api = api or _api()
        from app.telegram.fmt import fa
        lines = [x if x.startswith("/") else fa(x) for x in text.split("\n")]
        api.send(st.telegram_owner_id, "\n".join(lines))
        return True
    except Exception:
        log.exception("could not send a Telegram alert")
        return False


def alert(step: str, exc: BaseException, api=None) -> bool:
    """'Step X failed' to Telegram, every time."""
    first = str(exc).splitlines()[0][:200] if str(exc) else ""
    detail = f"{type(exc).__name__}: {first}" if first else type(exc).__name__
    text = (f"🚨 خطا در مرحله «{step}»\n{html.escape(detail)}\n"
            f"لاگ کامل: {LOG_FILE}\nبه Claude بگو لاگ رو بخونه. بعد از درست شدن، این رو بزن:\n/restart\n"
            f"برای خاموش کردن کامل:\n/stop")
    return notify(text, api)


def wait_for_command(api=None) -> int:
    """The agent could not start: listen only for /restart and /stop from the owner. -> exit code for
    run_agent.bat (3 restart, 4 stop). Without Telegram, exit at once (code 1)."""
    st = get_settings()
    if not (st.telegram_bot_token and st.telegram_owner_id):
        return 1
    api = api or _api()
    offset = None
    while True:
        try:
            updates = api.get_updates(offset, timeout=30)
        except Exception:
            log.exception("waiting for /restart: Telegram error")
            import time
            time.sleep(30)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if msg.get("from", {}).get("id") != st.telegram_owner_id:
                continue
            cmd = (msg.get("text") or "").strip().split(" ")[0].split("@")[0]
            if cmd in ("/restart", "/stop"):
                try:
                    api.get_updates(offset, timeout=0)         # confirm it, so it is not received again
                except Exception:
                    pass
                if cmd == "/stop":
                    request_stop()
                    notify("⏹ agent خاموش شد. برای روشن کردن دوباره، روی run_agent.bat دابل‌کلیک کن.", api)
                    return EXIT_STOP
                notify("🔄 agent داره ریستارت میشه. حدود یه دقیقه دیگه پیام «agent روشن شد» میاد.", api)
                return EXIT_RESTART
            notify("agent فعلاً روشن نیست چون موقع شروع خطا داد. فقط این دو دستور کار می‌کنن:\n/restart\n/stop", api)
