"""One record, one name, one date — from the alert to the deal.

*"After clicking this it becomes very confusing as where i am in the sequence of
events… clicking it takes me to incoming which has no date column so i dont know
what day it came in at… the opportunity name has no reference to what is named in
the Today and incoming tab. I just see a list of names i dont know whats new or old
or what belongs to what incoming signal. I need a clear path."* (operator, 2026-12-01)

Three faults, one path: the alert led with the company while the queue and the deal
both led with the project type, so the same record wore two names; neither list
carried a date; and promoting landed on a page that said nothing about what had just
been promoted or when it had arrived.
"""

import importlib


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("CHORDENTIAL_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("CHORDENTIAL_ADMIN_TOKEN", raising=False)
    from fastapi.testclient import TestClient
    from chordential_oia.web import db as db_mod
    importlib.reload(db_mod)
    from chordential_oia.web import app as app_mod
    importlib.reload(app_mod)
    return TestClient(app_mod.app), db_mod


def _a_lead(db, conn):
    lead_id = db.insert_inbound_lead(
        conn, "Jane Doe", "jane@example.com", "company testing",
        project_type="Intro call", description="d", source="book_call")
    conn.commit()
    return lead_id


# --- the dates ---------------------------------------------------------------- #

def test_the_incoming_queue_says_when_each_thing_arrived(tmp_path, monkeypatch):
    c, db = _client(tmp_path, monkeypatch)
    with c:
        _a_lead(db, db.connect())
        html = c.get("/incoming").text
    assert "<th>Arrived</th>" in html
    assert 'data-utc-date="' in html


def test_the_opportunity_list_says_when_each_deal_arrived(tmp_path, monkeypatch):
    c, db = _client(tmp_path, monkeypatch)
    with c:
        conn = db.connect()
        c.post(f"/leads/{_a_lead(db, conn)}/promote", follow_redirects=False)
        html = c.get("/inbox").text
    assert ">Arrived" in html
    assert 'data-utc-date="' in html


def test_the_list_says_where_a_deal_came_from_in_words(tmp_path, monkeypatch):
    """`front_of_house` is a column value, not a sentence."""
    c, db = _client(tmp_path, monkeypatch)
    with c:
        conn = db.connect()
        c.post(f"/leads/{_a_lead(db, conn)}/promote", follow_redirects=False)
        html = c.get("/inbox").text
    assert "From the website" in html
    assert "front_of_house" not in html


# --- the path ----------------------------------------------------------------- #

def test_promote_lands_on_the_deal_it_just_made(tmp_path, monkeypatch):
    c, db = _client(tmp_path, monkeypatch)
    with c:
        conn = db.connect()
        r = c.post(f"/leads/{_a_lead(db, conn)}/promote", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/opportunity/")
    assert "promoted=1" in r.headers["location"]


def test_the_deal_says_what_it_was_and_when_it_actually_arrived(tmp_path, monkeypatch):
    """The deal's own created_at is when it was PROMOTED. The banner has to carry the
    date the client got in touch, or the alert still cannot be matched to the deal."""
    c, db = _client(tmp_path, monkeypatch)
    with c:
        conn = db.connect()
        lead_id = _a_lead(db, conn)
        conn.execute("UPDATE inbound_leads SET created_at = ? WHERE id = ?",
                     ("2026-11-30T12:00:00+00:00", lead_id))
        conn.commit()
        loc = c.post(f"/leads/{lead_id}/promote",
                     follow_redirects=False).headers["location"]
        html = c.get(loc).text
    assert "Promoted into the pipeline" in html
    assert "company testing" in html          # the name the ALERT led with
    assert "Intro call" in html               # the name the QUEUE led with
    assert "2026-11-30" in html               # when it actually arrived


def test_a_deal_typed_in_by_hand_claims_no_origin(tmp_path, monkeypatch):
    c, db = _client(tmp_path, monkeypatch)
    with c:
        conn = db.connect()
        from chordential_oia.models import Opportunity
        oid = db.insert_opportunity(conn, Opportunity(
            client="Walk-in", need="Typed by hand", source="manual"))
        conn.commit()
        html = c.get(f"/opportunity/{oid}").text
    assert "Came in" not in html


# --- the name ----------------------------------------------------------------- #

def test_the_alert_leads_with_the_same_name_the_queue_does(monkeypatch):
    """The alert said "New website lead — company testing"; the queue and the deal
    both said "Intro call". Same record, two names, nothing to match on."""
    sent = {}
    from chordential_oia.web import signals

    monkeypatch.setattr(signals, "send_push",
                        lambda title, body="", click_url="": sent.update(body=body))
    signals.notify_new_lead("company testing", "website", "Intro call")
    assert "Intro call" in sent["body"]
    assert "company testing" in sent["body"]


def test_the_alert_does_not_say_a_thing_twice(monkeypatch):
    """A lead with no project type names the buyer once, not "Acme · Acme"."""
    sent = {}
    from chordential_oia.web import signals

    monkeypatch.setattr(signals, "send_push",
                        lambda title, body="", click_url="": sent.update(body=body))
    signals.notify_new_lead("Acme", "website", "Acme")
    assert sent["body"].count("Acme") == 1
    signals.notify_new_lead("Acme", "website", "")
    assert sent["body"].count("Acme") == 1


# --- and nobody types their job twice ----------------------------------------- #

def test_prefer_a_call_keeps_the_brief_already_written(tmp_path, monkeypatch):
    """*"after i filled out the brief it asked if i rather a call and its asking me
    to fill this whole thing out again"* (a tester, 2026-12-01). The button now
    submits what is already in the form; /book keeps it."""
    c, db = _client(tmp_path, monkeypatch)
    with c:
        r = c.post("/book", data={
            "contact_name": "Jane Doe", "contact_email": "jane@example.com",
            "phone": "3055550147", "company": "Acme",
            "description": "A 30s spot for a winter campaign",
            "project_type": "Spot", "budget_text": "$25,000 to $40,000",
        }, follow_redirects=False)
        assert r.status_code == 303
        row = db.connect().execute(
            "SELECT project_type, description, budget_text FROM inbound_leads "
            "ORDER BY id DESC LIMIT 1").fetchone()
    assert row["project_type"] == "Intro call"      # it is still a call request
    assert "winter campaign" in row["description"]  # nothing typed was dropped
    assert "Spot" in row["description"]
    assert row["budget_text"] == "$25,000 to $40,000"


def test_the_brief_offers_the_call_without_sending_them_elsewhere(tmp_path, monkeypatch):
    c, _db = _client(tmp_path, monkeypatch)
    with c:
        html = c.get("/start").text
    assert 'formaction="/book"' in html
    assert '<a class="btn btn-ghost" href="/book">' not in html


def test_booking_a_call_directly_still_needs_none_of_the_brief(tmp_path, monkeypatch):
    c, _db = _client(tmp_path, monkeypatch)
    with c:
        r = c.post("/book", data={"contact_name": "Bob",
                                  "contact_email": "b@example.com",
                                  "phone": "3055550148"}, follow_redirects=False)
    assert r.status_code == 303
