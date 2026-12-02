"""Error alerts, the stop flag, and the daily run as a chain that stops at a failing step."""
from datetime import timedelta

import pytest

from app.config import get_settings
from app.db.base import session_scope
from app.db.models import Meta
from app.ops import alerts

OWNER = 9


class API:
    def __init__(self, updates=()):
        self.sent, self.batches, self.offsets = [], [list(b) for b in updates], []

    def send(self, chat_id, text, rows=None):
        self.sent.append((chat_id, text))
        return 1

    def get_updates(self, offset, timeout=30):
        self.offsets.append(offset)
        return self.batches.pop(0) if self.batches else []


def _msg(text, uid, who=OWNER):
    return {"update_id": uid, "message": {"text": text, "from": {"id": who}, "chat": {"id": who}}}


@pytest.fixture
def tg(tmp_path, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "telegram_bot_token", "t")
    monkeypatch.setattr(st, "telegram_owner_id", OWNER)
    monkeypatch.setattr(alerts, "stop_flag", lambda: tmp_path / "STOP")
    return tmp_path


def test_every_error_is_sent_each_time(db, tg):
    api = API()
    exc = RuntimeError("boom\nsecond line")
    assert alerts.alert("inbox", exc, api=api) and alerts.alert("inbox", exc, api=api)
    assert len(api.sent) == 2 and api.sent[0][0] == OWNER
    text = api.sent[0][1]
    assert "RuntimeError: boom" in text and "second line" not in text
    assert "\n/restart\n" in text and text.endswith("\n/stop")        # commands stay tappable


def test_alerts_never_raise(db, tg, monkeypatch):
    class Broken:
        def send(self, *a, **k):
            raise OSError("offline")
    assert alerts.alert("x", RuntimeError("y"), api=Broken()) is False
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "")
    assert alerts.alert("x", RuntimeError("y"), api=API()) is False


def test_when_the_agent_cannot_start_it_waits_for_restart(db, tg):
    api = API([[_msg("hello", 1), _msg("/restart", 2, who=5)], [_msg("/restart", 3)]])
    assert alerts.wait_for_command(api) == alerts.EXIT_RESTART
    assert api.offsets[-1] == 4                    # confirmed, so it is not received again
    assert not (tg / "STOP").exists()


def test_stop_while_waiting_leaves_the_flag(db, tg):
    api = API([[_msg("/stop", 7)]])
    assert alerts.wait_for_command(api) == alerts.EXIT_STOP
    assert (tg / "STOP").exists()


# ---------------------------------------------------------------- the chain
@pytest.fixture
def chain(db, tg, monkeypatch):
    from app.discovery import worker
    monkeypatch.setattr(alerts, "notify", lambda text, api=None: True)
    ran, broken = [], {"findaphd"}

    def step(name):
        def run():
            if name in broken:
                raise RuntimeError(f"{name} bug")
            ran.append(name)
        return run
    monkeypatch.setattr(worker, "STEPS", {n: (n, step(n)) for n in worker.RUNS["morning"]})
    return worker, ran, broken


def test_a_failing_step_stops_the_chain(chain):
    worker, ran, broken = chain
    assert worker.run_chain("morning") is False
    assert ran == ["inbox", "jobsac"]               # outreach and portals did not run
    assert worker.halted()["step"] == "findaphd"
    with session_scope() as s:
        assert s.get(Meta, "pipeline:morning") is None


def test_nothing_runs_while_waiting_for_the_fix(chain):
    worker, ran, broken = chain
    worker.run_chain("morning")
    ran.clear()
    worker.afternoon()
    worker.morning()
    assert ran == []


def test_after_the_fix_the_chain_goes_on_from_the_failed_step(chain):
    worker, ran, broken = chain
    worker.run_chain("morning")
    ran.clear()
    broken.clear()                                  # the bug is fixed, then /restart
    assert worker.resume() is True
    assert ran == ["findaphd", "outreach", "portals"]
    assert worker.halted() is None
    with session_scope() as s:
        assert s.get(Meta, "pipeline:morning").value == worker._today().isoformat()
    assert worker.resume() is None


def test_still_broken_after_restart_stops_again_at_the_same_step(chain):
    worker, ran, broken = chain
    worker.run_chain("morning")
    ran.clear()
    assert worker.resume() is False and ran == [] and worker.halted()["step"] == "findaphd"


def test_a_halt_from_an_earlier_day_is_dropped(chain):
    worker, ran, broken = chain
    worker.run_chain("morning")
    with session_scope() as s:
        m = s.get(Meta, "pipeline:halt")
        m.value = {**m.value, "date": (worker._today() - timedelta(days=1)).isoformat()}
    assert worker.resume() is None and worker.halted() is None
