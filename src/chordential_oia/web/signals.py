"""Signal Engine — the Opportunity Detection layer (Phase 1).

A *signal* is the trading-desk tape: a detected opportunity the moment we learn
of it, scored and stamped with when it was posted vs. when we found it. Signals
are ranked by **freshness × score** (not score alone) and promoted into the
pipeline through the same human gate leads use.

Detection is the new layer; parsing (``intake``) and scoring (``evaluate``)
already exist and are reused here.
"""
from __future__ import annotations

import math
import os
import re
import threading
import urllib.request
from datetime import datetime, timezone
from typing import Callable, List, Optional
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from ..intake import extract_budget, parse_alert_email
from ..models import Opportunity
from . import db, rss
from .evaluate import evaluate

# Source priority (from the council weighting). Longest-match wins.
SOURCE_WEIGHTS = {
    "productionhub": 10, "mandy": 10, "agency": 10, "hitmarker": 9,
    "staffmeup": 8, "linkedin": 7, "thedots": 7, "f5bot": 7, "email": 7,
    "behance": 6, "google": 6, "rss": 6, "paste": 6, "reddit": 6,
    "upwork": 5, "soundbetter": 4,
}

# Freshness half-life: a signal's rank decays as it ages, so a fresh B-tier
# outranks a day-old A-tier (you can still be the first email in the inbox).
TAU_HOURS = 12.0

# Source priority enters the rank as a *gentle* multiplier centred on this
# weight: a top source (10) tilts ~1.4x above a low one (4 → ~0.6x) of equal
# freshness×score, but a fresher/stronger lead from a low-weight source can still
# win — freshness×score stays dominant.
WEIGHT_PIVOT = 7.0


def weight_for(source: str) -> int:
    """Source priority from SOURCE_WEIGHTS. Highest-weight match wins; unknown
    sources get a neutral 5. No floor — so a low-priority source (e.g. SoundBetter
    at 4) keeps its intended weight."""
    s = (source or "").lower()
    matched = [w for key, w in SOURCE_WEIGHTS.items() if key in s]
    return max(matched) if matched else 5


# --------------------------------------------------------------------------- #
# Scoring + freshness ranking
# --------------------------------------------------------------------------- #
def _score(title: str, body: str, bmin, bmax):
    opp = Opportunity(
        client="Unknown", need=title or "Opportunity", description=body or "",
        budget_min=bmin, budget_max=bmax,
    )
    _, scored = evaluate(opp)
    return scored.score, getattr(scored.tier, "value", str(scored.tier))


def age_hours(posted_at: Optional[str], now: Optional[datetime] = None) -> float:
    if not posted_at:
        return 0.0
    now = now or datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(posted_at)
    except Exception:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 3600.0)


def freshness(age_h: float) -> float:
    return math.exp(-age_h / TAU_HOURS)


def rank_value(score: Optional[float], posted_at: Optional[str], now=None,
               weight: Optional[float] = None) -> float:
    """freshness × score, gently tilted by source priority. ``weight`` None →
    no tilt (neutral), for back-compat."""
    base = (score or 0.0) * freshness(age_hours(posted_at, now))
    if weight is None:
        return base
    return base * (float(weight) / WEIGHT_PIVOT)


def rank_signals(rows) -> List[dict]:
    """Attach age + freshness×score×source-weight rank to each signal and sort,
    best-first."""
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        a = age_hours(r["posted_at"], now)
        weight = r["source_weight"] if "source_weight" in r.keys() else None
        out.append({
            "row": r, "age_hours": a, "age_label": _age_label(a), "fresh": a < 2.0,
            "rank": rank_value(r["score"], r["posted_at"], now, weight),
        })
    out.sort(key=lambda d: d["rank"], reverse=True)
    return out


def _age_label(h: float) -> str:
    if h < 1:
        return f"{int(h * 60)}m"
    if h < 24:
        return f"{int(h)}h"
    return f"{int(h / 24)}d"


# --------------------------------------------------------------------------- #
# Ingest adapters — many feeders, one tape
# --------------------------------------------------------------------------- #
# Demand vs. supply intent. F5Bot/keyword alerts can't tell "Composer needed"
# (a gig) from "Composer looking for work" (talent self-promo) — so we filter it
# here. Wide net at the alerter; precision at ingest. Tune these freely.
_SUPPLY_MARKERS = (
    "[for hire]", "for hire", "looking for work", "available for hire",
    "available for work", "available to compose", "open to work",
    "open for commissions", "open for work", "hire me", "i'm a composer",
    "i am a composer", "i'm a music", "offering my", "my portfolio",
    "freelance composer available", "i compose", "i can compose", "i make music",
    "check out my", "my services", "commissions open",
)
_DEMAND_MARKERS = (
    "[hiring]", "[paid]", "needed", "need a", "needs a", "needs an", "in need of",
    "we need", "we're looking", "we are looking",
    "looking for a composer", "looking for composer",
    "looking for a music", "looking for music", "seeking", "hiring", "wanted",
    "commission a", "in search of", "searching for", "looking to hire",
    "paid gig", "budget", "we're making", "we are making", "our game", "our film",
)

# Explicit self-promo ALWAYS means supply, even when a demand-ish word also appears
# — "[FOR HIRE] Composer seeking to work" is a job-seeker, not a gig. These hard-
# override the demand check in intent(). (Stage-0 precision per docs/qualification-spec.md.)
_HARD_SUPPLY_MARKERS = (
    "[for hire]", "for hire", "hire me", "available for hire", "available for work",
    "available to compose", "open for commissions", "open for work", "commissions open",
    "my portfolio", "my services", "check out my", "my demo", "demo track",
    "my soundcloud", "ign-featured", "ign featured", "my album", "my albums",
)
_SELF_PROMO_RE = re.compile(
    r"\bi(?:'m| am) a\b[^.?!]{0,40}\b(?:composer|sound design|musician|producer|score)"
    r"|\baward[- ]winning (?:game )?composer\b"
    r"|\bmy (?:music|work) can be found\b",
    re.IGNORECASE,
)

# Not a gig at all — product deals, ads, and bot system messages. Hard-rejected for
# EVERY source before scoring (the junk gate the qualification spec calls Stage 0).
_JUNK_MARKERS = (
    "[amazon]", "vinyl", "for sale", "on sale", "% off", "shop now", "buy now",
    "alert limit reached", "[deal]", "discount code", "coupon code",
)


def is_junk(title: str, body: str = "") -> bool:
    """A product deal, ad, or bot system message — never a real gig."""
    t = f"{title} {body}".lower()
    return any(m in t for m in _JUNK_MARKERS)


def intent(title: str, body: str = "") -> str:
    """'demand' (a real gig), 'supply' (talent self-promo), or 'unknown'."""
    t = f"{title} {body}".lower()
    # Explicit self-promo ("[FOR HIRE]", "I'm a composer…") is ALWAYS supply, even
    # when a demand-ish word appears — a job-seeker's post is not a gig.
    if any(m in t for m in _HARD_SUPPLY_MARKERS) or _SELF_PROMO_RE.search(t):
        return "supply"
    demand = any(m in t for m in _DEMAND_MARKERS)
    supply = any(m in t for m in _SUPPLY_MARKERS)
    # An explicit self-promo stays 'supply' even if it quotes a rate. Otherwise a
    # money/pay signal is enough to call it a real (demand) gig — it rescues paid
    # posts that never use a hiring verb ("Composer for our game — $500/track").
    if supply and not demand:
        return "supply"
    if demand or _MONEY_RE.search(t):
        return "demand"
    return "unknown"


# A real music gig (for the noisy keyword-alert sources). Must name a music role
# AND express hiring intent AND not be a collab/hobby/unpaid ask. This is the
# "ironclad" filter — everything else (discussions, news, polls, self-promo,
# off-topic, comments-on-old-posts) is dropped before it ever reaches the radar.
_MUSIC_ROLE_MARKERS = (
    "composer", "compose", "composing", "score", "scoring", "soundtrack",
    "original music", "original score", "sound design", "sound designer",
    "sonic brand", "music composer", "film music", "game audio", "music for",
    "theme music", "underscore", "additional music", "music producer",
)
_COLLAB_MARKERS = (
    "collab", "join our", "join my", "join the", "bandmate",
    "band member", "virtual band", "looking for members", "for fun",
    "just for fun", "[hobby]", "hobby project", "passion project", "rev share",
    "revshare", "unpaid", "be a part of", "co-writer", "cowriter",
    "start a band", "form a band", "no pay", "non-paid", "no budget",
)
# A paid gig often signals money instead of saying "hiring" — "$500/track",
# "USD 2k", "paying", "day rate". Treat that as demand so we don't drop real,
# obviously-paid work on a keyword technicality. Currency-anchored so "4k video"
# (a resolution, not a budget) doesn't false-trigger.
_MONEY_RE = re.compile(
    r"\$\s?\d"                                              # $500, $2k, $1,000
    r"|\b(?:usd|eur|gbp|cad|aud)\s?\d"                      # USD 500
    r"|\bper\s+(?:track|song|cue|episode|minute|spot|ep)\b" # per track
    r"|/(?:track|song|cue|episode|min)\b"                   # /track
    r"|\b(?:paying|will pay|paid gig|pay is|rate is|hourly rate|flat fee|day rate)\b",
    re.IGNORECASE,
)


def is_music_gig(title: str, body: str = "") -> bool:
    t = f"{title} {body}".lower()
    if "reddit comment" in t:          # F5Bot comment match → old post, new comment
        return False
    if not any(m in t for m in _MUSIC_ROLE_MARKERS):
        return False
    if any(m in t for m in _COLLAB_MARKERS):
        return False
    return intent(title, body) == "demand"


def ingest_signal(
    conn, *, source: str, title: str, body: str = "", url: str = "",
    external_ref: str = "", budget_min=None, budget_max=None, posted_at=None,
    strict: bool = False, contact_handle: str = "",
) -> Optional[int]:
    title = (title or "").strip()
    if not title:
        return None
    if is_junk(title, body):           # product deals, ads, bot system messages
        return None
    if strict:
        # Noisy keyword-alert source (F5Bot etc.) — keep only real music gigs.
        if not is_music_gig(title, body):
            return None
    elif intent(title, body) == "supply":
        # Curated source — just drop talent self-promo.
        return None
    bmin, bmax = budget_min, budget_max
    if bmin is None and bmax is None:
        bmin, bmax = extract_budget(f"{title}\n{body}", labeled_only=True)
    score, tier = _score(title, body, bmin, bmax)
    sid = db.insert_signal(
        conn, source=source, source_weight=weight_for(source),
        title=title[:300], body=(body or "")[:5000], url=url,
        external_ref=external_ref or url, budget_min=bmin, budget_max=bmax,
        score=score, tier=tier, posted_at=posted_at,
        contact_handle=contact_handle or None,
    )
    if sid is not None:                      # a genuinely new gig cleared the filter
        notify_new_gig(title, url)
    return sid


def push_configured() -> bool:
    """True when a mobile-push topic is set (CHORDENTIAL_NTFY_TOPIC)."""
    return bool(os.environ.get("CHORDENTIAL_NTFY_TOPIC", "").strip())


# Last push failure detail, surfaced on the radar so a silent failure is
# diagnosable instead of vanishing into a bare "error".
_LAST_PUSH_ERROR = ""


def last_push_error() -> str:
    return _LAST_PUSH_ERROR


def _ascii_header(value: str) -> str:
    """HTTP headers are latin-1 only — an emoji or smart-quote in a header value
    makes urllib raise and the whole push silently fail. Drop anything that can't
    encode so the alert always goes out. (Emoji in the body/Tags is fine.)"""
    return (value or "").encode("latin-1", "ignore").decode("latin-1")


def fire_and_forget(fn: Callable, *args, **kwargs) -> None:
    """Run a best-effort side effect (a phone/web push, an email) in a daemon
    thread so a public request never waits on it.

    The push/mail paths do blocking network I/O with multi-second timeouts. Even
    in a threadpooled (sync) request handler that keeps the whole site responsive,
    the *submitting* user would otherwise sit through the full round-trip before
    their form redirects. These notifications are already documented as
    "never blocks the submit" — this makes that literally true. Exceptions inside
    ``fn`` are swallowed (best-effort). Tests neutralize this by patching it to run
    ``fn`` inline, keeping notification assertions deterministic."""
    def _run():
        try:
            fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 — best-effort, never surfaces to the request
            pass
    threading.Thread(target=_run, daemon=True).start()


def _record_alert(title: str, body: str, status: str, channel: str = "push",
                  url: str = "") -> None:
    """Report an alert to the outbox (ADR-0086), never failing the alert.

    ``url`` is the SAME click target the phone gets — kept rather than discarded, so the
    dashboard's list of what happened can be a list of places to go."""
    try:
        from . import outbox
        outbox.record_alert(title=title, body=body, status=status, channel=channel,
                            url=url)
    except Exception:      # noqa: BLE001 — an audit trail may never break its subject
        pass


def send_push(title: str, body: str = "", click_url: str = "") -> str:
    """Send one ntfy.sh phone push. Returns a status: 'unset' (no topic
    configured), 'sent' (delivered to ntfy), or 'error' (network/ntfy failed).
    Best-effort — never raises.

    Recorded either way. 'unset' is the interesting one: an alert nobody configured a
    channel for looks identical, from the request's side, to one that fired — and the
    outbox is where that difference becomes visible."""
    status = _push_to_ntfy(title, body, click_url)
    _record_alert(title, body, status, url=click_url)
    return status


def _push_to_ntfy(title: str, body: str = "", click_url: str = "") -> str:
    """The TRANSPORT alone — try to deliver, report what happened, record nothing.

    Split out from `send_push` so a RETRY can update the outbox row it is retrying
    instead of inserting a new one. A retry that inserted would make the outbox grow
    a line per attempt and turn "what happened" into "what we tried".
    """
    global _LAST_PUSH_ERROR
    topic = os.environ.get("CHORDENTIAL_NTFY_TOPIC", "").strip()
    if not topic:
        return "unset"
    url = topic if topic.startswith("http") else f"https://ntfy.sh/{topic}"
    try:
        req = urllib.request.Request(
            url, data=(body or title or "New gig")[:240].encode("utf-8"),
            headers={
                "Title": _ascii_header(title or "New gig on Chordential")[:120],
                "Click": _ascii_header(click_url or "https://chordential.com/signals"),
                "Tags": "musical_note",   # ntfy renders this as 🎵 on the phone
                "Priority": "max",        # urgent → iOS plays sound + pops a banner
            },
        )
        urllib.request.urlopen(req, timeout=8)  # noqa: S310
        _LAST_PUSH_ERROR = ""
        return "sent"
    except Exception as e:                       # noqa: BLE001 — best-effort push
        _LAST_PUSH_ERROR = f"{type(e).__name__}: {e}"[:200]
        return "error"


def flush_pending_pushes(limit: int = 25) -> dict:
    """Deliver the pushes that were recorded but never actually sent.

    A push was attempted exactly once, in a daemon thread, with no retry and no
    queue. Two ways a real lead then went unannounced: ntfy was unreachable for a
    moment, or the instance restarted while the thread was still running — a daemon
    thread is killed the instant the process exits. Either way the outbox recorded
    the failure and nothing ever looked at it again: *"my friend is telling me he
    submitted weeks ago and i never got a ntfy notification till now"* (operator,
    2026-12-01).

    Runs on the scheduler tick and once at boot, so a restart DRAINS the backlog
    rather than being the thing that caused it. Best-effort; never raises.
    """
    out = {"sent": 0, "failed": 0, "skipped": 0}
    if not os.environ.get("CHORDENTIAL_NTFY_TOPIC", "").strip():
        return out                   # still no channel — leave the backlog intact
    try:
        from . import db
        conn = db.connect()
        try:
            rows = db.pending_pushes(conn, limit=limit)
            for r in rows:
                status = _push_to_ntfy(r["subject"] or "", r["body_text"] or "",
                                       (r["url"] if "url" in r.keys() else "") or "")
                if status == "unset":
                    out["skipped"] += 1          # nothing was tried; don't burn an attempt
                    continue
                db.mark_push_attempt(conn, r["id"], status)
                out["sent" if status == "sent" else "failed"] += 1
        finally:
            conn.close()
    except Exception:                # noqa: BLE001 — a retry may never break a request
        pass
    return out


def notify_new_gig(title: str, click_url: str = "") -> None:
    """Push a phone alert when a new live gig lands — only fires for gigs that
    passed the ironclad filter, so it's high-signal. Best-effort, never raises.

    Primary channel is native Web Push to the installed PWA (a real iOS/desktop
    notification that opens the app to the radar). ntfy.sh is kept as a fallback
    until Web Push is verified on the phone."""
    try:
        from . import webpush
        webpush.send_web_push("🎵 New gig on Chordential", body=title, url="/signals")
    except Exception:
        pass
    send_push("New gig on Chordential", body=title, click_url=click_url)


def notify_new_lead(company_or_name: str, source: str, what: str = "") -> None:
    """Push a phone alert when a new inbound lead lands — website questionnaire,
    book-a-call, or crawler find. A warm form-fill is a hotter lead than a cold
    RSS hit, so it earns the same buzz. Best-effort, never raises.

    Mirrors notify_new_gig: native Web Push to the installed PWA (opens the app
    to the unified Incoming queue) with ntfy.sh as a fallback."""
    # Lead with the SAME name the queue and the deal will lead with, then the buyer.
    # The alert used to carry the company alone while /incoming and /inbox both led
    # with the project type, so the same record wore two different names and nothing
    # could be matched up by eye: *"the opportunity name has no reference to what is
    # named in the Today and incoming tab"* (operator, 2026-12-01).
    who = (company_or_name or "").strip()
    what = (what or "").strip()
    label = f"{what} · {who}" if what and who and what != who else (what or who)
    msg = f"New {source} lead — {label}".strip()
    try:
        from . import webpush
        webpush.send_web_push("🌐 New lead on Chordential", body=msg, url="/incoming")
    except Exception:
        pass
    send_push("New lead on Chordential", body=msg,
              click_url="https://chordential.com/incoming")


def notify_new_talent_application(name: str) -> None:
    """Push a phone alert when a creator applies from the public site.
    Reported live: "I have no idea when people apply — there's no alert
    that gets sent out anywhere." Mirrors notify_new_lead: native Web Push
    to the installed PWA (opens the app to the talent roster) with ntfy.sh
    as a fallback. Best-effort, never raises."""
    msg = f"{name} applied to join Chordential".strip()
    try:
        from . import webpush
        webpush.send_web_push("🎤 New talent application", body=msg, url="/talent")
    except Exception:
        pass
    send_push("New talent application", body=msg,
              click_url="https://chordential.com/talent")


def notify_payment_received(client: str, kind: str, amount: str = "") -> None:
    """Push a phone alert the moment a client payment settles (deposit or final).
    Reported live: "I ran a payment and there was no alert." Native Web Push to
    the installed PWA (opens the dashboard) with ntfy.sh as a fallback. Best-effort."""
    label = (kind or "Payment").strip()
    msg = f"{label} paid — {client}".strip() + (f" · {amount}" if amount else "")
    try:
        from . import webpush
        webpush.send_web_push("💰 Payment received", body=msg, url="/dashboard")
    except Exception:
        pass
    send_push("Payment received on Chordential", body=msg,
              click_url="https://chordential.com/dashboard")


def ingest_alert(conn, raw: str, source: str = "email") -> int:
    """Parse a forwarded saved-search / F5Bot alert email into signals."""
    n = 0
    for o in parse_alert_email(raw):
        ref = f"{o.need}|{o.client or ''}"[:200]
        if ingest_signal(
            conn, source=source, title=o.need, body=o.description or "",
            budget_min=o.budget_min, budget_max=o.budget_max, external_ref=ref,
        ):
            n += 1
    return n


_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_LABEL_RE = re.compile(r"(?im)^\s*(title|role|gig|position|job|project)\s*[:\-]")


# "Reddit Posts (/r/sub/): 'Title' by author"  — F5Bot's per-match line.
# Group 4 captures the author handle so we can deep-link a DM to the poster.
_F5BOT_LINE = re.compile(
    r"Reddit\s+(Posts|Comments)\s*\(\s*(/r/[^)]+?)/?\s*\)\s*:\s*['\"]?(.*?)['\"]?(?:\s+by\s+(\S+))?\s*$",
    re.IGNORECASE,
)


def _unwrap_url(url: str) -> str:
    """F5Bot wraps links as f5bot.com/url?u=<real>. Unwrap to the real URL — both
    cleaner to show and easier to dedupe/classify."""
    if "f5bot.com/url" in url:
        q = parse_qs(urlparse(url).query)
        if q.get("u"):
            return unquote(q["u"][0])
    return url


def _signals_from_links(body: str) -> List[dict]:
    """Link-list alerts (F5Bot / Google Alerts): one candidate per URL. Parses
    F5Bot's "Reddit Posts (/r/sub/): 'Title'" lines into a clean title + source,
    DROPS comment matches (they fire on old posts), and unwraps the redirect."""
    out, seen = [], set()
    lines = (body or "").splitlines()
    for i, line in enumerate(lines):
        for m in _URL_RE.finditer(line):
            raw = m.group(0).rstrip(".,);]")
            url = _unwrap_url(raw)
            if url in seen:
                continue
            seen.add(url)
            ctx = line.replace(raw, "").strip(" -–—|:•\t")
            if len(ctx) < 4:
                for j in range(i - 1, -1, -1):
                    if lines[j].strip():
                        ctx = lines[j].strip()
                        break
            fm = _F5BOT_LINE.search(ctx)
            if fm:
                kind, sub, title = fm.group(1).lower(), fm.group(2), fm.group(3).strip()
                if kind == "comments":
                    continue   # a comment on a (usually old) post — never a gig
                handle = (fm.group(4) or "").strip().lstrip("/").removeprefix("u/")
                out.append({"title": (title or url)[:200], "url": url,
                            "source": sub, "handle": handle})
            else:
                out.append({"title": (ctx or url)[:200], "url": url, "source": "alert"})
    return out


def ingest_email(conn, subject: str, body: str, source: str = "email") -> int:
    """Robustly turn any forwarded alert email into signals. Labeled digests
    (Mandy/ProductionHUB) go through the structured parser; link-list alerts
    (F5Bot/Google Alerts) become one signal per link."""
    body = body or ""
    text = f"{subject}\n{body}" if subject else body
    links = _signals_from_links(body)
    # Structured digest, or a single forwarded posting → the rich parser.
    if _LABEL_RE.search(body) or len(links) < 2:
        n = 0
        for o in parse_alert_email(text):
            ref = f"{o.need}|{o.client or ''}"[:200]
            if ingest_signal(
                conn, source=source, title=o.need, body=o.description or "",
                budget_min=o.budget_min, budget_max=o.budget_max, external_ref=ref,
            ):
                n += 1
        if n:
            return n
    # Link-list alert (F5Bot/Google Alerts) → one signal per match, through the
    # ironclad music-gig filter (these sources are noisy).
    n = 0
    for c in links:
        if ingest_signal(
            conn, source=c.get("source") or source, title=c["title"],
            url=c["url"], external_ref=c["url"], strict=True,
            contact_handle=c.get("handle", ""),
        ):
            n += 1
    return n


def ingest_feed_report(conn, feed_url: str, source: str = "rss") -> dict:
    """Poll one RSS/Atom feed into signals; return ``{fetched, landed}`` so a
    manual poll can show how many items the feed returned vs. how many cleared
    the filter. Reddit feeds are noisy → strict is_music_gig filter; curated
    board feeds keep the lenient (supply-only) filter."""
    strict = "reddit" in feed_url.lower() or "reddit" in source.lower()
    items = rss.fetch_feed(feed_url)
    landed = 0
    for it in items:
        title = it["title"]
        # Reddit: fold the post flair into the title so the filter targets the
        # [PAID]/[Hiring] flair (and drops [For Hire]/[RevShare]) even when the
        # tag isn't repeated in the title text.
        if strict and it.get("flair"):
            title = f"[{it['flair']}] {title}"
        posted = it["published"].isoformat() if it.get("published") else None
        if ingest_signal(
            conn, source=source, title=title, body=it.get("summary", ""),
            url=it.get("link", ""), external_ref=it.get("link") or title,
            posted_at=posted, strict=strict,
        ):
            landed += 1
    return {"fetched": len(items), "landed": landed}


def ingest_feed(conn, feed_url: str, source: str = "rss") -> int:
    """Poll one feed; returns the number of new gigs landed (deduped on link)."""
    return ingest_feed_report(conn, feed_url, source)["landed"]


# --------------------------------------------------------------------------- #
# Whole-engine self-test — one synthetic lead from each weighted source, run
# through the real ingest → score → freshness-rank pipeline in a throwaway
# in-memory DB (never touches live data). Proves every source lands, scores, and
# ranks, and surfaces that source weight is recorded but not yet a rank factor.
# --------------------------------------------------------------------------- #
SELFTEST_SOURCES = [
    ("ProductionHUB", "productionhub"), ("Mandy", "mandy"),
    ("Agency Intelligence", "agency"), ("Hitmarker", "hitmarker"),
    ("Staff Me Up", "staffmeup"), ("LinkedIn", "linkedin"),
    ("The Dots", "thedots"), ("Behance", "behance"),
    ("Upwork", "upwork"), ("SoundBetter", "soundbetter"),
]

_SELFTEST_SAMPLE = (
    "[Hiring] Composer needed for a national commercial — original music & sonic "
    "branding for an agency campaign. Budget $8,000. Paid gig, DM to apply."
)


def engine_selftest() -> dict:
    """Run one identical synthetic gig from every weighted source through the
    real pipeline. Returns ``{"rows": [...], "weight_affects_rank": bool}``.
    Identical content means any rank difference is purely source weight — so if
    ranks are all equal, weight isn't influencing the order (it currently isn't)."""
    conn = db.connect(":memory:")
    db.init_db(conn)
    landed_by_key = {}
    for label, key in SELFTEST_SOURCES:
        sid = ingest_signal(
            conn, source=key, title=_SELFTEST_SAMPLE, body=_SELFTEST_SAMPLE,
            url=f"https://example.test/{key}", external_ref=f"selftest:{key}",
            strict=True,                     # toughest path — the is_music_gig filter
        )
        landed_by_key[key] = sid is not None

    ranked = rank_signals(db.list_signals(conn))
    rows = []
    seen = set()
    for pos, d in enumerate(ranked, 1):
        r = d["row"]
        key = r["source"]
        seen.add(key)
        label = next((lbl for lbl, k in SELFTEST_SOURCES if k == key), key)
        rows.append({
            "position": pos, "label": label, "key": key,
            "weight": weight_for(key), "landed": True,
            "score": r["score"], "tier": r["tier"], "rank": round(d["rank"], 2),
        })
    # Any source whose sample didn't clear the filter (shouldn't happen).
    for label, key in SELFTEST_SOURCES:
        if key not in seen:
            rows.append({
                "position": None, "label": label, "key": key,
                "weight": weight_for(key), "landed": landed_by_key.get(key, False),
                "score": None, "tier": None, "rank": None,
            })

    ranks = [r["rank"] for r in rows if r["rank"] is not None]
    weight_affects_rank = len(set(ranks)) > 1   # identical content → differs only if weight ranks
    conn.close()
    return {"rows": rows, "weight_affects_rank": weight_affects_rank,
            "all_landed": all(r["landed"] for r in rows)}
