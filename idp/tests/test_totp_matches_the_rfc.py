"""The second factor, checked against the RFC's own numbers.

A TOTP implementation that is wrong does not look wrong. It produces six
plausible digits that no authenticator app agrees with, and the only symptom is
that nobody can log in -- or, far worse, a window so wide that a code stays
usable for minutes. So this does not test the module against itself. It tests
it against the two published tables:

  * RFC 4226 Appendix D -- HOTP for counters 0..9
  * RFC 6238 Appendix B -- TOTP (SHA-1) at six timestamps

They overlap: TOTP at T=59 with a 30-second step IS HOTP counter 1, and both
tables independently say 287082. So the tables check each other as well as the
code, and a transcription slip in one of them cannot pass quietly.

Run: pytest idp/tests/test_totp_matches_the_rfc.py
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import totp  # noqa: E402

# base32 of the ASCII string "12345678901234567890", which is the seed both
# RFCs use.
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

RFC4226_HOTP = [
    "755224", "287082", "359152", "969429", "338314",
    "254676", "287922", "162583", "399871", "520489",
]

RFC6238_TOTP = [
    (59, "94287082"),
    (1111111109, "07081804"),
    (1111111111, "14050471"),
    (1234567890, "89005924"),
    (2000000000, "69279037"),
    (20000000000, "65353130"),
]


@pytest.mark.parametrize("counter,expected", list(enumerate(RFC4226_HOTP)))
def test_hotp_matches_rfc4226(counter, expected):
    assert totp.hotp(RFC_SECRET, counter) == expected


@pytest.mark.parametrize("at,expected", RFC6238_TOTP)
def test_totp_matches_rfc6238(at, expected):
    assert totp.totp(RFC_SECRET, at=at, digits=8) == expected


def test_the_two_tables_agree_where_they_overlap():
    """T=59 at a 30-second step is counter 1. If this ever stops holding, one
    of the tables above was mistyped and the rest of this file is measuring a
    transcription error rather than the code."""
    assert totp.totp(RFC_SECRET, at=59)[-6:] == RFC4226_HOTP[1]


# ---- the window, which is the part that decides how long a code lives -------

def test_a_code_is_valid_in_its_own_step():
    now = 1700000000
    assert totp.verify(RFC_SECRET, totp.totp(RFC_SECRET, at=now), at=now)


def test_a_code_survives_one_step_of_drift_either_way():
    """Clocks drift and people type slowly. One step either side is the whole
    tolerance -- not a nicety, and not open-ended."""
    now = 1700000000
    for shift in (-totp.PERIOD, totp.PERIOD):
        code = totp.totp(RFC_SECRET, at=now + shift)
        assert totp.verify(RFC_SECRET, code, at=now), f"rejected {shift}s of drift"


def test_a_code_two_steps_old_is_refused():
    """The reason the window is one step. Two steps would double the time an
    intercepted code stays usable, which is the thing TOTP exists to keep
    short."""
    now = 1700000000
    for shift in (-2 * totp.PERIOD, 2 * totp.PERIOD):
        code = totp.totp(RFC_SECRET, at=now + shift)
        assert not totp.verify(RFC_SECRET, code, at=now), \
            f"a code {shift}s away was accepted"


@pytest.mark.parametrize("junk", ["", "12345", "1234567", "abcdef", "12 34 56",
                                  None, "00000a", "٠١٢٣٤٥"])
def test_rubbish_is_refused_without_raising(junk):
    """Including the empty string and None: this runs on a login form, so
    whatever arrives has to be answered with False and not a 500."""
    assert totp.verify(RFC_SECRET, junk, at=1700000000) is False


def test_a_wrong_code_is_just_wrong():
    now = 1700000000
    right = totp.totp(RFC_SECRET, at=now)
    wrong = "000000" if right != "000000" else "111111"
    assert totp.verify(RFC_SECRET, wrong, at=now) is False


@pytest.mark.parametrize("at", [0, 1, 29, 30, 31])
def test_the_first_minute_of_the_epoch_does_not_raise(at):
    """There is no step before the first one to drift back into, and packing a
    negative counter RAISES -- a login form answering a wrong code with a 500.
    Nobody runs a clock at 1970, but a container with no RTC and no NTP yet
    starts there, and that is exactly when somebody is logging in to fix it."""
    assert totp.verify(RFC_SECRET, "123456", at=at) is False
    assert totp.verify(RFC_SECRET, totp.totp(RFC_SECRET, at=at), at=at) is True


def test_a_secret_can_be_typed_back_in_the_way_it_is_shown():
    """It is displayed in blocks for people with no camera, and authenticator
    apps lowercase it. Both have to come back to the same key."""
    s = totp.new_secret()
    now = 1700000000
    code = totp.totp(s, at=now)
    assert totp.verify(totp.grouped(s), code, at=now), "spaced secret was rejected"
    assert totp.verify(s.lower(), code, at=now), "lowercase secret was rejected"


def test_two_secrets_do_not_accept_each_other_s_codes():
    a, b = totp.new_secret(), totp.new_secret()
    now = 1700000000
    assert not totp.verify(b, totp.totp(a, at=now), at=now)


def test_secrets_are_not_predictable():
    assert len({totp.new_secret() for _ in range(50)}) == 50


def test_the_provisioning_uri_says_what_the_app_needs():
    uri = totp.provisioning_uri("SECRETSECRETSECR", "alice")
    assert uri.startswith("otpauth://totp/")
    for part in ("secret=SECRETSECRETSECR", "issuer=Sysible+SLOP",
                 "digits=6", "period=30", "algorithm=SHA1"):
        assert part in uri, f"the URI does not carry {part}: {uri}"
    assert "alice" in uri
