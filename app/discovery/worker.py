"""Daily discovery for both sources, inbox checks at fixed times, and the `phd serve` loop."""
import logging
import threading
from dataclasses import asdict
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout

from app.config import get_settings
from app.db.base import session_scope
from sqlalchemy import func, select

from app.db.models import Draft, Meta, Notification, Run
from app.discovery.fetch import HttpFetcher
from app.discovery.findaphd_browser import FindAPhDBrowser
from app.discovery.findaphd import run_findaphd
from app.discovery.pipeline import run_jobsac
from app.gmail.client import GmailClient
from app.llm.client import LLMClient
from app.mail.inbox import check_inbox, retry_unprocessed
from app.outreach.gmail_sync import push_drafts, sync_drafts
from app.outreach.run import run_outreach
from app.rules.engine import run_checks
from app.scheduler import run_forever


def discover(today: date | None = None, max_pages=None, scheduled=False, source="findaphd"):
    if source not in ("findaphd", "jobsac"):
        raise ValueError(f"unknown discovery source {source}")
    settings = get_settings()
    today = today or datetime.now(ZoneInfo(settings.timezone)).date()
    folder = settings.findaphd_archive_dir
    folder.mkdir(parents=True, exist_ok=True)
    lock = FileLock(folder / "worker.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        logging.info("Discovery is already running")
        return None
    try:
        with session_scope() as s:
            marker = f"{source}:last-scheduled"
            last = s.get(Meta, marker)
            if scheduled and last and last.value == today.isoformat():
                return None
            run = Run(kind=source)
            s.add(run)
            s.commit()
            run_id = run.id
        fetcher = FindAPhDBrowser() if source == "findaphd" else HttpFetcher()
        try:
            with session_scope() as s:
                llm = LLMClient(run_id=run_id)
                if source == "jobsac":
                    report = run_jobsac(s, fetcher, llm, today, max_pages)
                else:
                    report = run_findaphd(s, fetcher, llm, folder, today, max_pages)
                if source == "jobsac" or report.added:
                    run_checks(s, today)
        except Exception as exc:
            with session_scope() as s:
                run = s.get(Run, run_id)
                run.ok, run.finished_at = False, datetime.now(timezone.utc)
                run.report = {"error": type(exc).__name__}
                s.add(Notification(kind="report", ref_type="discovery",
                                   text=f"{source} | بررسی ناقص | {type(exc).__name__}"))
            raise
        finally:
            fetcher.close()
        with session_scope() as s:
            run = s.get(Run, run_id)
            run.ok, run.finished_at = not report.errors, datetime.now(timezone.utc)
            run.report = asdict(report)
            if scheduled:
                s.merge(Meta(key=marker, value=today.isoformat()))
        logging.info("%s", report.summary())
        return report
    finally:
        lock.release()


def daily_discovery():
    for source in ("jobsac", "findaphd"):
        try:
            discover(scheduled=True, source=source)
        except Exception:
            logging.exception("%s discovery failed", source)
    try:
        outreach()                      # right after discovery: new positions get their first email drafts
    except Exception:
        logging.exception("outreach failed")


def outreach(today: date | None = None, limit: int | None = None, review: bool = True):
    """Phase 5 daily step: reminders and first emails as drafts (and Gmail drafts until phase 6)."""
    settings = get_settings()
    today = today or datetime.now(ZoneInfo(settings.timezone)).date()
    with session_scope() as s:
        run = Run(kind="outreach")
        s.add(run)
        s.commit()
        run_id = run.id
    gmail = None
    gmail_error = None
    if settings.gmail_drafts:
        try:
            gmail = GmailClient()
        except Exception as exc:              # drafts are still written to the database
            gmail_error = f"Gmail: {type(exc).__name__}: {exc}"
    fetcher = HttpFetcher()
    try:
        with session_scope() as s:
            report = run_outreach(s, LLMClient(run_id=run_id), today, gmail=gmail, fetcher=fetcher, limit=limit)
            if gmail_error:
                report.errors.insert(0, gmail_error)
    finally:
        fetcher.close()
    with session_scope() as s:
        run = s.get(Run, run_id)
        run.ok, run.finished_at = not report.errors, datetime.now(timezone.utc)
        run.report = asdict(report)
    logging.info("%s", report.summary())
    if review:
        _say("review", "")                   # the bot now offers the drafts, category by category
    return report


def portals(today: date | None = None, limit: int | None = None):
    """Daily portal step: packs (facts only, no model calls) for invited and urgent portal positions,
    uploaded to Google Drive when DRIVE_PACKS is on, and deadline nudges."""
    from app.portal.run import run_portals
    settings = get_settings()
    today = today or datetime.now(ZoneInfo(settings.timezone)).date()
    with session_scope() as s:
        run = Run(kind="portals")
        s.add(run)
        s.commit()
        run_id = run.id
    with session_scope() as s:
        report = run_portals(s, today, limit=limit)
    with session_scope() as s:
        run = s.get(Run, run_id)
        run.ok, run.finished_at = not report.errors, datetime.now(timezone.utc)
        run.report = asdict(report)
    logging.info("%s", report.summary())
    return report


def inbox_check(now: datetime | None = None):
    """One scheduled inbox check: store and analyse new PhD email, then retry earlier failures."""
    settings = get_settings()
    today = (now or datetime.now(ZoneInfo(settings.timezone))).date()
    with session_scope() as s:
        run = Run(kind="inbox")
        s.add(run)
        s.commit()
        run_id = run.id
    errors = []
    try:
        gmail = GmailClient()
        with session_scope() as s:
            llm = LLMClient(run_id=run_id)
            report = check_inbox(s, gmail, llm)
            s.commit()
            errors += report.errors
            try:
                retried = retry_unprocessed(s, gmail, llm, today)
            except Exception as exc:                 # the email stays unprocessed for the next check
                retried = 0
                errors.append(f"retry: {type(exc).__name__}: {exc}")
            if report.stored or retried:
                run_checks(s, today)
            if settings.gmail_drafts:
                try:                              # reply drafts reach Gmail Drafts; sent ones are recorded
                    sync_drafts(s, gmail, today)
                    push_drafts(s, gmail)
                except Exception as exc:
                    errors.append(f"Gmail drafts: {type(exc).__name__}: {exc}")
    except Exception as exc:
        with session_scope() as s:
            run = s.get(Run, run_id)
            run.ok, run.finished_at = False, datetime.now(timezone.utc)
            run.report = {"error": f"{type(exc).__name__}: {exc}"}
            s.add(Notification(kind="report", ref_type="inbox", text=f"بررسی اینباکس ناموفق | {type(exc).__name__}"))
        raise
    with session_scope() as s:
        run = s.get(Run, run_id)
        run.ok, run.finished_at = not errors, datetime.now(timezone.utc)
        run.report = {**asdict(report), "retried": retried, "errors": errors}
    logging.info("inbox: %s stored, %s analysed, %s drafts, %s retried, %s errors",
                 report.stored, report.analysed, report.drafts, retried, len(errors))
    return report


# ---------------------------------------------------------------------- the day, step by step
# 08:00: inbox -> both sites -> outreach -> review in Telegram (replies, new emails, reminders).
# 14:00, 17:00, 20:00: inbox only. One step at a time, each announced in Telegram, never interleaved.

def _today() -> date:
    return datetime.now(ZoneInfo(get_settings().timezone)).date()


def _say(kind: str, text: str):
    """A line for Telegram. kind 'stage' marks the start or end of a step; 'review' opens the review."""
    with session_scope() as s:
        s.add(Notification(kind=kind, ref_type="pipeline", text=text))


def _last_notification_id() -> int:
    with session_scope() as s:
        return s.scalar(select(func.max(Notification.id))) or 0


def _inbox_summary(after_id: int, report) -> str:
    """One message with what the supervisors wrote (collected from the inbox items, which the bot does not
    send on their own)."""
    with session_scope() as s:
        items = list(s.scalars(select(Notification).where(Notification.id > after_id, Notification.kind == "email")
                               .order_by(Notification.id)))
        drafts = sum(1 for n in items if n.ref_type == "draft")
        texts = [n.text for n in items]
    if not texts:
        return "📭 پیام جدیدی از استادها نیومده."
    head = f"📧 {len(texts)} ایمیل جدید از استادها"
    if drafts:
        head += f"، برای {drafts} تاش جواب نوشته شد (بعداً تو بخش جواب‌ها نشونت میدم)"
    return head + ":\n\n" + "\n\n".join(texts)


# Each run is a chain: every step uses what the steps before it did. When a step raises, the chain stops
# there (the next steps do not run), Telegram gets the error, and the agent waits. After the fix, /restart
# starts the agent again and the chain goes on from the step that failed (Meta 'pipeline:halt').
# Small problems inside a step (one advert, one email) are reported by the step itself and do not stop it.

def _inbox_step():
    hhmm = datetime.now(ZoneInfo(get_settings().timezone)).strftime("%H:%M")
    _say("stage", f"📥 {hhmm} | شروع بررسی inbox")
    start = _last_notification_id()
    report = inbox_check()
    _say("report", _inbox_summary(start, report))
    _say("stage", "✅ بررسی inbox تموم شد")


def _discovery_step(source: str):
    def run():
        if source == "jobsac":
            _say("stage", "🔎 شروع جستجوی پوزیشن‌های جدید: jobs.ac.uk و FindAPhD")
        discover(scheduled=True, source=source)
        if source == "findaphd":
            _say("stage", "✅ جستجوی دو سایت تموم شد")
    return run


def _outreach_step():
    _say("stage", "✉️ شروع آماده کردن ایمیل‌ها (جواب‌ها، ایمیل‌های جدید، یادآوری‌ها)")
    outreach(review=False)


def _portals_step():
    _say("stage", "🗂 شروع آماده کردن پک پورتال‌ها")
    rep = portals()
    _say("stage", f"✅ پک پورتال‌ها: {len(rep.packed)} پک جدید، {rep.waiting} پورتال دیگه برای انتخاب تو")


STEPS = {   # name -> (Persian label, function)
    "inbox": ("بررسی inbox", _inbox_step),
    "jobsac": ("جستجوی jobs.ac.uk", _discovery_step("jobsac")),
    "findaphd": ("جستجوی FindAPhD", _discovery_step("findaphd")),
    "outreach": ("آماده کردن ایمیل‌ها", _outreach_step),
    "portals": ("آماده کردن پک پورتال‌ها", _portals_step),
}
RUNS = {"morning": ["inbox", "jobsac", "findaphd", "outreach", "portals"], "afternoon": ["inbox"]}


def halted() -> dict | None:
    with session_scope() as s:
        m = s.get(Meta, "pipeline:halt")
        return dict(m.value) if m and isinstance(m.value, dict) else None


def _finish(run: str, today: date):
    if run == "morning":
        _say("review", "")                   # the review: replies, new emails, reminders, portals
        with session_scope() as s:
            s.merge(Meta(key="pipeline:morning", value=today.isoformat()))
    else:
        with session_scope() as s:
            replies = s.scalar(select(func.count(Draft.id)).where(Draft.status == "pending", Draft.kind == "reply"))
        if replies:
            _say("review", "replies")           # straight to the replies written in this round


def run_chain(run: str, start_at: str | None = None) -> bool:
    """Run the steps of `run` in order, from `start_at`. Stops at the first step that raises. -> finished"""
    from app.ops.alerts import alert
    today = _today()
    steps = RUNS[run]
    if start_at in steps:
        steps = steps[steps.index(start_at):]
    for name in steps:
        label, fn = STEPS[name]
        try:
            fn()
        except Exception as exc:
            logging.exception("%s failed; the %s run stops here", name, run)
            with session_scope() as s:
                s.merge(Meta(key="pipeline:halt", value={"date": today.isoformat(), "run": run, "step": name,
                                                         "error": f"{type(exc).__name__}: {exc}"[:500]}))
            _say("stage", f"⛔ {label} خطا داد و کار همینجا متوقف شد. مرحله‌های بعدی اجرا نمیشن تا مشکل درست بشه.")
            alert(label, exc)
            return False
    with session_scope() as s:
        m = s.get(Meta, "pipeline:halt")
        if m:
            s.delete(m)
    _finish(run, today)
    return True


def _waiting(run: str) -> bool:
    h = halted()
    if h:
        logging.warning("%s skipped: waiting for a fix of %s (send /restart after the fix)", run, h.get("step"))
        return True
    return False


def morning():
    """08:00: inbox, both sites, outreach, portals, then the review. Nothing runs while a step waits for a fix."""
    if not _waiting("morning"):
        run_chain("morning")


def afternoon():
    """14:00, 17:00, 20:00: inbox only; offer the replies for review if any were drafted."""
    if not _waiting("afternoon"):
        run_chain("afternoon")


def resume() -> bool | None:
    """At start: go on from the step that failed. A halt from an earlier day is dropped (today's morning run
    does everything again). -> None when there was nothing to resume."""
    h = halted()
    if not h:
        return None
    if h.get("date") != _today().isoformat() or h.get("run") not in RUNS:
        with session_scope() as s:
            m = s.get(Meta, "pipeline:halt")
            if m:
                s.delete(m)
        return None
    _say("stage", f"🔁 ادامه کار از مرحله «{STEPS[h['step']][0]}»")
    return run_chain(h["run"], start_at=h["step"])


def serve():
    """One schedule, one step at a time. The Telegram bot runs alongside it."""
    settings = get_settings()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)          # its request log prints the bot token
    from app.ops.alerts import notify
    from app.telegram.bot import make_bot
    bot = make_bot()
    if bot is not None:                       # phase 6: drafts wait for Approve in Telegram
        threading.Thread(target=bot.run_forever, name="telegram", daemon=True).start()
    else:
        logging.warning("TELEGRAM_BOT_TOKEN not set: no Telegram bot (drafts stay in Gmail Drafts)")
    notify("✅ agent روشن شد و کار می‌کنه.")
    resumed = resume()
    now = datetime.now(ZoneInfo(settings.timezone))
    with session_scope() as s:
        done = s.get(Meta, "pipeline:morning")
    if (resumed is None or (resumed and halted() is None)) and now.time() >= time.fromisoformat(settings.daily_run_time) \
            and not (done and done.value == now.date().isoformat()):
        morning()                             # catch up a missed morning after a restart
    later = [t for t in settings.inbox_check_times if t != settings.daily_run_time]
    run_forever({"morning": ([settings.daily_run_time], morning), "inbox": (later, afternoon)}, settings.timezone)
