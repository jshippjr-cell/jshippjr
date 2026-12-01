"""The public intake forms check what they are handed.

A tester put the holes in the fields themselves, 2026-12-01: *"789456 dont let me
put numbers in a name or this many characters ... !@#$%^^123456789"* in the name,
*"no letters on the phone field"* in the phone, and an address meant to show the
email check was nominal. He was right on all three — the gate was
`"@" in email and "." in email`, which `"@."` passes, with no name, phone or
length rules at all.

The rules are deliberately asymmetric, and these tests pin BOTH directions: a
person's name may not carry digits, a COMPANY's name may (3M, 4AD, Studio 54),
and a phone number may carry no letters except a trailing extension. A validator
that rejects José, O'Brien-Smith or 北京 is worse than the hole it closes.
"""

from chordential_oia.web.public import _validate_lead_contact as check


def _ok(**kw):
    kw.setdefault("email", "jane@example.com")
    kw.setdefault("phone", "305-555-0147")
    kw.setdefault("linkedin", "")
    kw.setdefault("name", "Jane Doe")
    kw.setdefault("company", "Acme")
    return check(kw["email"], kw["phone"], kw["linkedin"], kw["name"], kw["company"])


# --- what the tester actually typed ----------------------------------------- #

def test_the_testers_submission_is_refused():
    assert _ok(
        name="789456 dont let me put numbers in a name or this many characters "
             "... !@#$%^^123456789",
        company="87978978 band name",
        phone="no letters on the phone field",
    ) is not None


def test_a_digit_in_a_persons_name_is_refused():
    err = _ok(name="Jane 3 Doe")
    assert err and "numbers" in err


def test_symbol_soup_in_a_name_is_refused():
    assert _ok(name="Jane !@#$%^ Doe") is not None


def test_letters_in_the_phone_field_are_refused():
    err = _ok(phone="no letters on the phone field")
    assert err and "phone" in err.lower()


def test_an_at_and_a_dot_is_not_an_email_address():
    """The exact string the old check let through."""
    assert _ok(email="@.") is not None
    assert _ok(email="jane@example") is not None
    assert _ok(email="jane@.com") is not None


def test_a_name_longer_than_the_column_is_refused():
    assert _ok(name="J" * 100) is not None
    assert _ok(company="C" * 200) is not None


def test_a_phone_number_that_is_too_short_is_refused():
    assert _ok(phone="123") is not None


# --- and the far more important direction: real people get through ---------- #

def test_a_company_may_contain_digits():
    """3M, 4AD, Studio 54. The tester's own '87978978 band name' is odd but legal —
    only the NAME field forbids digits."""
    assert _ok(company="87978978 band name") is None
    assert _ok(company="3M") is None
    assert _ok(company="Studio 54") is None


def test_real_names_with_punctuation_get_through():
    assert _ok(name="O'Brien-Smith") is None
    assert _ok(name="Jane Doe Jr.") is None


def test_names_outside_the_latin_alphabet_get_through():
    """A rule written as [a-zA-Z] would lock out most of the world."""
    assert _ok(name="José Álvarez") is None
    assert _ok(name="北京 王") is None
    assert _ok(name="Ольга Иванова") is None


def test_a_single_letter_name_gets_through():
    """Real: the Chinese surname 乜; people who go by one initial. The rule is about
    digits and symbol soup, not about how short a name is allowed to be."""
    assert _ok(name="X") is None
    assert _ok(name="乜") is None


def test_a_name_of_only_digits_or_symbols_is_refused():
    assert _ok(name="12345") is not None
    assert _ok(name="!@#$%") is not None


def test_a_business_number_with_an_extension_gets_through():
    assert _ok(phone="+1 (305) 555-0147 ext 22") is None
    assert _ok(phone="305.555.0147 x404") is None
    assert _ok(phone="+44 20 7946 0958") is None


def test_a_link_is_not_a_name():
    """A bot pasted "New message :https://chordential.com/start:" into every field
    and it became a deal whose name, buyer and contact were all that string:
    *"especially the one that comes in as a website… thats terrible"* (operator)."""
    spam = "New message :https://chordential.com/start:"
    assert _ok(name=spam) is not None
    assert _ok(company=spam) is not None
    assert _ok(company="www.acme.com") is not None
    assert _ok(name="http://x.com") is not None


def test_a_company_whose_name_contains_a_dot_still_gets_through():
    """Booking.com and Match.com are real companies. Only an explicit scheme or
    `www.` is refused — a bare dot is left alone, and so is "Mary St. John"."""
    assert _ok(company="Booking.com") is None
    assert _ok(company="Match.com") is None
    assert _ok(name="Mary St. John") is None


def test_the_reachability_rule_still_stands():
    """Founder's ruling #6: email always, plus a phone OR a LinkedIn."""
    assert _ok(phone="", linkedin="") is not None
    assert _ok(phone="", linkedin="linkedin.com/in/jane") is None
