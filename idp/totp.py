"""Time-based one-time passwords (RFC 6238), in the standard library.

The IdP's requirements.txt says what this module is doing here: "deliberately
tiny. Everything else (sqlite3, hashlib.scrypt, hmac, secrets) is Python
stdlib, so the identity provider stays easy to audit." A second factor is
exactly the component where that matters most, and TOTP is a HMAC, a counter
and a modulo -- about forty lines. Pulling in a dependency to do that, in a
platform that ships as an ISO and runs airgapped, would cost more than it
saves.

Verified against the published test vectors, not against itself: RFC 4226's
HOTP table (counter 0-9) and RFC 6238's TOTP table (six timestamps). Those two
overlap at one value -- TOTP at T=59 with a 30-second step is HOTP counter 1,
and both tables say 287082 -- so they check each other as well as this code.
"""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
import urllib.parse

DIGITS = 6
PERIOD = 30
# One step either side. Clocks drift and people type slowly; two steps would
# double the window an intercepted code stays usable in, which is the thing the
# scheme exists to keep short.
WINDOW = 1


def new_secret(length: int = 20) -> str:
    """A fresh base32 secret. 20 bytes = 160 bits, the SHA-1 block the RFC uses
    and what every authenticator app expects."""
    return base64.b32encode(secrets.token_bytes(length)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    """Base32 as the apps write it: case-insensitive, spaces allowed (people
    retype these off a screen), padding optional."""
    s = re.sub(r"[\s-]", "", secret or "").upper()
    s += "=" * (-len(s) % 8)
    return base64.b32decode(s, casefold=True)


def hotp(secret: str, counter: int, digits: int = DIGITS) -> str:
    """RFC 4226. Dynamic truncation: the low nibble of the last byte picks where
    in the digest to read the four bytes from, and the high bit is masked off so
    the result is the same on every machine's signed arithmetic."""
    mac = hmac.new(_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def totp(secret: str, at: float = None, digits: int = DIGITS,
         period: int = PERIOD) -> str:
    """RFC 6238: HOTP whose counter is the number of whole periods since the
    epoch."""
    now = time.time() if at is None else at
    return hotp(secret, int(now // period), digits)


def verify(secret: str, code: str, at: float = None, digits: int = DIGITS,
           period: int = PERIOD, window: int = WINDOW) -> bool:
    """True if `code` is valid now, or within `window` steps either side.

    Compared with compare_digest: a plain == leaks, through how long it takes to
    fail, how many leading digits were right, and six digits is a small enough
    space for that to matter.
    """
    code = re.sub(r"\s", "", code or "")
    # ASCII digits, checked as ASCII. str.isdigit() is Unicode-aware and says
    # yes to "٠١٢٣٤٥", which then reaches compare_digest -- and comparing
    # strings with non-ASCII characters RAISES there. A login form has no
    # business turning a strange keyboard into a 500.
    if len(code) != digits or not code.isascii() or not code.isdigit():
        return False
    now = time.time() if at is None else at
    counter = int(now // period)
    for drift in range(-window, window + 1):
        step = counter + drift
        # Before the first period there is no step to drift back into, and
        # struct.pack(">Q", -1) RAISES rather than returning False -- a login
        # form that answers a wrong code with a 500. Found by the test that
        # feeds this rubbish.
        if step < 0:
            continue
        if hmac.compare_digest(hotp(secret, step, digits), code):
            return True
    return False


def provisioning_uri(secret: str, username: str, issuer: str = "Sysible SLOP") -> str:
    """The otpauth:// URI every authenticator app understands. On a phone it is
    a link: tapping it opens the app with the account already filled in, which
    is the enrolment path that does not need a camera pointed at a screen."""
    label = urllib.parse.quote(f"{issuer}:{username}", safe="")
    q = urllib.parse.urlencode({
        "secret": secret, "issuer": issuer,
        "algorithm": "SHA1", "digits": DIGITS, "period": PERIOD,
    })
    return f"otpauth://totp/{label}?{q}"


def grouped(secret: str, size: int = 4) -> str:
    """The secret in blocks, for typing in by hand when there is no camera."""
    return " ".join(secret[i:i + size] for i in range(0, len(secret), size))
