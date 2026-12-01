"""The Incoming queue is bounded, and the count is counted — not measured by reading.

On 2026-12-01 chordential.com returned 502. Render's cause: the instance exceeded
its memory limit and restarted. No code had changed in three months; the data had.
`list_incoming` read EVERY open row from `inbound_leads` and `signals` so that
`/dashboard` could display six of them and take `len()` of the rest. While the
operator was working the queue, triage kept the open set small. He stopped; the
crawler did not (`CHORDENTIAL_ENABLE_SCRAPE=1`, every 900s, for three months), so
nothing ever left `status IN ('New','Reviewed')` again and the read grew without
limit until it would not fit in a 512 MB instance.

These tests fail if anyone restores the unbounded read, or counts rows by loading
them. The cap is the fix; the SQL LIMIT is where the cap has to live, because a
Python slice after `.fetchall()` has already spent the memory.
"""

import importlib


def _db(tmp_path, monkeypatch):
    monkeypatch.setenv("CHORDENTIAL_DB", str(tmp_path / "t.db"))
    from chordential_oia.web import db as db_mod
    importlib.reload(db_mod)
    conn = db_mod.connect()
    db_mod.init_db(conn)
    return db_mod, conn


class _Watched:
    """A connection that records the SQL it is asked to run.

    `sqlite3.Connection.execute` is read-only, so it cannot be monkeypatched in
    place; wrapping is also how `db.read_memo` already does this.
    """

    def __init__(self, conn):
        self._conn = conn
        self.sql: list[str] = []

    def execute(self, sql, *a, **kw):
        self.sql.append(" ".join(str(sql).split()))
        return self._conn.execute(sql, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _fill(db, conn, *, leads: int, signals: int) -> None:
    """An untriaged queue, the way three unattended months leave one."""
    for i in range(leads):
        db.insert_inbound_lead(
            conn, contact_name="(discovered)", company=f"Agency {i}",
            project_type="Spot", source="crawl",
        )
    for i in range(signals):
        db.insert_signal(
            conn, source="reddit", source_weight=1, title=f"Gig {i}",
            body="x" * 400, external_ref=f"ref-{i}",
        )
    conn.commit()


def test_the_queue_is_capped_however_much_arrived(tmp_path, monkeypatch):
    db, conn = _db(tmp_path, monkeypatch)
    _fill(db, conn, leads=150, signals=150)

    assert len(db.list_incoming(conn, limit=6)) == 6
    assert len(db.list_incoming(conn, limit=25)) == 25
    # The default is a cap, not "everything": there is no unbounded path to restore.
    assert len(db.list_incoming(conn)) == db.INCOMING_PAGE_CAP


def test_the_limit_is_in_the_sql_not_a_slice(tmp_path, monkeypatch):
    """A slice after fetchall() has already paid the memory the cap exists to save."""
    db, conn = _db(tmp_path, monkeypatch)
    _fill(db, conn, leads=120, signals=120)

    spy = _Watched(conn)
    db.list_incoming(spy, limit=6)

    reads = [q for q in spy.sql if q.upper().startswith("SELECT")
             and ("inbound_leads" in q or "FROM signals" in q)]
    assert reads, "list_incoming stopped reading the intake tables"
    for q in reads:
        assert "LIMIT" in q.upper(), f"unbounded read restored: {q}"


def test_the_count_is_counted_not_read(tmp_path, monkeypatch):
    """`incoming_open_count` must agree with the uncapped truth AND use COUNT()."""
    db, conn = _db(tmp_path, monkeypatch)
    _fill(db, conn, leads=40, signals=35)

    assert db.incoming_open_count(conn) == 75

    spy = _Watched(conn)
    db.incoming_open_count(spy)

    seen = [q.upper() for q in spy.sql]
    assert seen and all("COUNT(" in q for q in seen), seen
    assert not any("SELECT *" in q for q in seen), "the count read whole rows"


def test_an_indicator_is_not_in_the_queue_or_the_count(tmp_path, monkeypatch):
    """The cap must not quietly change which rows the queue is about."""
    db, conn = _db(tmp_path, monkeypatch)
    db.insert_signal(conn, source="x", source_weight=1, title="a gig",
                     external_ref="g1")
    db.insert_signal(conn, source="x", source_weight=1, title="an indicator",
                     external_ref="i1", signal_type="indicator")
    conn.commit()

    titles = [r["title"] for r in db.list_incoming(conn)]
    assert "a gig" in titles and "an indicator" not in titles
    assert db.incoming_open_count(conn) == 1


def test_the_newest_survive_the_cap(tmp_path, monkeypatch):
    """Capping each table then merging still yields the true newest overall."""
    db, conn = _db(tmp_path, monkeypatch)
    for i in range(30):
        db.insert_signal(conn, source="x", source_weight=1, title=f"Gig {i}",
                         external_ref=f"r{i}")
        conn.execute("UPDATE signals SET found_at = ? WHERE external_ref = ?",
                     (f"2026-01-{i + 1:02d}T00:00:00+00:00", f"r{i}"))
    conn.commit()

    top = [r["title"] for r in db.list_incoming(conn, limit=3)]
    assert top == ["Gig 29", "Gig 28", "Gig 27"], top
