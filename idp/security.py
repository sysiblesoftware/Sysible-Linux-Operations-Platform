"""Enterprise security controls for SLOP's identity provider.

Asked for as: "Sysible controller enterprise edition had mfa and bunch of other
security controls. Add those to slop", and then narrowed to four — password
policy, account lockout, session & device control, audit & retention. The second
factor shipped first and lives in totp.py; these are the other four.

The policies live in platform_settings, not in the environment, because an
estate's security posture is something an administrator changes at 16:00 on a
Tuesday and must be able to see afterwards. Every default below is what the IdP
already did before there was a setting, so turning nothing on changes nothing.

Two rules shape all of it:

  * A control that locks everybody out is not a security control, it is an
    outage. Password expiry forces a CHANGE, it does not refuse the sign-in;
    MFA enforcement sends an un-enrolled user to enrol; a lockout always has a
    way back that does not need the locked-out person.

  * Nothing here may claim to know something it does not. A session's "device"
    is a self-reported User-Agent string, so it is labelled as the browser's own
    claim rather than presented as a device inventory.

Pure where it can be: the policy checks take values and return answers, so they
can be tested without a database, a clock or a request.
"""
from __future__ import annotations

import re
import time

# ---------------------------------------------------------------------------
# Password policy
# ---------------------------------------------------------------------------
# Defaults match what the IdP enforced before this existed (a 10-character
# minimum, SLOP_MIN_PASSWORD_LEN), so an estate that never opens the screen
# keeps exactly the rules it had.
PASSWORD_DEFAULTS = {
    "min_length": 10,
    "require_upper": False,
    "require_lower": False,
    "require_digit": False,
    "require_symbol": False,
    # Refuse the handful of passwords that every credential-stuffing list opens
    # with. NOT a dictionary check — a 100k-word list in the IdP image would be
    # security theatre at the cost of the image; this catches "Password123!",
    # which a complexity rule happily accepts.
    "reject_common": True,
    # How many previous passwords to refuse. 0 = only the current one, which is
    # what the IdP already did.
    "history": 0,
    # Days before a password must be changed. 0 = never. Expiry sets
    # must_change; it NEVER refuses the sign-in.
    "max_age_days": 0,
}

# Deliberately short, and chosen from the openings of real credential-stuffing
# lists rather than from a generator: these are the ones a complexity rule waves
# through. Compared case-insensitively, with trailing digits and punctuation
# stripped, so Password1!, password123 and PASSWORD all land on "password".
_COMMON = {
    "password", "passw0rd", "letmein", "welcome", "admin", "administrator",
    "qwerty", "qwertyuiop", "iloveyou", "monkey", "dragon", "sunshine",
    "princess", "football", "baseball", "superman", "trustno", "changeme",
    "secret", "default", "root", "toor", "test", "guest", "login", "abc",
    "sysible", "slop", "controller",
}
_TRAILING = re.compile(r"[0-9!@#$%^&*()_+\-=\[\]{};:'\",.<>/?\\|`~]+$")
_SYMBOL = re.compile(r"[^A-Za-z0-9]")


def password_policy(get_setting) -> dict:
    """The stored policy, with every missing or unreadable field defaulted.

    `get_setting(key, default)` is passed in so this module needs no database:
    the caller owns storage, and a test can hand it a dict.
    """
    out = dict(PASSWORD_DEFAULTS)
    for key, default in PASSWORD_DEFAULTS.items():
        raw = get_setting("pw_" + key, "")
        if raw == "" or raw is None:
            continue
        if isinstance(default, bool):
            out[key] = str(raw).strip().lower() in ("1", "true", "yes", "on")
        else:
            try:
                out[key] = max(0, int(raw))
            except (TypeError, ValueError):
                pass                       # keep the default rather than 0
    # A minimum of zero is not a policy, it is a mistake with a keyboard.
    out["min_length"] = max(1, min(int(out["min_length"]), 256))
    out["history"] = min(int(out["history"]), 24)
    out["max_age_days"] = min(int(out["max_age_days"]), 3650)
    return out


def _stem(password: str) -> str:
    """What a password is 'really' — lowercased, with a trailing run of digits
    and punctuation removed. Password123! and password are the same guess."""
    return _TRAILING.sub("", (password or "").strip().lower())


def password_problems(password: str, policy: dict, username: str = "") -> list:
    """Every reason this password is refused, in the order a person would fix
    them. A list rather than the first failure: being told "too short", fixing
    it, and then being told "needs a digit" is three round trips for one form.
    """
    pw = password or ""
    out = []
    if len(pw) < policy["min_length"]:
        out.append(f"Use at least {policy['min_length']} characters.")
    if policy["require_upper"] and not any(c.isupper() for c in pw):
        out.append("Include an upper-case letter.")
    if policy["require_lower"] and not any(c.islower() for c in pw):
        out.append("Include a lower-case letter.")
    if policy["require_digit"] and not any(c.isdigit() for c in pw):
        out.append("Include a digit.")
    if policy["require_symbol"] and not _SYMBOL.search(pw):
        out.append("Include a symbol.")
    if policy["reject_common"]:
        stem = _stem(pw)
        if stem in _COMMON:
            out.append("That is one of the first passwords an attacker tries.")
        elif username and stem and stem == _stem(username):
            out.append("Don't use your username as your password.")
    return out


def password_expired(updated_at, policy: dict, now=None) -> bool:
    """Whether this password is past its maximum age.

    The caller turns this into must_change, NOT into a refusal: an expiry that
    locks the estate out is an outage with a security rationale.
    """
    days = policy.get("max_age_days") or 0
    if not days or not updated_at:
        return False
    now = time.time() if now is None else now
    return (now - float(updated_at)) > days * 86400


# ---------------------------------------------------------------------------
# Account lockout
# ---------------------------------------------------------------------------
# The in-memory throttle in app.py is a RATE LIMIT: it slows a burst, forgets
# everything on restart, and is invisible to an administrator. A lockout is a
# different control — persistent, per-account, and something you can see and
# lift. Both are kept: the throttle blunts spraying across many accounts, the
# lockout stops a sustained attack on one.
LOCKOUT_DEFAULTS = {
    # 0 disables lockout entirely, which is the default: an estate that has not
    # chosen a threshold must not acquire one from an upgrade.
    "threshold": 0,
    "window_minutes": 15,
    # Minutes a lock lasts. 0 means "until an administrator lifts it", which is
    # the stricter reading and needs to be a deliberate choice, because it is the
    # setting that can leave nobody able to sign in.
    "duration_minutes": 15,
}


def lockout_policy(get_setting) -> dict:
    out = dict(LOCKOUT_DEFAULTS)
    for key, default in LOCKOUT_DEFAULTS.items():
        raw = get_setting("lock_" + key, "")
        if raw in ("", None):
            continue
        try:
            out[key] = max(0, int(raw))
        except (TypeError, ValueError):
            pass
    out["threshold"] = min(out["threshold"], 100)
    out["window_minutes"] = max(1, min(out["window_minutes"], 1440))
    out["duration_minutes"] = min(out["duration_minutes"], 10080)   # a week
    return out


def lock_until(policy: dict, now=None):
    """When a lock taken NOW should lift, or 0 for "until an administrator does".

    Returned rather than written, so the caller decides what to persist and this
    stays testable against a fixed clock.
    """
    now = int(time.time() if now is None else now)
    mins = policy.get("duration_minutes") or 0
    return now + mins * 60 if mins else 0


def lock_state(locked_until, now=None) -> tuple:
    """(locked, seconds_left). seconds_left is 0 for an indefinite lock, which is
    not the same as "not locked" — the caller must read `locked` for that."""
    if not locked_until:
        return False, 0
    now = int(time.time() if now is None else now)
    if locked_until < 0:                   # sentinel for an indefinite lock
        return True, 0
    if locked_until <= now:
        return False, 0
    return True, locked_until - now


# ---------------------------------------------------------------------------
# Session & device control
# ---------------------------------------------------------------------------
SESSION_DEFAULTS = {
    # Minutes of inactivity after which a session stops being accepted. 0 = the
    # absolute TTL alone decides, which is what the IdP did before.
    "idle_minutes": 0,
    # Most simultaneous sessions per account. 0 = unlimited. When exceeded the
    # OLDEST is dropped, never the new one: refusing the new sign-in would lock
    # a person out of their own account from a new device.
    "max_per_user": 0,
}


def session_policy(get_setting) -> dict:
    out = dict(SESSION_DEFAULTS)
    for key, default in SESSION_DEFAULTS.items():
        raw = get_setting("sess_" + key, "")
        if raw in ("", None):
            continue
        try:
            out[key] = max(0, int(raw))
        except (TypeError, ValueError):
            pass
    out["idle_minutes"] = min(out["idle_minutes"], 10080)
    out["max_per_user"] = min(out["max_per_user"], 100)
    return out


def session_idle_expired(last_seen, policy: dict, now=None) -> bool:
    mins = policy.get("idle_minutes") or 0
    if not mins or not last_seen:
        return False
    now = time.time() if now is None else now
    return (now - float(last_seen)) > mins * 60


# A User-Agent is whatever the client says it is. These names are a READING of
# that string, offered so a person can recognise their own session in a list —
# not a device inventory, and the UI says so.
_UA_BROWSERS = (
    ("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
    ("Chrome/", "Chrome"), ("Safari/", "Safari"), ("curl/", "curl"),
    ("python-requests", "python-requests"), ("HTTPie", "HTTPie"),
)
_UA_PLATFORMS = (
    ("Windows NT", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"),
    ("iPad", "iPad"), ("Mac OS X", "macOS"), ("Macintosh", "macOS"),
    ("CrOS", "ChromeOS"), ("Linux", "Linux"),
)


def describe_agent(user_agent: str) -> str:
    """A short, human reading of a User-Agent, or "unknown"."""
    ua = (user_agent or "").strip()
    if not ua:
        return "unknown"
    browser = next((name for frag, name in _UA_BROWSERS if frag in ua), "")
    platform = next((name for frag, name in _UA_PLATFORMS if frag in ua), "")
    if browser and platform:
        return f"{browser} on {platform}"
    return browser or platform or ua[:40]


# ---------------------------------------------------------------------------
# Audit & retention
# ---------------------------------------------------------------------------
# Every event the IdP records. Listed rather than free-form so a console can
# offer them as a filter and a test can prove each one is actually written —
# an audit vocabulary nobody emits is the most convincing kind of empty log.
AUDIT_EVENTS = (
    "signin.ok", "signin.failed", "signin.locked", "signin.mfa_ok",
    "signin.mfa_failed", "signin.recovery_used", "signout",
    "account.locked", "account.unlocked",
    "password.changed", "password.reset", "password.expired",
    "mfa.enabled", "mfa.disabled", "mfa.recovery_regenerated",
    "user.created", "user.deleted", "user.role_changed",
    "session.revoked", "session.revoked_all", "session.evicted",
    "policy.changed", "grant.set", "grant.revoked",
)

AUDIT_DEFAULTS = {
    # Days of history to keep. 0 = keep everything, which is the default: an
    # upgrade must never start deleting an audit trail on its own.
    "retention_days": 0,
    # Hard ceiling on rows, so an unattended estate cannot fill its volume with
    # sign-in records. Trimming the OLDEST is authorized retention.
    "max_rows": 200000,
}


def audit_policy(get_setting) -> dict:
    out = dict(AUDIT_DEFAULTS)
    for key, default in AUDIT_DEFAULTS.items():
        raw = get_setting("audit_" + key, "")
        if raw in ("", None):
            continue
        try:
            out[key] = max(0, int(raw))
        except (TypeError, ValueError):
            pass
    out["retention_days"] = min(out["retention_days"], 3650)
    out["max_rows"] = min(out["max_rows"], 5000000)
    return out
