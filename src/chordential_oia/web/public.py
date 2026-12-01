"""Public front-of-house site — the audience-facing surface.

A standalone magazine/brochure layout (``public_base.html``) mounted at the site
root (``/``) on the same FastAPI app and SQLite DB as the internal dashboard, with
no internal navigation and no logins. This module owns the public routes only; it is imported
by :mod:`chordential_oia.web.app` (never the reverse) to avoid a circular import.

Cycle 1.1 ships the brochure pages (home / capabilities / samples). Inbound
intake (questionnaire + book-a-call → review queue) and the client-facing price
band arrive in later cycles of Phase 1.
"""

from __future__ import annotations

import os
import re
from typing import List

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..models import MusicDiscipline, Opportunity
from ..talent import Talent, normalize_url
from . import db
from .estimate import estimate_for
from .filters import displayurl, money, pct, slug
from ..capabilities import quote_band
from ..intake import extract_budget
from .showcase import get_showcase, listening_rows
from . import landing
from ..estimation import PUBLIC_BANDS, PUBLIC_LENGTHS, PUBLIC_USAGE

# Disciplines offered on the public applicant form (exclude the disqualified bucket).
APPLY_DISCIPLINES = [d for d in MusicDiscipline if d is not MusicDiscipline.NON_CRAFT]

_HERE = os.path.dirname(__file__)
templates = Jinja2Templates(directory=os.path.join(_HERE, "templates"))
templates.env.filters["money"] = money
templates.env.filters["pct"] = pct
templates.env.filters["slug"] = slug
templates.env.filters["displayurl"] = displayurl
# One source for the static-asset cache-buster. This used to be a hand-bumped
# constant ("22") — and the failure mode it warned about happened AGAIN: a CSS
# change shipped without a bump and browsers kept the 7-day-cached stylesheet
# (the reel's curtain effect arrived in HTML with no styles). Now computed from
# the static bundle's newest mtime, which changes on every Render build — no
# human step, every deploy busts every browser cache.
def _asset_version() -> str:
    latest = 0.0
    for dirpath, _dirs, files in os.walk(os.path.join(_HERE, "static")):
        for fname in files:
            try:
                latest = max(latest, os.path.getmtime(os.path.join(dirpath, fname)))
            except OSError:
                pass
    return str(int(latest))


ASSET_VERSION = _asset_version()
templates.env.globals["asset_v"] = ASSET_VERSION
# One string, every surface that plays a demo (see showcase.py).

router = APIRouter(tags=["public"])


def render(request: Request, name: str, **kw):
    """Render a public template (active marks the current marketing nav item)."""
    status_code = kw.pop("status_code", 200)
    context = {"active": kw.pop("active", "")}
    context.update(kw)
    return templates.TemplateResponse(
        request=request, name=name, context=context, status_code=status_code,
    )


def _round_band(value: float, *, up: bool) -> int:
    """Round a price to a tidy $100 boundary (down for low, up for high)."""
    step = 100.0
    import math
    return int((math.ceil if up else math.floor)(value / step) * step)


def public_price_band(project_type: str, description: str, budget_text: str = ""):
    """The indicative band a visitor is shown at intake — never a hard quote, and
    never any new pricing math.

    When they tell us a budget it wins, because ``capabilities.quote_band`` is the
    one authority on what we put in front of a buyer (ADR-0034) and the disclosed
    budget is its second leg. ADR-0034 deliberately left this function alone on the
    grounds that intake captured no budget and so had none to prefer; ADR-0042 gave
    the form a budget field, which retires that reasoning. Without it, a visitor who
    said "$25,000–$40,000" was shown **$7,200–$15,100** here and quoted their own
    number later — a jump that reads as a bait-and-switch on the one surface where
    trust is cheapest to lose.

    With no budget stated this is unchanged: the estimator's cost band converted at
    the estimate's own margin, which is ADR-0028's single public pricing voice.
    Returns ``None`` when there's nothing to estimate from.
    """
    text = f"{project_type} {description}".strip()
    if not text:
        return None
    opp = Opportunity(
        client="(prospect)", need=project_type or "Music commission",
        description=description or "",
    )
    stated = extract_budget(budget_text or "")
    if stated and stated[0] and stated[1]:
        opp.budget_min, opp.budget_max = stated
    est = estimate_for(opp)
    if est.estimated_cost <= 0:
        return None
    low, high = quote_band(opp, est)
    if not (low and high):
        return None
    # No conversion. `quote_band` returns a PRICE (ADR-0065) — creative fee plus licence,
    # floored at cost — where it used to hand back the estimator's cost band on the
    # no-budget path, which this function then converted at margin itself. Converting the
    # new number would mark it up twice, and the visitor would be shown a figure the
    # proposal will not honour. The whole point of one authority is that a caller renders
    # it rather than adjusting it.
    return {"low": _round_band(low, up=False), "high": _round_band(high, up=True)}


# A real address: something before the @, a real domain, a letters-only TLD. The
# old test was `"@" in email and "." in email`, which "@." passes.
_EMAIL_RE = re.compile(
    r"^[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,24}$"
)
# A trailing extension is normal on a business number and is not a letter problem.
_PHONE_EXT_RE = re.compile(r"(?i)\s*(?:ext|extension|x)\.?\s*\d{1,6}$")

# Generous enough for a real name or a real company, short enough that a paste
# cannot land in the queue. Reported by a tester who put 789456 and
# "!@#$%^^123456789" through the name field and letters through the phone field.
_LIMITS = {"name": 80, "company": 120, "email": 254, "phone": 32, "linkedin": 200}


def _length_error(value: str, key: str, label: str):
    cap = _LIMITS[key]
    if len(value.strip()) > cap:
        return f"{label} is longer than we can store — please keep it under {cap} characters."
    return None


# A LINK IS NOT A NAME. A bot pasted "New message :https://chordential.com/start:"
# into every field on the form and it became a deal whose name, buyer and contact
# were all that string: *"especially the one that comes in as a website… thats
# terrible"* (operator, 2026-12-01). Only an explicit scheme or `www.` is refused —
# a bare dot is left alone, because Booking.com and Match.com are real companies.
_URL_RE = re.compile(r"(?i)(?:https?://|://|\bwww\.)")


def _link_error(value: str, what: str):
    if _URL_RE.search(value or ""):
        return f"Please enter {what}, not a web address."
    return None


def _person_name_error(name: str):
    """A person's name. Letters (in ANY alphabet), spaces, and the punctuation real
    names carry: ' - . Digits are the tell, and symbol runs are the other one."""
    v = (name or "").strip()
    # ONE letter, not two: single-character names are real (the Chinese surname 乜,
    # people who go by a single initial), and this rule exists to catch digits and
    # symbol soup, not to have an opinion about how short a name may be.
    if not any(c.isalpha() for c in v):
        return "Please enter your name."
    if any(c.isdigit() for c in v):
        return "Names don't usually contain numbers — please enter your name as you'd write it."
    if any(c in v for c in "!@#$%^*_=+<>{}[]|\\~`"):
        return "That name has characters we can't store — letters, spaces, hyphens and apostrophes, please."
    return _link_error(v, "your name")


def _company_error(company: str):
    """A company name MAY contain digits — 3M, 4AD, Studio 54 are real — so the test
    is only that something in it is a letter, and that it is not symbol soup."""
    v = (company or "").strip()
    if not v:
        return None                               # company is optional on both forms
    if not any(c.isalpha() for c in v):
        return "Please enter the company name as words, not only numbers."
    if any(c in v for c in "<>{}|\\~`"):
        return "That company name has characters we can't store."
    return _link_error(v, "the company name")


def _phone_error(phone: str):
    """Digits and the punctuation phone numbers are written with. No letters, apart
    from a trailing extension. Reported: *"no letters on the phone field."*"""
    v = (phone or "").strip()
    if not v:
        return None                               # optional — LinkedIn can stand in
    core = _PHONE_EXT_RE.sub("", v)
    if any(c.isalpha() for c in core):
        return "That doesn't look like a phone number — digits only, please."
    digits = sum(1 for c in core if c.isdigit())
    if digits < 7 or digits > 15:
        return "That doesn't look like a phone number — please include the full number."
    if any(c for c in core if not (c.isdigit() or c in " ()+-./")):
        return "That doesn't look like a phone number — digits only, please."
    return None


def _validate_lead_contact(email: str, phone: str, linkedin: str,
                           name: str = "", company: str = ""):
    """Server-side gate for the intake forms (founder's ruling #6, option b):
    email is ALWAYS required, PLUS at least one of {phone, LinkedIn}. Returns an
    error string when the submission fails, or ``None`` when it's reachable.

    HTML ``required`` and ``pattern`` are bypassable (bots skip the form entirely),
    so every rule here runs regardless of the client-side attributes. The client-side
    ones exist to answer while the person is still typing; THIS is what decides.

    The rules are deliberately asymmetric: a person's name may not carry digits, a
    company's name may (3M, 4AD, Studio 54), and a phone number may carry no letters
    beyond an extension. Each returns ONE sentence saying what to change — the form
    re-renders with everything the person typed still in it.
    """
    email, phone = (email or "").strip(), (phone or "").strip()
    linkedin, name = (linkedin or "").strip(), (name or "").strip()
    company = (company or "").strip()

    for value, key, label in ((name, "name", "Your name"),
                              (company, "company", "The company name"),
                              (email, "email", "That email address"),
                              (phone, "phone", "That phone number"),
                              (linkedin, "linkedin", "That LinkedIn address")):
        err = _length_error(value, key, label)
        if err:
            return err

    err = _person_name_error(name) if name else None
    if err:
        return err
    err = _company_error(company)
    if err:
        return err
    if not email or not _EMAIL_RE.match(email):
        return "Please enter a valid email address so we can reach you."
    err = _phone_error(phone)
    if err:
        return err
    if not phone and not linkedin:
        return "Please add a phone number or LinkedIn so we have a way to follow up."
    return None


@router.get("/", response_class=HTMLResponse)
def public_home(request: Request):
    """The front door is the score: 728 pieces of engraved notation converging into
    the cube as the visitor reads, with the recordings reached by pressing a lit
    piece of the score and the delivery package written by the engine itself.

    ADR-0040 still holds — the front door plays music — and the guarantees behind it
    moved with the page rather than being relaxed: distinct real recordings served
    from our own origin, one lit note each, no track hardcoded in the template, and the same records
    /samples renders. `tests/test_hear_the_work.py` asserts all of it against `/`,
    and the Commission's own guarantees followed it to /commission.

    The Commission remains at /commission — it is the reference for what this page
    is rebuilding, and links handed out before the cutover still land on it."""
    return _render_score(request)


@router.get("/commission", response_class=HTMLResponse)
def public_commission(request: Request):
    """The Commission at its original address, so links handed out before it became
    the front door still land on it."""
    return _render_commission(request)


def _render_commission(request: Request):
    """The planning band's priors come from the estimation engine rather than being
    hardcoded in the template, so the number a visitor is shown and the number the
    engine works from cannot drift apart again.

    ``demos`` are the real capability demonstrations (ADR-0040) — the front door of a
    music company has to let you hear music. They come from the same ``showcase``
    module ``/samples`` renders, so the home section and the full page cannot tell
    different stories about the same track."""
    show = get_showcase()
    return render(
        request, "public/commission.html", active="home",
        public_bands={k: list(v) for k, v in PUBLIC_BANDS.items()},
        public_lengths=PUBLIC_LENGTHS, public_usage=PUBLIC_USAGE,
        demos=[d for d in show.demos if d.audio_url],
        demos_intro=show.demos_intro,
    )


# ── Retired pages ────────────────────────────────────────────────────────────
# /samples and /capabilities were a second and third place the work was described.
# The landing world now carries it: beat 04 IS the player, and its lit notes play the
# same records /samples listed. Both are 301s rather than deletions — an indexed URL
# or a bookmark that 404s is a worse answer than the page that replaced it.
_RETIRED = "/#hear"


@router.get("/capabilities")
def public_capabilities():
    return RedirectResponse(_RETIRED, status_code=301)


@router.get("/samples")
def public_samples():
    return RedirectResponse(_RETIRED, status_code=301)


_GALLERY_GRADIENTS = [
    "wine-orange", "slate-sand", "ink-orange", "wine-slate", "orange-sand", "ink-wine",
]


@router.get("/reel")
def public_reel():
    """Retired. The reel deep-link handler it used to target lived on a homepage that has
    since been replaced twice, so an old bookmark landed at the top of a film showing no
    work at all. Send it to the page that actually plays the tracks."""
    return RedirectResponse(_RETIRED, status_code=307)


@router.get("/stills", response_class=HTMLResponse)
def public_stills(request: Request):
    """An editorial alternative to /reel's orbiting carousel: the same tracks
    + case studies as a scroll-tilted grid — each tile rises tipped forward,
    settles into focus, then tilts away as it exits. Pure CSS transform/filter
    driven by a small vanilla-JS scroll engine (scroll-tilted-grid.js); falls
    back to a static grid on touch/reduced-motion/narrow screens via CSS.
    Same card data + gradient tiles as /reel, so no new imagery is needed."""
    show = get_showcase()
    tracks = [d for d in show.demos if (d.audio_url or "").strip()]
    cards = []
    for i, t in enumerate(tracks):
        cards.append({
            "title": t.title, "label": t.discipline_label,
            "href": f"/showreel?t={i}", "kind": "Track",
        })
    # 2026-09-10, brief §6: "a demonstration, never sample or case study" — there is no
    # client work, and a "Case study" label on an invented brand read as fabricated proof.
    for c in show.cases:
        cards.append({
            "title": c.title, "label": "Demonstration · invented brand",
            "href": _RETIRED, "kind": "Demonstration",
        })
    for i, c in enumerate(cards):
        c["gradient"] = _GALLERY_GRADIENTS[i % len(_GALLERY_GRADIENTS)]
    return render(request, "public/stills.html", active="", cards=cards)


@router.get("/showreel", response_class=HTMLResponse)
def public_showreel(request: Request):
    """Immersive showreel stage: hero video background, a cursor-following 'play'
    label, and the cleared capability tracks playing in a docked player. Doubles as
    a sell-by-hand asset — a clickable reel of original, cleared music."""
    show = get_showcase()
    tracks = [d for d in show.demos if (d.audio_url or "").strip()]
    return render(
        request, "public/showreel.html", active="", hero=show.hero, tracks=tracks,
    )


@router.get("/score", response_class=HTMLResponse)
def public_score(request: Request):
    """The notation world: 728 pieces of real engraved notation, scattered on
    individual orbits, converging into the assembled cube as the copy reads. The
    scroll is the mission spine — brief, discovery, composition, review, delivery.

    It is NOT the front door. The front door plays music (ADR-0040) and this page
    has no audio yet; swapping it onto `/` would regress that decision and the
    tests behind it. It lives here until the listening beat is built.

    Not at /world: that address is retired (the World film), and
    test_public_site asserts it stays a 404. Different page, different name."""
    return _render_score(request)


def _render_score(request: Request):
    """One renderer for `/` and `/score` — the front door and its original address
    must never be able to drift into showing different pages."""
    _rows = listening_rows()
    return render(request, "public/score.html", active="",
                  manifest=landing.sample_package_lines(),
                  review_versions=landing.review_versions(),
                  take_seconds=landing.SAMPLE_TAKE_SECONDS,
                  listening=_rows,
                  review_track=(_rows[0] if _rows else
                                {'title': 'Take', 'url': '', 'seconds': 45}))


@router.get("/delivery-sample", response_class=HTMLResponse)
def public_delivery_sample(request: Request):
    """Sample agency delivery package — the artifact a producer forwards to
    business affairs, and the reason it must be right.

    Its cue sheet and rights block are RENDERED by the same builders that assemble
    a real client's ZIP (see :mod:`chordential_oia.web.landing`), over an invented
    campaign. Hand-typed, this page had drifted into filing usage code VV on a
    campaign bed — a claim that performers appear on camera, which nothing in this
    system knows. A document that exists to be believed cannot be maintained by
    hand beside the engine it depicts."""
    return render(request, "public/delivery_sample.html", active="",
                  **landing.sample_context())


# --------------------------------------------------------------------------- #
# Inbound intake — questionnaire + book-a-call. Submissions become review-queue
# leads (NOT opportunities); Jon promotes them from the internal dashboard.
# --------------------------------------------------------------------------- #
@router.get("/start", response_class=HTMLResponse)
def public_start(request: Request):
    show = get_showcase()
    return render(
        request, "public/start.html", active="start", capabilities=show.capabilities,
    )


@router.post("/start", response_class=HTMLResponse)
def public_start_submit(
    request: Request,
    contact_name: str = Form(...),
    contact_email: str = Form(""),
    phone: str = Form(""),
    contact_linkedin: str = Form(""),
    company: str = Form(""),
    project_type: str = Form(""),
    description: str = Form(""),
    budget_text: str = Form(""),
    timeline: str = Form(""),
    company_url: str = Form(""),          # honeypot — must stay blank for humans
):
    # Honeypot: a bot fills the off-screen field. Pretend success without
    # inserting a lead or firing a notification.
    if company_url.strip():
        return RedirectResponse("/thanks?kind=project", status_code=303)

    error = _validate_lead_contact(contact_email, phone, contact_linkedin,
                                   contact_name, company)
    if error:
        show = get_showcase()
        return render(
            request, "public/start.html", active="start",
            capabilities=show.capabilities, error=error,
            contact_name=contact_name, contact_email=contact_email,
            phone=phone, contact_linkedin=contact_linkedin, company=company,
            project_type=project_type, description=description,
            budget_text=budget_text, timeline=timeline,
            status_code=400,
        )

    band = public_price_band(project_type.strip(), description.strip(),
                             budget_text.strip())
    conn = db.connect()
    try:
        db.insert_inbound_lead(
            conn, contact_name.strip(), contact_email.strip(), company.strip(),
            project_type.strip(), description.strip(), budget_text.strip(),
            timeline.strip(), source="questionnaire",
            shown_price_low=(band["low"] if band else None),
            shown_price_high=(band["high"] if band else None),
            phone=phone.strip(), contact_linkedin=contact_linkedin.strip(),
        )
    finally:
        conn.close()
    # Best-effort phone push, off the request thread so the submit redirects
    # instantly (the push does blocking network I/O; prod has Web Push configured).
    from . import signals
    signals.fire_and_forget(
        signals.notify_new_lead, company.strip() or contact_name.strip(), "website",
        project_type.strip())
    # Automated acknowledgment to the client (best-effort, off-thread; a no-op
    # until SMTP is configured). Confirms we received their request.
    from .. import mailer
    signals.fire_and_forget(
        mailer.send_intake_ack, contact_email.strip(), contact_name.strip())
    # The indicative band is stored on the lead for the internal quoted-vs-won
    # moat, but is NOT shown back to the client — quoting a range at intake reads
    # as untactful (founder call). So the thank-you response carries no price.
    return RedirectResponse("/thanks?kind=project", status_code=303)


@router.get("/book", response_class=HTMLResponse)
def public_book(request: Request):
    return render(request, "public/book.html", active="book")


@router.post("/book", response_class=HTMLResponse)
def public_book_submit(
    request: Request,
    contact_name: str = Form(...),
    contact_email: str = Form(""),
    phone: str = Form(""),
    contact_linkedin: str = Form(""),
    company: str = Form(""),
    timeline: str = Form(""),
    description: str = Form(""),
    # Carried over when "Prefer a call" is pressed from inside the brief, so the
    # person does not type their job twice: *"after i filled out the brief it asked
    # if i rather a call and its asking me to fill this whole thing out again"*
    # (operator relaying a tester, 2026-12-01). Absent on a direct visit to /book.
    project_type: str = Form(""),
    budget_text: str = Form(""),
    company_url: str = Form(""),          # honeypot — must stay blank for humans
):
    # Honeypot: silently accept the bot's submission without storing it.
    if company_url.strip():
        return RedirectResponse("/thanks?kind=call", status_code=303)

    error = _validate_lead_contact(contact_email, phone, contact_linkedin,
                                   contact_name, company)
    if error:
        return render(
            request, "public/book.html", active="book", error=error,
            contact_name=contact_name, contact_email=contact_email,
            phone=phone, contact_linkedin=contact_linkedin, company=company,
            timeline=timeline, description=description,
            status_code=400,
        )

    conn = db.connect()
    try:
        # The lead stays an "Intro call" — that is what was asked for, and it is
        # what the queue has to show. Anything written in the brief is kept with it
        # rather than dropped on the floor.
        detail = description.strip()
        carried = [b for b in (project_type.strip(), budget_text.strip()) if b]
        if carried:
            detail = (detail + "\n\n" if detail else "") + " · ".join(carried)
        db.insert_inbound_lead(
            conn, contact_name.strip(), contact_email.strip(), company.strip(),
            project_type="Intro call", description=detail,
            timeline=timeline.strip(), source="book_call",
            budget_text=budget_text.strip(),
            phone=phone.strip(), contact_linkedin=contact_linkedin.strip(),
        )
    finally:
        conn.close()
    # Best-effort phone push, off the request thread so the submit redirects
    # instantly (the push does blocking network I/O; prod has Web Push configured).
    from . import signals
    signals.fire_and_forget(
        signals.notify_new_lead, company.strip() or contact_name.strip(), "website",
        "Intro call")
    # Automated acknowledgment to the client (best-effort, off-thread).
    from .. import mailer
    signals.fire_and_forget(
        mailer.send_intake_ack, contact_email.strip(), contact_name.strip())
    return RedirectResponse("/thanks?kind=call", status_code=303)


@router.get("/thanks", response_class=HTMLResponse)
def public_thanks(
    request: Request, kind: str = "project", low: int = 0, high: int = 0
):
    band = {"low": low, "high": high} if (low and high) else None
    return render(request, "public/thanks.html", active="", kind=kind, band=band)


# --------------------------------------------------------------------------- #
# Creator applications — supply-side intake. Applicants enter the SAME review
# funnel as sourced/manual talent: Pending until Jon reviews the reel.
# --------------------------------------------------------------------------- #
@router.get("/for-artists", response_class=HTMLResponse)
def public_for_artists(request: Request):
    """The supply-side analog of the first-touch page: why a creator would join."""
    return render(request, "public/for_artists.html", active="for-artists")


@router.get("/apply", response_class=HTMLResponse)
def public_apply(request: Request):
    return render(
        request, "public/apply.html", active="apply", disciplines=APPLY_DISCIPLINES,
    )


@router.post("/apply", response_class=HTMLResponse)
def public_apply_submit(
    request: Request,
    name: str = Form(...),
    email: str = Form(""),
    disciplines: List[str] = Form([]),
    credits: str = Form(""),
    location: str = Form(""),
    demo_reel_url: str = Form(""),
):
    valid = [
        MusicDiscipline(d) for d in disciplines
        if d in {m.value for m in MusicDiscipline}
    ]
    reel_url = normalize_url(demo_reel_url)
    t = Talent(
        name=name.strip(), email=email.strip() or None, disciplines=valid,
        credits=credits.strip(), location=location.strip() or None,
        demo_reel_url=reel_url,
        source="applicant", source_url=reel_url,
    )
    conn = db.connect()
    try:
        db.insert_talent(conn, t)
    finally:
        conn.close()
    # Best-effort phone push, off the request thread so the submit redirects
    # instantly (the push does blocking network I/O; prod has Web Push configured).
    from . import signals
    signals.fire_and_forget(signals.notify_new_talent_application, t.name)
    return RedirectResponse("/thanks?kind=apply", status_code=303)


# --------------------------------------------------------------------------- #
# Referral loop — a creator we trust refers a peer. Council's recommended,
# ToS-clean supply channel: it needs no scraping at all. The referred creator
# enters the SAME reel-review funnel, tagged source="referral".
# --------------------------------------------------------------------------- #
@router.get("/refer", response_class=HTMLResponse)
def public_refer(request: Request):
    return render(
        request, "public/refer.html", active="", disciplines=APPLY_DISCIPLINES,
    )


@router.post("/refer", response_class=HTMLResponse)
def public_refer_submit(
    request: Request,
    name: str = Form(...),
    email: str = Form(""),
    disciplines: List[str] = Form([]),
    credits: str = Form(""),
    location: str = Form(""),
    demo_reel_url: str = Form(""),
    referred_by: str = Form(""),
):
    valid = [
        MusicDiscipline(d) for d in disciplines
        if d in {m.value for m in MusicDiscipline}
    ]
    by = referred_by.strip()
    note = f"Referred by {by}." if by else "Peer referral."
    reel_url = normalize_url(demo_reel_url)
    t = Talent(
        name=name.strip(), email=email.strip() or None, disciplines=valid,
        credits=credits.strip(), location=location.strip() or None,
        demo_reel_url=reel_url,
        source="referral", source_url=reel_url, notes=note,
    )
    conn = db.connect()
    try:
        db.insert_talent(conn, t)
    finally:
        conn.close()
    # Best-effort phone push (mirrors /apply) — a referral enters the same review gate.
    from . import signals
    label = f"{t.name} (referred{f' by {by}' if by else ''})"
    signals.fire_and_forget(signals.notify_new_talent_application, label)
    return RedirectResponse("/thanks?kind=refer", status_code=303)
