"""A push that failed once is tried again. It used to be lost for good.

*"my friend is telling me he submitted weeks ago and i never got a ntfy
notification till now"* (operator, 2026-12-01)

`send_push` ran in a DAEMON thread, tried ntfy exactly once, wrote the outcome to
the outbox and stopped. Two ways a real lead then went unannounced:

  * ntfy was unreachable for a moment → recorded 'error', never retried;
  * the instance restarted while the thread was still running → a daemon thread is
    killed the instant the process exits, so nothing was sent AND nothing was logged.

And 'unset' — recorded when no channel was configured — stayed silent for ever even
after a channel was configured, which is the case that loses the EARLIEST leads.

The outbox already knew. Nothing ever read it back.
"""

import importlib

import pytest


@pytest.fixture
def mods(tmp_path, monkeypatch):
    monkeypatch.setenv("CHORDENTIAL_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("CHORDENTIAL_NTFY_TOPIC", "test-topic")
    from chordential_oia.web import db as db_mod
    importlib.reload(db_mod)
    from chordential_oia.web import signals as sig_mod
    importlib.reload(sig_mod)
    conn = db_mod.connect()
    db_mod.init_db(conn)
    return db_mod, sig_mod, conn


def _queued(db, conn, status: str, subject: str = "New lead on Chordential") -> int:
    return db.record_outbound(
        conn, channel="push", recipient="", subject=subject,
        body_text="New website lead — Intro call · company testing",
        status=status, url="/incoming")


def _statuses(conn):
    return [r["status"] for r in conn.execute(
        "SELECT status FROM outbox ORDER BY id").fetchall()]


def test_a_failed_push_is_sent_again(mods, monkeypatch):
    db, sig, conn = mods
    _queued(db, conn, "error")
    monkeypatch.setattr(sig, "_push_to_ntfy", lambda *a, **k: "sent")

    assert sig.flush_pending_pushes()["sent"] == 1
    assert _statuses(conn) == ["sent"]


def test_an_unsent_push_goes_out_once_a_channel_exists(mods, monkeypatch):
    """'unset' is the case that loses the EARLIEST leads — the ones that arrived
    before anyone configured a phone."""
    db, sig, conn = mods
    _queued(db, conn, "unset")
    monkeypatch.setattr(sig, "_push_to_ntfy", lambda *a, **k: "sent")

    assert sig.flush_pending_pushes()["sent"] == 1
    assert _statuses(conn) == ["sent"]


def test_the_retry_updates_the_row_it_retried(mods, monkeypatch):
    """A retry that INSERTED would grow the outbox a line per attempt and turn
    'what happened' into 'what we tried'."""
    db, sig, conn = mods
    _queued(db, conn, "error")
    monkeypatch.setattr(sig, "_push_to_ntfy", lambda *a, **k: "error")

    sig.flush_pending_pushes()
    sig.flush_pending_pushes()

    rows = conn.execute("SELECT attempts FROM outbox").fetchall()
    assert len(rows) == 1, "the retry wrote new rows instead of updating"
    assert rows[0]["attempts"] == 2


def test_it_gives_up_eventually(mods, monkeypatch):
    db, sig, conn = mods
    _queued(db, conn, "error")
    monkeypatch.setattr(sig, "_push_to_ntfy", lambda *a, **k: "error")

    for _ in range(db.PUSH_MAX_ATTEMPTS + 3):
        sig.flush_pending_pushes()

    attempts = conn.execute("SELECT attempts FROM outbox").fetchone()["attempts"]
    assert attempts == db.PUSH_MAX_ATTEMPTS
    assert db.pending_pushes(conn) == []


def test_stale_news_is_not_delivered(mods, monkeypatch):
    """Waking someone for something four days old is not a notification."""
    db, sig, conn = mods
    oid = _queued(db, conn, "error")
    conn.execute("UPDATE outbox SET created_at = ? WHERE id = ?",
                 ("2020-01-01T00:00:00+00:00", oid))
    conn.commit()

    assert db.pending_pushes(conn) == []


def test_a_delivered_push_is_left_alone(mods, monkeypatch):
    db, sig, conn = mods
    _queued(db, conn, "sent")
    monkeypatch.setattr(sig, "_push_to_ntfy",
                        lambda *a, **k: pytest.fail("re-sent a delivered push"))

    assert sig.flush_pending_pushes()["sent"] == 0


def test_with_no_channel_the_backlog_is_kept_not_burned(mods, monkeypatch):
    """Flushing with nothing configured must not spend the attempts — otherwise the
    backlog quietly exhausts itself before a phone is ever attached."""
    db, sig, conn = mods
    _queued(db, conn, "unset")
    monkeypatch.delenv("CHORDENTIAL_NTFY_TOPIC", raising=False)

    sig.flush_pending_pushes()

    assert conn.execute("SELECT attempts FROM outbox").fetchone()["attempts"] == 0
    assert len(db.pending_pushes(conn)) == 1


def test_sending_normally_still_records_exactly_one_row(mods, monkeypatch):
    """The transport was split out of `send_push`; it must still log its own result."""
    db, sig, conn = mods
    monkeypatch.setattr(sig, "_push_to_ntfy", lambda *a, **k: "sent")

    assert sig.send_push("New lead on Chordential", "body", "/incoming") == "sent"
    assert _statuses(conn) == ["sent"]
