#!/usr/bin/env python3
"""Sysible Linux Operations Platform — the SLOP Identity Provider (CE).

SLOP is the single front door for the three Sysible apps (Controller, SLEP,
Connect). This service is the ONE place a user signs in: it owns the user
store, issues the shared single-sign-on session, and is where every account
and password (for all three apps) is managed — because behind the gateway the
apps no longer keep their own logins; they trust the identity SLOP asserts.

How the pieces fit (see ../docs/SSO.md for the full contract):

  browser ──► Caddy gateway ──► app (Controller/SLEP/Connect)
                 │  forward_auth
                 ▼
             this IdP  /auth/verify   ← "is this browser signed in?"

  * A browser signs in here (POST /login). We set a HOST-ONLY session cookie
    (no Domain=). SLOP is ONE origin — the portal and all three apps share it,
    addressed by path — so that one cookie rides every /controller /slep /connect
    request, which is what makes it single sign-on rather than three logins.
  * On each proxied request Caddy calls GET /auth/verify with the browser's
    cookies. We answer 200 + headers `X-Sysible-User` / `X-Sysible-Role` when
    the session is valid (Caddy copies those onto the upstream request and adds
    the shared-secret header so the app can trust them), or 401 so Caddy bounces
    the browser to /login.
  * Password resets for ALL THREE apps happen here (self-service /account, or a
    superuser resetting anyone from /admin), because this is the sole credential.

CE scope: a small, dependency-light service (FastAPI + stdlib sqlite3 + stdlib
scrypt). EE hardening (MFA, external IdP/OIDC federation, per-app fine-grained
RBAC, signed assertions, mTLS to the apps) is deliberately left for the EE build.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from html import escape
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import security
import tlsconfig
import totp
import updates

# ---------------------------------------------------------------------------
# Configuration (env-driven; every value has a working single-host default).
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get("SLOP_DATA_DIR", "/data")
DB_PATH = os.environ.get("SLOP_DB_PATH", os.path.join(DATA_DIR, "slop-idp.db"))

# SLOP has NO configured domain: it answers on whatever IP/name the client uses,
# on one origin addressed by path. The session cookie is therefore always HOST-ONLY
# (no Domain=), which is the only valid choice for a raw IP and needs no config. The
# CSRF checks below are same-origin (compare against the request's own host), so
# nothing here needs to know the address.
COOKIE = "sysible_sso"
# Double-submit CSRF token cookie. Deliberately HOST-ONLY (no Domain=), matching
# the session cookie, and readable by our own form
# JS-free flow (the server echoes it into a hidden field); a state-changing POST
# must return the same value in that field.
CSRF_COOKIE = "sysible_csrf"
# The ticket a password buys when the account has a second factor. Short-lived,
# role-less, and never accepted as a session.
MFA_COOKIE = "sysible_mfa"

# Secure cookie by default (the gateway always terminates TLS). A deliberate
# plain-HTTP dev run opts out so the cookie rides http:// during local testing.
_ALLOW_INSECURE = os.environ.get("SLOP_ALLOW_INSECURE_COOKIE", "0") == "1"
SESSION_TTL = int(os.environ.get("SLOP_SESSION_TTL", str(12 * 3600)))  # 12h

# Brute-force throttle for POST /login. Caddy is the SOLE front end and APPENDS
# the real client to X-Forwarded-For, so _client_ip() takes the rightmost hop as
# the trusted per-client key (see the note there for why the raw proxy peer would
# collapse into one platform-wide bucket). We throttle on that client IP AND per
# target username, so neither source-address rotation nor username spraying slips
# past the cap — and one client's failures can't lock everyone else out.
_LOGIN_MAX = int(os.environ.get("SLOP_LOGIN_MAX_ATTEMPTS", "8"))
_LOGIN_WINDOW = int(os.environ.get("SLOP_LOGIN_WINDOW_S", "300"))
# Bound the in-memory attempt map: a flood of distinct usernames/peers must not
# grow it without limit. Empty/expired buckets are purged each check; if still
# over this many keys, the stalest are evicted.
_LOGIN_ATTEMPTS_MAX_KEYS = int(os.environ.get("SLOP_LOGIN_MAX_KEYS", "4096"))

# The three canonical SLOP roles, most→least privileged. Each app maps these onto
# its own vocabulary (e.g. SLEP: auditor→viewer). Keep this list authoritative.
ROLES = ("superuser", "operator", "auditor")
# Least→most privileged, so two grants can be compared.
_ROLE_RANK = {r: i for i, r in enumerate(reversed(ROLES))}

# The apps a role can be granted in. Kept as a literal rather than derived from
# _APP_ADMIN (defined further down, with the admin UI) so the storage layer has no
# forward reference into the presentation layer; a test pins the two together.
APPS = ("controller", "slep", "connect", "baseline", "flashback", "visualizer")
ANY_APP = "*"
SUBJECT_KINDS = ("user", "group")

# What the UI calls `superuser`. The wire value is unchanged on purpose: every app
# validates X-Sysible-Role against its own tuple and REFUSES a value it does not
# know, so renaming it here would lock every app out until all of them shipped the
# new word together.
ROLE_LABELS = {"superuser": "Admin", "operator": "Operator", "auditor": "Auditor"}

# Accepted username shape at CREATION time (existing/bootstrap accounts are never
# re-validated). Keep it to a portable identifier set so the same name is valid as
# a primary key here and in every downstream app's user vocabulary.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")

# scrypt work factors (OWASP-ish interactive defaults). Stored alongside each hash
# so a later bump doesn't lock out existing users. scrypt's buffer is ~128*r*N
# bytes; OpenSSL caps that at 32 MiB unless we raise maxmem, so set a generous
# ceiling that comfortably fits these params (and any stored older ones).
_SCRYPT = dict(n=2 ** 15, r=8, p=1)
_SCRYPT_MAXMEM = 256 * 1024 * 1024


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def _db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_db() -> None:
    with _db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                   username     TEXT PRIMARY KEY,
                   pw_hash      TEXT NOT NULL,
                   role         TEXT NOT NULL,
                   must_change  INTEGER NOT NULL DEFAULT 0,
                   created_at   INTEGER NOT NULL,
                   updated_at   INTEGER NOT NULL
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                   token_hash  TEXT PRIMARY KEY,
                   username    TEXT NOT NULL,
                   role        TEXT NOT NULL,
                   created_at  INTEGER NOT NULL,
                   expires_at  INTEGER NOT NULL
               )"""
        )
        # ---- who may do what, and where ---------------------------------
        # SLOP owns identity. Before this, `users.role` was ONE role for the whole
        # platform: an operator was an operator of every app, and an organization
        # was a concept that lived inside SLEP only. These tables move both up here
        # so a grant can say "operator of the Controller, in this organization" and
        # nothing else.
        c.execute(
            """CREATE TABLE IF NOT EXISTS organizations (
                   id         INTEGER PRIMARY KEY AUTOINCREMENT,
                   name       TEXT NOT NULL UNIQUE,
                   created_at INTEGER NOT NULL
               )"""
        )
        # `groups` is a keyword in enough SQL dialects to be worth avoiding.
        c.execute(
            """CREATE TABLE IF NOT EXISTS user_groups (
                   id         INTEGER PRIMARY KEY AUTOINCREMENT,
                   name       TEXT NOT NULL UNIQUE,
                   created_at INTEGER NOT NULL
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS group_members (
                   group_id INTEGER NOT NULL,
                   username TEXT NOT NULL,
                   PRIMARY KEY (group_id, username)
               )"""
        )
        # One row = one grant. org_id NULL means every organization; app '*' means
        # every app. A user's effective role is the MOST privileged grant that
        # matches, whether it reached them directly or through a group.
        c.execute(
            """CREATE TABLE IF NOT EXISTS grants (
                   id           INTEGER PRIMARY KEY AUTOINCREMENT,
                   subject_kind TEXT NOT NULL,
                   subject      TEXT NOT NULL,
                   org_id       INTEGER,
                   app          TEXT NOT NULL,
                   role         TEXT NOT NULL,
                   created_at   INTEGER NOT NULL,
                   UNIQUE (subject_kind, subject, org_id, app)
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS platform_settings (
                   key   TEXT PRIMARY KEY,
                   value TEXT NOT NULL
               )"""
        )
        # Administering SLOP itself (creating organizations, granting roles) is
        # deliberately NOT the same thing as being an administrator of every app.
        _add_column(c, "users", "platform_admin", "INTEGER NOT NULL DEFAULT 0")
        # ---- second factor ----------------------------------------------
        # The secret is the credential: anyone holding it can mint codes for
        # ever. It is stored because TOTP is symmetric and there is nowhere
        # else to put it, which is the argument for keeping the IdP's volume as
        # guarded as the password hashes already in this table.
        _add_column(c, "users", "totp_secret", "TEXT NOT NULL DEFAULT ''")
        _add_column(c, "users", "totp_enrolled_at", "INTEGER NOT NULL DEFAULT 0")
        # Recovery codes are HASHED, like passwords and session tokens. They are
        # shown once at enrolment and never again -- a list that can be re-read
        # from the console is a second password, not a recovery path.
        c.execute(
            """CREATE TABLE IF NOT EXISTS recovery_codes (
                   username   TEXT NOT NULL,
                   code_hash  TEXT NOT NULL,
                   created_at INTEGER NOT NULL,
                   used_at    INTEGER NOT NULL DEFAULT 0,
                   PRIMARY KEY (username, code_hash)
               )"""
        )
        # ---- account lockout --------------------------------------------
        # The in-memory throttle further down is a RATE LIMIT: it slows a burst,
        # forgets everything on restart and is invisible to an administrator. A
        # lock is a different control — persistent, per-account, and something
        # that can be seen and lifted. -1 means "until an administrator lifts
        # it", which is distinct from 0 (not locked) precisely because an
        # indefinite lock is the setting that can leave nobody able to sign in.
        _add_column(c, "users", "locked_until", "INTEGER NOT NULL DEFAULT 0")
        _add_column(c, "users", "lock_reason", "TEXT NOT NULL DEFAULT ''")
        # When the password was last set, for expiry. Seeded from updated_at for
        # existing accounts rather than from now: a migration that pretended every
        # password was fresh today would postpone the first rotation by its whole
        # period, which is the one thing an expiry policy exists to prevent.
        _add_column(c, "users", "pw_changed_at", "INTEGER NOT NULL DEFAULT 0")
        c.execute("UPDATE users SET pw_changed_at = updated_at WHERE pw_changed_at = 0")
        c.execute(
            """CREATE TABLE IF NOT EXISTS login_failures (
                   username   TEXT NOT NULL,
                   at         INTEGER NOT NULL,
                   ip         TEXT NOT NULL DEFAULT ''
               )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_login_failures ON login_failures (username, at)")
        # ---- password history -------------------------------------------
        # HASHES, with their scrypt parameters, exactly as users.pw_hash holds
        # them: a history of recoverable passwords would be a worse thing to keep
        # than no history at all.
        c.execute(
            """CREATE TABLE IF NOT EXISTS password_history (
                   username   TEXT NOT NULL,
                   pw_hash    TEXT NOT NULL,
                   created_at INTEGER NOT NULL
               )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_pw_history ON password_history (username, created_at)")
        # ---- sessions: whose, from where, and when last used --------------
        # user_agent is the BROWSER'S OWN CLAIM and is labelled as such wherever
        # it is shown. last_seen is what makes an idle timeout possible and what
        # lets a person recognise which row in the list is the laptop in front
        # of them.
        _add_column(c, "sessions", "ip", "TEXT NOT NULL DEFAULT ''")
        _add_column(c, "sessions", "user_agent", "TEXT NOT NULL DEFAULT ''")
        _add_column(c, "sessions", "last_seen", "INTEGER NOT NULL DEFAULT 0")
        c.execute("UPDATE sessions SET last_seen = created_at WHERE last_seen = 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (username, created_at)")
        # ---- the security audit trail -------------------------------------
        # Separate from any app's activity log: this records what happened to
        # IDENTITY — who signed in, who was locked out, whose role changed — and
        # it is the record an estate is asked for when something goes wrong.
        c.execute(
            """CREATE TABLE IF NOT EXISTS security_audit (
                   id      INTEGER PRIMARY KEY AUTOINCREMENT,
                   at      INTEGER NOT NULL,
                   event   TEXT NOT NULL,
                   actor   TEXT NOT NULL DEFAULT '',
                   subject TEXT NOT NULL DEFAULT '',
                   detail  TEXT NOT NULL DEFAULT '',
                   ip      TEXT NOT NULL DEFAULT ''
               )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_audit_at ON security_audit (at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_audit_event ON security_audit (event, at)")
        # A password that has been accepted but not yet seconded. NOT a session:
        # it carries no role, /auth/verify will not look at it, and it dies in
        # five minutes. Separate table so there is no possibility of one being
        # mistaken for the other.
        c.execute(
            """CREATE TABLE IF NOT EXISTS mfa_pending (
                   token_hash TEXT PRIMARY KEY,
                   username   TEXT NOT NULL,
                   next_url   TEXT NOT NULL DEFAULT '/',
                   created_at INTEGER NOT NULL,
                   expires_at INTEGER NOT NULL
               )"""
        )


def _add_column(c: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Add a column if it isn't there. sqlite has no ADD COLUMN IF NOT EXISTS, and
    this is the first schema change the IdP has ever made to an existing table."""
    have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
    if column not in have:
        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _setting(key: str, default: str = "") -> str:
    with _db() as c:
        r = c.execute("SELECT value FROM platform_settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def _set_setting(key: str, value: str) -> None:
    with _db() as c:
        c.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def rbac_enforced() -> bool:
    """Whether per-app grants actually decide access yet.

    Off by default, and deliberately. Turning the new model on is a revocation:
    until this is flipped, /auth/verify keeps stamping the global role exactly as
    it always has, so an upgrade cannot lock a running platform's operators out of
    every app before anyone has had the chance to grant them anything."""
    return _setting("rbac_enforced", "0") == "1"


def effective_role(username: str, app: str, org_id: int | None = None) -> str | None:
    """The role `username` holds in `app`, or None if they hold none.

    The most privileged matching grant wins, and a grant reaches a user either
    directly or through a group they belong to. A grant for app '*' counts for
    every app; a grant with org_id NULL counts in every organization. Asking about
    a specific organization also matches the org-wide grants, because "operator
    everywhere" must not be narrower than "operator here".

    NOTHING PASSES org_id TODAY. /auth/verify, the only caller that decides
    access, asks (username, app) because the gateway has no organization to pass
    and no app has one to scope to -- so an organization-scoped grant matches
    nothing here and resolves to None. set_grant refuses to create one for that
    reason. The argument and the filter are kept because they are correct and
    are what an app that CAN scope will use."""
    if app != ANY_APP and app not in APPS:
        return None
    with _db() as c:
        rows = c.execute(
            """SELECT g.role FROM grants g
                WHERE g.app IN (?, ?)
                  AND (g.org_id IS NULL OR g.org_id = ?)
                  AND ( (g.subject_kind='user'  AND g.subject = ?)
                     OR (g.subject_kind='group' AND g.subject IN (
                            SELECT ug.name FROM user_groups ug
                              JOIN group_members gm ON gm.group_id = ug.id
                             WHERE gm.username = ?)) )""",
            (app, ANY_APP, org_id, username, username),
        ).fetchall()
    ranked = [r["role"] for r in rows if r["role"] in ROLES]
    if not ranked:
        return None
    return max(ranked, key=lambda r: _ROLE_RANK[r])


def org_roles(username: str, app: str) -> dict:
    """{organization name: role} for `username` in `app` — the thing an app needs
    to scope a request to a tenant, which until now nothing could ask for.

    The grant model has always had an org dimension and nothing consumed it:
    /auth/verify asked effective_role(username, app) with no organization, so a
    grant scoped to one resolved to nothing and the administrator who made it had
    silently removed access instead of narrowing it. This is the other half.

    Two kinds of grant, and the difference is the whole point:

      * org_id NULL -- "this role in EVERY organization". It appears here against
        every org that exists, because that is what it means; an app must not
        read "operator everywhere" as narrower than "operator in one place".
      * org_id N    -- that role in that organization alone.

    Most privileged wins per organization, and a grant reaches a user directly or
    through a group, exactly as effective_role resolves it. Names, not ids: the
    app matches them to its own organizations, and an id would make two databases
    agree on numbering, which they never will.
    """
    if app != ANY_APP and app not in APPS:
        return {}
    with _db() as c:
        rows = c.execute(
            """SELECT g.role AS role, g.org_id AS org_id, o.name AS org_name
                 FROM grants g LEFT JOIN organizations o ON o.id = g.org_id
                WHERE g.app IN (?, ?)
                  AND ( (g.subject_kind='user'  AND g.subject = ?)
                     OR (g.subject_kind='group' AND g.subject IN (
                            SELECT ug.name FROM user_groups ug
                              JOIN group_members gm ON gm.group_id = ug.id
                             WHERE gm.username = ?)) )""",
            (app, ANY_APP, username, username)).fetchall()
        every = [r["name"] for r in c.execute("SELECT name FROM organizations")]
    out: dict[str, str] = {}

    def _offer(name, role):
        if role not in ROLES or not name:
            return
        if name not in out or _ROLE_RANK[role] > _ROLE_RANK[out[name]]:
            out[name] = role

    for r in rows:
        if r["org_id"] is None:
            for name in every:
                _offer(name, r["role"])
        else:
            _offer(r["org_name"], r["role"])
    return out


# The header the gateway stamps so an app can scope a request to a tenant.
# `name=role` pairs, comma separated, each NAME percent-encoded -- an
# organization is named by a human and may hold a comma, an equals sign or a
# character outside ASCII, none of which a header value may carry raw.
# "asserted, and the answer is none" must not look like "nothing asserted at
# all": the first means the user holds no org-bearing grant, the second means an
# older gateway that cannot answer, and an app has to fall back on one and not
# the other. An empty header value is exactly what a proxy is entitled to drop,
# so none is spelled with a sentinel that survives the trip.
NO_ORGS = "-"


def encode_org_roles(mapping: dict) -> str:
    if not mapping:
        return NO_ORGS
    return ",".join(f"{quote(str(k), safe='')}={quote(str(v), safe='')}"
                    for k, v in sorted(mapping.items()))


def migrate_rbac() -> None:
    """Carry today's administrators into the grant model. Runs once, idempotently.

    Only administrators come across, which is the decision taken deliberately:
    everyone else is re-granted on purpose rather than inheriting access nobody
    chose for them. Each existing superuser becomes a platform administrator AND
    gets a wildcard superuser grant, so the people who have to do the granting can
    still reach everything to do it.

    Nothing is revoked here. Enforcement is a separate switch (rbac_enforced), so
    this migration is safe to run on a live platform: it only adds rows."""
    if _setting("rbac_migrated") == "1":
        return
    now = int(time.time())
    with _db() as c:
        supers = [r["username"] for r in
                  c.execute("SELECT username FROM users WHERE role='superuser'").fetchall()]
        for u in supers:
            c.execute("UPDATE users SET platform_admin=1 WHERE username=?", (u,))
            c.execute("INSERT OR IGNORE INTO grants"
                      "(subject_kind,subject,org_id,app,role,created_at) "
                      "VALUES('user',?,NULL,?,'superuser',?)", (u, ANY_APP, now))
    _set_setting("rbac_migrated", "1")


def access_report() -> list[dict]:
    """Who would lose what the moment enforcement is turned on.

    This is the whole point of the switch being separate. Flipping it is a
    revocation, and an upgrade that silently removes an operator's access to every
    app -- then shows them a login that works and an app that 403s -- is indefensible.
    So the report names every account, the apps it would keep, and the apps it
    would lose, and the UI refuses to be cheerful about it."""
    with _db() as c:
        users = c.execute("SELECT username, role, platform_admin FROM users "
                          "ORDER BY username").fetchall()
    out = []
    for u in users:
        keeps, loses = [], []
        for app in APPS:
            (keeps if effective_role(u["username"], app) else loses).append(app)
        out.append({"username": u["username"], "role": u["role"],
                    "platform_admin": bool(u["platform_admin"]),
                    "keeps": keeps, "loses": loses})
    return out


# ---- organizations, groups, grants -------------------------------------
def list_orgs() -> list[sqlite3.Row]:
    with _db() as c:
        return c.execute("SELECT * FROM organizations ORDER BY name").fetchall()


def create_org(name: str) -> None:
    with _db() as c:
        c.execute("INSERT OR IGNORE INTO organizations(name,created_at) VALUES(?,?)",
                  (name, int(time.time())))


def delete_org(org_id: int) -> None:
    """Deleting an organization takes its grants with it. A grant pointing at an
    organization that no longer exists would be unreachable but still readable, and
    an org id is reused by AUTOINCREMENT only after a vacuum -- not a risk worth
    carrying for a row nobody can see."""
    with _db() as c:
        c.execute("DELETE FROM grants WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organizations WHERE id=?", (org_id,))


def list_groups() -> list[sqlite3.Row]:
    with _db() as c:
        return c.execute("SELECT * FROM user_groups ORDER BY name").fetchall()


def create_group(name: str) -> None:
    with _db() as c:
        c.execute("INSERT OR IGNORE INTO user_groups(name,created_at) VALUES(?,?)",
                  (name, int(time.time())))


def delete_group(group_id: int) -> None:
    with _db() as c:
        r = c.execute("SELECT name FROM user_groups WHERE id=?", (group_id,)).fetchone()
        if r:
            c.execute("DELETE FROM grants WHERE subject_kind='group' AND subject=?", (r["name"],))
        c.execute("DELETE FROM group_members WHERE group_id=?", (group_id,))
        c.execute("DELETE FROM user_groups WHERE id=?", (group_id,))


def group_members(group_id: int) -> list[str]:
    with _db() as c:
        return [r["username"] for r in
                c.execute("SELECT username FROM group_members WHERE group_id=? "
                          "ORDER BY username", (group_id,)).fetchall()]


def add_group_member(group_id: int, username: str) -> None:
    with _db() as c:
        if not c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise ValueError("no such user")
        c.execute("INSERT OR IGNORE INTO group_members(group_id,username) VALUES(?,?)",
                  (group_id, username))


def remove_group_member(group_id: int, username: str) -> None:
    with _db() as c:
        c.execute("DELETE FROM group_members WHERE group_id=? AND username=?",
                  (group_id, username))


def list_grants() -> list[sqlite3.Row]:
    with _db() as c:
        return c.execute(
            "SELECT g.*, o.name AS org_name FROM grants g "
            "LEFT JOIN organizations o ON o.id = g.org_id "
            "ORDER BY g.subject_kind, g.subject, g.app").fetchall()


def set_grant(subject_kind: str, subject: str, app: str, role: str,
              org_id: int | None = None) -> None:
    """Create or move one grant. Validated here rather than at the callers, because
    `app` and `role` reach SQL and X-Sysible-Role respectively, and an app that is
    handed a role it does not recognise refuses the request outright."""
    if subject_kind not in SUBJECT_KINDS:
        raise ValueError("subject must be a user or a group")
    if role not in ROLES:
        raise ValueError("role must be one of: " + ", ".join(ROLES))
    if app != ANY_APP and app not in APPS:
        raise ValueError("unknown app: " + app)
    with _db() as c:
        if subject_kind == "user":
            if not c.execute("SELECT 1 FROM users WHERE username=?", (subject,)).fetchone():
                raise ValueError("no such user")
        else:
            if not c.execute("SELECT 1 FROM user_groups WHERE name=?", (subject,)).fetchone():
                raise ValueError("no such group")
        if org_id is not None and not c.execute(
                "SELECT 1 FROM organizations WHERE id=?", (org_id,)).fetchone():
            raise ValueError("no such organization")
        # DELETE then INSERT, rather than ON CONFLICT ... DO UPDATE.
        #
        # SQLite treats NULLs as DISTINCT in a UNIQUE index, so for an org-wide
        # grant — org_id IS NULL, which is the common case — the conflict never
        # fired and a SECOND row was inserted beside the first. effective_role
        # takes the most privileged match, so the old row kept winning: setting
        # a superuser to auditor left them superuser, the Access page showed two
        # grants for one subject and app, and nothing reported an error.
        #
        # Demonstrated: two inserts with org_id NULL leave rows
        #   (1, None, 'superuser'), (2, None, 'auditor')
        # while the same pair with org_id 1 correctly leaves one.
        #
        # `IS` is SQLite's NULL-safe comparison, so one statement covers both
        # the org-wide and the per-organization case. The UNIQUE constraint
        # stays as a backstop for the non-NULL half.
        c.execute("DELETE FROM grants WHERE subject_kind=? AND subject=? "
                  "AND app=? AND org_id IS ?",
                  (subject_kind, subject, app, org_id))
        c.execute("INSERT INTO grants(subject_kind,subject,org_id,app,role,created_at) "
                  "VALUES(?,?,?,?,?,?)",
                  (subject_kind, subject, org_id, app, role, int(time.time())))


def revoke_grant(grant_id: int) -> None:
    with _db() as c:
        c.execute("DELETE FROM grants WHERE id=?", (grant_id,))


def app_from_path(path: str) -> str:
    """The app a request is for, from its mount prefix. '' means SLOP's own portal.

    The gateway stamps X-Sysible-App with the mount prefix it matched ('/slep'),
    because a role is granted per app and the IdP cannot answer "may this person
    in?" without knowing which one. Anything that is not a known app reads as the
    portal, which is the safe direction: the portal is a launcher and shows people
    what they can and cannot reach, so it must stay open to someone holding no
    grants at all -- otherwise the only page that could explain the situation is
    the one they are locked out of."""
    first = (path or "").strip().lstrip("/").split("/")[0].split("?")[0].lower()
    return first if first in APPS else ""


def _hash_password(password: str) -> str:
    """scrypt with a per-password random salt; self-describing so params can change."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, maxmem=_SCRYPT_MAXMEM, **_SCRYPT)
    return "scrypt${n}${r}${p}${salt}${hash}".format(
        salt=salt.hex(), hash=dk.hex(), **_SCRYPT
    )


def _verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, hash_hex = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


# A fixed dummy hash (current _SCRYPT params) verified against whenever the
# submitted username doesn't exist, so the login path always pays the same scrypt
# cost either way — closing the username-enumeration timing side channel.
_DUMMY_HASH = _hash_password(secrets.token_urlsafe(16))


def _get_user(username: str) -> sqlite3.Row | None:
    with _db() as c:
        return c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()


_INITIAL_PW_FILE = "initial-password"

# The credentials a fresh SLOP ships with. These are DOCUMENTED and therefore
# public: every install runs on them until somebody changes them, which is a
# deliberate product decision — "I can't find the default slop username and
# password" is the support question they exist to answer.
#
# The previous default generated a random password instead and wrote it to a
# 0600 file so it never entered the container log. That is still the right
# setting for anything reachable from outside, and it is one value away:
# SLOP_ADMIN_PASSWORD=random. Note that SLOP_MIN_PASSWORD_LEN (10 by default)
# applies to every password a human sets afterwards, so the default below is
# shorter than any replacement for it can be.
_DEFAULT_ADMIN_USER = "admin"
_DEFAULT_ADMIN_PASSWORD = "sysible"


def _initial_password_path() -> str:
    return os.path.join(os.environ.get("SLOP_DATA_DIR", "/data"), _INITIAL_PW_FILE)


def _write_initial_password(pw: str) -> str | None:
    """Drop the generated bootstrap password where only root in this container can
    read it. Returns the path, or None if it could not be written."""
    path = _initial_password_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(pw + "\n")
        os.chmod(path, 0o600)
        return path
    except OSError:
        return None


def _clear_initial_password() -> None:
    """Once the bootstrap account has signed in, the file has done its job."""
    try:
        os.unlink(_initial_password_path())
    except OSError:
        pass


def _upsert_user(username: str, password: str, role: str, must_change: bool) -> None:
    now = int(time.time())
    pw_hash = _hash_password(password)
    with _db() as c:
        c.execute(
            """INSERT INTO users(username, pw_hash, role, must_change, created_at,
                                 updated_at, pw_changed_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(username) DO UPDATE SET
                   pw_hash=excluded.pw_hash, role=excluded.role,
                   must_change=excluded.must_change, updated_at=excluded.updated_at,
                   pw_changed_at=excluded.pw_changed_at""",
            (username, pw_hash, role, int(must_change), now, now, now),
        )
    # pw_changed_at is what the expiry policy reads, and it is set HERE rather
    # than reusing updated_at, because updated_at also moves on a role change —
    # which would silently reset every account's rotation clock.
    _remember_password(username, pw_hash)


def _new_session(username: str, role: str, ip: str = "", user_agent: str = "") -> str:
    _sweep_expired_sessions()  # opportunistic, self-throttled bulk cleanup on login
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with _db() as c:
        c.execute(
            "INSERT INTO sessions(token_hash, username, role, created_at, expires_at, "
            "ip, user_agent, last_seen) VALUES(?,?,?,?,?,?,?,?)",
            (_sha(token), username, role, now, now + SESSION_TTL,
             (ip or "")[:64], (user_agent or "")[:300], now),
        )
    _enforce_session_cap(username)
    return token


def _enforce_session_cap(username: str) -> None:
    """Hold the account to its maximum concurrent sessions by dropping the
    OLDEST, never by refusing the newest.

    Refusing the new sign-in is the obvious reading of a cap and the wrong one:
    it locks a person out of their own account from a new device, and the device
    they would have to use to fix it is the one they no longer have. Dropping the
    oldest signs out a session they are not sitting at.
    """
    cap = sess_policy()["max_per_user"]
    if not cap:
        return
    with _db() as c:
        rows = c.execute("SELECT token_hash FROM sessions WHERE username=? "
                         "ORDER BY created_at DESC, rowid DESC", (username,)).fetchall()
        extra = [r["token_hash"] for r in rows[cap:]]
        for th in extra:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (th,))
    if extra:
        audit("session.evicted", actor="", subject=username,
              detail=f"{len(extra)} older session(s) signed out — the account is "
                     f"limited to {cap} at once")


# Touching last_seen on EVERY request would be a write per page view, and
# /auth/verify is called by every app on every request behind the gateway. One
# write a minute per session is enough for an idle timeout measured in minutes
# and for a list that says "last used" to the minute.
_SESSION_TOUCH_INTERVAL = 60


def _resolve_session(token: str | None) -> sqlite3.Row | None:
    if not token:
        return None
    now = int(time.time())
    with _db() as c:
        row = c.execute(
            "SELECT * FROM sessions WHERE token_hash=?", (_sha(token),)
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < now:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))
            return None
        # IDLE TIMEOUT. Separate from the absolute TTL: a 12-hour session left
        # open on an unattended machine is the thing this setting exists for, and
        # the absolute expiry cannot see the difference between that and a
        # session in active use.
        last = row["last_seen"] if "last_seen" in row.keys() else 0
        if security.session_idle_expired(last, sess_policy(), now):
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))
            return None
        if not last or now - last >= _SESSION_TOUCH_INTERVAL:
            c.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?",
                      (now, _sha(token)))
        return row


def sessions_for(username: str, current_token: str = "") -> list:
    """This account's live sessions, newest first, each marked if it is the one
    making the request.

    `device` is a READING of the browser's own User-Agent claim, not a device
    inventory — the page says so, because a list that looks authoritative about
    hardware invites exactly the wrong conclusion from an unfamiliar row.
    """
    cur = _sha(current_token) if current_token else ""
    now = int(time.time())
    with _db() as c:
        rows = c.execute("SELECT * FROM sessions WHERE username=? AND expires_at >= ? "
                         "ORDER BY created_at DESC", (username, now)).fetchall()
    return [{"token_hash": r["token_hash"],
             "current": r["token_hash"] == cur,
             "created_at": r["created_at"],
             "expires_at": r["expires_at"],
             "last_seen": (r["last_seen"] if "last_seen" in r.keys() else 0) or r["created_at"],
             "ip": (r["ip"] if "ip" in r.keys() else "") or "",
             "device": security.describe_agent(
                 r["user_agent"] if "user_agent" in r.keys() else "")}
            for r in rows]


def revoke_session_hash(username: str, token_hash: str) -> bool:
    """Drop one session of this user, by its hash. Scoped to the username so a
    guessed or copied hash from another account cannot be used to sign that
    account out."""
    with _db() as c:
        cur = c.execute("DELETE FROM sessions WHERE username=? AND token_hash=?",
                        (username, token_hash))
        return cur.rowcount == 1


def _drop_session(token: str | None) -> None:
    if not token:
        return
    with _db() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))


def _drop_user_sessions(username: str) -> None:
    """Kill every live session for a user — used on password reset / role change /
    delete, so a credential change takes effect immediately everywhere."""
    with _db() as c:
        c.execute("DELETE FROM sessions WHERE username=?", (username,))


_last_session_sweep = 0.0
_SESSION_SWEEP_INTERVAL = 3600  # seconds between opportunistic sweeps


def _sweep_expired_sessions(force: bool = False) -> None:
    """Bulk-delete every expired session row. _resolve_session already drops a row
    lazily when its own token is presented, but a session that's simply abandoned
    (browser closed, device lost) is never presented again and would otherwise sit
    in the table forever. Sweep on startup and at most once an interval thereafter
    so the table can't grow without bound."""
    global _last_session_sweep
    now = time.time()
    if not force and now - _last_session_sweep < _SESSION_SWEEP_INTERVAL:
        return
    _last_session_sweep = now
    with _db() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (int(now),))


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------- security controls
# Policy lives in platform_settings so an administrator can see and change it;
# the rules themselves are in security.py, which takes values and returns
# answers so they can be tested without a database, a clock or a request.
def pw_policy() -> dict:
    return security.password_policy(_setting)


def lock_policy() -> dict:
    return security.lockout_policy(_setting)


def sess_policy() -> dict:
    return security.session_policy(_setting)


def audit_retention() -> dict:
    return security.audit_policy(_setting)


def audit(event: str, actor: str = "", subject: str = "", detail: str = "",
          ip: str = "") -> None:
    """Record one identity event.

    NEVER raises. This is called from the middle of a sign-in, a password change
    and a role grant, and an audit write that could fail the action it records
    would make the trail the most dangerous component in the IdP. A write that
    does fail is lost, which is the lesser harm and the reason the event list is
    pinned by a test instead.
    """
    try:
        with _db() as c:
            c.execute(
                "INSERT INTO security_audit(at, event, actor, subject, detail, ip) "
                "VALUES(?,?,?,?,?,?)",
                (int(time.time()), str(event)[:64], str(actor or "")[:64],
                 str(subject or "")[:64], str(detail or "")[:500], str(ip or "")[:64]),
            )
    except Exception:                      # noqa: BLE001 - see above
        return
    _prune_audit()


_last_audit_prune = 0.0
_AUDIT_PRUNE_INTERVAL = 3600


def _prune_audit(force: bool = False) -> None:
    """Apply the retention policy. Opportunistic and self-throttled, like the
    session sweep: a prune on every write would be a table scan per sign-in.

    Trimming the OLDEST rows under a policy an administrator set is authorized
    retention, not tampering. The default keeps everything, because an upgrade
    must never start deleting an audit trail on its own."""
    global _last_audit_prune
    now = time.time()
    if not force and now - _last_audit_prune < _AUDIT_PRUNE_INTERVAL:
        return
    _last_audit_prune = now
    pol = audit_retention()
    try:
        with _db() as c:
            if pol["retention_days"]:
                c.execute("DELETE FROM security_audit WHERE at < ?",
                          (int(now) - pol["retention_days"] * 86400,))
            if pol["max_rows"]:
                c.execute(
                    "DELETE FROM security_audit WHERE id <= "
                    "(SELECT MAX(id) - ? FROM security_audit)", (pol["max_rows"],))
    except Exception:                      # noqa: BLE001
        return


def audit_rows(limit: int = 200, event: str = "", subject: str = "",
               before_id: int = 0) -> list:
    """Newest-first audit rows, narrowed in SQL. `event` may be one event or a
    prefix with a trailing dot ("signin." for every sign-in event), because the
    question an operator asks is "what happened at sign-in", not "which of these
    six event names"."""
    where, args = [], []
    if event:
        if event.endswith("."):
            where.append("event LIKE ?")
            args.append(event + "%")
        else:
            where.append("event = ?")
            args.append(event)
    if subject:
        where.append("(subject = ? OR actor = ?)")
        args += [subject, subject]
    if before_id:
        where.append("id < ?")
        args.append(int(before_id))
    sql = "SELECT * FROM security_audit"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit or 200), 5000)))
    with _db() as c:
        return [dict(r) for r in c.execute(sql, args)]


def audit_counts() -> dict:
    """How many rows the retained trail holds, per event. The console shows
    these, so a count is of the table and not of the page on screen."""
    out = {"total": 0, "events": {}, "oldest": None, "newest": None}
    with _db() as c:
        for r in c.execute("SELECT event, COUNT(*) n FROM security_audit GROUP BY event"):
            out["events"][r["event"]] = r["n"]
            out["total"] += r["n"]
        r = c.execute("SELECT MIN(at) a, MAX(at) b FROM security_audit").fetchone()
        if r and r["b"]:
            out["oldest"], out["newest"] = r["a"], r["b"]
    return out


# ---- lockout --------------------------------------------------------------
def account_lock_state(user) -> tuple:
    """(locked, seconds_left) for a user row. A lock whose time has passed is
    cleared here rather than left to look like a lock that is still in force."""
    if user is None:
        return False, 0
    until = user["locked_until"] if "locked_until" in user.keys() else 0
    locked, left = security.lock_state(until)
    if until and not locked:
        _unlock_account(user["username"], by="", reason="expired", quiet=True)
    return locked, left


def _record_login_failure(username: str, ip: str) -> tuple:
    """Record one failed sign-in and lock the account if that crossed the line.

    Returns (locked, seconds_left). Counting in the DATABASE and not in the
    in-memory bucket is the whole point: a restart must not hand an attacker a
    fresh allowance, and an administrator must be able to see that it happened.
    """
    pol = lock_policy()
    now = int(time.time())
    with _db() as c:
        c.execute("INSERT INTO login_failures(username, at, ip) VALUES(?,?,?)",
                  (username, now, ip or ""))
        # Keep the table from growing without bound on a sprayed username.
        c.execute("DELETE FROM login_failures WHERE username=? AND at < ?",
                  (username, now - max(pol["window_minutes"], 60) * 60))
        if not pol["threshold"]:
            return False, 0
        recent = c.execute(
            "SELECT COUNT(*) n FROM login_failures WHERE username=? AND at >= ?",
            (username, now - pol["window_minutes"] * 60)).fetchone()["n"]
        if recent < pol["threshold"]:
            return False, 0
        until = security.lock_until(pol, now) or -1
        c.execute("UPDATE users SET locked_until=?, lock_reason=? WHERE username=?",
                  (until, f"{recent} failed sign-ins", username))
    audit("account.locked", actor="", subject=username, ip=ip,
          detail=(f"{recent} failed sign-ins in {pol['window_minutes']}m; "
                  + ("locked until an administrator unlocks it" if until < 0
                     else f"locked for {pol['duration_minutes']}m")))
    locked, left = security.lock_state(until, now)
    return locked, left


def _clear_login_failures(username: str) -> None:
    with _db() as c:
        c.execute("DELETE FROM login_failures WHERE username=?", (username,))


def _unlock_account(username: str, by: str = "", reason: str = "",
                    quiet: bool = False) -> None:
    with _db() as c:
        c.execute("UPDATE users SET locked_until=0, lock_reason='' WHERE username=?",
                  (username,))
        c.execute("DELETE FROM login_failures WHERE username=?", (username,))
    if not quiet:
        audit("account.unlocked", actor=by, subject=username, detail=reason)


def locked_accounts() -> list:
    """Every account currently locked, with how long is left. The screen an
    administrator needs when somebody says "I cannot get in"."""
    out = []
    with _db() as c:
        rows = c.execute("SELECT username, locked_until, lock_reason FROM users "
                         "WHERE locked_until <> 0 ORDER BY username").fetchall()
    for r in rows:
        locked, left = security.lock_state(r["locked_until"])
        if locked:
            out.append({"username": r["username"], "seconds_left": left,
                        "indefinite": left == 0, "reason": r["lock_reason"]})
    return out


def recent_failures(username: str, minutes: int = 0) -> int:
    pol = lock_policy()
    window = (minutes or pol["window_minutes"]) * 60
    with _db() as c:
        return c.execute("SELECT COUNT(*) n FROM login_failures WHERE username=? AND at >= ?",
                         (username, int(time.time()) - window)).fetchone()["n"]


# ---- password history -----------------------------------------------------
def _remember_password(username: str, pw_hash: str) -> None:
    """Keep this hash in the history and trim to the policy's depth + 1.

    Unconditionally, even when the policy keeps nothing: a policy turned ON
    tomorrow with an empty history would accept the password it was turned on to
    forbid, and nobody would know why.
    """
    keep = max(pw_policy()["history"], 1) + 1
    with _db() as c:
        c.execute("INSERT INTO password_history(username, pw_hash, created_at) VALUES(?,?,?)",
                  (username, pw_hash, int(time.time())))
        c.execute(
            "DELETE FROM password_history WHERE rowid IN ("
            "  SELECT rowid FROM password_history WHERE username=? "
            "  ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
            (username, keep))


def password_reused(username: str, password: str) -> bool:
    """Whether this password is one of the last `history` the account used.

    Verifies against each stored hash, which costs one scrypt per entry — the
    reason `history` is capped, and the reason this runs only after the cheap
    policy checks have passed.
    """
    depth = pw_policy()["history"]
    if depth <= 0:
        return False
    with _db() as c:
        rows = c.execute("SELECT pw_hash FROM password_history WHERE username=? "
                         "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                         (username, depth)).fetchall()
    return any(_verify_password(password, r["pw_hash"]) for r in rows)


# ------------------------------------------------------- the second factor --
#
# A password is one secret, and the whole of SLOP is behind it: Controller,
# Engineering Platform, Connect, Flashback, Baseline, the Visualizer. TOTP adds
# a second that lives on a device the password does not reach.
#
# idp/totp.py is the arithmetic, checked against RFC 4226 and RFC 6238's own
# tables. Everything here is the plumbing around it.
MFA_PENDING_TTL = 300        # seconds a half-finished sign-in stays usable
RECOVERY_CODES = 10
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no l/1, no o/0


def _mfa_enrolled(user) -> bool:
    return bool(user and (user["totp_secret"] or ""))


def mfa_policy() -> str:
    """Who has to have a second factor: 'off', 'admins' or 'all'.

    Stored, not an environment variable, so it can be changed from the console
    without a restart -- and so the answer is the same for every worker."""
    v = (_setting("mfa_required", "off") or "off").strip().lower()
    return v if v in ("off", "admins", "all") else "off"


def _mfa_required_for(user) -> bool:
    if not user:
        return False
    policy = mfa_policy()
    if policy == "all":
        return True
    if policy == "admins":
        return bool(user["platform_admin"]) or (user["role"] or "") == "superuser"
    return False


def _set_totp(username: str, secret: str) -> None:
    with _db() as c:
        c.execute("UPDATE users SET totp_secret=?, totp_enrolled_at=?, updated_at=? "
                  "WHERE username=?",
                  (secret, int(time.time()), int(time.time()), username))


def _clear_totp(username: str) -> None:
    """Turning it off takes the recovery codes with it. Leaving them behind
    would keep a set of one-time passwords alive for an account that no longer
    has a second factor at all."""
    with _db() as c:
        c.execute("UPDATE users SET totp_secret='', totp_enrolled_at=0, updated_at=? "
                  "WHERE username=?", (int(time.time()), username))
        c.execute("DELETE FROM recovery_codes WHERE username=?", (username,))


def _new_recovery_codes(username: str) -> list:
    """Ten fresh codes, REPLACING any that existed. Returned in the clear once,
    for the operator to write down, and stored only as hashes."""
    codes = []
    for _ in range(RECOVERY_CODES):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10))
        codes.append(raw[:5] + "-" + raw[5:])
    now = int(time.time())
    with _db() as c:
        c.execute("DELETE FROM recovery_codes WHERE username=?", (username,))
        c.executemany(
            "INSERT INTO recovery_codes(username, code_hash, created_at) VALUES(?,?,?)",
            [(username, _sha(_norm_recovery(x)), now) for x in codes])
    return codes


def _norm_recovery(code: str) -> str:
    """Typed back in from paper: case and separators are noise."""
    return re.sub(r"[^a-z0-9]", "", (code or "").strip().lower())


def _use_recovery_code(username: str, code: str) -> bool:
    """Spend one. SINGLE USE -- marked spent in the same statement that checks
    it, so two requests racing with the same code cannot both win."""
    norm = _norm_recovery(code)
    if not norm:
        return False
    now = int(time.time())
    with _db() as c:
        cur = c.execute(
            "UPDATE recovery_codes SET used_at=? "
            " WHERE username=? AND code_hash=? AND used_at=0",
            (now, username, _sha(norm)))
        return cur.rowcount == 1


def recovery_codes_left(username: str) -> int:
    with _db() as c:
        r = c.execute("SELECT COUNT(*) n FROM recovery_codes "
                      " WHERE username=? AND used_at=0", (username,)).fetchone()
    return int(r["n"]) if r else 0


def _new_pending_mfa(username: str, next_url: str) -> str:
    """A password accepted but not yet seconded. This is NOT a session: it has
    no role on it, /auth/verify never looks at this table, and it expires in
    five minutes."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with _db() as c:
        c.execute("DELETE FROM mfa_pending WHERE expires_at < ? OR username = ?",
                  (now, username))
        c.execute("INSERT INTO mfa_pending(token_hash, username, next_url, "
                  "created_at, expires_at) VALUES(?,?,?,?,?)",
                  (_sha(token), username, next_url, now, now + MFA_PENDING_TTL))
    return token


def _resolve_pending_mfa(token: str | None):
    if not token:
        return None
    with _db() as c:
        row = c.execute("SELECT * FROM mfa_pending WHERE token_hash=?",
                        (_sha(token),)).fetchone()
        if not row:
            return None
        if row["expires_at"] < int(time.time()):
            c.execute("DELETE FROM mfa_pending WHERE token_hash=?", (_sha(token),))
            return None
        return row


def _drop_pending_mfa(token: str | None) -> None:
    if token:
        with _db() as c:
            c.execute("DELETE FROM mfa_pending WHERE token_hash=?", (_sha(token),))


def _qr_svg(uri: str) -> str:
    """The enrolment URI as an inline SVG. Inline because it is a secret: a QR
    served from its own URL is a secret with a URL, cacheable by anything in
    between. If segno is somehow absent the page still works -- the secret is
    printed for typing in by hand regardless."""
    try:
        import segno
        return segno.make(uri, error="m").svg_inline(scale=5, dark="#0d1117",
                                                     light="#ffffff")
    except Exception:
        return ""



# ---------------------------------------------------------------------------
# First-run bootstrap: guarantee exactly one way in on a fresh install.
# ---------------------------------------------------------------------------
def _bootstrap_admin() -> None:
    with _db() as c:
        n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    if n:
        return
    user = (os.environ.get("SLOP_ADMIN_USER", _DEFAULT_ADMIN_USER).strip()
            or _DEFAULT_ADMIN_USER)
    pw = os.environ.get("SLOP_ADMIN_PASSWORD", "").strip()
    generated = False
    shipped_default = False
    if pw.lower() == "random":
        pw = secrets.token_urlsafe(12)
        generated = True
    elif not pw:
        pw = _DEFAULT_ADMIN_PASSWORD
        shipped_default = True
    # A GENERATED password must be changed: nobody chose it, it exists only in a
    # file on disk, and leaving it live indefinitely is the thing the file was
    # introduced to avoid. The shipped default is deliberately NOT forced — it is
    # documented, and making the documented credential fail until replaced turned
    # the first login into a puzzle instead of a login.
    must_change = generated or os.environ.get("SLOP_ADMIN_FORCE_CHANGE", "0") == "1"
    _upsert_user(user, pw, "superuser", must_change)
    banner = "=" * 70
    print(banner)
    print(" SLOP IdP: created the initial superuser account.")
    print(f"   username: {user}")
    if generated:
        # NOT printed. "Shown once" was never once: a container log is kept, and
        # `docker compose logs` replays it to anyone who can read it, for as long
        # as the service lives. Forced change mitigates that only if somebody
        # actually signs in — until then it is a live credential sitting in a log.
        # Write it 0600 instead and print the PATH, so retrieving it is a
        # deliberate act that leaves the secret out of the log entirely.
        where = _write_initial_password(pw)
        if where:
            print("   password: written to " + where + " (mode 0600)")
            print("   read it with:  docker compose exec idp cat " + where)
            print("   it is deleted the first time this account signs in.")
        else:
            # A read-only data dir is the one case where the log is all there is.
            print(f"   password: {pw}    <-- could not write the password file")
    elif shipped_default:
        # Printed on purpose. Withholding a value that is in the docs protects
        # nothing, and the generated-password machinery above exists precisely so
        # that a secret password is never the one being printed.
        print(f"   password: {pw}")
        print("   This is the SHIPPED DEFAULT and it is public. Change it at")
        print("   /account, or set SLOP_ADMIN_PASSWORD before the first run.")
        print("   Exposed to a network? Use SLOP_ADMIN_PASSWORD=random instead:")
        print("   a random password is written to a 0600 file, never the log.")
    else:
        print("   password: (from SLOP_ADMIN_PASSWORD)")
    print(banner, flush=True)


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------
# Failed-login timestamps, keyed by "ip:<peer>" and "user:<username>".
_login_attempts: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    # Caddy (the single front proxy) APPENDS the real client's address to
    # X-Forwarded-For, so the LAST hop is the trusted client IP. Keying the throttle on
    # the direct peer instead would be Caddy's OWN address for every user — a single
    # global bucket that a few failed logins could use to lock the whole platform out of
    # sign-in (the SSO front door for Controller/SLEP/Connect). Taking the last XFF hop
    # is spoofing-resistant: a client may PREPEND fake entries, but only Caddy appends
    # the rightmost one. Falls back to the direct peer when there's no proxy (standalone).
    xff = request.headers.get("x-forwarded-for", "")
    peer = request.client.host if request.client else "unknown"
    if xff:
        return xff.split(",")[-1].strip() or peer
    return peer


def _prune_attempts(now: float) -> None:
    """Purge empty/expired buckets and, if still over the cap, evict the stalest
    keys — so distinct source keys can't grow the map without bound."""
    for k in [k for k, v in _login_attempts.items()
              if not v or now - v[-1] >= _LOGIN_WINDOW]:
        _login_attempts.pop(k, None)
    excess = len(_login_attempts) - _LOGIN_ATTEMPTS_MAX_KEYS
    if excess > 0:
        for k in sorted(_login_attempts, key=lambda k: _login_attempts[k][-1])[:excess]:
            _login_attempts.pop(k, None)


def _bucket_wait(key: str, now: float) -> int:
    hits = [t for t in _login_attempts.get(key, []) if now - t < _LOGIN_WINDOW]
    if hits:
        _login_attempts[key] = hits
    else:
        _login_attempts.pop(key, None)
    if len(hits) >= _LOGIN_MAX:
        return int(_LOGIN_WINDOW - (now - hits[0]))
    return 0


def _throttled(ip: str, username: str) -> int:
    """Seconds the caller must wait before another attempt (0 if allowed).
    Throttles on the trusted proxy peer AND the target username, so a spray that
    rotates the source address still can't exceed the per-account limit."""
    now = time.time()
    _prune_attempts(now)
    return max(_bucket_wait("ip:" + ip, now), _bucket_wait("user:" + username, now))


def _record_fail(ip: str, username: str) -> None:
    now = time.time()
    for key in ("ip:" + ip, "user:" + username):
        _login_attempts.setdefault(key, []).append(now)


def _clear_fails(ip: str, username: str) -> None:
    _login_attempts.pop("ip:" + ip, None)
    _login_attempts.pop("user:" + username, None)


def _cookie_domain() -> None:
    # Always host-only (no Domain=). SLOP is one origin addressed by path, reached by
    # the server's IP, so a host-only cookie is both correct and the only valid choice
    # for an IP (a Domain=.<ip> cookie is malformed and silently dropped). Nothing to
    # configure.
    return None


def _set_session_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(
        COOKIE, token,
        max_age=SESSION_TTL,
        httponly=True,
        secure=not _ALLOW_INSECURE,
        samesite="lax",
        domain=_cookie_domain(),
        path="/",
    )


def _clear_session_cookie(resp: Response) -> None:
    resp.delete_cookie(COOKIE, domain=_cookie_domain(), path="/")


# A DIFFERENT COOKIE from the session one, deliberately. Giving the half-done
# sign-in the session cookie's name would mean every place that reads a session
# had to learn the difference between "signed in" and "typed a password", and
# one of them would eventually forget.
def _set_mfa_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(
        MFA_COOKIE, token,
        max_age=MFA_PENDING_TTL,
        httponly=True,
        secure=not _ALLOW_INSECURE,
        samesite="lax",
        domain=_cookie_domain(),
        path="/",
    )


def _clear_mfa_cookie(resp: Response) -> None:
    resp.delete_cookie(MFA_COOKIE, domain=_cookie_domain(), path="/")


def _csrf_token(request: Request) -> str:
    """The browser's double-submit CSRF token, minting a fresh one if it has none
    yet. Deterministic given an existing cookie, so building a form and setting
    the cookie in the same handler use the SAME value."""
    return request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)


def _set_csrf_cookie(resp: Response, token: str) -> None:
    # Host-only (no Domain) so siblings can't read it; not httponly since it's a
    # double-submit token the form must echo, never a credential.
    resp.set_cookie(
        CSRF_COOKIE, token,
        max_age=SESSION_TTL,
        httponly=False,
        secure=not _ALLOW_INSECURE,
        samesite="lax",
        path="/",
    )


def _csrf_html(html: str, token: str, status_code: int = 200) -> HTMLResponse:
    """Render HTML that already embeds `token` and (re)issue the matching cookie."""
    resp = HTMLResponse(html, status_code=status_code)
    _set_csrf_cookie(resp, token)
    return resp


def _csrf_ok(request: Request, submitted: str | None) -> bool:
    """Double-submit check: the form's token must match the cookie (constant-time)."""
    have = request.cookies.get(CSRF_COOKIE)
    if not have or not submitted:
        return False
    return hmac.compare_digest(have, submitted)


def _origin_ok(request: Request) -> bool:
    """Same-origin guard for state-changing POSTs. The Origin/Referer host must be
    the IdP's OWN origin. Fail CLOSED when a browser sends neither header (no
    silent allow)."""
    # Same-origin: the Origin/Referer host must match the host THIS request was
    # addressed to. No fixed domain — SLOP answers on whatever IP/name the client
    # used, and the gateway preserves that as the Host / X-Forwarded-Host header.
    self_host = (request.headers.get("x-forwarded-host")
                 or request.headers.get("host") or "").split(",")[0].split(":")[0].strip().lower()
    for h in ("origin", "referer"):
        v = request.headers.get(h)
        if not v:
            continue
        host = (urlsplit(v).hostname or "").lower()
        return bool(self_host) and host == self_host
    return False  # neither Origin nor Referer present → reject


def _safe_next(raw: str | None) -> str:
    """Validate a ?next= redirect target to stop open-redirects. SLOP is one origin
    addressed by path, so every legitimate target is a site-relative path (e.g.
    /controller/…); anything with a scheme/host is refused and falls back to /."""
    if not raw:
        return "/"
    # Must be a single-slash site-relative path. Reject, in addition to any
    # scheme/host: a leading "//" (scheme-relative -> another origin) and ANY
    # backslash. urlsplit() does NOT fold "\" to "/", so "/\evil.com" parses with
    # an empty netloc and would slip through the scheme/host test — yet a browser
    # treats "\" as "/", so Location: /\evil.com navigates to //evil.com. The
    # shipped Starlette happens to percent-encode "\" in the Location and defang it,
    # but that's an implementation detail one dependency bump could remove, so we
    # refuse backslashes here rather than lean on it.
    # Control characters, for the same reason the backslash is refused above and
    # with the same caveat. Browsers STRIP tab/CR/LF out of a URL before parsing
    # it, so "/<TAB>//evil.example.com" becomes "///evil.example.com" and
    # navigates off-origin — verified in Chromium, which left the origin entirely
    # when a raw tab reached the Location header. Starlette happens to
    # percent-encode them on the way out, exactly as it defangs the backslash, so
    # this is not reachable today; that is a dependency's behaviour and not a
    # guarantee, which is precisely why the backslash is not left to it either.
    if any(c in raw for c in "\t\r\n\x0b\x0c\x00"):
        return "/"
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/"
    parts = urlsplit(raw)
    if not parts.scheme and not parts.netloc:
        return raw  # site-relative
    return "/"


def _current(request: Request) -> sqlite3.Row | None:
    return _resolve_session(request.cookies.get(COOKIE))


# ---------------------------------------------------------------------------
# HTML (inlined — three small server-rendered pages, styled to match the portal)
# ---------------------------------------------------------------------------
# Palette, fonts and background glows are lifted verbatim from portal/style.css so
# the sign-in flow reads as one product with the portal and the app consoles: same
# engineering-dark ground, same brand green, same light-theme toggle. The legacy
# --fg/--mut/--brand names are kept as aliases so the page bodies need no edits.
# ONE theme for the whole suite, chosen once and shared by every Sysible console.
#
# The Controller kept its choice under "sysible_theme", SLOP under "slop-theme",
# SLEP under "slep_theme" — three keys for one setting. Behind the gateway all
# three are served from the SAME ORIGIN, so they share localStorage and could
# always have agreed; they simply never looked at the same key. The visible
# result was a light SLOP sign-in handing over to a dark Controller.
#
# The defaults disagreed too: SLOP followed the OS, the Controller and SLEP hard
# -coded dark. So on a light-mode desktop the split appeared without anyone ever
# touching a toggle.
#
# This script is the single source of that decision:
#   - reads "sysible-theme";
#   - if unset, adopts the first legacy key that holds a real value and WRITES
#     it forward, so nobody loses the theme they had picked;
#   - if still unset, follows prefers-color-scheme;
#   - applies it to <html data-theme> BEFORE first paint, so no console flashes
#     the wrong colour on the way in;
#   - listens for `storage`, so changing the theme in one app repaints the
#     others that are already open;
#   - exposes window.sysibleTheme for the toggle to call.
#
# It is embedded verbatim in every console, this repo's and the other two's.
# tests/test_the_theme_is_one_setting.py asserts the copies are identical, so
# they cannot drift back apart in silence.
_THEME_JS = (
    "(function(){var K='sysible-theme',O=['sysible_theme','slop-theme','slep_theme'"
    "],r=document.documentElement;function g(){try{var t=localStorage.getItem(K);if"
    "(t!=='light'&&t!=='dark'){for(var i=0;i<O.length;i++){var v=localStorage.getIt"
    "em(O[i]);if(v==='light'||v==='dark'){t=v;try{localStorage.setItem(K,t)}catch(e"
    "){}break}}}if(t!=='light'&&t!=='dark')t=matchMedia('(prefers-color-scheme: lig"
    "ht)').matches?'light':'dark';return t}catch(e){return'dark'}}function a(t){r.s"
    "etAttribute('data-theme',t)}a(g());try{window.addEventListener('storage',funct"
    "ion(e){if(e.key===K&&(e.newValue==='light'||e.newValue==='dark'))a(e.newValue)"
    "})}catch(e){}window.sysibleTheme={get:g,apply:a,set:function(t){a(t);try{local"
    "Storage.setItem(K,t)}catch(e){}}}})();"
)


_CSS = """
:root{--bg:#0d1117;--panel:#131923;--panel2:#1a212d;--line:#26303f;
--text:#e6edf5;--muted:#9aa7bd;--faint:#6f7d92;--on-accent:#0d1117;
--accent:#43a047;--accent2:#5580ee;--ok:#63c869;--err:#e5534b;--amber:#e0a83b;
--shadow:0 1px 2px rgba(0,0,0,.35),0 10px 30px rgba(0,0,0,.30);
--font:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
--field:#0d1320;
--fg:var(--text);--mut:var(--muted);--brand:var(--accent);--topo:url(/brand/topo-dark.svg);}
:root[data-theme="light"]{--bg:#eef1f6;--panel:#ffffff;--panel2:#f3f5f9;--line:#dbe1ea;
--text:#1b2431;--muted:#5b6675;--faint:#8794a4;
--accent:#2e8736;--accent2:#2f6fe0;--ok:#2f9e4a;--err:#d23a30;--amber:#c98a12;
--shadow:0 1px 2px rgba(20,30,50,.08),0 10px 30px rgba(20,30,50,.10);
--field:#ffffff;--topo:url(/brand/topo-light.svg);}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%}
body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;
background:var(--bg);color:var(--text);font:15px/1.5 var(--font);-webkit-font-smoothing:antialiased}
/* The platform ground — the same topographic field as the portal, Flashback, the
Visualizer, sysible.com's hero and the Workstation wallpapers. One field,
generated by portal/brand/make_topo.py and served by the gateway at /brand/. */
.bg{position:fixed;inset:0;z-index:-1;pointer-events:none;
background:var(--topo) center / cover no-repeat,
radial-gradient(70% 55% at 15% -10%,rgba(67,160,71,.12),transparent 60%),
radial-gradient(70% 60% at 100% 110%,rgba(85,128,238,.09),transparent 55%)}
.card{width:min(94vw,420px);background:var(--panel);border:1px solid var(--line);
border-radius:16px;padding:28px 26px;box-shadow:var(--shadow)}
.wide{width:min(94vw,760px)}
/* The administration cap, named because it is a JUDGEMENT and has now been
   wrong twice. 760 was set for a 1600px window; 1240 replaced it for the same
   reason; on a 2165px window 1240 is 57% and the report was the same again --
   "why is administration so compact and not using the entirety of the window".
   Raising it is not the whole answer either: dropping the cap entirely leaves
   the sparse tabs (Accounts, Configuration) stretched, with a single account
   row spanning the window and its controls marooned from its name.
   So: a cap, set where a normal desktop window is nearly filled and an
   ultrawide does not spread a four-column table across 3000px. If this is
   reported a third time the answer is structural -- see the per-tab and
   app-shell options -- not a bigger number. */
:root{--admin-max:1700px}
/* Administration is not a login form, and it was wearing the login form's card.
   These pages carry a four-column product table, a module list per product, a
   progress panel and an embedded app console — all capped at 760px, which is
   under half of a 1600px window. The visible cost: module cards stacked one per
   row down the middle of the page, status text wrapping to three lines beside a
   column of nothing, and a whole app console squeezed into 760px on the Apps
   tab. `wide` stays for the pages that are a paragraph and a form. */
.wide.xl{width:min(96vw,var(--admin-max))}
/* Two things must NOT take the new width. A text field is no more usable at
   1240px than at 560 — and this is a max, not a width, so a field inside a
   table cell or a grid column still fills it. Prose keeps a readable measure;
   the structural content is what the space is for. */
.wide.xl input:not([type]),.wide.xl input[type=text],
.wide.xl input[type=password],.wide.xl select{max-width:560px}
.wide.xl p.sub,.wide.xl details.help p{max-width:78ch}
.brand{display:flex;align-items:center;gap:12px;margin-bottom:10px}
/* THE MARK MUST NOT BE WHAT GIVES WAY. Reported as "in SLOP Admin panel the
   glyph is malformed when making the browser window skinny".
   .brand is a flex row and a flex item's default flex-shrink is 1, so when the
   card gets narrower than "Sysible Linux Operations Platform" needs, the only
   thing that can yield is the 34x34 svg -- and shrinking happens on the MAIN
   axis only, so its width came down while align-items:center held its height at
   34. Measured on this stylesheet: 34.0x34.0 down to 1200px, 27.0x34.0 at 380px,
   20.9x34.0 at 320px. The chip renders as a tall narrow rectangle with the
   arches squeezed inside it, which is the malformation.
   flex:none pins it, and the text wraps instead -- which is what a flex row with
   a fixed-size badge and wrappable text should do. Scoped to .brand because
   `.mark` is also a job-table cell class (.job-done .d .mark). */
.brand .mark{flex:none}
.brand .brand-text{font-size:18px;letter-spacing:.2px;min-width:0}
.brand b{color:var(--accent);font-weight:700}
h1{font-size:19px;margin:.2em 0 .1em}
p.sub{color:var(--muted);margin:.1em 0 1.2em;font-size:13.5px;line-height:1.55}
td.sub{color:var(--muted);font-size:12.5px}
span.sub{color:var(--muted);font-size:12.5px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;font-size:12.5px}
/* A bare <code> had NO rule here, so it fell through to the user agent, which
   sets font-family:monospace and then resolves font-size:medium against the
   browser's SEPARATE monospace default (13px in Chrome) instead of inheriting
   the surrounding text. Inside <p class=sub> at 13.5px that is a different
   family AND a size jump mid-sentence -- reported as "a font mismatch on
   sysiblectl <product> update". ~100 of these are written through the page.
   em, not px: <code> appears in 13.5px prose, in table cells and in 15px body
   text, so it has to scale with whatever it sits in rather than pick one size
   and be wrong in the other two places. */
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
font-size:.92em}
label{display:block;font-size:12.5px;color:var(--muted);margin:.9em 0 .3em}
input:not([type]),input[type=text],input[type=password],select{width:100%;padding:10px 12px;border-radius:10px;
border:1px solid var(--line);background:var(--field);color:var(--text);font-size:14px;font-family:var(--font)}
input:focus,select:focus{outline:none;border-color:var(--accent)}
input:-webkit-autofill,input:-webkit-autofill:focus{-webkit-text-fill-color:var(--text);
-webkit-box-shadow:0 0 0 1000px var(--field) inset;caret-color:var(--text)}
button{margin-top:1.3em;width:100%;padding:11px;border:0;border-radius:10px;cursor:pointer;
background:var(--accent);color:#04120a;font-weight:600;font-size:14.5px;font-family:var(--font)}
button:hover{filter:brightness(1.06)}
button.sec{background:var(--panel2);color:var(--text);border:1px solid var(--line);font-weight:500}
button.danger{background:transparent;color:var(--err);width:auto;margin:0;padding:6px 10px;font-size:12.5px;
border:1px solid color-mix(in srgb,var(--err) 45%,var(--line))}
button.mini{width:auto;margin:0;padding:6px 10px;font-size:12.5px}
a{color:var(--accent2);text-decoration:none}
a:hover{text-decoration:underline}
.msg{padding:9px 12px;border-radius:9px;font-size:13px;margin:.4em 0;border:1px solid transparent}
.msg.err{background:color-mix(in srgb,var(--err) 14%,var(--panel));color:var(--err);
border-color:color-mix(in srgb,var(--err) 40%,var(--line))}
.msg.ok{background:color-mix(in srgb,var(--ok) 14%,var(--panel));color:var(--ok);
border-color:color-mix(in srgb,var(--ok) 38%,var(--line))}
.row{display:flex;gap:10px}.row>*{flex:1}
table{width:100%;border-collapse:collapse;margin-top:.6em;font-size:13.5px}
th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:500;font-size:12px}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:.4em}
.pill{font-size:11.5px;color:var(--muted)}
/* Toast stack — same shape and behaviour as the Controller console's, so the
   two feel like one product. Fixed to the corner, auto-dismissed by JS. */
.toast-stack{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;
gap:8px;z-index:60;width:min(380px,90vw)}
.toast{display:flex;gap:10px;align-items:flex-start;padding:.65rem .8rem;border-radius:10px;
border:1px solid var(--line);background:var(--panel);box-shadow:0 8px 24px rgba(0,0,0,.35);
font-size:13px;animation:toast-in .18s ease-out}
@keyframes toast-in{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.toast.success{border-color:#4ec07a}.toast.error{border-color:#e5534b}
.toast.warn{border-color:#e0a83a}
.toast-title{font-weight:600;margin-bottom:2px;white-space:nowrap}
.toast-msg{color:var(--muted);line-height:1.45;word-break:break-word}
.toast-x{margin-left:auto;background:none;border:none;color:var(--muted);cursor:pointer;
font-size:16px;line-height:1;padding:0 2px}
.toast-x:hover{color:var(--text)}
/* "Updates available" pill — shown only when something is actually behind. */
.upd-pill{display:none;align-items:center;gap:6px;border:1px solid #e0a83a;color:#e0a83a;
background:none;border-radius:20px;padding:.15rem .6rem;font-size:12px;cursor:pointer;
font-family:inherit;text-decoration:none}
.upd-pill.on{display:inline-flex}
.upd-pill b{background:#e0a83a;color:#0d1117;border-radius:9px;padding:0 6px;font-size:11px}
/* Buttons that are NOT a form's submit.
   The base `button{}` rule above is the login form's full-width green submit, and
   every button on every admin page inherited it — including the Software &
   services controls, which ask for .btn/.ghost/.sm and found none of them defined
   here. Four per product rendered as four full-width green bars, so the page was
   2173px wide inside a 760px card: buttons ran up to 993px past its right edge
   and every viewport had a horizontal scrollbar. This is the vocabulary those
   pages were already written against. */
.btn{width:auto;margin:0;padding:7px 13px;border-radius:9px;font-size:13px;
font-weight:600;background:var(--accent);color:#04120a;border:1px solid transparent}
.btn.ghost{background:var(--panel2);color:var(--text);border-color:var(--line);font-weight:500}
.btn.ghost:hover{border-color:var(--accent);filter:none}
.btn.sm{padding:5px 10px;font-size:12px}
.btn.danger{background:transparent;color:var(--err);
border-color:color-mix(in srgb,var(--err) 45%,var(--line))}
.btn.danger:hover{border-color:var(--err);filter:none}
.btn:disabled{opacity:.45;cursor:not-allowed;filter:none}

/* A section heading inside a card. The accounts page used a <fieldset>+<legend>
   for "Add a user" and nothing at all for the list above it, so the two halves of
   the page were labelled in two different ways and only one of them was labelled.
   One heading style for both. */
h2.sect{font-size:13px;font-weight:600;color:var(--muted);text-transform:uppercase;
letter-spacing:.06em;margin:1.6em 0 .2em}
h2.sect:first-of-type{margin-top:1.1em}
/* Accounts — one line per account, same shape as the product list below.
   It was a four-column table, and the columns were the problem: with one account
   the Password header sat 300px from the button it labelled, because column 4
   (Delete) is empty for your own row and the widths come from the content. Worse,
   the role form was a .row, so `.row>*{flex:1}` made the Set button exactly as
   wide and as loud as the select it confirms — the accent green, the strongest
   colour on the page, spent on the least consequential control.
   Here the account is the row, the role sits with its confirm, and the actions
   that change nothing by themselves are quiet. The only accent button on the page
   is the one that creates an account. */
/* ONE grid for the whole list, with each row as display:contents, so the three
   columns are tracks of a single grid and line up down the page. A grid per row
   does not: the tracks are then sized per row, so with seven accounts every
   select started at a different x depending on how long the name above it was,
   which is the jitter that made the old table feel untidy in the first place. */
.accts{display:grid;grid-template-columns:minmax(0,1fr) auto auto;
margin-top:.9rem;border:1px solid var(--line);border-radius:12px}
.acct{display:contents}
/* NOT align-self:center. Each cell draws the row's separator, so a cell only as
   tall as its own content puts its border at its own top edge — with a wrapped
   name beside a single-line select, one row's rule came out as three disconnected
   segments at three different heights. Stretched, every cell is the row's height,
   the three borders meet, and the cells centre their own content instead. */
/* The spacing BETWEEN cells is padding inside them, never a margin or a grid
   column-gap. Each cell draws its own slice of the row's separator, and a gap
   between cells is a gap with no border in it: the rule came out as three
   segments with two notches punched through it. */
.accts>.acct>*{padding:.7rem .45rem;border-top:1px solid var(--line)}
.accts>.acct>*:first-child{padding-left:.95rem}
.accts>.acct>*:last-child{padding-right:.95rem}
.accts>.acct:first-child>*{border-top:0}
.acct-name{font-weight:600;min-width:0;line-height:1.35;font-size:14px;
display:flex;align-items:center;gap:.45rem;flex-wrap:wrap}
/* Left-aligned inside their track, not right: your own row has no Delete, and
   pushing its cluster to the right edge moved its Reset password 63px out of
   line with every other row's. Aligning left keeps the Reset buttons a column
   and leaves the gap where the missing Delete actually is. */
.acct-role,.acct-act{display:flex;gap:.4rem;align-items:center;justify-content:flex-start}
.acct select{width:auto;min-width:140px;padding:6px 10px;font-size:13px}
/* A badge, not the bare muted text .pill gives: "must change" is a state of the
   account and reads as one. */
.tag{display:inline-block;border:1px solid var(--line);border-radius:20px;
padding:.05rem .5rem;font-size:11px;color:var(--muted);background:var(--panel2)}
/* No .tag.warn for "must change password". Every account created here starts
   that way, so amber on all of them paints a list of perfectly healthy accounts
   as a wall of warnings and leaves no colour for something actually wrong. */
/* The form's one real action. Full width is the LOGIN form's shape and it was
   inherited here, so "Create user" was a 672px green bar under three fields. */
.formact{display:flex;justify-content:flex-end;align-items:center;gap:.7rem;margin-top:1.1em}
.formact .hint{color:var(--muted);font-size:12px;margin-right:auto}
@media (max-width:640px){
  /* One column: the row's three cells stack, and the padding/border rules above
     would then draw a line between a name and its own controls. */
  .accts{grid-template-columns:minmax(0,1fr)}
  .accts>.acct>*{padding:.15rem .95rem;border-top:0}
  .accts>.acct>*:first-child{padding-top:.7rem;border-top:1px solid var(--line)}
  .accts>.acct>*:last-child{padding-bottom:.7rem}
  .accts>.acct:first-child>*:first-child{border-top:0}
  .acct-role,.acct-act{justify-content:flex-start;margin-left:0;flex-wrap:wrap}
  .formact{flex-wrap:wrap}
  .formact .hint{margin-right:0;flex:1 0 100%}
}
/* Software & services — one line per product.
   It was a table whose every row carried four equally loud buttons, so nothing
   on the page said which of them mattered. A product needs at most ONE action
   right now (update it, when there is one); restart/stop/start/recreate are
   recovery, wanted rarely and dangerous to hit by accident, so they sit behind
   the row's own toggle instead of competing with the thing you came for. */
.prods{margin-top:.9rem;border:1px solid var(--line);border-radius:12px}
.prod{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr) auto;
gap:.35rem .9rem;align-items:center;padding:.8rem .95rem;border-top:1px solid var(--line)}
.prod:first-child{border-top:0}
.prod-name{font-weight:600;min-width:0;line-height:1.35}
.prod-meta{grid-column:1;color:var(--muted);font-size:12px;min-width:0;line-height:1.4}
.prod-state{min-width:0;font-size:13px;line-height:1.4}
.prod-act{display:flex;gap:.4rem;align-items:center;justify-self:end;flex-wrap:wrap}
.prod-controls{grid-column:1/-1;display:flex;gap:.4rem;flex-wrap:wrap;align-items:center;
margin-top:.45rem;padding-top:.6rem;border-top:1px dashed var(--line)}
/* An author `display` beats the hidden attribute's UA `display:none`, so without
   this every Manage panel renders permanently open — which is the busy row of
   four buttons the toggle exists to put away. */
.prod-controls[hidden]{display:none}
.prod-controls .hint{color:var(--muted);font-size:12px;margin-left:.2rem}
/* What's inside a product. SLOP is one git checkout that happens to contain
   Flashback, Baseline, the Visualizer, sign-in and the gateway, so a single
   "6 services: all running" line was the only place any of them appeared — you
   could not see that Flashback was installed, what it does, or which one of the
   six was the one that is down. Each module gets its own section with its own
   state and its own controls.

   Deliberately NOT its own "Update now": they are built from one tree by one
   compose file, so that button would rebuild the whole stack while claiming to
   touch one service. Restart/stop/start/recreate ARE per-service — `docker
   compose restart baseline` is exactly one container — so those are offered. */
/* A grid, not a stack: six modules one per row is a column of short cards down
   the middle of a wide page. auto-fill means the column count follows the card
   — one on a phone, two at the old 760px, three or four at the administration
   width — with no breakpoint to keep in step. The heading and the footnote
   span, because they describe the whole set. */
/* The services disclosure. It is on EVERY product row, which is the change:
   the service count used to be a line of prose in .prod-meta for three products
   and was REPLACED outright on the fourth by the card grid, so SLOP's row was
   the one row with no count and the only one that was taller than one line. The
   count lives in this control now, and the control is the same on all four. A
   product differs by the number in it.

   Collapsed by default, including SLOP's six: the page's length stopped being
   decided by whichever product happens to be last. */
/* Automatic updates. One line when off, three when on. */
.autoup{margin-top:.7rem;padding:.7rem .85rem;border:1px solid var(--line);
border-radius:10px;background:var(--panel2);display:flex;
flex-direction:column;gap:.5rem}
.autoup-on{display:flex;align-items:center;gap:.45rem;font-size:13.5px;cursor:pointer}
.autoup-when{display:flex;align-items:center;gap:.45rem;flex-wrap:wrap;
font-size:13px;color:var(--muted)}
.autoup-when[hidden]{display:none}
.autoup-when select{font:inherit;font-size:13px;padding:.2rem .35rem;
border-radius:6px;border:1px solid var(--line);background:var(--field);
color:var(--text)}
.autoup-plat{display:flex;align-items:center;gap:.35rem;margin-left:.35rem;cursor:pointer}
.autoup .sub{font-size:12px;line-height:1.45}
.autoup .sub.warn{color:var(--amber)}
.prod-disc{grid-column:1/-1;margin-top:.5rem;padding-top:.5rem;
border-top:1px dashed var(--line);display:flex;align-items:center;
gap:.4rem;flex-wrap:wrap}
.svc-tw{appearance:none;background:none;border:0;padding:.15rem .1rem;margin:0;
font:inherit;font-size:12.5px;color:var(--muted);cursor:pointer;
display:flex;align-items:center;gap:.4rem;border-radius:6px;text-align:left}
.svc-tw:hover{color:var(--text)}
.svc-tw:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
/* The arrow is drawn from aria-expanded rather than written by the handler, so
   the mark and the state it claims cannot drift apart — and the SERVER-rendered
   row gets the right one without the JS having run at all. */
.svc-tw::before{content:"▸";display:inline-block;font-size:9px;
line-height:1;color:var(--faint);transition:transform .12s ease}
.svc-tw[aria-expanded=true]::before{transform:rotate(90deg)}
.prod-disc .disc-note{color:var(--faint);font-size:11.5px;line-height:1.45;
min-width:0}
/* No dashed border and no top padding of its own: the disclosure above it draws
   the separator, and when the grid is collapsed there must be nothing left
   behind to hint at a second rule. */
.prod-mods{grid-column:1/-1;margin-top:.5rem;
display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));
gap:.4rem;align-content:start}
.prod-mods[hidden]{display:none}
.prod-mods>.mods-f{grid-column:1/-1}
/* ONE column. The buttons used to sit in a second `auto` track beside the
   text, and `auto` means max-content: four buttons measure ~250px, the cards
   are ~330px wide inside, and minmax(0,1fr) let the text shrink to whatever
   was left -- 69px. The name was clipped mid-word and the description came
   out one word per line, 250px tall. The 640px breakpoint below stacked them,
   but that is the VIEWPORT's width and the cards are 280-350px at every
   viewport above it, so the broken layout was the desktop layout. Four
   buttons do not fit beside a title in a 330px card at any window size, so
   they go underneath at every size. */
.mod{display:grid;grid-template-columns:minmax(0,1fr);gap:.2rem .8rem;
align-items:start;padding:.55rem .65rem;border-radius:9px;background:var(--panel2);
border:1px solid var(--line)}
/* The grid gap spaces them now; a sibling margin would add to it, and only
   between rows, so the columns would not line up. */
.mod+.mod{margin-top:0}
.mod{align-content:start}
.mod-name{font-weight:600;font-size:13.5px;min-width:0;line-height:1.35}
.mod-detail{grid-column:1;color:var(--muted);font-size:12px;line-height:1.45;min-width:0}
.mod-state{grid-column:1;font-size:12px;line-height:1.45;margin-top:1px}
/* A module's own recovery buttons ride the SAME Manage toggle as the product's.
   Six sections times four buttons, all on screen, would put Stop one stray click
   away in six new places — and the sections are there to be READ. So: sections
   always visible, controls only while managing. The class is on the container,
   which a repaint does not rebuild, so toggling survives a refresh. */
.mod-act{grid-column:1;justify-self:start;margin-top:.45rem;
display:none;gap:.3rem;flex-wrap:wrap}
.prod-mods.managing .mod-act{display:flex}
.mod-why{grid-column:1;color:var(--faint);font-size:11.5px;line-height:1.4;
margin-top:.2rem;display:none}
.prod-mods.managing .mod-why{display:block}
.prod-mods>.mods-f{color:var(--faint);font-size:11.5px;line-height:1.45;
margin-top:.45rem}
.mod.down{background:color-mix(in srgb,#e0a83a 10%,var(--panel2))}
/* The row you came to act on. A tint, not another button. */
.prod.due{background:color-mix(in srgb,#e0a83a 8%,transparent)}
@media(max-width:640px){
  .prod{grid-template-columns:1fr}
  .prod-act{justify-self:start;margin-top:.3rem}
}
/* Status, as one readable phrase plus its detail underneath. */
.st b{font-weight:600}
.st.ok b{color:#4ec07a}
.st.due b{color:#e0a83a}
.st.unk b{color:var(--muted)}
.st-note{display:block;color:var(--muted);font-size:12px;margin-top:2px;line-height:1.4}
.st-note.warn{color:#e0a83a}
/* The explanation, available without being in the way. */
details.help{margin:.5rem 0 .2rem;font-size:12.5px;color:var(--muted)}
details.help>summary{cursor:pointer;color:var(--accent2);list-style:none}
details.help>summary::-webkit-details-marker{display:none}
details.help>summary:hover{text-decoration:underline}
details.help p{margin:.5rem 0 0;line-height:1.55}
.toolbar{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;margin:.9rem 0 .2rem}
.toolbar .sub{margin:0}
.upd-row td{vertical-align:middle}
/* Hosted app administration. The frame is the app's REAL settings UI on the same
   origin — sized generously because it contains a full console, not a widget. */
.prodtabs{display:flex;gap:.4rem;flex-wrap:wrap;margin:.6rem 0 .5rem}
.chip.prod{font-size:13px;padding:.3rem .8rem;font-weight:600}
.subtabs{display:flex;gap:.35rem;flex-wrap:wrap;margin:.2rem 0 .7rem}
.chip{display:inline-block;padding:.2rem .65rem;border:1px solid var(--line);
border-radius:20px;font-size:12.5px;color:var(--muted);text-decoration:none}
.chip:hover{color:var(--text);border-color:var(--accent)}
.chip.on{color:var(--text);border-color:var(--accent);background:var(--panel2)}
/* The `hidden` attribute is only `display:none` from the UA stylesheet, so ANY
   explicit display rule silently beats it. This stylesheet has now hit that
   twice: .prod-controls set display:flex, so every Manage panel rendered
   permanently open; .appframe sets display:block, so hiding a failed app frame
   left the frame AND the failure message on screen together. The portal's
   stylesheet already answers this globally — so does this one now, and the
   next element someone hides does not have to rediscover it. */
[hidden]{display:none !important}
.appframe{width:100%;height:min(72vh,900px);border:1px solid var(--line);
border-radius:12px;background:var(--panel);display:block}
/* The progress panel for a running update.

   An update is minutes long and recreates the containers serving this page, so
   "it is running" is not enough to show: what phase, how long, which product of
   how many, and what has already finished. The log is still there, but behind a
   disclosure — a wall of compose output is a reference, not a progress bar. */
.jobpanel{margin:1.1rem 0 .2rem;padding:.9rem 1rem 1rem;border:1px solid var(--line);
border-radius:12px;background:var(--panel)}
.jobpanel.ok{border-color:color-mix(in srgb,var(--ok) 55%,var(--line))}
.jobpanel.bad{border-color:color-mix(in srgb,var(--err) 55%,var(--line))}
.job-head{display:flex;align-items:baseline;gap:.8rem;flex-wrap:wrap}
.job-title{font-weight:600;font-size:14.5px}
.job-meta{margin-left:auto;display:flex;gap:.9rem;color:var(--muted);font-size:12px;
font-variant-numeric:tabular-nums}
/* The phases, as a rail. Grid so the labels sit under their own marker however
   many there are, and the connectors stretch evenly. */
.job-steps{display:grid;grid-auto-flow:column;grid-auto-columns:1fr;
margin:.85rem 0 .2rem;padding:0;list-style:none}
.job-step{position:relative;padding-top:1.45rem;text-align:center;
color:var(--faint);font-size:11.5px;letter-spacing:.02em}
.job-step::before{content:'';position:absolute;top:.15rem;left:50%;
transform:translateX(-50%);width:11px;height:11px;border-radius:50%;
border:2px solid var(--line);background:var(--panel);z-index:1}
/* The connector runs from this marker to the next one, so the last step has
   none — a line running off the end reads as another phase that is missing. */
.job-step::after{content:'';position:absolute;top:calc(.15rem + 4px);left:50%;
width:100%;height:3px;background:var(--line)}
.job-step:last-child::after{display:none}
.job-step.done{color:var(--muted)}
.job-step.done::before{border-color:var(--ok);background:var(--ok)}
.job-step.done::after{background:var(--ok)}
.job-step.now{color:var(--text);font-weight:600}
.job-step.now::before{border-color:var(--accent2);background:var(--accent2);
animation:jobpulse 1.4s ease-in-out infinite}
.job-step.bad::before{border-color:var(--err);background:var(--err);animation:none}
.job-step.bad{color:var(--err)}
@keyframes jobpulse{0%,100%{box-shadow:0 0 0 0 color-mix(in srgb,var(--accent2) 60%,transparent)}
50%{box-shadow:0 0 0 5px transparent}}
/* Respect a reduced-motion preference: the pulse is decoration, and the phase
   is already carried by colour and weight. */
@media(prefers-reduced-motion:reduce){.job-step.now::before{animation:none}}
.job-say{margin-top:.75rem;font-size:13px;line-height:1.5;color:var(--muted)}
.job-say b{color:var(--text);font-weight:600}
.job-say .waiting{color:var(--amber)}
/* The whole waiting line is one sentence, so the lead-in is emphasis WITHIN it
   rather than a differently coloured fragment stuck to the front. */
.job-say .waiting b{color:inherit}
/* display:contents on the rows, so the mark, the name and the outcome line up
   down the panel. As three flex rows the columns start wherever each product's
   name happens to end, which on names of very different lengths reads as a
   list that was not laid out at all. */
.job-done{margin-top:.6rem;display:grid;gap:.25rem .7rem;font-size:12.5px;
grid-template-columns:1rem max-content 1fr}
.job-done .d{display:contents}
.job-done .d .k{color:var(--text)}
.job-done .d.ok .m{color:var(--muted)}
.job-done .d.bad .m{color:var(--err)}
.job-done .d .mark{text-align:center}
.job-done .d.ok .mark{color:var(--ok)}
.job-done .d.bad .mark{color:var(--err)}
.job-done .d.now .mark{color:var(--accent2)}
/* Narrow: a max-content name column leaves the outcome a few characters wide,
   and "controller updated and restarted." comes out one word per line. Give
   the name the row and put the outcome under it. */
@media(max-width:620px){
  .job-done{grid-template-columns:1rem 1fr}
  .job-done .d .m{grid-column:2;margin-bottom:.2rem}
  .job-meta{margin-left:0}
}
.job-tools{margin-top:.7rem;display:flex;gap:.5rem;align-items:center}
.upd-log{margin:.6rem 0 0;padding:.6rem .8rem;background:var(--field,#0d1320);
border:1px solid var(--line);border-radius:8px;max-height:40vh;overflow:auto;
font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;
line-height:1.5;white-space:pre-wrap;word-break:break-word}
.back{display:inline-flex;align-items:center;gap:5px;margin-bottom:10px;padding:5px 11px;
  border:1px solid var(--line);border-radius:8px;font-size:13px;color:var(--muted)}
.back:hover{color:var(--accent2);border-color:var(--accent2)}
/* Administration's nav. Each of these four pages used to hand-write its own
   run of "Configuration · Apps · Software & services · Your account · Portal →"
   — a sentence of undifferentiated blue links that omitted the page you were
   on, mixed the four SECTIONS of Administration with two links that LEAVE it,
   and had already drifted into a different order on every page. You could not
   see where you were, and the only way to learn the whole set was to visit
   every page and union them.

   One strip, generated once, with the current section marked. */
/* ONE SIZE FOR EVERY TAB. Sized to its own label, "Apps" was a third the width
   of "Software &amp; services" and the strip read as a ragged sentence rather
   than a row of tabs -- worse once it wrapped, because the second row started
   wherever the first happened to run out. A grid of equal columns instead: they
   wrap as before, every cell is the same width, and the widest label sets the
   floor so none of them breaks mid-label. */
/* The three forms on Access (grant, add organization, add group). `.gf` is on
   all three and was NEVER DEFINED -- the note inside the first one carries an
   inline `grid-column:1/-1`, which means nothing outside a grid, so the rule
   was lost rather than never written. Unstyled, each <select> flowed inline
   AFTER its own label text at its natural width. At the narrow width this page
   used to render at there was no room beside the text, so it wrapped onto the
   next line and looked deliberate; at the administration width it fits, and the
   label reads as sitting on top of its own field. */
.gf{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));
gap:0 1rem;align-items:start;margin:.4rem 0 0}
.gf label{display:block;margin:.9em 0 0}
.gf select,.gf input:not([type]),.gf input[type=text]{display:block;width:100%;
margin-top:.3rem}
.gf>p{grid-column:1/-1}
/* The app picker spans the form's full width and lays its boxes out in the same
   auto-fit rhythm as the fields above it, so adding a seventh app needs nothing
   here. `legend` sits where the other fields' labels do. */
.gf fieldset.apps{grid-column:1/-1;margin:.9em 0 0;padding:.6rem .8rem .2rem;
border:1px solid var(--line);border-radius:8px}
.gf fieldset.apps legend{padding:0 .35rem;font-size:.92em}
.gf label.cb{display:inline-flex;align-items:center;gap:.45rem;margin:0 1.1rem .5rem 0;
font-weight:normal}
.gf label.cb input{width:auto;margin:0}
.gf fieldset.apps>p{margin:.1rem 0 .5rem}
.gf button{grid-column:1/-1;justify-self:start;width:auto;padding:10px 22px;
margin-top:1.1em}
.anav{display:grid;grid-template-columns:repeat(auto-fit,minmax(158px,1fr));
gap:4px;align-items:stretch;margin:2px 0 14px;
padding-bottom:0;border-bottom:1px solid var(--line)}
.anav a{display:inline-flex;align-items:center;justify-content:center;gap:7px;
padding:8px 13px;font-size:13.5px;text-align:center;
color:var(--muted);border:1px solid transparent;
border-radius:9px 9px 0 0;position:relative;top:1px}
.anav a:hover{color:var(--text);background:var(--panel2)}
/* The current section, and the only one that is not a link. */
/* Colour only. This used to add a bottom border the other tabs did not have,
   making the current tab 1px taller -- and with the tabs in a grid, that px went
   to every tab sharing its row. Every tab now carries all four borders and the
   current one just colours them. */
.anav a[aria-current=page]{color:var(--text);font-weight:600;background:var(--panel2);
border-color:var(--line);border-bottom-color:var(--panel2)}
/* The count of products behind, ON the tab it leads to — it used to float in
   the link run as a separate pill pointing at the same place. */
.anav .n{background:#e0a83a;color:#0d1117;border-radius:9px;padding:0 6px;
font-size:11px;font-weight:700;line-height:17px}
.anav .n[hidden]{display:none}
/* Links that LEAVE Administration. They are still not sections you can BE on,
   and that is carried by colour -- but they are the same box as everything else
   in the strip, because a row of tabs with one odd-sized item in it looks like a
   mistake. display:contents puts the link itself in the grid, so it takes a
   column like the rest instead of being pushed to the end at its own width. */
.anav .away{display:contents}
.anav .away a{color:var(--faint)}
.anav .away a:hover{color:var(--accent2)}
/* Configuration is eight tables and about three thousand pixels tall. There
   was no way to reach any one of them except scrolling past the others, and no
   way to see from the top what the page even contained. */
/* Shown instead of the embedded console when the app answers with something
   that is not one. */
.framefail{margin:.8rem 0 0;padding:16px 18px;border:1px solid var(--line);
border-radius:12px;background:var(--panel2)}
.framefail[hidden]{display:none}
.framefail b{display:block;margin-bottom:.3rem}
.cfgindex{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:1em 0 0;
padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:var(--panel2)}
.cfgindex-h{color:var(--faint);font-size:11px;letter-spacing:.06em;text-transform:uppercase;
margin-right:4px}
.cfgindex a{font-size:12.5px;color:var(--accent2);padding:3px 9px;border-radius:7px;
border:1px solid var(--line);background:var(--panel)}
.cfgindex a:hover{border-color:var(--accent2)}
/* So a jumped-to section is not welded to the top edge of the viewport. */
fieldset[id^=cfg-]{scroll-margin-top:16px}
.foot{margin-top:1.4em;color:var(--faint);font-size:12px;text-align:center;letter-spacing:.04em}
fieldset{border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:1.2em 0 0}
legend{color:var(--muted);font-size:12.5px;padding:0 6px}
/* The sun/moon are INLINE SVG, not text. U+2600 and U+263E are in none of the
   fonts this stack names (-apple-system / Segoe UI / Roboto / Helvetica / Arial
   all lack the astronomical block), so every browser substituted whatever symbol
   font it had and drew a thin, lopsided crescent with foreign metrics -- measured
   at 13.5x17 in a 34x34 button. There was no centring either: width/height with no
   flex leaves a glyph sitting wherever its baseline falls, low and to the left.
   Two CSS fixes went at the box and neither could touch the cause, because the
   cause was the font. An SVG has no font dependency and exact geometry. */
.theme-btn{position:fixed;top:16px;right:16px;background:transparent;border:1px solid var(--line);
color:var(--muted);width:34px;height:34px;border-radius:8px;cursor:pointer;padding:0;
display:inline-flex;align-items:center;justify-content:center}
.theme-btn svg{width:16px;height:16px;display:block;flex:none}
.theme-btn .i-moon{display:none}
:root[data-theme="light"] .theme-btn .i-sun{display:none}
:root[data-theme="light"] .theme-btn .i-moon{display:block}
.theme-btn:hover{color:var(--text);border-color:var(--accent)}
"""

# The portal's mark, verbatim (gradient chip + SLOP's nested-arches portal glyph:
# a bold green outer arch framing a blue inner arch = the single front door).
_REV = (os.getenv("SYSIBLE_REV") or "").strip()

_MARK = (
    '<svg class="mark" width="34" height="34" viewBox="0 0 128 128" aria-hidden="true">'
    '<defs><linearGradient id="t" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0" stop-color="#161d29"/><stop offset="1" stop-color="#0a0d13"/></linearGradient></defs>'
    '<rect x="6" y="6" width="116" height="116" rx="28" fill="url(#t)"/>'
    '<rect x="8.5" y="8.5" width="111" height="111" rx="25.5" fill="none" stroke="#43a047" stroke-width="4"/>'
    '<path d="M38 98 L38 64 A26 26 0 0 1 90 64 L90 98" fill="none" stroke="#43a047" '
    'stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M54 98 L54 68 A10 10 0 0 1 74 68 L74 98" fill="none" stroke="#5580ee" '
    'stroke-width="9" stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


# Transient notifications, mirroring the Controller console's: a small stack in
# the corner, auto-dismissed, dismissable by hand. Defined once here so every
# admin page can call pushToast(msg, {title, kind}) without repeating it.
# RAW string: this is JavaScript, and its escapes are JS escapes. In a normal
# Python string "\n" becomes a real newline, which lands INSIDE a JS string
# literal and makes the whole file a syntax error that only shows up in the
# browser console.
_TOAST_JS = r"""
window.pushToast=function(msg,opts){
  opts=opts||{};
  var stack=document.getElementById('toasts'); if(!stack)return;
  var el=document.createElement('div');
  el.className='toast '+(opts.kind||'info');
  var body=document.createElement('div');
  if(opts.title){var t=document.createElement('div');t.className='toast-title';
    t.textContent=opts.title;body.appendChild(t);}
  var m=document.createElement('div');m.className='toast-msg';m.textContent=msg;
  body.appendChild(m); el.appendChild(body);
  var x=document.createElement('button');x.className='toast-x';x.type='button';
  x.setAttribute('aria-label','Dismiss');x.textContent='\u00d7';
  x.onclick=function(){el.remove();};
  el.appendChild(x); stack.appendChild(el);
  // Sticky on request: an update that failed should stay put until it is read.
  if(opts.ttl!==0)setTimeout(function(){el.remove();},opts.ttl||9000);
};
"""


# Apps that are TOLD which organization a request is about, and so can honour a
# grant scoped to one. The gateway stamps membership (X-Sysible-Orgs) for every
# app; this is the set that reads it. Anywhere else an org-scoped grant still
# resolves to nothing, which is why the grants list says so per row rather than
# labelling every scoped grant "not enforced" as it did when none of them were.
_ORG_AWARE_APPS = {"slep"}


# Administration's four sections, in one place. Each page used to name the
# other three itself, in its own order, leaving its own name out — so no page
# ever showed the whole set and none of them said where you were.
_ADMIN_SECTIONS = (
    ("accounts", "/admin", "Accounts"),
    ("access", "/admin/access", "Access"),
    ("apps", "/admin/apps", "Apps"),
    # Next to Access, because they are the two halves of one question: Access is
    # who may do what, Security is how hard it is to become them.
    ("security", "/admin/security", "Security"),
    ("settings", "/admin/settings", "Configuration"),
    ("tls", "/admin/tls", "TLS"),
    ("updates", "/admin/updates", "Software &amp; services"),
)


def _admin_nav(current: str) -> str:
    """The section strip. `current` is a key from _ADMIN_SECTIONS.

    The count of products behind rides the tab it leads to. It was a separate
    "⬆ Updates available 3" pill sitting in the same line and pointing at the
    same page — two controls for one fact.
    """
    tabs = []
    for key, href, label in _ADMIN_SECTIONS:
        here = " aria-current=page" if key == current else ""
        badge = ("<span class=n id=updn hidden>0</span>" if key == "updates" else "")
        tabs.append(f"<a href='{href}'{here}>{label}{badge}</a>")
    # Deliberately NOT a "Portal →" here: every admin page carries a "← Portal"
    # button top-left, and a second link to the same place in the same strip is
    # the duplication this nav exists to remove. "Your account" stays, because
    # it is the one destination that is neither a section nor the way out.
    return ("<nav class=anav aria-label='Administration'>"
            + "".join(tabs)
            + "<span class=away><a href='/account'>Your account</a></span></nav>")


# Kept as a name because the poll below writes to it; it is now the count on the
# Software &amp; services tab rather than a pill of its own.
_PILL = ""
# "Set" confirms a role change, so with nothing changed it has nothing to do.
# Disabling it says that, and keeps the row quiet until there is something to
# apply. Rendered ENABLED and disabled from here, so a browser with no JavaScript
# gets a working button rather than a dead one.
_SETROLE_JS = (
    "<script>(function(){"
    "document.querySelectorAll('form.acct-role').forEach(function(f){"
    "var sel=f.querySelector('select'),btn=f.querySelector('.js-setrole');"
    "if(!sel||!btn)return;"
    "function sync(){btn.disabled=(sel.value===btn.dataset.was);}"
    "sel.addEventListener('change',sync);sync();});"
    # Deleting an account was one click with nothing between it and the deletion.
    # window.confirm is what this codebase already uses for the destructive things
    # (updating SLOP, restoring a config in Flashback), so it is what this uses.
    "document.querySelectorAll('form.js-del').forEach(function(f){"
    "f.addEventListener('submit',function(e){"
    "if(!window.confirm('Delete the account \"'+f.dataset.user+'\"? They lose access to "
    "every app immediately. This cannot be undone.'))e.preventDefault();});});"
    "})();</script>"
)

_PILL_POLL = ("<script>fetch('/admin/updates/status',{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(d){if(!d||!d.apps)return;var n=d.apps.filter(function(a){return a.available;}).length;var b=document.getElementById('updn');if(b){b.textContent=n;b.hidden=(n===0);b.title=n+' product'+(n===1?'':'s')+' can be updated';}}).catch(function(){});</script>")


def _page(title: str, body: str, wide: bool = False, xl: bool = False) -> str:
    """`xl` is the ADMINISTRATION width — the tabs under /admin, which carry
    tables, module grids and an embedded console rather than a form. It implies
    `wide`, and every /admin tab uses it: the tab strip is one control, so a
    card that resized as you moved along it would read as the page breaking."""
    # The pre-paint script picks up the theme the operator chose on the portal
    # (the one 'sysible-theme' key every Sysible console reads), falling back to
    # the OS preference, so the login never flashes the wrong theme. The trailing
    # script wires the corner toggle through window.sysibleTheme.
    return (
        f"<!doctype html><html lang=en data-theme=dark><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title>"
        f"<script>{_THEME_JS}</script>"
        f"<style>{_CSS}</style></head><body>"
        f"<div class=bg></div>"
        # Both icons ship in the markup and CSS picks one off <html data-theme>, so the
        # right one is correct before any script runs and the toggle needs no DOM
        # writing -- which also means nothing can wipe the SVGs the way setting
        # textContent used to.
        f"<button class=theme-btn id=theme title='Toggle light / dark' aria-label='Toggle theme'>"
        f"<svg class=i-sun viewBox='0 0 24 24' fill=none stroke=currentColor stroke-width=2"
        f" stroke-linecap=round aria-hidden=true><circle cx=12 cy=12 r='4.2'/>"
        f"<path d='M12 2.2v2.6M12 19.2v2.6M2.2 12h2.6M19.2 12h2.6M5.1 5.1l1.8 1.8"
        f"M17.1 17.1l1.8 1.8M18.9 5.1l-1.8 1.8M6.9 17.1l-1.8 1.8'/></svg>"
        f"<svg class=i-moon viewBox='0 0 24 24' fill=none stroke=currentColor stroke-width=2"
        f" stroke-linecap=round stroke-linejoin=round aria-hidden=true>"
        f"<path d='M20.5 14.2A8.6 8.6 0 0 1 9.8 3.5a8.6 8.6 0 1 0 10.7 10.7z'/></svg>"
        f"</button>"
        f"<div class='card{' wide' if (wide or xl) else ''}{' xl' if xl else ''}'>"
        f"<div class=brand>{_MARK}<div class=brand-text>Sysible <b>Linux Operations Platform</b></div></div>"
        f"{body}"
        # The build this container came from. A SLOP console is server-rendered,
        # so a stale image and a current one look identical from outside — which
        # is three rounds of "is this my browser, my server, or your code?" with
        # no way to answer it. Empty means nobody set it (a bare compose up), and
        # it says so rather than inventing a version.
        f"<div class=foot>Sysible Linux Operations Platform · Community Edition"
        f" · <span class=rev title='The commit this container was built from'>"
        f"{('build ' + escape(_REV)) if _REV else 'version unknown'}</span></div>"
        f"</div>"
        # Toast stack: one per page, outside the card so it can sit in the corner.
        # Pages that have nothing to say simply never call pushToast.
        f"<div class=toast-stack id=toasts></div>"
        f"<script>{_TOAST_JS}</script>"
        # The toggle goes through window.sysibleTheme.set, which the shared
        # script above installs: it writes the ONE key every Sysible console
        # reads, so flipping it here flips the Controller and SLEP too. Writing
        # localStorage directly from here is what let this drift in the first
        # place.
        f"<script>(function(){{var b=document.getElementById('theme'),r=document.documentElement;"
        # No storage listener here: the shared pre-paint snippet already applies a
        # theme changed in another tab to <html data-theme>, and the icon is chosen
        # from that attribute by CSS, so it follows with nothing to wire up.
        f"b.addEventListener('click',function(){{"
        f"window.sysibleTheme.set(r.getAttribute('data-theme')==='light'?'dark':'light')}})}})();</script>"
        f"</body></html>"
    )


def _msg(text: str, kind: str = "err") -> str:
    return f"<div class='msg {kind}'>{escape(text)}</div>" if text else ""


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(title="SLOP IdP", docs_url=None, redoc_url=None, openapi_url=None)

# ---------------------------------------------------------------------------
# Request body cap. Same shape as Flashback's and the Visualizer's, which both
# had one while this service did not: without it an unauthenticated POST can make
# the process buffer an arbitrarily large body before any handler — and before any
# authentication — runs. Small here on purpose: everything this service accepts is
# a short form or a small JSON object.
# ---------------------------------------------------------------------------
_MAX_REQUEST_BYTES = int(os.environ.get("SLOP_MAX_REQUEST_BYTES", str(1 * 1024 * 1024)))


class _BodyLimitASGI:
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for k, v in scope.get("headers") or []:
            if k == b"content-length" and v.isdigit() and int(v) > self.max_bytes:
                return await self._too_large(scope, send)
        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
            # A chunked body never declares its length, so the running total is
            # the only thing that can stop it.
            if len(body) > self.max_bytes:
                return await self._too_large(scope, send)
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _too_large(self, scope, send):
        async def _noop_receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        await JSONResponse({"detail": "Request body too large."}, status_code=413)(
            scope, _noop_receive, send)


app.add_middleware(_BodyLimitASGI, max_bytes=_MAX_REQUEST_BYTES)


# Content-Security-Policy for the IdP's own pages. The single-origin SLOP model
# means an XSS in ANY app runs at the same origin as this admin console, so a real
# CSP here is the containment that separate origins would otherwise give: no
# framing (anti-clickjacking of the destructive admin forms), no base-tag or form
# hijack, no plugins, nothing loaded off-origin. The pages carry a small inline
# theme <script> and inline <style>, so script/style keep 'unsafe-inline' (server-
# rendered, no user-injected markup reaches them). The gateway adds framing/sniff
# headers for the apps it fronts; this covers the IdP whether reached through the
# gateway or directly.
_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'self'; object-src 'none'"
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    # same-origin, NOT no-referrer: Chromium derives a navigation's Origin header
    # from the referrer policy, so no-referrer turns every HTML form POST here
    # (login, /account/password, the admin forms, sign out) into `Origin: null`
    # with no Referer, which _origin_ok correctly rejects — breaking sign-in and
    # sign-out outright. same-origin still sends nothing off-site.
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    # The IdP serves only per-user, security-relevant responses (login forms with
    # CSRF tokens, the admin user list, one-time temp passwords). None of it should
    # ever land in a shared/back-button cache; auth_verify already sets this, hence
    # setdefault.
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.on_event("startup")
def _startup() -> None:
    _init_db()
    _bootstrap_admin()
    # Adds rows only; enforcement is the separate rbac_enforced switch.
    migrate_rbac()
    _sweep_expired_sessions(force=True)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


# ---- the forward_auth probe the gateway calls on every proxied request -----
@app.get("/auth/verify")
def auth_verify(request: Request) -> Response:
    """Answer the gateway's one question: is this browser signed in?

    200 + X-Sysible-User / X-Sysible-Role when the session cookie is valid (Caddy
    copies those headers onto the upstream request and adds the shared secret so
    the app can trust them); 401 otherwise, so Caddy redirects to /login.
    """
    sess = _current(request)
    if not sess:
        return Response(status_code=401, headers={"Cache-Control": "no-store"})
    # Re-read the user on EVERY verify (the session row predates any later admin
    # reset/role change). If the account is gone, or a forced password change is
    # still pending, refuse: Caddy bounces to /login, which routes to /account, so
    # no app subdomain is reachable until the password is actually changed.
    user = _get_user(sess["username"])
    if not user or user["must_change"]:
        return Response(status_code=401, headers={"Cache-Control": "no-store"})
    # WHICH app, and therefore which grant. Until enforcement is switched on this
    # is the old behaviour byte for byte -- one global role stamped for every app
    # -- because turning the per-app model on is a revocation and must be somebody's
    # decision, not a side effect of installing an update.
    app = app_from_path(request.headers.get("X-Sysible-App", ""))
    role = user["role"]
    if app and rbac_enforced():
        role = effective_role(user["username"], app)
        if role is None:
            # 403, which the gateway turns into a redirect to /login -- and /login
            # renders the no-access page rather than bouncing straight back here,
            # or the browser would loop between the two forever.
            return Response(status_code=403, headers={"Cache-Control": "no-store"})
    # WHICH TENANTS, as well as which role. An app that scopes a request to an
    # organization had no way to ask: the grant model's org dimension was
    # computed nowhere and carried nowhere. Stamped as a header beside the
    # identity, so an app reads it from the same assertion, proven by the same
    # shared secret, with no second round trip and no second trust boundary.
    # Empty when the user holds no org-bearing grant, and absent apps get {}.
    orgs = encode_org_roles(org_roles(user["username"], app)) if app else ""
    return Response(
        status_code=204,
        headers={
            "X-Sysible-User": user["username"],
            "X-Sysible-Role": role,
            "X-Sysible-Orgs": orgs,
            "Cache-Control": "no-store",
        },
    )


@app.get("/auth/me")
def auth_me(request: Request):
    sess = _current(request)
    if not sess:
        return JSONResponse({"authenticated": False}, status_code=401)
    u = _get_user(sess["username"])
    # Per-app roles, so the portal can show what this account can actually open
    # instead of nine tiles of which some 403 when clicked. While enforcement is
    # off every app is open at the global role, and this says so rather than
    # advertising a restriction that is not in force yet.
    apps = ({a: effective_role(u["username"], a) for a in APPS}
            if (u and rbac_enforced()) else
            {a: (u["role"] if u else None) for a in APPS})
    return {
        "authenticated": True,
        "apps": {a: r for a, r in apps.items() if r},
        "platform_admin": bool(u["platform_admin"]) if u else False,
        "rbac_enforced": rbac_enforced(),
        "user": sess["username"],
        # Report the LIVE role from the user row (like /auth/verify), not the value
        # frozen into the session at login. Role changes drop sessions today, so the
        # two agree — but reading the live row keeps them consistent if that ever
        # changes, and never over-reports a stale privileged role.
        "role": (u["role"] if u else sess["role"]),
        "must_change": bool(u["must_change"]) if u else False,
        # The build the PLATFORM is running, for the portal's footer. The portal
        # is static files on a bind mount, so unlike every other console it has
        # no image of its own to stamp — it asks the IdP, which does.
        "rev": _REV,
    }


# ---- login / logout --------------------------------------------------------
def _hidden_csrf(token: str) -> str:
    return f"<input type=hidden name=csrf value='{escape(token)}'>"


def _login_form(next_url: str, msg: str = "", csrf: str = "") -> str:
    body = (
        # Name everything this one sign-in actually covers. It listed the three
        # fronted apps and predated Flashback and the Visualizer, so the page that
        # exists to explain "one login for all of it" quietly undersold itself.
        "<h1>Sign in</h1><p class=sub>One sign-in for Controller, Engineering "
        "Platform, Connect, Flashback and the Visualizer.</p>"
        f"{_msg(msg)}"
        f"<form method=post action='/login?{urlencode({'next': next_url})}'>"
        f"{_hidden_csrf(csrf)}"
        "<label>Username</label>"
        "<input name=username autocomplete=username autofocus required>"
        "<label>Password</label>"
        "<input type=password name=password autocomplete=current-password required>"
        "<button type=submit>Sign in</button></form>"
    )
    return _page("Sign in · SLOP", body)


def scoped_grants(username: str) -> list:
    """Grants this user holds that name an organization, directly or through a
    group. These resolve to nothing today -- effective_role is asked without an
    organization, because nothing upstream has one -- so they are exactly the
    grants an administrator can make and then not see the effect of."""
    with _db() as c:
        return list(c.execute(
            """SELECT g.* FROM grants g
                WHERE g.org_id IS NOT NULL
                  AND ( (g.subject_kind='user'  AND g.subject = ?)
                     OR (g.subject_kind='group' AND g.subject IN (
                            SELECT ug.name FROM user_groups ug
                              JOIN group_members gm ON gm.group_id = ug.id
                             WHERE gm.username = ?)) )""",
            (username, username)))


def _no_access_page(user: sqlite3.Row, want: str, tok: str) -> Response:
    """"You are signed in, and you may not open this." Said plainly, with what the
    account CAN open, because the alternative an operator actually meets is a
    redirect loop or a bare 403 with no clue which of nine apps refused them."""
    label = _APP_ADMIN.get(want, (want.title(),))[0]
    mine = [(a, effective_role(user["username"], a)) for a in APPS]
    mine = [(a, r) for a, r in mine if r]
    if mine:
        have = ("<p class=sub>This account can open: "
                + ", ".join("<b>%s</b> (%s)" % (escape(_APP_ADMIN.get(a, (a.title(),))[0]),
                                                escape(ROLE_LABELS.get(r, r)))
                            for a, r in mine) + ".</p>")
    elif scoped_grants(user["username"]):
        # NOT "no role in any app". The account holds grants -- they are all
        # scoped to an organization, and no app can say which organization a
        # request is about, so effective_role is asked without one and matches
        # only the org-wide rows. Telling an administrator there are no grants
        # while the table is full of them sends them to grant a role the account
        # already has, which is the one answer that cannot help.
        have = ("<p class=sub>This account's roles are all granted <b>within one "
                "organization</b>, and this app does not take an organization into "
                "account &mdash; so it asks for a role across every organization and "
                "finds none. Grant one that is not scoped to an organization, or "
                "reach an app that honours the scope, such as SLEP.</p>")
    else:
        have = ("<p class=sub>This account holds no role in any app yet. That is what a "
                "new account looks like until an administrator grants it one.</p>")
    body = ("<h1>No access to %s</h1>"
            "<p class=sub>You are signed in as <b>%s</b>, but this account has not been "
            "granted a role in %s.</p>%s"
            "<p class=sub>A Sysible administrator can grant it under "
            "Administration &middot; Access. <a href='/'>Back to the portal &rarr;</a></p>"
            % (escape(label), escape(user["username"]), escape(label), have))
    resp = HTMLResponse(_page("No access", body), status_code=403)
    _set_csrf_cookie(resp, tok)
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_get(request: Request, next: str = "/"):
    nxt = _safe_next(next)
    tok = _csrf_token(request)
    sess = _current(request)
    if sess:  # already signed in
        # A pending forced change must land on /account, never on an app: the app's
        # /auth/verify keeps 401'ing while must_change is set, so redirecting to it
        # would bounce the browser app -> /login -> app forever.
        u = _get_user(sess["username"])
        # Signed in, but holding no role in the app they were sent here from. The
        # gateway answers a 403 from /auth/verify by redirecting HERE, so
        # redirecting back would loop the browser between the two forever -- the
        # same trap the must_change case above exists to avoid. Say it instead.
        want = app_from_path(nxt)
        if u and not u["must_change"] and want and rbac_enforced() \
                and effective_role(u["username"], want) is None:
            return _no_access_page(u, want, tok)
        dest = "/account?first=1" if (u and u["must_change"]) else nxt
        resp: Response = RedirectResponse(dest, status_code=302)
    else:
        resp = HTMLResponse(_login_form(nxt, csrf=tok))
    _set_csrf_cookie(resp, tok)  # seed the double-submit token either way
    return resp


@app.post("/login")
def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(""),
    next: str = "/",
):
    nxt = _safe_next(next)
    tok = _csrf_token(request)
    if not _origin_ok(request):
        return _csrf_html(_login_form(nxt, "Request blocked (bad origin).", tok), tok, 403)
    if not _csrf_ok(request, csrf):
        return _csrf_html(_login_form(nxt, "Request blocked (bad or missing token).", tok), tok, 403)
    uname = username.strip()
    ip = _client_ip(request)
    wait = _throttled(ip, uname)
    if wait:
        return _csrf_html(
            _login_form(nxt, f"Too many attempts. Try again in {max(wait, 1)}s.", tok), tok, 429
        )
    user = _get_user(uname)
    # THE LOCK IS CHECKED BEFORE THE PASSWORD, and says so. A locked account that
    # answered "invalid username or password" to the right password would send
    # the person to reset a password that is not the problem — and tell an
    # attacker nothing either way, which is the only argument for the vaguer
    # message. The account holder needs to know they are locked; the lock itself
    # is what denies the attacker, not the wording.
    if user is not None:
        locked, left = account_lock_state(user)
        if locked:
            audit("signin.locked", subject=uname, ip=ip,
                  detail=(user["lock_reason"] or "locked"))
            when = (f" Try again in {max(left // 60, 1)} minute(s)." if left
                    else " An administrator has to unlock it.")
            return _csrf_html(
                _login_form(nxt, f"This account is locked.{when}", tok), tok, 423)
    # Always run a scrypt verification — against a fixed dummy hash when the user
    # doesn't exist — so both branches cost the same and the response latency can't
    # be used to enumerate valid usernames (timing side channel).
    pw_hash = user["pw_hash"] if user else _DUMMY_HASH
    ok = _verify_password(password, pw_hash)
    if not user or not ok:
        _record_fail(ip, uname)
        # The persistent, per-account count — see _record_login_failure. Only for
        # an account that EXISTS: counting failures against names that do not
        # would let anyone fill the table, and there is nothing to lock.
        if user is not None:
            locked, left = _record_login_failure(uname, ip)
            if locked:
                when = (f" Try again in {max(left // 60, 1)} minute(s)." if left
                        else " An administrator has to unlock it.")
                return _csrf_html(
                    _login_form(nxt, f"This account is now locked.{when}", tok), tok, 423)
        audit("signin.failed", subject=uname, ip=ip,
              detail="no such account" if user is None else "wrong password")
        return _csrf_html(_login_form(nxt, "Invalid username or password.", tok), tok, 401)
    _clear_fails(ip, uname)
    _clear_login_failures(uname)
    _clear_initial_password()
    # THE PASSWORD ALONE DOES NOT MAKE A SESSION when the account has a second
    # factor. It buys a five-minute ticket whose only privilege is the right to
    # present a code.
    if _mfa_enrolled(user):
        pending = _new_pending_mfa(user["username"], nxt)
        resp = RedirectResponse("/login/mfa", status_code=302)
        _set_mfa_cookie(resp, pending)
        _set_csrf_cookie(resp, tok)
        return resp
    token = _new_session(user["username"], user["role"], ip=ip,
                         user_agent=request.headers.get("user-agent", ""))
    audit("signin.ok", actor=user["username"], subject=user["username"], ip=ip,
          detail=security.describe_agent(request.headers.get("user-agent", "")))
    # PASSWORD EXPIRY FORCES A CHANGE, IT DOES NOT REFUSE THE SIGN-IN. An expiry
    # that locked people out would be an outage with a security rationale, and
    # the account that would have to fix it is one of the locked ones.
    must_change = bool(user["must_change"])
    if not must_change and security.password_expired(
            user["pw_changed_at"] if "pw_changed_at" in user.keys() else 0, pw_policy()):
        with _db() as c:
            c.execute("UPDATE users SET must_change=1 WHERE username=?", (user["username"],))
        audit("password.expired", subject=user["username"], ip=ip,
              detail=f"older than {pw_policy()['max_age_days']} days")
        must_change = True
    # A forced password change (fresh account / admin reset) routes to /account first.
    dest = "/account?first=1" if must_change else nxt
    # ENFORCEMENT NEVER LOCKS ANYONE OUT. Turning the policy on for people who
    # have not enrolled yet sends them to enrol -- it does not refuse the
    # sign-in and leave an estate with nobody able to reach it.
    if not must_change and _mfa_required_for(user):
        dest = "/account/mfa?required=1"
    resp = RedirectResponse(dest, status_code=302)
    _set_session_cookie(resp, token)
    _set_csrf_cookie(resp, tok)
    return resp


@app.post("/logout")
def logout_post(request: Request, csrf: str = Form("")):
    # SAME-ORIGIN is the gate here, not the token. With SameSite=Lax the session
    # cookie is not sent on a cross-site POST at all, so a forged logout can't even
    # name a session to kill — the origin check alone closes forced-logout CSRF.
    # The double-submit token is still verified WHEN SUPPLIED (the account page and
    # the portal both send it), but a missing token must not wedge sign-out:
    # requiring it silently broke the portal's "Sign out" button, which is static
    # HTML served by Caddy with no server-rendered token to embed. Fail-closed on
    # the origin, fail-open on an absent token — logout must always work for a
    # legitimate same-origin click.
    if not _origin_ok(request):
        return RedirectResponse("/", status_code=302)
    if csrf and not _csrf_ok(request, csrf):
        return RedirectResponse("/", status_code=302)
    who = _resolve_session(request.cookies.get(COOKIE))
    _drop_session(request.cookies.get(COOKIE))
    if who is not None:
        audit("signout", actor=who["username"], subject=who["username"],
              ip=_client_ip(request))
    resp = RedirectResponse("/login", status_code=302)
    _clear_session_cookie(resp)
    return resp


# ---- self-service account (change my own password) -------------------------
def _account_page(sess: sqlite3.Row, first: bool, msg: str = "", kind: str = "err",
                  csrf: str = "") -> str:
    must = first or (_get_user(sess["username"]) or {"must_change": 0})["must_change"]
    intro = (
        "<div class='msg err'>Set a new password to continue.</div>"
        if must else ""
    )
    admin_link = "<a href='/admin'>Manage accounts →</a> · " if sess["role"] == "superuser" else ""
    # THE SECOND FACTOR AND THE SESSION LIST WERE REACHABLE ONLY BY TYPING THE
    # URL. /account/mfa shipped with no link from anywhere, which is the same
    # fault as the quickstart that "in practice did not exist for anyone using
    # the console" — a security control nobody can find is not a control. Both
    # are stated here with their current state, so the page answers "is my
    # account protected" without being clicked through.
    _u = _get_user(sess["username"])
    _on = _mfa_enrolled(_u) if _u else False
    _left = recovery_codes_left(sess["username"]) if _on else 0
    security_links = (
        "<p class=sub>"
        f"<a href='/account/mfa'>Two-step sign-in \u2192</a> "
        + ("on" if _on else "<b>off</b>")
        + (f" \u00b7 {_left} recovery code(s) left" if _on else "")
        + " \u00b7 "
        f"<a href='/account/sessions'>Your sessions \u2192</a>"
        "</p>"
    )
    body = (
        "<a class=back href='/'>&larr; Portal</a>"
        f"<div class=top><h1>Your account</h1><span class=pill>{escape(sess['username'])} "
        f"· {escape(sess['role'])}</span></div>"
        f"<p class=sub>{admin_link}<a href='/'>Open portal →</a></p>"
        f"{security_links}"
        f"{intro}{_msg(msg, kind)}"
        "<form method=post action='/account/password'>"
        f"{_hidden_csrf(csrf)}"
        "<label>Current password</label>"
        "<input type=password name=current autocomplete=current-password required>"
        "<label>New password</label>"
        "<input type=password name=new1 autocomplete=new-password required>"
        "<label>Confirm new password</label>"
        "<input type=password name=new2 autocomplete=new-password required>"
        "<button type=submit>Change password</button></form>"
        "<form method=post action='/logout' style='margin-top:.6em'>"
        f"{_hidden_csrf(csrf)}"
        "<button class=sec type=submit>Sign out</button></form>"
    )
    return _page("Account · SLOP", body)


# ----------------------------------------------- second factor: signing in --

def _mfa_form(msg: str = "", csrf: str = "", recovery: bool = False) -> str:
    if recovery:
        inner = (
            "<label>Recovery code</label>"
            "<input name=code autocomplete=one-time-code autofocus required "
            "placeholder='abcde-fghij' inputmode=text>"
            "<p class=sub>Each code works once. Dashes and capitals do not matter.</p>"
            "<input type=hidden name=mode value=recovery>"
            "<button type=submit>Sign in</button></form>"
            "<p class=sub><a href='/login/mfa'>Use a code from your "
            "authenticator instead</a></p>")
    else:
        inner = (
            "<label>Authentication code</label>"
            # inputmode=numeric so a phone shows a number pad, and
            # one-time-code so the OS offers the code it just saw.
            "<input name=code autocomplete=one-time-code autofocus required "
            "inputmode=numeric pattern='[0-9]*' maxlength=6 placeholder='000000'>"
            "<p class=sub>From your authenticator app.</p>"
            "<button type=submit>Sign in</button></form>"
            "<p class=sub><a href='/login/mfa?recovery=1'>Lost your phone? Use a "
            "recovery code</a></p>")
    body = ("<h1>One more step</h1>"
            "<p class=sub>This account has a second factor.</p>"
            f"{_msg(msg)}"
            "<form method=post action='/login/mfa'>"
            f"{_hidden_csrf(csrf)}" + inner)
    return _page("Verify \u00b7 SLOP", body)


@app.get("/login/mfa", response_class=HTMLResponse)
def login_mfa_get(request: Request, recovery: int = 0):
    if not _resolve_pending_mfa(request.cookies.get(MFA_COOKIE)):
        # Expired, or somebody arrived here without a password. Either way the
        # answer is the same and says nothing about which.
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    return _csrf_html(_mfa_form("", tok, recovery=bool(recovery)), tok)


@app.post("/login/mfa")
def login_mfa_post(request: Request, code: str = Form(""), mode: str = Form(""),
                   csrf: str = Form("")):
    tok = _csrf_token(request)
    recovery = mode == "recovery"
    if not _origin_ok(request):
        return _csrf_html(_mfa_form("Request blocked (bad origin).", tok, recovery), tok, 403)
    if not _csrf_ok(request, csrf):
        return _csrf_html(_mfa_form("Request blocked (bad or missing token).", tok, recovery), tok, 403)
    pending_token = request.cookies.get(MFA_COOKIE)
    pending = _resolve_pending_mfa(pending_token)
    if not pending:
        return RedirectResponse("/login", status_code=302)
    uname = pending["username"]
    ip = _client_ip(request)
    # THROTTLED LIKE A PASSWORD. Six digits is a million guesses, and without
    # this the second factor would be the weakest part of the sign-in rather
    # than the strongest.
    wait = _throttled(ip, uname)
    if wait:
        return _csrf_html(
            _mfa_form(f"Too many attempts. Try again in {max(wait, 1)}s.", tok, recovery),
            tok, 429)
    user = _get_user(uname)
    if not user:
        _drop_pending_mfa(pending_token)
        return RedirectResponse("/login", status_code=302)
    if recovery:
        ok = _use_recovery_code(uname, code)
    else:
        ok = totp.verify(user["totp_secret"], code)
    if not ok:
        _record_fail(ip, uname)
        # A WRONG SECOND FACTOR COUNTS TOWARDS THE LOCK. The password is already
        # known to whoever is here — if only the first factor were counted, an
        # attacker holding a stolen password could sit on the code form for ever.
        locked, left = _record_login_failure(uname, ip)
        audit("signin.mfa_failed", subject=uname, ip=ip,
              detail="recovery code" if recovery else "authenticator code")
        if locked:
            when = (f" Try again in {max(left // 60, 1)} minute(s)." if left
                    else " An administrator has to unlock it.")
            return _csrf_html(
                _mfa_form(f"This account is now locked.{when}", tok, recovery), tok, 423)
        return _csrf_html(_mfa_form("That code is not right.", tok, recovery), tok, 401)
    _clear_fails(ip, uname)
    _clear_login_failures(uname)
    # Written as two calls, not one with a conditional event name, so every name
    # in security.AUDIT_EVENTS appears literally in this file — a test asserts
    # that, because a vocabulary with a name nothing emits is the most
    # convincing kind of empty log.
    if recovery:
        audit("signin.recovery_used", actor=uname, subject=uname, ip=ip,
              detail=f"{recovery_codes_left(uname)} recovery code(s) left")
    else:
        audit("signin.mfa_ok", actor=uname, subject=uname, ip=ip,
              detail=security.describe_agent(request.headers.get("user-agent", "")))
    # SPENT. The ticket is one sign-in, not five minutes of them.
    _drop_pending_mfa(pending_token)
    session = _new_session(user["username"], user["role"], ip=ip,
                          user_agent=request.headers.get("user-agent", ""))
    dest = "/account?first=1" if user["must_change"] else _safe_next(pending["next_url"])
    resp = RedirectResponse(dest, status_code=302)
    _set_session_cookie(resp, session)
    _clear_mfa_cookie(resp)
    _set_csrf_cookie(resp, tok)
    return resp


# ------------------------------------------------ second factor: enrolling --

def _mfa_page(user, csrf: str, msg: str = "", secret: str = "",
              codes: list = None, required: bool = False) -> str:
    name = user["username"]
    if codes:
        # SHOWN ONCE. They are hashed at rest, so this page is the only time
        # they exist in readable form -- say so where it cannot be missed.
        items = "".join(f"<li><code>{escape(c)}</code></li>" for c in codes)
        body = ("<h1>Recovery codes</h1>"
                "<p class=sub>Write these down now. Each works once, and this is "
                "the only time they can be shown \u2014 they are stored hashed, so "
                "nobody, including an administrator, can read them back.</p>"
                f"<ul class=codes>{items}</ul>"
                "<p class=sub>Lost your phone and your codes? An administrator can "
                "turn the second factor off for your account.</p>"
                "<p><a class=btn href='/account'>Done</a></p>")
        return _page("Recovery codes \u00b7 SLOP", body)
    if _mfa_enrolled(user):
        left = recovery_codes_left(name)
        body = ("<h1>Two-step sign-in</h1>"
                f"{_msg(msg)}"
                "<p class=sub>On for this account. You are asked for a code from "
                "your authenticator after your password.</p>"
                f"<p class=sub>{left} unused recovery code"
                f"{'' if left == 1 else 's'} left.</p>"
                "<form method=post action='/account/mfa/recovery'>"
                f"{_hidden_csrf(csrf)}"
                "<button type=submit>Generate new recovery codes</button></form>"
                "<form method=post action='/account/mfa/disable'>"
                f"{_hidden_csrf(csrf)}"
                "<label>Confirm your password to turn it off</label>"
                "<input type=password name=password autocomplete=current-password required>"
                "<button class=danger type=submit>Turn off two-step sign-in</button></form>")
        return _page("Two-step sign-in \u00b7 SLOP", body)
    uri = totp.provisioning_uri(secret, name)
    qr = _qr_svg(uri)
    note = ("<p class=warn>Your administrator requires a second factor on this "
            "account. Set it up to carry on.</p>" if required else "")
    body = ("<h1>Set up two-step sign-in</h1>"
            f"{note}{_msg(msg)}"
            "<p class=sub>Scan this with an authenticator app \u2014 Google "
            "Authenticator, 1Password, Aegis, whichever you use.</p>"
            f"<div class=qr>{qr}</div>"
            f"<p class=sub>On the phone you are reading this on, "
            f"<a href='{escape(uri)}'>tap here</a> to open it directly. No camera "
            f"and no app link? Type this in instead:</p>"
            f"<p><code class=secret>{escape(totp.grouped(secret))}</code></p>"
            "<form method=post action='/account/mfa/enable'>"
            f"{_hidden_csrf(csrf)}"
            f"<input type=hidden name=secret value='{escape(secret)}'>"
            "<label>Enter the six-digit code it shows</label>"
            "<input name=code autocomplete=one-time-code required inputmode=numeric "
            "pattern='[0-9]*' maxlength=6 placeholder='000000'>"
            "<button type=submit>Turn on two-step sign-in</button></form>")
    return _page("Set up two-step sign-in \u00b7 SLOP", body)


@app.get("/account/mfa", response_class=HTMLResponse)
def account_mfa_get(request: Request, required: int = 0):
    sess = _resolve_session(request.cookies.get(COOKIE))
    if not sess:
        return RedirectResponse("/login?next=/account/mfa", status_code=302)
    user = _get_user(sess["username"])
    if not user:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    # A CANDIDATE secret, not an active one. Nothing is stored until a code
    # proves the app actually has it -- otherwise a half-finished enrolment
    # locks the account behind a secret nobody holds.
    secret = "" if _mfa_enrolled(user) else totp.new_secret()
    return _csrf_html(_mfa_page(user, tok, secret=secret, required=bool(required)), tok)


@app.post("/account/mfa/enable")
def account_mfa_enable(request: Request, secret: str = Form(""),
                       code: str = Form(""), csrf: str = Form("")):
    sess = _resolve_session(request.cookies.get(COOKIE))
    if not sess:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    user = _get_user(sess["username"])
    if not _origin_ok(request) or not _csrf_ok(request, csrf):
        return _csrf_html(_mfa_page(user, tok, "Request blocked.", secret), tok, 403)
    if _mfa_enrolled(user):
        return RedirectResponse("/account/mfa", status_code=302)
    secret = re.sub(r"\s", "", secret or "")
    if not secret or not totp.verify(secret, code):
        return _csrf_html(
            _mfa_page(user, tok, "That code is not right \u2014 nothing was turned on.",
                      secret or totp.new_secret()), tok, 400)
    _set_totp(user["username"], secret)
    codes = _new_recovery_codes(user["username"])
    audit("mfa.enabled", actor=user["username"], subject=user["username"],
          ip=_client_ip(request), detail=f"{len(codes)} recovery codes issued")
    # EVERY OTHER SESSION GOES. Adding a factor is a credential change, and a
    # session opened before it would otherwise outlive the decision.
    _drop_user_sessions(user["username"])
    token = _new_session(user["username"], user["role"])
    resp = _csrf_html(_mfa_page(user, tok, codes=codes), tok)
    _set_session_cookie(resp, token)
    return resp


@app.post("/account/mfa/disable")
def account_mfa_disable(request: Request, password: str = Form(""),
                        csrf: str = Form("")):
    sess = _resolve_session(request.cookies.get(COOKIE))
    if not sess:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    user = _get_user(sess["username"])
    if not _origin_ok(request) or not _csrf_ok(request, csrf):
        return _csrf_html(_mfa_page(user, tok, "Request blocked."), tok, 403)
    # THE PASSWORD, AGAIN. Otherwise a borrowed open session can take the
    # second factor off and the account is back to one secret.
    if not _verify_password(password, user["pw_hash"]):
        return _csrf_html(_mfa_page(user, tok, "That password is not right."), tok, 401)
    if _mfa_required_for(user):
        return _csrf_html(
            _mfa_page(user, tok, "Your administrator requires a second factor on "
                                 "this account, so it cannot be turned off."), tok, 403)
    _clear_totp(user["username"])
    audit("mfa.disabled", actor=user["username"], subject=user["username"],
          ip=_client_ip(request))
    return RedirectResponse("/account/mfa", status_code=302)


@app.post("/account/mfa/recovery")
def account_mfa_recovery(request: Request, csrf: str = Form("")):
    sess = _resolve_session(request.cookies.get(COOKIE))
    if not sess:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    user = _get_user(sess["username"])
    if not _origin_ok(request) or not _csrf_ok(request, csrf):
        return _csrf_html(_mfa_page(user, tok, "Request blocked."), tok, 403)
    if not _mfa_enrolled(user):
        return RedirectResponse("/account/mfa", status_code=302)
    # New codes REPLACE the old ones, so a list written down and lost stops
    # working the moment a new one is printed.
    codes = _new_recovery_codes(user["username"])
    audit("mfa.recovery_regenerated", actor=user["username"],
          subject=user["username"], ip=_client_ip(request),
          detail=f"{len(codes)} codes; any previous list stopped working")
    return _csrf_html(_mfa_page(user, tok, codes=codes), tok)


@app.get("/account", response_class=HTMLResponse)
def account_get(request: Request, first: int = 0):
    sess = _current(request)
    if not sess:
        return RedirectResponse("/login?" + urlencode({"next": "/account"}), status_code=302)
    tok = _csrf_token(request)
    return _csrf_html(_account_page(sess, bool(first), csrf=tok), tok)


_MIN_PW = int(os.environ.get("SLOP_MIN_PASSWORD_LEN", "10"))


@app.post("/account/password")
def account_password(
    request: Request,
    current: str = Form(...),
    new1: str = Form(...),
    new2: str = Form(...),
    csrf: str = Form(""),
):
    sess = _current(request)
    if not sess:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    if not _origin_ok(request):
        return _csrf_html(_account_page(sess, False, "Request blocked (bad origin).", csrf=tok), tok, 403)
    if not _csrf_ok(request, csrf):
        return _csrf_html(_account_page(sess, False, "Request blocked (bad or missing token).", csrf=tok), tok, 403)
    user = _get_user(sess["username"])
    if not user or not _verify_password(current, user["pw_hash"]):
        return _csrf_html(_account_page(sess, False, "Current password is incorrect.", csrf=tok), tok, 401)
    if new1 != new2:
        return _csrf_html(_account_page(sess, False, "The new passwords don't match.", csrf=tok), tok, 400)
    problems = security.password_problems(new1, pw_policy(), user["username"])
    if problems:
        # EVERY reason at once. Being told "too short", fixing it, and then being
        # told "needs a digit" is three round trips for one form.
        return _csrf_html(_account_page(sess, False, " ".join(problems), csrf=tok), tok, 400)
    if _verify_password(new1, user["pw_hash"]):
        return _csrf_html(_account_page(sess, False, "Choose a password you haven't used here.", csrf=tok), tok, 400)
    # One scrypt verification per remembered password, so it runs only after the
    # cheap checks have passed.
    if password_reused(user["username"], new1):
        # NOTE THE `False`: _account_page's second parameter is the
        # first-sign-in flag, not the message. Passing the message positionally
        # made it the flag and showed the operator a 400 with NO REASON on it —
        # which is the exact failure this whole day has been about.
        return _csrf_html(_account_page(
            sess, False,
            f"That is one of your last {pw_policy()['history']} passwords \u2014 "
            f"choose a different one.", csrf=tok), tok, 400)
    _upsert_user(user["username"], new1, user["role"], must_change=False)
    audit("password.changed", actor=user["username"], subject=user["username"],
          ip=_client_ip(request), detail="all other sessions ended")
    # Belt to the sign-in braces: login_post already clears the bootstrap password
    # file, and reaching here requires a session, so this is defence in depth
    # rather than a live gap. It is here because the two components disagreed —
    # Connect cleared on CHANGE and not on sign-in, this cleared on sign-in and
    # not on change — and a first password readable on disk after it has stopped
    # being the password is the same mistake as logging it. Both now do both.
    _clear_initial_password()
    # A password change must revoke a stolen/older cookie: drop EVERY session for
    # this user (including this browser's), then mint a fresh one and set it on the
    # response so the acting browser stays signed in while all others are killed.
    _drop_user_sessions(user["username"])
    new_token = _new_session(user["username"], user["role"])
    # must_change is now cleared, so send them INTO the platform (the portal
    # launcher) rather than leaving them staring at the change-password form — this
    # is the "you're in" moment right after the forced first-login change. 303 so
    # the browser re-issues it as a GET.
    resp: Response = RedirectResponse("/", status_code=303)
    _set_session_cookie(resp, new_token)
    return resp


# ---- superuser: manage accounts + reset anyone's password ------------------
def _admin_page(sess: sqlite3.Row, msg: str = "", kind: str = "ok", csrf: str = "") -> str:
    with _db() as c:
        rows = c.execute("SELECT username, role, must_change FROM users ORDER BY username").fetchall()
    hidden = _hidden_csrf(csrf)
    accts = ""
    for r in rows:
        opts = "".join(
            f"<option value='{ro}'{' selected' if ro == r['role'] else ''}>{ro}</option>"
            for ro in ROLES
        )
        user = escape(r["username"])
        is_self = r["username"] == sess["username"]
        # Beside the name, not under it: a badge is a property of the account, and
        # on its own line it pushed the row's controls off the name's flashback for
        # the sake of two words. "this is you" is also the only explanation this
        # row has for its missing Delete, which is a rule rather than an accident.
        tags = ""
        if is_self:
            tags += "<span class=tag>this is you</span>"
        if r["must_change"]:
            tags += "<span class='tag warn'>must change password</span>"
        accts += (
            f"<div class=acct>"
            f"<div class=acct-name>{user}{tags}</div>"
            + f"<form class=acct-role method=post action='/admin/users/{user}/role'>"
            f"{hidden}<select name=role aria-label='Role for {user}'>{opts}</select>"
            # Enabled in the markup and disabled by the script below, so the page
            # still works with no JavaScript at all.
            f"<button class='btn ghost sm js-setrole' type=submit "
            f"data-was='{escape(r['role'])}'>Set</button></form>"
            f"<div class=acct-act>"
            f"<form method=post action='/admin/users/{user}/reset'>"
            f"{hidden}<button class='btn ghost sm' type=submit>Reset password</button></form>"
            + ("" if is_self else
               f"<form method=post action='/admin/users/{user}/delete' class=js-del "
               f"data-user='{user}'>"
               # Ghost, not danger-red. Red on every row of a seven-account list is
               # a wall of alarm over the ordinary act of removing a user, and it
               # leaves nothing louder for the confirm. The confirm is where the
               # weight belongs — and there was none at all before, so one misclick
               # removed an account outright.
               f"{hidden}<button class='btn ghost sm' type=submit>Delete</button></form>")
            + "</div></div>"
        )
    role_opts = "".join(f"<option value='{ro}'>{ro}</option>" for ro in ROLES)
    n = len(rows)
    body = (
        "<a class=back href='/'>&larr; Portal</a>"
        f"<div class=top><h1>Administration · Accounts</h1><span class=pill>{escape(sess['username'])} · superuser</span></div>"
        + _admin_nav("accounts")
        # "all three apps" was written when there were three. It also carries
        # the note the Apps page used to open with: accounts are not per app,
        # and this is the page that says so, to someone already looking for
        # accounts rather than to everyone visiting Apps.
        + "<p class=sub>One credential signs a user into every app, and the "
        "role set here is the role every app enforces. Accounts and password "
        "resets are only here &mdash; no app keeps its own.</p>"
        f"{_msg(msg, kind)}"
        f"<h2 class=sect>{n} account{'' if n == 1 else 's'}</h2>"
        f"<div class=accts>{accts}</div>"
        "<h2 class=sect>Add a user</h2>"
        "<form method=post action='/admin/users' autocomplete=off>"
        f"{hidden}"
        "<div class=row><div><label for=nu>Username</label>"
        # autocomplete: without it the browser treats this as a sign-in form and
        # fills it with the SIGNED-IN admin's own saved credentials — one stray
        # submit away from a second superuser holding your password. new-password
        # is the token that actually stops it; off on the username is advisory.
        "<input id=nu name=username required autocomplete=off spellcheck=false></div>"
        f"<div><label for=nr>Role</label><select id=nr name=role>{role_opts}</select></div></div>"
        "<label for=np>Temporary password</label>"
        "<input id=np type=password name=password required autocomplete=new-password>"
        "<div class=formact><span class=hint>They are asked to change it at first sign-in.</span>"
        "<button class=btn type=submit>Create user</button></div></form>"
    )
    return _page("Accounts · SLOP", body + _PILL_POLL + _SETROLE_JS, xl=True)


def _require_super(request: Request):
    sess = _current(request)
    if not sess:
        return None, RedirectResponse("/login?" + urlencode({"next": "/admin"}), status_code=302)
    if sess["role"] != "superuser":
        return None, HTMLResponse(_page("Forbidden", "<h1>Forbidden</h1>"
                                        "<p class=sub>Superuser access required. "
                                        "<a href='/account'>Your account →</a></p>"), status_code=403)
    return sess, None


def _admin_guard(request: Request, sess: sqlite3.Row, csrf: str, tok: str):
    """Shared origin + CSRF check for admin mutations. Returns an error response
    to send, or None when the request may proceed."""
    if not _origin_ok(request):
        return _csrf_html(_admin_page(sess, "Request blocked (bad origin).", "err", csrf=tok), tok, 403)
    if not _csrf_ok(request, csrf):
        return _csrf_html(_admin_page(sess, "Request blocked (bad or missing token).", "err", csrf=tok), tok, 403)
    return None


@app.get("/admin", response_class=HTMLResponse)
def admin_get(request: Request):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    return _csrf_html(_admin_page(sess, csrf=tok), tok)


@app.post("/admin/users")
def admin_add(request: Request, username: str = Form(...), role: str = Form(...),
              password: str = Form(...), csrf: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    blocked = _admin_guard(request, sess, csrf, tok)
    if blocked:
        return blocked
    username = username.strip()
    if not username or role not in ROLES:
        return _csrf_html(_admin_page(sess, "Username and a valid role are required.", "err", csrf=tok), tok, 400)
    if not _USERNAME_RE.match(username):
        return _csrf_html(_admin_page(
            sess, "Username must be 1–64 chars: letters, digits, dot, dash or underscore.",
            "err", csrf=tok), tok, 400)
    # The policy applies to a TEMPORARY password as much as a permanent one: it
    # is a working credential for the whole platform until the person changes it,
    # and "it is only temporary" is how a weak one ends up in a chat message.
    problems = security.password_problems(password, pw_policy(), username)
    if problems:
        return _csrf_html(_admin_page(
            sess, "Temporary password: " + " ".join(problems), "err", csrf=tok), tok, 400)
    if _get_user(username):
        return _csrf_html(_admin_page(sess, f"User '{username}' already exists.", "err", csrf=tok), tok, 409)
    _upsert_user(username, password, role, must_change=True)
    audit("user.created", actor=sess["username"], subject=username,
          ip=_client_ip(request), detail=f"role {role}")
    return _csrf_html(_admin_page(sess, f"Created '{username}'.", "ok", csrf=tok), tok)


@app.post("/admin/users/{username}/reset")
def admin_reset(request: Request, username: str, csrf: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    blocked = _admin_guard(request, sess, csrf, tok)
    if blocked:
        return blocked
    u = _get_user(username)
    if not u:
        return _csrf_html(_admin_page(sess, "No such user.", "err", csrf=tok), tok, 404)
    temp = secrets.token_urlsafe(12)
    _upsert_user(username, temp, u["role"], must_change=True)
    # Unconditional, not only for the bootstrap account: the file exists to let the
    # FIRST person in, and an administrator resetting somebody's password means
    # somebody already is in. Keeping it past that point serves nobody.
    _clear_initial_password()
    _drop_user_sessions(username)  # force re-login with the new password
    # A reset is also the way back in for somebody who locked themselves out, so
    # it lifts the lock: leaving it in place would hand them a working password
    # the account still refuses.
    _unlock_account(username, by=sess["username"], reason="password reset")
    audit("password.reset", actor=sess["username"], subject=username,
          ip=_client_ip(request), detail="temporary password issued; all sessions ended")
    return _csrf_html(
        _admin_page(sess, f"Temporary password for '{username}': {temp}  (they must change it at next login)", "ok", csrf=tok), tok
    )


@app.post("/admin/users/{username}/role")
def admin_role(request: Request, username: str, role: str = Form(...), csrf: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    blocked = _admin_guard(request, sess, csrf, tok)
    if blocked:
        return blocked
    u = _get_user(username)
    if not u or role not in ROLES:
        return _csrf_html(_admin_page(sess, "No such user, or invalid role.", "err", csrf=tok), tok, 400)
    # Update only the role in place — never touch the stored password hash. The
    # "don't demote the last superuser" guard lives INSIDE the UPDATE (the count
    # sub-select is evaluated under the same write lock as the write), so two
    # superusers demoting each other at once can't both slip past a separate
    # count-then-update and leave zero superusers (TOCTOU). rowcount==0 means the
    # guard blocked the demotion.
    with _db() as c:
        cur = c.execute(
            """UPDATE users SET role=?, updated_at=? WHERE username=? AND (
                   ?='superuser' OR role<>'superuser'
                   OR (SELECT COUNT(*) FROM users WHERE role='superuser')>1)""",
            (role, int(time.time()), username, role),
        )
        changed = cur.rowcount
    if not changed:
        return _csrf_html(_admin_page(sess, "Can't demote the only superuser.", "err", csrf=tok), tok, 400)
    _drop_user_sessions(username)  # role change takes effect immediately
    audit("user.role_changed", actor=sess["username"], subject=username,
          ip=_client_ip(request), detail=f"{u['role']} \u2192 {role}")
    return _csrf_html(_admin_page(sess, f"Set {username}'s role to {role}.", "ok", csrf=tok), tok)


@app.post("/admin/users/{username}/delete")
def admin_delete(request: Request, username: str, csrf: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    blocked = _admin_guard(request, sess, csrf, tok)
    if blocked:
        return blocked
    if username == sess["username"]:
        return _csrf_html(_admin_page(sess, "You can't delete your own account.", "err", csrf=tok), tok, 400)
    u = _get_user(username)
    if not u:
        return _csrf_html(_admin_page(sess, "No such user.", "err", csrf=tok), tok, 404)
    # As with role demotion, the last-superuser guard is evaluated INSIDE the
    # DELETE (count sub-select under the same write lock) so two concurrent
    # superuser deletes can't both pass a separate count check and empty the admin
    # set (TOCTOU). rowcount==0 means the guard held.
    with _db() as c:
        cur = c.execute(
            """DELETE FROM users WHERE username=? AND (
                   role<>'superuser'
                   OR (SELECT COUNT(*) FROM users WHERE role='superuser')>1)""",
            (username,),
        )
        deleted = cur.rowcount
    if not deleted:
        return _csrf_html(_admin_page(sess, "Can't delete the only superuser.", "err", csrf=tok), tok, 400)
    _drop_user_sessions(username)
    audit("user.deleted", actor=sess["username"], subject=username,
          ip=_client_ip(request), detail=f"role {u['role']}")
    return _csrf_html(_admin_page(sess, f"Deleted '{username}'.", "ok", csrf=tok), tok)


# ---------------------------------------------------------------------------
# Configuration console — a read-only reference of every SLOP parameter, with
# the running values (secrets never shown) and where each is set. SLOP is
# configured through environment variables applied on restart, so this is a
# status + reference view, not an editor; the account actions on /admin are the
# runtime-editable surface.
# ---------------------------------------------------------------------------
_BACKTICK = re.compile(r"`([^`]{1,120})`")


def _desc(text: str) -> str:
    """A parameter description: escaped, then `backticks` become <code>.

    Descriptions are plain text and are escaped, which is right — several of
    them contain literal placeholders like <app> and <host-ip> that MUST show
    as angle brackets. But one of them had been written with real markup in it,
    so the page rendered the characters `<span class=mono>` to the operator,
    inside the sentence, as text. Escaping was not the bug; having no safe way
    to say "this bit is a path" was. Backticks are that way.
    """
    return _BACKTICK.sub(r"<code>\1</code>", escape(text))


def _cfg_table(items) -> str:
    """items: list of (env_name, value_html, desc). value_html is pre-escaped/marked;
    desc is PLAIN TEXT and may use `backticks` for code."""
    trs = "".join(
        f"<tr><td><code>{escape(name)}</code></td><td class=mono>{value}</td>"
        f"<td class=sub style='margin:0'>{_desc(desc)}</td></tr>"
        for name, value, desc in items
    )
    return ("<table><tr><th>Parameter</th><th>Value</th><th>What it does</th></tr>"
            f"{trs}</table>")


def _secret_status(v: str) -> str:
    # Never render a secret; show only whether it is configured.
    return "<span class=pill>configured</span>" if v else "<span class=pill>not set</span>"


def _config_page(sess: sqlite3.Row) -> str:
    _admin_pw_set = bool(os.environ.get("SLOP_ADMIN_PASSWORD", "").strip())

    identity = _cfg_table([
        ("SLOP_ADMIN_USER", escape(os.environ.get("SLOP_ADMIN_USER", _DEFAULT_ADMIN_USER)
                                    or _DEFAULT_ADMIN_USER),
         "Username of the first-run bootstrap superuser."),
        ("SLOP_ADMIN_PASSWORD",
         "<span class=pill>set</span>" if _admin_pw_set
         else "<span class=pill>shipped default</span>",
         "Bootstrap admin password. Empty = the documented default "
         f"`{_DEFAULT_ADMIN_PASSWORD}`, which is public and should be changed. "
         "Set it to `random` to have one generated into "
         "`$SLOP_DATA_DIR/initial-password` (mode 0600, never the log, deleted "
         "at first sign-in) — the right choice for anything exposed."),
        ("SLOP_ADMIN_FORCE_CHANGE",
         "on" if os.environ.get("SLOP_ADMIN_FORCE_CHANGE", "0") == "1" else "off",
         "Force the bootstrap admin to change the password at first login. "
         "Always on for a generated password."),
        ("SLOP_MIN_PASSWORD_LEN", str(_MIN_PW),
         "Minimum length for a new or changed password."),
        ("SLOP_SESSION_TTL", f"{SESSION_TTL}s (≈{SESSION_TTL // 3600}h)",
         "How long a sign-in lasts before re-login is required."),
    ])

    logins = _cfg_table([
        ("SLOP_LOGIN_MAX_ATTEMPTS", str(_LOGIN_MAX),
         "Failed sign-ins allowed per source within the window before throttling."),
        ("SLOP_LOGIN_WINDOW_S", f"{_LOGIN_WINDOW}s",
         "Rolling window the failed-login count is measured over."),
        ("SLOP_LOGIN_MAX_KEYS", str(_LOGIN_ATTEMPTS_MAX_KEYS),
         "Cap on tracked source keys for the throttle (memory bound against a spray)."),
        ("SLOP_ALLOW_INSECURE_COOKIE", "on (HTTP allowed)" if _ALLOW_INSECURE else "off (HTTPS only)",
         "Allow the session cookie over plain HTTP. Keep off in production."),
    ])

    sso = _cfg_table([
        ("SYSIBLE_SSO_SHARED_SECRET", _secret_status(os.environ.get("SYSIBLE_SSO_SHARED_SECRET", "")),
         "The gateway stamps this on proxied requests so each app can prove a request came "
         "through the gateway before trusting the asserted identity. Must be IDENTICAL here "
         "and in every app's SYSIBLE_SSO_SHARED_SECRET."),
    ])

    store = _cfg_table([
        ("SLOP_DATA_DIR", escape(DATA_DIR), "Directory holding the IdP data volume."),
        ("SLOP_DB_PATH", escape(DB_PATH), "Path to the SQLite user + session store."),
        ("PORT", escape(os.environ.get("PORT", "8080")), "Port the IdP listens on inside its container."),
    ])

    # Gateway-side values live on the Caddy container, not this IdP process, so show the
    # documented defaults (from .env.example) rather than a value this process can't read.
    upstreams = _cfg_table([
        ("SLOP_CONTROLLER_UPSTREAM", "host.docker.internal:8800", "Where the Controller listens (host:port)."),
        ("SLOP_SLEP_UPSTREAM", "host.docker.internal:8810", "Where the Engineering Platform (SLEP) listens."),
        ("SLOP_CONNECT_UPSTREAM", "host.docker.internal:8700", "Where Connect listens."),
        ("SLOP_IDP_UPSTREAM", "idp:8080", "Where the gateway finds this IdP."),
    ])

    # One identity, three apps: how the SLOP-asserted role maps into each app's own
    # role model (SLOP is the identity authority; each app trusts + maps it).
    role_map = (
        "<table><tr><th>SLOP role</th><th>Controller</th><th>Engineering Platform</th><th>Connect</th></tr>"
        "<tr><td>superuser</td><td>superuser</td><td>superuser</td><td>full user</td></tr>"
        "<tr><td>operator</td><td>sysadmin</td><td>operator</td><td>full user</td></tr>"
        "<tr><td>auditor</td><td>auditor</td><td>viewer</td><td>&mdash;</td></tr>"
        "</table>"
    )

    # The Controller owns the deep RBAC + security parameters (they're managed live
    # there, with its own audit trail). Surface them here as one-click deep links —
    # SSO carries the operator's identity, so each opens the exact settings tab with
    # no second login.
    def _clink(tab, label, desc):
        # Points at the HOSTED panel, not the app in a new tab.
        href = f"/admin/apps?app=controller&amp;tab={tab}"
        return (f"<tr><td><a href='{href}'>{escape(label)} &rarr;</a></td>"
                f"<td class=sub style='margin:0'>{escape(desc)}</td></tr>")

    # Superseded by /admin/apps, which HOSTS these panels instead of linking out.
    # Kept as a compact index so the Configuration page still documents what each
    # one manages.
    controller_rbac = (
        "<table><tr><th>Controller setting</th><th>What it manages</th></tr>"
        + _clink("admins", "Administrators (RBAC)",
                 "Controller admin accounts, roles (superuser / sysadmin / auditor), and per-account 'sudo on Connect'.")
        + _clink("policy", "Password Policy",
                 "Minimum length and required character classes for Controller passwords.")
        + _clink("enrollacl", "Enrollment Access",
                 "Which source networks may enroll agents, the enrollment pause kill-switch, and rate limits.")
        + _clink("tls", "TLS / Certificates",
                 "The Controller's HTTPS certificate and the hostnames it's valid for.")
        + _clink("controller", "Controller address",
                 "The routable address / hostnames agents and SLEP connect to (host:9000).")
        + _clink("audit", "Audit log",
                 "The record of privileged Controller actions.")
        + "</table>"
    )

    # App-side flags each app reads from its OWN .env; listed here as the SSO reference.
    apps = _cfg_table([
        ("SYSIBLE_WEBGUI_TRUST_SSO", "1 in SLOP", "Controller: trust the gateway-asserted identity."),
        ("SLEP_TRUST_GATEWAY_AUTH", "1 in SLOP", "SLEP: trust the gateway-asserted identity."),
        ("SYSIBLE_CONNECT_TRUST_GATEWAY_AUTH", "1 in SLOP", "Connect: trust the gateway-asserted identity."),
        ("SYSIBLE_CONNECT_CONTROLLER_URL", "https://&lt;host-ip&gt;:9000",
         "Connect auto-attaches to the local Controller at this URL over SSO (no manual login)."),
    ])

    body = (
        "<a class=back href='/'>&larr; Portal</a>"
        f"<div class=top><h1>Administration · Configuration</h1>"
        f"<span class=pill>{escape(sess['username'])} · superuser</span></div>"
        + _admin_nav("settings")
        + "<p class=sub>SLOP is configured through environment variables in <code>.env</code> "
        "(the gateway host, and each app), applied when the stack is restarted "
        "(<code>sysiblectl &lt;app&gt; up</code>). This page shows the running values and "
        "documents every parameter &mdash; stored passwords and the shared secret are never "
        "displayed (only whether each is set; a one-time temp password from a reset is shown "
        "once, on the reset screen). "
        "Manage users and password resets under <a href='/admin'>Accounts</a>.</p>"
    )

    # The sections, ONCE. The jump index below and the fieldsets are rendered
    # from this one list, so an index entry can never point at a section that
    # moved or was renamed — and a new section gets its index entry for free.
    role_note = ("<p class=sub style='margin:.2rem 0 .6rem'>SLOP is the identity "
                 "authority; each app trusts the gateway-asserted role and maps it "
                 "to its own.</p>")
    rbac_note = ("<p class=sub style='margin:.2rem 0 .6rem'>These are managed live in "
                 "the Controller (with its own audit trail). Each link opens the exact "
                 "settings tab &mdash; signed in by SSO, no second login.</p>")
    up_note = ("<p class=sub style='margin:.2rem 0 .6rem'>Defaults shown &mdash; "
               "override in the gateway's <code>.env</code> if an app runs "
               "elsewhere.</p>")
    sections = (
        ("identity", "Identity &amp; passwords", identity),
        ("logins", "Login throttle &amp; sessions", logins),
        ("sso", "Single sign-on (trust boundary)", sso),
        ("roles", "Role mapping (one identity, every app)", role_note + role_map),
        ("rbac", "Controller RBAC &amp; security parameters", rbac_note + controller_rbac),
        ("upstreams", "App upstreams (set on the gateway)", up_note + upstreams),
        ("perapp", "Per-app SSO (set in each app's .env)", apps),
        ("store", "Data store", store),
    )
    # Eight tables, roughly three thousand pixels of them, and no way to reach
    # any one of them except scrolling past the others. The index is what makes
    # the page a reference instead of a document.
    index = ("<nav class=cfgindex aria-label='Configuration sections'>"
             "<span class=cfgindex-h>Jump to</span>"
             + "".join(f"<a href='#cfg-{sid}'>{legend}</a>"
                       for sid, legend, _html in sections)
             + "</nav>")
    body += index + "".join(
        f"<fieldset id='cfg-{sid}'><legend>{legend}</legend>{html}</fieldset>"
        for sid, legend, html in sections)

    return _page("Configuration · SLOP", body + _PILL_POLL, xl=True)


# ---------------------------------------------------------------------------
# Administration → Apps: each app's administration, HOSTED HERE
# ---------------------------------------------------------------------------
# Administration used to LINK OUT to each app's settings in a new tab, which is
# not consolidation — it is a bookmark. These pages host the real thing: SLOP is
# one origin, so the app's own settings UI is embedded in-page (frame-ancestors
# 'self'). You stay in Administration, and there is no second copy of eight
# panels to drift out of step with the app that owns them.
#
# Accounts are the exception: they are NOT hosted, they are GONE from the apps.
# SLOP is the identity authority, so "Administrators" and "My Account" would be a
# second account store — which is the very thing single sign-on removes.
# EVERY product the portal offers, in the portal's order. It carried three --
# Controller, SLEP, Connect -- while the portal showed six, so Baseline,
# Flashback and the Visualizer had no administration here at all and the one
# page called "each app's own administration" was quietly about half of them.
#
# (key, label, where its administration lives, its sections)
#
# A product with no sections embeds whole, which is honest: its console has no
# separate administration to deep-link to. A product WITH sections must be able
# to be addressed by URL -- which is why SLEP's rail became ?view= links before
# this list could name its sections.
_APP_ADMIN = {
    "controller": ("Sysible Controller", "/controller/?view=settings&tab={tab}", [
        ("controller", "Controller", "Software updates, address and port, restart."),
        ("policy", "Password policy", "Length and character classes."),
        ("enrollacl", "Enrollment access", "Which networks may enroll agents; the kill-switch."),
        ("tls", "TLS / certificates", "The console's certificate."),
        ("license", "License", "Edition and license key."),
        ("audit", "Audit log", "Privileged Controller actions."),
    ]),
    "slep": ("Sysible Linux Engineering Platform", "/slep/?view={tab}", [
        # NO "Organizations" TAB. Administration owns organizations now -- the
        # IdP holds them, /auth/verify answers which ones a user is in, and the
        # gateway stamps it; SLEP reads that and keeps its own orgs/teams only
        # as a fallback for a standalone install. So this tab opened a panel
        # whose own first paragraph says "Who is in which organization is set in
        # Sysible Administration, not here" -- a tab, inside Administration,
        # pointing at Administration. Administration · Access is the one place.
        ("users", "Users", "Membership and roles within this platform."),
        ("credentials", "Credentials", "Stored secrets used by runs."),
        ("jumphosts", "Jump Hosts", "Bastions runs reach hosts through."),
        ("controllers", "Controllers", "The Controllers this platform drives."),
        ("activity", "Activity", "What has been done here."),
    ]),
    "connect": ("Sysible Connect", "/connect/", []),
    "baseline": ("Sysible Baseline", "/baseline/", []),
    "flashback": ("Sysible Flashback", "/flashback/", []),
    "visualizer": ("Sysible Visualizer", "/visualizer/", []),
}


# When an app is down, or behind a gateway route that answers 404, the frame
# renders whatever came back. That was a 700px black panel containing the two
# words {"detail":"Not Found"} and a "Pretty-print" checkbox — the browser's own
# JSON viewer, shown to an operator as if it were a console.
#
# SLOP is ONE origin, so this frame is same-origin and its document can be read.
# A real admin console is hundreds of elements; a failure is a handful and a
# line of text. That is the test — not the status code, which the frame does not
# expose.
# WHY IT WATCHES RATHER THAN JUDGES ONCE. Both embedded consoles are single-page
# apps. Their first paint is a placeholder — SLEP renders "Loading…", the
# Controller a bare spinner — and the real tree appears only once /me resolves.
# The iframe's `load` event fires when the HTML and the bundle have loaded, which
# is BEFORE that. Judging on `load` therefore reported a perfectly healthy SLEP
# as "did not load its administration. It returned: Loading…", hid the frame,
# and never looked again — the SPA does not reload, so it could not self-correct.
#
# The measure below is right; the timing was wrong. So the document is watched
# (MutationObserver, with an interval as the backstop) and failure is declared
# only if it still looks empty at the deadline. A genuinely dead app costs the
# operator those few seconds; a live one is never slandered.
_APPFRAME_JS = r"""
(function(){
  var f=document.getElementById('appframe'), box=document.getElementById('framefail');
  if(!f||!box)return;
  // 4s: the bundle is already loaded when `load` fires, so all that is left is
  // the console's own /me round trip on the same host. Long enough that no
  // healthy app is slandered, short enough that a dead one is reported while
  // the operator is still looking — and inside the 5s that
  // tests/test_admin_navigation.py waits for the failure box.
  var DEADLINE_MS=4000, POLL_MS=250, watcher=null;
  function describe(d){
    var t=((d.body&&d.body.textContent)||'').trim();
    var n=d.body?d.body.querySelectorAll('*').length:0;
    // A console has structure. Few elements AND little text is a failure page,
    // a bare JSON body, or nothing at all.
    if(n>12||t.length>600) return null;
    if(!t) return 'It returned an empty page.';
    return 'It returned: ' + (t.length>200 ? t.slice(0,200)+'\u2026' : t);
  }
  function stop(){
    if(!watcher)return;
    if(watcher.timer)clearInterval(watcher.timer);
    if(watcher.obs)watcher.obs.disconnect();
    watcher=null;
  }
  f.addEventListener('load', function(){
    // A navigation inside the frame fires this again; the previous watcher must
    // not keep polling a document it no longer describes.
    stop();
    var started=Date.now(), w={timer:null, obs:null};
    watcher=w;
    function look(){
      if(watcher!==w)return;
      var d;
      try{ d=f.contentDocument; }catch(e){ stop(); return; }
      // No document at all means cross-origin, which this is not supposed to be
      // \u2014 leave the frame alone rather than guess.
      if(!d){ stop(); return; }
      var why=describe(d);
      if(!why){ stop(); f.hidden=false; box.hidden=true; return; }
      if(Date.now()-started>=DEADLINE_MS){
        stop();
        f.hidden=true; box.hidden=false;
        document.getElementById('framewhy').textContent=why;
      }
    }
    try{
      var d0=f.contentDocument;
      if(d0&&d0.body&&window.MutationObserver){
        w.obs=new MutationObserver(look);
        w.obs.observe(d0.body,{childList:true,subtree:true,characterData:true});
      }
    }catch(e){}
    w.timer=setInterval(look, POLL_MS);
    look();
  });
})();
"""


def _apps_page(sess: sqlite3.Row, app_key: str, tab: str) -> str:
    if app_key not in _APP_ADMIN:
        app_key = "controller"
    label, base, tabs = _APP_ADMIN[app_key]
    if tabs and tab not in {t for t, _, _ in tabs}:
        tab = tabs[0][0]
    if not tabs:
        tab = ""

    # The IdP styles .chip, not .btn — a .btn here rendered as a bare blue link
    # and the tab strip read as unfinished.
    prod = "".join(
        f"<a class='chip prod{' on' if k == app_key else ''}' "
        f"href='/admin/apps?app={k}'>{escape(_APP_ADMIN[k][0])}</a>"
        for k in _APP_ADMIN)

    if tabs:
        sub = "<div class=subtabs>" + "".join(
            f"<a class='chip{' on' if t == tab else ''}' "
            f"href='/admin/apps?app={escape(app_key)}&amp;tab={escape(t)}' "
            f"title='{escape(desc)}'>{escape(lbl)}</a>"
            for t, lbl, desc in tabs) + "</div>"
        # The app says where its section lives, with {tab} where its own query
        # parameter goes. Appending "&tab=" here was right for the Controller
        # and quietly wrong for everything that spells it differently: SLEP
        # reads ?view=, so every one of its section chips would have opened
        # the same page.
        src = base.format(tab=tab)
    else:
        sub = ""
        src = base

    body = (
        "<a class=back href='/'>&larr; Portal</a>"
        f"<div class=top><h1>Administration · Apps</h1>"
        f"<span class=pill>{escape(sess['username'])} · superuser</span></div>"
        + _admin_nav("apps")
        # ONE line, not two paragraphs. The page opened with an explanation of
        # what it is and a second one about where accounts are NOT -- both true,
        # both above the content, every visit. The "signed in once" promise is
        # what the page demonstrates by working; the accounts note belongs
        # beside Accounts, where someone looking for accounts already is.
        + f"<div class=prodtabs>{prod}</div>"
        f"{sub}"
        # The hint used to sit AFTER the iframe while saying "the panel below".
        f"<p class=sub>{escape(label)}&rsquo;s own administration, embedded. "
        f"<a href='{escape(src)}' target=_blank rel=noopener>Open on its own &rarr;</a></p>"
        # No data-label/data-src: nothing ever read them. _APPFRAME_JS works off
        # the element id and its own fetch, so the attributes were two more
        # copies of the label and the url to keep in step for no reader.
        f"<iframe class=appframe id=appframe src='{escape(src)}' "
        f"title='{escape(label)} administration'></iframe>"
        # Shown in place of the frame when the app answers with something that is
        # not its console. See _APPFRAME_JS.
        f"<div class=framefail id=framefail hidden>"
        f"<b>{escape(label)} did not load its administration.</b>"
        f"<p class=sub id=framewhy></p>"
        f"<p class=sub>The app may still be starting. "
        f"<a href='{escape(src)}' target=_blank rel=noopener>Open {escape(label)} "
        f"directly &rarr;</a> &middot; "
        f"<a href='/admin/updates'>check whether it is running</a></p>"
        f"</div>"
    )
    # Apps had no _PILL_POLL, so the Software & services tab showed no count
    # while you were on it — the badge appeared on two of the four admin pages
    # and nobody could see the rule.
    return _page("Apps · SLOP",
                 body + _PILL_POLL + f"<script>{_APPFRAME_JS}</script>", xl=True)


def _require_platform_admin(request: Request):
    """Administering SLOP is its own privilege, deliberately separate from being an
    administrator of every app. Today every superuser is one (migrate_rbac says so),
    but the two are now distinct columns rather than one word, so a platform
    administrator can exist who administers nobody's apps and an app administrator
    can exist who cannot grant themselves more."""
    sess = _current(request)
    if not sess:
        return None, RedirectResponse("/login?" + urlencode({"next": "/admin/access"}),
                                      status_code=302)
    u = _get_user(sess["username"])
    if not u or not (u["platform_admin"] or u["role"] == "superuser"):
        return None, HTMLResponse(_page("Forbidden", "<h1>Forbidden</h1>"
                                        "<p class=sub>Platform administrator access required. "
                                        "<a href='/account'>Your account &rarr;</a></p>"),
                                  status_code=403)
    return sess, None


def _app_label(key: str) -> str:
    return _APP_ADMIN.get(key, (key.title(),))[0]


def _access_page(sess: sqlite3.Row, msg: str = "", kind: str = "ok", csrf: str = "") -> str:
    hidden = _hidden_csrf(csrf)
    enforced = rbac_enforced()
    orgs = list_orgs()
    groups = list_groups()
    grants = list_grants()
    with _db() as c:
        users = [r["username"] for r in
                 c.execute("SELECT username FROM users ORDER BY username").fetchall()]

    def opts(values, selected=None, labels=None):
        out = []
        for v in values:
            lab = (labels or {}).get(v, v)
            sel = " selected" if v == selected else ""
            out.append(f"<option value='{escape(str(v))}'{sel}>{escape(str(lab))}</option>")
        return "".join(out)

    # ---- the switch, and what flipping it would cost ----------------------
    report = access_report()
    losing = [r for r in report if r["loses"]]
    if enforced:
        state = ("<p class=sub><b>Per-app grants are in force.</b> An account reaches an app "
                 "only where it has been granted a role.</p>")
        button = (f"<form method=post action='/admin/access/enforce'>{hidden}"
                  "<input type=hidden name=on value='0'>"
                  "<button type=submit>Stop enforcing</button></form>")
    else:
        state = ("<p class=sub><b>Not in force yet.</b> Every signed-in account still reaches "
                 "every app at its single global role, exactly as before. Grants below are "
                 "recorded and resolved, but nothing is refused until this is switched on.</p>")
        if losing:
            rows = "".join(
                "<tr><td>%s</td><td>%s</td><td>%s</td></tr>"
                % (escape(r["username"]), escape(ROLE_LABELS.get(r["role"], r["role"])),
                   escape(", ".join(_app_label(a) for a in r["loses"])))
                for r in losing)
            state += ("<p class=sub style='color:var(--err)'><b>Switching on would remove access "
                      f"for {len(losing)} account(s)</b> &mdash; named here rather than discovered "
                      "by them at a 403. Grant what they should keep first.</p>"
                      "<table class=rep><tr><th>Account</th><th>Role today</th>"
                      "<th>Would lose</th></tr>" + rows + "</table>")
        else:
            state += ("<p class=sub style='color:var(--ok)'>Every account already holds a grant "
                      "for every app it can reach today, so switching on removes nothing.</p>")
        button = (f"<form method=post action='/admin/access/enforce'>{hidden}"
                  "<input type=hidden name=on value='1'>"
                  "<button type=submit class=danger>Switch on per-app grants</button></form>")

    # ---- grants ----------------------------------------------------------
    grows = ""
    for g in grants:
        # What the scope actually DOES, per row. A blanket "not enforced" was
        # right when no app read the organization dimension; SLEP does now, so
        # the same label on a SLEP grant would be telling an administrator their
        # working grant is inert. The app is on the row, so say which case it is.
        if not g["org_name"]:
            where = "<i>every organization</i>"
        elif g["app"] in _ORG_AWARE_APPS:
            where = escape(g["org_name"])
        elif g["app"] == ANY_APP:
            where = (escape(g["org_name"])
                     + " <span class=pill>in %s only</span>"
                     % escape(", ".join(sorted(_app_label(a) for a in _ORG_AWARE_APPS))))
        else:
            where = escape(g["org_name"]) + " <span class=pill>not enforced</span>"
        what = "<i>every app</i>" if g["app"] == ANY_APP else escape(_app_label(g["app"]))
        grows += ("<tr><td>%s <span class=pill>%s</span></td><td>%s</td><td>%s</td>"
                  "<td>%s</td><td><form method=post action='/admin/access/grants/%d/revoke'>"
                  "%s<button type=submit class=danger>Revoke</button></form></td></tr>"
                  % (escape(g["subject"]), escape(g["subject_kind"]), what, where,
                     escape(ROLE_LABELS.get(g["role"], g["role"])), g["id"], hidden))
    if not grows:
        grows = "<tr><td colspan=5 class=sub>No grants yet.</td></tr>"

    subj_opts = ("<optgroup label='Users'>" + opts(users) + "</optgroup>"
                 + ("<optgroup label='Groups'>"
                    + opts(["group:" + g["name"] for g in groups],
                           labels={"group:" + g["name"]: g["name"] for g in groups})
                    + "</optgroup>" if groups else ""))
    org_opts = "<option value=''>every organization</option>" + opts(
        [str(o["id"]) for o in orgs], labels={str(o["id"]): o["name"] for o in orgs})
    # Checkboxes, not a <select>. "Admin of the Controller and SLEP but not of
    # Flashback" was a THREE-trip job through a one-at-a-time picker, and the
    # storage model never needed that: `grants` has always been one row per app,
    # so one submit can write several. A <select multiple> would also do it, but
    # it hides half its options behind a scroll and needs ctrl-click to mean what
    # it looks like; with six apps, six boxes fit and read at a glance.
    #
    # The field is still named `app`, so an older client posting a single value
    # keeps working -- it arrives as a one-item list.
    app_boxes = "".join(
        "<label class=cb><input type=checkbox name=app value='%s'>%s</label>"
        % (escape(a), escape(_app_label(a))) for a in APPS)
    app_boxes = ("<label class=cb><input type=checkbox name=app value='%s'>"
                 "<i>every app</i></label>" % escape(ANY_APP)) + app_boxes

    grant_form = (
        f"<form method=post action='/admin/access/grants' class=gf>{hidden}"
        f"<label>Who<select name=subject required>{subj_opts}</select></label>"
        f"<label>Organization<select name=org_id>{org_opts}</select></label>"
        f"<fieldset class=apps><legend>Apps</legend>{app_boxes}"
        f"<p class=sub>Pick as many as the role should cover &mdash; one grant is "
        f"written per app. &ldquo;Every app&rdquo; already covers all of them, so "
        f"ticking it ignores the rest.</p></fieldset>"
        f"<p class=sub style='grid-column:1/-1;margin:.2rem 0 0'>A grant scoped to "
        f"one organization takes effect in apps that are told which organization a "
        f"request is about &mdash; SLEP is. Apps that are not still read the "
        f"account&rsquo;s org-wide grants only, so scoping a grant there narrows it "
        f"to nothing. Use &ldquo;every organization&rdquo; if you are unsure.</p>"
        f"<label>Role<select name=role>{opts(list(ROLES), labels=ROLE_LABELS)}</select></label>"
        "<button type=submit>Grant</button></form>")

    # ---- organizations ---------------------------------------------------
    orows = "".join(
        "<tr><td>%s</td><td><form method=post action='/admin/access/orgs/%d/delete'>%s"
        "<button type=submit class=danger>Delete</button></form></td></tr>"
        % (escape(o["name"]), o["id"], hidden) for o in orgs)
    if not orows:
        orows = ("<tr><td colspan=2 class=sub>No organizations yet. Until there is one, a grant "
                 "applies everywhere.</td></tr>")

    # ---- groups ----------------------------------------------------------
    rrows = ""
    for gr in groups:
        mem = group_members(gr["id"])
        chips = "".join(
            "<span class=pill>%s <form method=post style='display:inline' "
            "action='/admin/access/groups/%d/members/remove'>%s"
            "<input type=hidden name=username value='%s'>"
            "<button type=submit class=x title='Remove'>&times;</button></form></span>"
            % (escape(m), gr["id"], hidden, escape(m)) for m in mem)
        addable = [u for u in users if u not in mem]
        add = ("<form method=post action='/admin/access/groups/%d/members' style='display:inline'>"
               "%s<select name=username>%s</select><button type=submit>Add</button></form>"
               % (gr["id"], hidden, opts(addable))) if addable else "<span class=sub>everyone</span>"
        rrows += ("<tr><td>%s</td><td>%s %s</td>"
                  "<td><form method=post action='/admin/access/groups/%d/delete'>%s"
                  "<button type=submit class=danger>Delete</button></form></td></tr>"
                  % (escape(gr["name"]), chips or "<span class=sub>empty</span>", add,
                     gr["id"], hidden))
    if not rrows:
        rrows = "<tr><td colspan=3 class=sub>No groups yet.</td></tr>"

    banner = f"<p class='msg {escape(kind)}'>{escape(msg)}</p>" if msg else ""
    # xl, like every other /admin tab. Access had neither wide nor xl and TLS had
    # wide, so the strip -- ONE control -- was three different widths depending on
    # which tab you were on, and the same control appeared to move and resize as
    # you crossed the row. _page's own docstring already says every /admin tab
    # uses xl; these two were added later and did not.
    return _page("Administration · Access",
        "<div class=top><h1>Administration &middot; Access</h1>"
        f"<span class=pill>{escape(sess['username'])} &middot; platform admin</span></div>"
        + _admin_nav("access")
        + banner
        + "<section><h2>Per-app access</h2>" + state + button + "</section>"
        + "<section><h2>Grants</h2>"
          "<p class=sub>A role in one app, optionally in one organization. The most "
          "privileged grant that matches wins, whether it reached the account directly "
          "or through a group.</p>"
        + grant_form
        + "<table class=rep><tr><th>Who</th><th>App</th><th>Organization</th><th>Role</th>"
          "<th></th></tr>" + grows + "</table></section>"
        + "<section><h2>Organizations</h2>"
          "<p class=sub>Who the work belongs to. Owned here rather than inside one app, "
          "which is where it used to live.</p>"
          f"<form method=post action='/admin/access/orgs' class=gf>{hidden}"
          "<label>Name<input name=name required maxlength=64></label>"
          "<button type=submit>Add organization</button></form>"
        + "<table class=rep><tr><th>Organization</th><th></th></tr>" + orows + "</table></section>"
        + "<section><h2>Groups</h2>"
          "<p class=sub>Grant to a group and every member holds it. Removing someone from "
          "the group removes the access with them.</p>"
          f"<form method=post action='/admin/access/groups' class=gf>{hidden}"
          "<label>Name<input name=name required maxlength=64></label>"
          "<button type=submit>Add group</button></form>"
        + "<table class=rep><tr><th>Group</th><th>Members</th><th></th></tr>"
        + rrows + "</table></section>", xl=True)


def _access_guard(request: Request, csrf: str):
    """Shared: platform admin + origin + CSRF. Returns (sess, tok, error)."""
    sess, err = _require_platform_admin(request)
    if err:
        return None, "", err
    tok = _csrf_token(request)
    if not _origin_ok(request):
        return None, tok, _csrf_html(_access_page(sess, "Request blocked (bad origin).",
                                                  "err", csrf=tok), tok, 403)
    if not _csrf_ok(request, csrf):
        return None, tok, _csrf_html(_access_page(sess, "Request blocked (bad or missing token).",
                                                  "err", csrf=tok), tok, 403)
    return sess, tok, None


@app.get("/admin/access", response_class=HTMLResponse)
def admin_access_get(request: Request):
    sess, err = _require_platform_admin(request)
    if err:
        return err
    tok = _csrf_token(request)
    return _csrf_html(_access_page(sess, csrf=tok), tok)


@app.post("/admin/access/enforce")
def admin_access_enforce(request: Request, on: str = Form("0"), csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    want = on == "1"
    _set_setting("rbac_enforced", "1" if want else "0")
    if want:
        n = len([r for r in access_report() if r["loses"]])
        note = ("Per-app grants are now in force." if not n else
                f"Per-app grants are now in force. {n} account(s) lost access to at least "
                f"one app and will be told so by name when they try to open it.")
    else:
        note = "Per-app grants are no longer enforced; every account reaches every app again."
    return _csrf_html(_access_page(sess, note, "ok", csrf=tok), tok)


def _chosen_apps(posted: list[str]) -> list[str]:
    """The apps one submit should write a grant for.

    Three rules, and each is here rather than in the loop below because getting
    any of them wrong is silent:

      * NOTHING TICKED IS AN ERROR, never a default. The old single <select>
        defaulted to ANY_APP when the field was absent, which was harmless for a
        dropdown that always posts something. With checkboxes, absent is what a
        form posts when the administrator ticked nothing -- and silently reading
        that as "every app" would hand out the widest grant on the page to
        somebody who thought they had submitted an empty form.
      * "Every app" absorbs the rest. One submit carries one role, and a '*'
        grant already matches every app at that role, so the individual rows
        would be duplicates that only make the Access table harder to read.
      * Order is kept and duplicates dropped, so the confirmation lists the apps
        in the order they appear on the page rather than in posting order.
    """
    seen, out = set(), []
    for a in posted:
        a = a.strip()
        if a and a not in seen:
            seen.add(a)
            out.append(a)
    if not out:
        raise ValueError("pick at least one app, or tick 'every app'")
    if ANY_APP in out:
        return [ANY_APP]
    return [a for a in APPS if a in seen] + [a for a in out if a not in APPS]


def _and_list(items: list[str]) -> str:
    """'a', 'a and b', 'a, b and c' -- so the confirmation reads as a sentence."""
    if len(items) <= 1:
        return items[0] if items else ""
    return ", ".join(items[:-1]) + " and " + items[-1]


@app.post("/admin/access/grants")
def admin_access_grant(request: Request, subject: str = Form(...),
                       app: list[str] = Form(default=[]),
                       role: str = Form(...), org_id: str = Form(""), csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    kind, name = ("group", subject[6:]) if subject.startswith("group:") else ("user", subject)
    try:
        apps = _chosen_apps(app)
        # Validate EVERY app before writing ANY of them. set_grant opens its own
        # connection per call, so a bad name in the middle of the list would
        # otherwise leave the earlier ones written and report a failure -- the
        # administrator then cannot tell from the message which half happened.
        # The rest of set_grant's checks (subject exists, role known, org exists)
        # are identical for every app in the loop, so this is the only one that
        # can differ between iterations.
        for a in apps:
            if a != ANY_APP and a not in APPS:
                raise ValueError("unknown app: " + a)
        org = int(org_id) if org_id.strip() else None
        for a in apps:
            set_grant(kind, name, a, role, org)
    except (ValueError, TypeError) as e:
        return _csrf_html(_access_page(sess, str(e), "err", csrf=tok), tok, 400)
    where = _and_list(["every app" if a == ANY_APP else _app_label(a) for a in apps])
    audit("grant.set", actor=sess["username"], subject=name, ip=_client_ip(request),
          detail=f"{kind} {name}: {role} on {where}"
                 + (f" (org {org})" if org else ""))
    return _csrf_html(_access_page(
        sess, f"{name} is now {ROLE_LABELS.get(role, role)} on {where}.",
        "ok", csrf=tok), tok)


@app.post("/admin/access/grants/{grant_id}/revoke")
def admin_access_revoke(request: Request, grant_id: int, csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    # Read it before it is gone: "grant 14 revoked" is not a record of anything
    # an auditor can act on six months later.
    with _db() as c:
        g = c.execute("SELECT * FROM grants WHERE id=?", (grant_id,)).fetchone()
    revoke_grant(grant_id)
    audit("grant.revoked", actor=sess["username"],
          subject=(g["subject"] if g else ""), ip=_client_ip(request),
          detail=(f"{g['subject_kind']} {g['subject']}: {g['role']} on {g['app']}"
                  if g else f"grant {grant_id}"))
    return _csrf_html(_access_page(sess, "Grant revoked.", "ok", csrf=tok), tok)


@app.post("/admin/access/orgs")
def admin_access_org_add(request: Request, name: str = Form(...), csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    name = name.strip()
    if not _USERNAME_RE.match(name):
        return _csrf_html(_access_page(
            sess, "Organization name must be 1-64 chars: letters, digits, dot, dash or "
                  "underscore.", "err", csrf=tok), tok, 400)
    create_org(name)
    return _csrf_html(_access_page(sess, f"Added '{name}'.", "ok", csrf=tok), tok)


@app.post("/admin/access/orgs/{org_id}/delete")
def admin_access_org_del(request: Request, org_id: int, csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    delete_org(org_id)
    return _csrf_html(_access_page(
        sess, "Organization deleted, with the grants that named it.", "ok", csrf=tok), tok)


@app.post("/admin/access/groups")
def admin_access_group_add(request: Request, name: str = Form(...), csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    name = name.strip()
    if not _USERNAME_RE.match(name):
        return _csrf_html(_access_page(
            sess, "Group name must be 1-64 chars: letters, digits, dot, dash or underscore.",
            "err", csrf=tok), tok, 400)
    create_group(name)
    return _csrf_html(_access_page(sess, f"Added group '{name}'.", "ok", csrf=tok), tok)


@app.post("/admin/access/groups/{group_id}/delete")
def admin_access_group_del(request: Request, group_id: int, csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    delete_group(group_id)
    return _csrf_html(_access_page(
        sess, "Group deleted, with its grants.", "ok", csrf=tok), tok)


@app.post("/admin/access/groups/{group_id}/members")
def admin_access_group_add_member(request: Request, group_id: int,
                                  username: str = Form(...), csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    try:
        add_group_member(group_id, username.strip())
    except ValueError as e:
        return _csrf_html(_access_page(sess, str(e), "err", csrf=tok), tok, 400)
    return _csrf_html(_access_page(sess, f"Added {username}.", "ok", csrf=tok), tok)


@app.post("/admin/access/groups/{group_id}/members/remove")
def admin_access_group_del_member(request: Request, group_id: int,
                                  username: str = Form(...), csrf: str = Form("")):
    sess, tok, err = _access_guard(request, csrf)
    if err:
        return err
    remove_group_member(group_id, username.strip())
    return _csrf_html(_access_page(
        sess, f"Removed {username}, and the access the group gave them.", "ok", csrf=tok), tok)


@app.get("/admin/apps", response_class=HTMLResponse)
def admin_apps(request: Request, app: str = "controller", tab: str = ""):
    sess, err = _require_super(request)
    if err:
        return err
    return HTMLResponse(_apps_page(sess, app, tab))


# ---------------------------------------------------------------------------
# Administration → Software updates
# ---------------------------------------------------------------------------
# The IdP holds no Docker socket. It asks the updater sidecar what is behind and,
# on a superuser's click, to update ONE allowlisted product. Everything here is
# superuser-gated, and the apply route carries the same origin + CSRF guard as
# every other admin mutation.
_UPDATES_JS = r"""
(function(){
  var rows={}, polling=null;
  function el(t,c,x){var e=document.createElement(t);if(c)e.className=c;
    if(x!=null)e.textContent=x;return e;}
  // One line an operator can read at a glance: what state this product is in,
  // with the version detail and any blocker underneath rather than crammed in
  // beside it.
  function fmtRow(a){
    var td=document.getElementById('u-'+a.key); if(!td)return;
    var row=document.getElementById('p-'+a.key);
    td.innerHTML='';
    if(row)row.classList.remove('due');
    if(!a.installed){
      td.appendChild(st('unk','Not installed', 'on this host'));
      hide('b-'+a.key); hide('r-'+a.key); hide('m-'+a.key);
      // paintModules too. The updater reports a product's services even when it
      // is NOT installed here, deliberately \u2014 so the screen can say what
      // would come with it rather than silently omitting it. This branch used to
      // return before painting them, which left the server-rendered cards sitting
      // on "checking\u2026" for as long as the page stayed open: the one state
      // that is neither true nor ever going to change.
      paintServices(a); paintActions(a); paintModules(a);
      return;
    }
    // Built from the platform's own tree. Not "up to date" (there is no remote
    // of its own to be up to date WITH) and emphatically not "not installed" —
    // its containers are running, they are just services of the platform's
    // project. The row stays, with its name and its services on it, because an
    // operator who knows this platform has a Controller should not have to work
    // out that the row went away when the source moved.
    if(a.vendored){
      td.appendChild(st('ok','Built with the platform',
        'updating the Operations Platform updates this'));
      var vb=document.getElementById('b-'+a.key); if(vb) vb.hidden=true;
      paintServices(a); paintActions(a); paintModules(a);
      return;
    }
    if(a.checked===false){
      td.appendChild(st('unk',"Couldn't check", a.reason||''));
    } else if(a.available){
      td.appendChild(st('due','Update available',
        (a.current&&a.latest)?(a.current+' \u2192 '+a.latest):''));
      if(row)row.classList.add('due');
    } else {
      td.appendChild(st('ok','Up to date', a.current?('at '+a.current):''));
    }
    // A reason alongside "up to date" is a BLOCKER (a dirty checkout), not a
    // footnote — it is the thing standing between this row and being updatable.
    if(a.reason && a.checked!==false){
      var n=el('div','st-note warn', a.reason);
      td.appendChild(n);
    }
    var btn=document.getElementById('b-'+a.key);
    if(btn){ btn.hidden=!a.can_update; btn.disabled=!a.can_update; }
    paintServices(a);
    paintActions(a);
    paintModules(a);
  }
  function st(kind, label, detail){
    var w=el('div','st '+kind);
    var b=el('b',null,label); w.appendChild(b);
    if(detail)w.appendChild(el('span','st-note',detail));
    return w;
  }
  function hide(id){ var e=document.getElementById(id); if(e)e.hidden=true; }
  // What is actually RUNNING. "Up to date" said nothing about whether the thing
  // was up, which is how a stack could sit dead behind a green row.
  // The services summary, which is now the LABEL OF THE DISCLOSURE rather than
  // a line of prose in the row. It used to be both: three products got
  // "2 services: all running" in .prod-meta, and the fourth had that line
  // replaced outright by its card grid \u2014 so the one product with the most to
  // say was the only one that never said how many services it had, and the only
  // one whose row was taller than a line. One control, every row, count inside.
  function paintServices(a){
    var lbl=document.getElementById('sv-'+a.key);
    var note=document.getElementById('sn-'+a.key);
    if(note) note.innerHTML='';
    if(!lbl) return;
    lbl.innerHTML='';
    var svcs=a.services||[];
    var mods=a.modules||[];
    // A service the declared cards do not cover. A compose override on the host
    // can add one, and it has to be counted or the number in the control would
    // disagree with what is behind it \u2014 which is the specific sin this
    // control was introduced to stop.
    var covered={};
    mods.forEach(function(m){ covered[m.key]=1; });
    var extra=svcs.filter(function(s){ return !covered[s.service]; });
    // Cards plus uncovered, NOT `compose ps` length: a declared service with no
    // container is absent from compose ps and still has a card reading "No
    // container", so counting rows of ps output would say "Services (5)" above
    // six cards. The count is what the disclosure opens onto.
    var n = mods.length ? (mods.length + extra.length) : svcs.length;
    lbl.appendChild(el('span',null,'Services ('+n+')'));
    if(!a.installed || !svcs.length){
      // No count claim about a stack nothing has looked at. The disclosure still
      // renders \u2014 the cards behind it name what WOULD be installed, which is
      // the one thing this screen can honestly say about a product that is not.
      lbl.appendChild(el('span','sub', ' \u00b7 '+(a.installed
        ? 'no containers' : 'not installed')));
      return;
    }
    var bad=svcs.filter(function(s){return s.state!=='running';});
    // A declared service with NO container is absent from `compose ps`, so it
    // never reached this filter \u2014 and the rollup would read "2 not running"
    // over three cards an operator can see are wrong, one of them saying "No
    // container" in as many words. Missing entirely is not better than exited.
    var gone=mods.filter(function(m){ return !(m.services||[]).length; });
    var wrong=bad.length+gone.length;
    var roll=el('span',null, wrong ? (wrong+' not running') : 'all running');
    roll.style.color = wrong ? 'var(--amber)' : 'var(--ok)';
    roll.style.fontWeight='600';
    lbl.appendChild(el('span',null,' \u00b7 '));
    lbl.appendChild(roll);
    // Name only what has no card of its own. A card reading "Exited" directly
    // below a label reading "\u2014 baseline (exited)" is one sentence twice, and
    // the card is the better one: it also says what baseline IS. The rollup
    // above still COUNTS it, so nothing is hidden \u2014 it is said once, in the
    // place that says it best.
    var namable = mods.length ? bad.filter(function(s){ return !covered[s.service]; })
                             : bad;
    if(namable.length){
      lbl.appendChild(el('span','sub',' \u2014 '+namable.map(function(s){
        return s.service+' ('+(s.state||'?')+')';}).join(', ')));
    }
    // A service with no card. A compose override can add one this build has no
    // entry for, and THAT is the service worth naming: it is in the count above
    // and nowhere else, so without this line it would be a number with nothing
    // behind it. Said beside the control, not inside it, so it is readable while
    // the grid is still shut.
    if(note && mods.length && extra.length){
      note.appendChild(el('span',null,'\u00b7 no card for '+extra.map(function(s){
        return s.service+' ('+(s.state||'?')+')';}).join(', ')
        +' \u2014 added by a compose override on this host'));
    }
  }
  // Buttons come from the API's own allowlist, so a refused action can never be
  // offered — the rule and the button cannot disagree.
  // Buttons come from the API's own allowlist, so a refused action can never be
  // offered — the rule and the button cannot disagree. They live behind the row's
  // Manage toggle: four of them per product, always on screen, gave every row the
  // same weight as the one thing the page is for, and put Stop one stray click
  // away. Rare and interrupting is exactly what a disclosure is for.
  function paintActions(a){
    var box=document.getElementById('a-'+a.key);
    var tog=document.getElementById('m-'+a.key);
    if(!box)return;
    box.innerHTML='';
    var acts=(a.installed && (a.actions||[]).length) ? a.actions : [];
    var rst=document.getElementById('r-'+a.key);
    if(rst){
      rst.hidden = acts.indexOf('restart') < 0;
      rst.onclick = function(){ runAction(a.key, 'restart', rst); };
    }
    // Offered once. It is on the row now, so the fold holds what is left.
    acts = acts.filter(function(x){ return x !== 'restart'; });
    if(tog){
      tog.hidden = !acts.length;
      if(!acts.length){ box.hidden=true; tog.setAttribute('aria-expanded','false'); }
    }
    if(!acts.length) return;
    acts.forEach(function(act){
      var cls = (act==='stop') ? 'btn danger sm' : 'btn ghost sm';
      var b=el('button', cls, act.charAt(0).toUpperCase()+act.slice(1));
      b.onclick=function(){ runAction(a.key, act, b); };
      box.appendChild(b);
    });
    box.appendChild(el('span','hint', a.key==='slop'
      ? 'Stopping the platform from here would take this page down with it.'
      : 'Brief downtime while the containers come back.'));
  }
  // What's INSIDE a product, one section each. SLOP is a single git checkout
  // that contains Flashback, Baseline, the Visualizer, sign-in and the gateway;
  // before this the only trace of any of them was "6 services: all running", so
  // the screen could not tell you that Flashback was installed, what it does, or
  // which one of the six was the one that was down.
  //
  // The sections carry state and recovery controls but NO "Update now": one tree,
  // one compose file, one build. The footer line says so rather than leaving the
  // absence to be guessed at.
  // Which product's services grid the operator has SHUT. Kept out here, not read
  // off the DOM, because the row is REBUILT every poll: reading the old node's
  // hidden flag would work right up until the repaint that replaced it.
  //
  // Shut, not open \u2014 i.e. open is the default. Collapsing every row by
  // default would have made the page shorter at the cost of the request these
  // cards exist to answer: "I don't see a flashback tile", asked twice, about a
  // screen where the only trace of Flashback was the number 6. Putting the names
  // back behind a click is most of the way back to that. The count in the
  // control is what makes the rows uniform; the cards being open is what makes
  // them useful, and an operator who wants a row quiet can shut it.
  var discShut={};
  function applyDisc(key){
    var box=document.getElementById('mods-'+key);
    var tw=document.getElementById('d-'+key);
    var open=!discShut[key];
    if(box) box.hidden=!open;
    // The arrow is drawn from this attribute in CSS, so setting it here is all
    // that turns the mark \u2014 one source of truth for "is it open".
    if(tw) tw.setAttribute('aria-expanded', open?'true':'false');
  }
  function paintModules(a){
    var box=document.getElementById('mods-'+a.key); if(!box)return;
    var mods=a.modules||[];
    box.innerHTML='';
    if(!mods.length){ box.hidden=true; return; }
    // The "INSIDE THE … CHECKOUT" heading is gone. It was there when SLOP was
    // the only product with cards and they needed saying what they were inside
    // OF; the disclosure that opens them now carries that, on every row, and a
    // heading repeating it is a second label for one thing.
    mods.forEach(function(m){ box.appendChild(modRow(a,m)); });
    // Says WHY these six are here and the other products are not. The footer
    // used to give only the consequence ("updating it updates all of them"),
    // which leaves the obvious question unanswered: Flashback and Baseline are
    // products in their own right — own tiles, own marks, own manuals — so
    // finding them filed under another product looks arbitrary until you know
    // the rule. This screen groups by WHAT UPDATES TOGETHER, which is a
    // different question from what is a product, and it is the question the
    // screen exists to answer.
    // Only where there is something to explain. The footnote answers "why is
    // Flashback filed under another product instead of getting its own row" \u2014
    // a fair question about SIX services built from one tree, and no question at
    // all under a product that is one service. Printing it under every card grid
    // would be back to the shape this screen was fixed to get rid of: boilerplate
    // that scales with the list rather than with what the list needs said.
    if(mods.length > 1){
      box.appendChild(el('div','mods-f', a.installed
        ? ('These ship inside the one ' + (a.label||a.key) + ' checkout and are '
           + 'built by one compose file, so updating it updates all of them '
           + 'together \u2014 there is no separate update for a module. A product '
           + 'with its own checkout gets its own row above.')
        : ('These come with ' + (a.label||a.key) + ', which is not installed here.')));
    } else if(!a.installed){
      box.appendChild(el('div','mods-f',
        (a.label||a.key) + ' is not installed on this host.'));
    }
    // Collapsed unless this operator opened it, and it STAYS as they left it
    // across the poll that repaints this row every few seconds. Owning the
    // hidden flag here, in the one place that rebuilds the grid, is what keeps
    // a repaint from quietly reopening six cards under someone reading the row
    // above \u2014 or shutting the one they just opened.
    applyDisc(a.key);
  }
  function modRow(a, m){
    var row=el('div','mod'); row.id='mod-'+a.key+'-'+m.key;
    row.appendChild(el('div','mod-name', m.label||m.key));
    if(m.detail) row.appendChild(el('div','mod-detail', m.detail));
    var st=el('div','mod-state');
    var svcs=m.services||[];
    if(!a.installed){
      st.appendChild(modSt('unk','Not installed', 'ships with '+(a.label||a.key)));
    } else if(!svcs.length){
      // A declared module with no container at all. Not the same as "stopped":
      // compose has never created it, or the service was renamed out from under
      // this list. Either way it is NOT running, so say that and tint the row.
      st.appendChild(modSt('due','No container',
        'docker compose ps does not list the '+m.key+' service'));
      row.classList.add('down');
    } else {
      var bad=svcs.filter(function(s){return s.state!=='running';});
      var ill=svcs.filter(function(s){return s.health==='unhealthy';});
      if(bad.length||ill.length) row.classList.add('down');
      var detail=svcs.map(function(s){
        return s.status || s.state || '?';
      }).join(', ');
      if(bad.length){
        st.appendChild(modSt('due', bad.length===svcs.length
          ? capit(bad[0].state||'not running') : 'Partly running', detail));
      } else if(ill.length){
        // Up, and failing its own health check. "Running" alone would read as
        // fine, which is how a broken module hides behind a green line.
        st.appendChild(modSt('due','Running, unhealthy', detail));
      } else {
        st.appendChild(modSt('ok','Running', detail));
      }
    }
    row.appendChild(st);
    var acts=(a.installed && (m.actions||[]).length) ? m.actions : [];
    if(acts.length){
      var box=el('div','mod-act');
      acts.forEach(function(act){
        var cls=(act==='stop') ? 'btn danger sm' : 'btn ghost sm';
        var b=el('button', cls, capit(act));
        b.onclick=function(){ runModuleAction(a, m, act, b); };
        box.appendChild(b);
      });
      row.appendChild(box);
    }
    // Why a module offers fewer buttons than its neighbour \u2014 in the words of
    // the table that refuses them, carried on the payload. This used to be two
    // sentences written here: one about cutting the console off, one about the
    // service that carries out the request. Both were guesses at which rule had
    // fired, and the moment a third rule existed (a product that IS one service,
    // whose own row already runs that command) the page stated the wrong reason
    // with complete confidence. Only while managing, because that is the only
    // time the gap is visible.
    if(a.installed){
      var why=m.refusals||{};
      var missing=['restart','stop','start','recreate'].filter(function(x){
        return acts.indexOf(x)<0; });
      // Distinct reasons, in the order the buttons would have appeared. Four
      // refused actions usually share one reason; printing it four times would
      // be noise.
      var seen={}, lines=[];
      missing.forEach(function(x){
        var r=why[x];
        if(r && !seen[r]){ seen[r]=1; lines.push(r); }
      });
      if(lines.length){
        lines.forEach(function(r){
          row.appendChild(el('div','mod-why', 'No '+missing.filter(function(x){
            return why[x]===r; }).join('/')+' from here \u2014 '+r));
        });
      } else if(missing.length){
        // Refused with no reason given: the updater is older than this console,
        // or newer. Say that the gap is real rather than inventing why.
        row.appendChild(el('div','mod-why',
          'No '+missing.join('/')+' from here \u2014 the updater did not say why. '
          + 'Use sysiblectl '+a.key+' on the host.'));
      }
    }
    return row;
  }
  function modSt(kind, label, detail){
    var w=el('span','st '+kind);
    w.appendChild(el('b',null,label));
    if(detail)w.appendChild(el('span','st-note',detail));
    return w;
  }
  function capit(s){ return String(s).charAt(0).toUpperCase()+String(s).slice(1); }
  // One service of one stack. Same discipline as runAction: the product key, the
  // module and the action are all identifiers the updater re-checks against its
  // own fixed tables, and nothing here builds a command.
  function runModuleAction(a, m, act, b){
    var name=m.label||m.key;
    var warn = (act==='stop')
      ? 'Stop '+name+"? It will be DOWN until you start it again. The rest of "
        +(a.label||a.key)+' keeps running.'
      : (act==='restart'||act==='recreate')
        ? (act==='restart'?'Restart ':'Recreate ')+name+'? Brief downtime for that '
          +'one service.'
        : null;
    if(warn && !window.confirm(warn)) return;
    b.disabled=true;
    var body=new URLSearchParams();
    body.set('csrf', document.getElementById('csrf').value);
    body.set('app', a.key); body.set('module', m.key); body.set('action', act);
    fetch('/admin/updates/module-action',{method:'POST',body:body,
      headers:{'Content-Type':'application/x-www-form-urlencoded'}})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(!res.ok){ pushToast(res.d.detail||'Refused',
          {title:'Software & services',kind:'warn',ttl:0}); b.disabled=false; return; }
        pushToast(res.d.message||(act+' '+m.key),{title:'Software & services'});
        // Restarting a module OF SLOP can be this very console: the gateway and
        // the IdP are two of them. Treat the whole product as self-affecting
        // rather than keeping a list of which services serve this page, which
        // would be one more thing to keep in step with the compose file.
        startWatch(a.key==='slop');
      })
      .catch(function(e){ pushToast(String(e.message||e),
        {title:'Software & services',kind:'error',ttl:0}); b.disabled=false; });
  }
  // Bound once, on the list, so a repaint cannot lose the handler or stack a
  // second one on top of it.
  function bindManage(){
    var list=document.getElementById('updtable'); if(!list||list._bound)return;
    list._bound=true;
    list.addEventListener('click',function(ev){
      // The services disclosure. Same delegated listener as Manage: a repaint
      // cannot lose it and cannot stack a second one on top of it.
      var d=ev.target.closest('button[data-disc]');
      if(d){
        var dk=d.getAttribute('data-disc');
        discShut[dk]=!discShut[dk];
        applyDisc(dk);
        return;
      }
      var t=ev.target.closest('button[data-manage]'); if(!t)return;
      var key=t.getAttribute('data-manage');
      var box=document.getElementById('a-'+key); if(!box)return;
      var open=box.hidden;
      box.hidden=!open;
      // The module sections share this one toggle rather than growing six of
      // their own — see .mod-act in the stylesheet.
      var mods=document.getElementById('mods-'+key);
      if(mods) mods.classList.toggle('managing', open);
      t.setAttribute('aria-expanded', open?'true':'false');
      t.textContent = open ? 'Hide' : 'More actions';
    });
  }
  function runAction(key, act, b){
    // Stop and restart interrupt service; make that explicit before doing it.
    // The platform's own restart takes the Controller, SLEP and Connect with
    // it -- they are services of this compose project -- and this console too.
    // "Restart slop? Brief downtime" undersold all three.
    var whole = (key==='slop' && (act==='restart'||act==='recreate'));
    var warn = (act==='stop')
      ? 'Stop '+key+"? Its services will be DOWN until you start them again."
      : whole
        ? (act==='restart'?'Restart':'Recreate')+' everything? Every container '
          + 'the platform runs goes down and comes back, this page included. '
          + 'A few seconds.'
        : (act==='restart'||act==='recreate')
          ? (act==='restart'?'Restart ':'Recreate ')+key+'? Brief downtime while it comes back.'
          : null;
    if(warn && !window.confirm(warn)) return;
    b.disabled=true;
    var body=new URLSearchParams();
    body.set('csrf', document.getElementById('csrf').value);
    body.set('app', key); body.set('action', act);
    fetch('/admin/updates/action',{method:'POST',body:body,
      headers:{'Content-Type':'application/x-www-form-urlencoded'}})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(!res.ok){ pushToast(res.d.detail||'Refused',
          {title:'Software & services',kind:'warn',ttl:0}); b.disabled=false; return; }
        pushToast(res.d.message||(act+' '+key),{title:'Software & services'});
        // A lifecycle action is a job like any other, and restarting or
        // recreating SLOP hands off to the same detached helper an update does
        // (see start_action) — so it takes this console down with it. Watching
        // it is what turns that drop into "restarting" instead of silence.
        startWatch(key==='slop');
      })
      .catch(function(e){ pushToast(String(e.message||e),
        {title:'Software & services',kind:'error',ttl:0}); b.disabled=false; });
  }
  // A product the API knows about but the server-rendered table does not: build
  // its row rather than dropping it. The skeleton exists so an unreachable updater
  // still lists the known products; it must not become a filter that hides one
  // that was added to the updater's allowlist afterwards.
  function ensureRow(a){
    if(document.getElementById('u-'+a.key)) return;
    var list=document.getElementById('updtable'); if(!list) return;
    var row=el('div','prod'); row.id='p-'+a.key;
    var name=el('div','prod-name', a.label||a.key);
    var state=el('div','prod-state'); state.id='u-'+a.key;
    var act=el('div','prod-act');
    var btn=el('button','btn','Update now'); btn.id='b-'+a.key;
    btn.setAttribute('data-app',a.key); btn.hidden=true; btn.disabled=true;
    btn.addEventListener('click',function(){ startUpdate(a.key, btn); });
    var rst=el('button','btn ghost','Restart everything'); rst.id='r-'+a.key;
    rst.setAttribute('data-restart',a.key); rst.hidden=true;
    var tog=el('button','btn ghost sm','More actions'); tog.id='m-'+a.key;
    tog.setAttribute('data-manage',a.key); tog.setAttribute('aria-expanded','false');
    tog.hidden=true;
    act.appendChild(btn); act.appendChild(rst); act.appendChild(tog);
    var meta=el('div','prod-meta'); meta.id='s-'+a.key;
    if(a.blurb) meta.textContent=a.blurb;
    var ctrls=el('div','prod-controls'); ctrls.id='a-'+a.key; ctrls.hidden=true;
    // Same disclosure as every server-rendered row, built the same way. A
    // product the skeleton did not know about must not be the one row that is
    // shaped differently \u2014 that is the defect this whole screen change is.
    var disc=el('div','prod-disc');
    var tw=el('button','svc-tw'); tw.id='d-'+a.key;
    tw.setAttribute('type','button');
    tw.setAttribute('data-disc',a.key);
    tw.setAttribute('aria-expanded','true');
    tw.setAttribute('aria-controls','mods-'+a.key);
    var swrap=el('span',null); swrap.id='sv-'+a.key;
    swrap.appendChild(el('span',null,'Services'));
    tw.appendChild(swrap);
    var snote=el('span','disc-note'); snote.id='sn-'+a.key;
    disc.appendChild(tw); disc.appendChild(snote);
    var mods=el('div','prod-mods'); mods.id='mods-'+a.key;
    row.appendChild(name); row.appendChild(state); row.appendChild(act);
    row.appendChild(meta); row.appendChild(ctrls);
    row.appendChild(disc); row.appendChild(mods);
    list.appendChild(row);
  }
  // Shared with _PILL_POLL, which does the same thing from its own fetch on
  // every OTHER admin page. Here the data has already arrived, so this page
  // updates the badge from what it is painting rather than asking again.
  function setUpdCount(n){
    var b=document.getElementById('updn');
    if(!b)return;
    b.textContent=n;
    b.hidden=(n===0);
    b.title=n+' product'+(n===1?'':'s')+' can be updated';
  }
  function paint(d){
    bindManage();
    (d.apps||[]).forEach(ensureRow);
    (d.apps||[]).forEach(fmtRow);
    resolveUnreported(d.apps||[]);
    // The count on the Software & services tab. This wrote to #updpill — the
    // standalone "Updates available" pill that was REPLACED by the tab badge —
    // so on the one page that already has this data it set nothing at all, and
    // pressing Check now never moved the number. The id is the badge's.
    setUpdCount((d.apps||[]).filter(function(a){return a.available;}).length);
    // "Update all" offers exactly what the rows say is updatable — a blocked
    // checkout is not silently swept in, and the count on the button is the
    // number of rows that would actually move.
    var able=(d.apps||[]).filter(function(a){return a.can_update;});
    var all=document.getElementById('updateall');
    if(all){
      all.hidden = able.length < 2;
      all.textContent = 'Update all (' + able.length + ')';
      all.dataset.slop = able.some(function(a){return a.key==='slop';}) ? '1' : '';
    }
    if(d.job){
      showJob(d.job);
      // Opening this page in the middle of an update — or landing back on it
      // after the restart — should show the job running, not a frozen snapshot
      // of the moment the page happened to load.
      if(d.job.state==='running') startWatch(!!d.job.self_update);
    }
  }
  // The skeleton names every product this platform knows about, so the list is
  // still useful when the updater cannot be reached. But when the updater DOES
  // answer and simply does not manage one of them, that row kept its initial
  // "checking\u2026" forever \u2014 a row that looks like it is still working, on a
  // page that has finished. Say what is actually true instead.
  function resolveUnreported(apps){
    var known={};
    apps.forEach(function(a){ known[a.key]=1; });
    var rows=document.querySelectorAll('#updtable .prod');
    Array.prototype.forEach.call(rows, function(row){
      var key=(row.id||'').replace(/^p-/,'');
      if(!key||known[key]) return;
      var td=document.getElementById('u-'+key); if(!td) return;
      td.innerHTML='';
      td.appendChild(st('unk','Not managed here',
        'the updater does not track this product'));
      hide('b-'+key); hide('r-'+key); hide('m-'+key);
      var box=document.getElementById('a-'+key);
      if(box){ box.innerHTML=''; box.hidden=true; }
      staleModules(key);
    });
  }
  // The module sections survive an unreachable updater \u2014 they are the only
  // place the screen names what is inside a product. What must NOT survive is
  // the state they were last painted with: "Running" beside Baseline, held over
  // from the last successful poll, is exactly the kind of green line that gets
  // believed. Keep the names, drop the claim, take the buttons away.
  function staleModules(key){
    var box=document.getElementById('mods-'+key); if(!box)return;
    box.classList.remove('managing');
    Array.prototype.forEach.call(box.querySelectorAll('.mod'), function(row){
      row.classList.remove('down');
      Array.prototype.forEach.call(row.querySelectorAll('.mod-act,.mod-why'),
        function(n){ n.parentNode.removeChild(n); });
      var st=row.querySelector('.mod-state');
      if(!st){ st=el('div','mod-state'); row.appendChild(st); }
      st.innerHTML='';
      st.appendChild(modSt('unk',"Can't check",'the updater did not report it'));
    });
  }
  // ---- what a running update looks like ------------------------------------
  //
  // An update is minutes long, so "running" on its own is not a thing to watch.
  // These are the phases, as the server reports them on the job (see
  // updater/backend/jobs.py: the job writes a marker into its own log at the
  // start of each one, in process and in the detached helper alike).
  var PHASES = {
    update: [['pull','Pull'],['build','Build & start'],['done','Done']],
    act:    [['act','Working'],['done','Done']]
  };
  var SAYS = {
    pull:  'Fetching the new code.',
    build: 'Building images and recreating containers — this is the long '
           +'part, minutes rather than seconds.',
    act:   'Asking Docker to carry it out.'
  };
  var jobTimer=null, lastJob=null;

  function fmtDur(sec){
    sec=Math.floor(sec);
    var m=Math.floor(sec/60), s=sec%60;
    return m ? (m+'m '+(s<10?'0':'')+s+'s') : (s+'s');
  }
  // The container's clock is not this browser's. A duration that comes out
  // negative, or longer than a day, is skew rather than a very slow update —
  // and no timer at all is better than a wrong one ticking confidently.
  function elapsedOf(j){
    if(!j||!j.started) return null;
    var d=(j.finished||(Date.now()/1000))-j.started;
    return (d>=0 && d<86400) ? d : null;
  }
  // The product's real name, taken from the row the page already rendered, so
  // this panel and the table above cannot call the same thing two names.
  function prettyName(key){
    var row=document.getElementById('p-'+key);
    var n=row&&row.querySelector('.prod-name');
    return (n&&n.textContent.trim())||key||'';
  }
  function paintSteps(j, how){
    var ol=document.getElementById('jobsteps'); if(!ol)return;
    var phases=j.action?PHASES.act:PHASES.update;
    var keys=phases.map(function(p){return p[0];});
    // A FAILURE marks the phase it happened in, not the end of the rail. Keying
    // off "terminal" alone put the cross on "Done" — a step the job never
    // reached — and left the phase that actually failed showing as complete.
    var at=keys.indexOf((how.terminal && !how.failed) ? 'done' : (j.step||keys[0]));
    if(at<0)at=0;
    ol.innerHTML='';
    phases.forEach(function(p,n){
      var cls='job-step';
      if(how.ok) cls+=' done';                       // all of it is behind us
      else if(n<at) cls+=' done';
      else if(n===at) cls+=(how.failed?' bad':' now');
      ol.appendChild(el('li',cls,p[1]));
    });
  }
  // In a batch, which products are finished and how each went. One failure does
  // not stop the rest (see _queue_worker), so "3 of 4" is not the whole story —
  // WHICH one failed is.
  function paintDone(j){
    var box=document.getElementById('jobdone'); if(!box)return;
    var queue=j.queue||[], results=j.done||[];
    if(queue.length<2 && !results.length){ box.hidden=true; box.innerHTML=''; return; }
    box.hidden=false; box.innerHTML='';
    var seen={}; results.forEach(function(d){ seen[d.key]=d; });
    (queue.length?queue:[j.app]).forEach(function(k){
      var d=seen[k], running=(!d && k===j.app && j.state==='running');
      var row=el('div','d '+(d?(d.ok?'ok':'bad'):(running?'now':'')));
      row.appendChild(el('span','mark', d?(d.ok?'✓':'✗'):(running?'…':'')));
      row.appendChild(el('span','k', prettyName(k)));
      row.appendChild(el('span','m',
        d?(d.message||(d.ok?'done':'failed')):(running?'in progress':'waiting')));
      box.appendChild(row);
    });
  }
  // The log is a reference, not the progress display it used to be: a wall of
  // compose output is where you go when something looks wrong, not what you
  // watch to see how far along an update is.
  function paintLog(j){
    var pre=document.getElementById('joblog'), t=document.getElementById('joblogtoggle');
    if(!pre||!t)return;
    var lines=(j.log||[]).filter(function(l){
      // The phase markers are this page's own wiring. They are readable, but
      // they are not output the operator asked to see.
      return String(l).indexOf('>>> step: ')!==0;
    });
    var stick = pre.scrollTop+pre.clientHeight >= pre.scrollHeight-24;
    pre.textContent=lines.join('\n');
    t.hidden=!lines.length;
    t.textContent=(pre.hidden?'Show log':'Hide log')
      +' ('+lines.length+' line'+(lines.length===1?'':'s')+')';
    // Follow the tail only when already at it, so reading further up is not
    // yanked back by the next poll.
    if(!pre.hidden && stick) pre.scrollTop=pre.scrollHeight;
  }
  function startTimer(j){
    if(jobTimer){clearInterval(jobTimer);jobTimer=null;}
    var out=document.getElementById('jobtime'); if(!out)return;
    var paint=function(){ var d=elapsedOf(j); out.textContent=(d==null)?'':fmtDur(d); };
    paint();
    // Ticks locally rather than waiting on the next poll, so the elapsed time
    // keeps moving even while the service it is timing is unreachable.
    if(!j.finished) jobTimer=setInterval(paint,1000);
  }
  // The table above is painted from /admin/updates/status, which is NOT re-read
  // while a job runs. Without this the row for the product being updated keeps
  // whatever it said before the button was pressed — "Up to date", most often,
  // which is the one thing it certainly is not in the middle of being updated.
  function markRowBusy(j){
    var running=(j.state==='running');
    var td=document.getElementById('u-'+j.app);
    if(td && running){
      td.innerHTML='';
      td.appendChild(st('due', j.action?'Working…':'Updating…',
                        SAYS[j.step||'']||''));
    }
    var btn=document.getElementById('b-'+j.app);
    if(btn && running){ btn.disabled=true; }
  }
  // `note` is [kind, text] when the console cannot see the job right now, and
  // the panel then keeps showing the last phase it DID see rather than blanking.
  function showJob(j, note){
    var panel=document.getElementById('jobpanel'); if(!panel||!j)return;
    lastJob=j;
    // Bring it into view the first time it appears, and only then — this runs
    // on every poll. The panel sits above the table, but the button that
    // started the job may be several rows down, so without this the operator is
    // left looking at the row they clicked while the progress is off-screen
    // above them. 'nearest' means no scroll at all when it is already visible,
    // which is the common case of landing on the page mid-update.
    var wasHidden=panel.hidden;
    panel.hidden=false;
    if(wasHidden && panel.scrollIntoView){
      try{ panel.scrollIntoView({behavior:'smooth', block:'nearest'}); }catch(e){
        panel.scrollIntoView();
      }
    }
    var ok=(j.state==='succeeded'), failed=(j.state==='failed');
    var terminal=ok||failed;
    panel.className='jobpanel'+(note?'':(ok?' ok':(failed?' bad':'')));
    var verb=j.action?(j.action.charAt(0).toUpperCase()+j.action.slice(1)):'Update';
    var title=document.getElementById('jobtitle');
    if(title) title.textContent=verb+' of '+prettyName(j.app)
      +(note?'':(ok?' — done':(failed?' — failed':'')));
    var cnt=document.getElementById('jobcount');
    if(cnt) cnt.textContent=(j.queue&&j.queue.length>1)
      ? (((j.index||0)+1)+' of '+j.queue.length) : '';
    paintSteps(j,{ok:ok&&!note, failed:failed&&!note, terminal:terminal&&!note});
    var say=document.getElementById('jobsay');
    if(say){
      say.innerHTML='';
      if(note){
        var w=el('span','waiting');
        if(note[0]==='restart'){
          // MINUTES, not seconds. Updating SLOP rebuilds EVERY image in the
          // project — this console among them — and that is minutes of work.
          // "a few seconds" was wrong by an order of magnitude, and an
          // operator told seconds who then watches six minutes pass concludes
          // it has hung. Reported as exactly that: "it's just stuck".
          //
          // The services are deliberately not listed here. This comment is
          // served inside the page, and a test forbids that list appearing in
          // it — because a list spelled out by hand is a list that is wrong
          // the first time a module is added. (That test has now been tripped
          // by an explanation of why the list should not be spelled out.)
          w.appendChild(el('b',null,'SLOP is restarting itself. '));
          w.appendChild(document.createTextNode(
            'This console is part of what is being updated, so it goes away '
            +'and comes back on its own. A full rebuild is usually a few '
            +'minutes, and the work carries on without this page. '));
        } else if(note[0]==='signout'){
          w.appendChild(el('b',null,'Update finished \u2014 signing you out. '));
          w.appendChild(document.createTextNode(
            'This console was rebuilt by the update, so you are handed back to '
            +'the sign-in page as soon as it answers again. '));
        } else {
          w.appendChild(el('b',null,'Lost contact with the updater. '));
          w.appendChild(document.createTextNode(
            'The job is still running on the host. '));
        }
        w.appendChild(document.createTextNode(note[1]));
        say.appendChild(w);
      } else if(terminal){
        say.textContent=j.message||(ok?'Finished.':'Failed.');
      } else {
        say.textContent=SAYS[j.step||'']||'Starting…';
      }
    }
    paintDone(j); paintLog(j); startTimer(j); markRowBusy(j);
  }
  // THE UPDATER IS PART OF THE STACK IT UPDATES. Updating SLOP recreates it,
  // so it is guaranteed to be unreachable for a few seconds every single time —
  // and this page used to give up permanently on that: one sticky toast, every
  // product row left at "checking\u2026", and no retry anywhere. The condition
  // heals itself in seconds and the screen did not.
  var tries = 0, retryTimer = null;
  function load(fresh){
    return fetch('/admin/updates/status'+(fresh?'?refresh=1':''),{cache:'no-store'})
      .then(function(r){return r.ok?r.json():Promise.reject(new Error('HTTP '+r.status));})
      .then(function(d){
        if(d.error){ unreachable(d.error); return; }
        reachable(); paint(d);
      })
      .catch(function(e){ unreachable(String(e.message||e)); });
  }
  function reachable(){
    tries = 0;
    if(retryTimer){ clearTimeout(retryTimer); retryTimer = null; }
    var box = document.getElementById('updfail');
    if(box) box.hidden = true;
  }
  function unreachable(why){
    var box = document.getElementById('updfail');
    if(box){
      box.hidden = false;
      document.getElementById('updwhy').textContent = why;
    }
    // A row still saying "checking\u2026" on a page that has finished is the
    // same lie as a spinner that never stops.
    document.querySelectorAll('#updtable .prod').forEach(function(row){
      var key = (row.id||'').replace(/^p-/,'');
      var td = document.getElementById('u-'+key);
      if(td && /checking/i.test(td.textContent||'')){
        td.innerHTML='';
        td.appendChild(st('unk','Not known',"the updater could not be asked"));
      }
      hide('b-'+key); hide('r-'+key); hide('m-'+key);
      staleModules(key);
    });
    if(tries < 5){
      tries++;
      var wait = Math.min(2000 * tries, 8000);
      var note = document.getElementById('updretry');
      if(note) note.textContent = 'Trying again in ' + Math.round(wait/1000) + 's.';
      if(retryTimer) clearTimeout(retryTimer);
      retryTimer = setTimeout(function(){ retryTimer = null; load(); }, wait);
    } else {
      var n = document.getElementById('updretry');
      if(n) n.textContent = 'Gave up after ' + tries +
        ' attempts \u2014 press Check now to try again.';
    }
  }
  // ---- watching a job through a restart ------------------------------------
  //
  // THE UPDATER IS PART OF THE STACK IT UPDATES. `compose up -d --build` on the
  // SLOP project recreates this very container, so the connection to it WILL
  // drop, every time, by design.
  //
  // This page used to treat that as the end: it stopped polling and put up a
  // sticky toast telling the operator to reload by hand in a moment. That is
  // the one moment they most want to be told what is happening, and it was
  // exactly the moment the screen gave up and handed the job back to them — to
  // sit refreshing until something changed. (The old wording is deliberately
  // paraphrased here: a test asserts that sentence appears nowhere on the page,
  // and a comment quoting it verbatim is the fifth assertion in this repo to be
  // tripped by its own explanation.)
  //
  // There is an answer to wait for. A self-affecting job runs in a detached
  // helper container that compose never touches (updater/backend/detached.py),
  // so the WORK survives the restart and so do its log and its exit code. The
  // poller waits for the service to come back and reads it.
  var lost=0, selfJob=false, watching=false;

  function stopWatch(){
    if(polling){clearTimeout(polling);polling=null;}
    watching=false;
  }
  // A restart is seconds, so stay quick at first. A longer outage is worth
  // slowing down for — but never worth giving up on, because something on the
  // other side is still holding the result.
  function backoffMs(n){ return n<10 ? 1000 : (n<30 ? 2000 : 5000); }
  function pollIn(ms){
    if(polling)clearTimeout(polling);
    polling=setTimeout(pollOnce,ms);
  }
  function startWatch(isSelf){
    selfJob = selfJob || !!isSelf;
    if(watching)return;
    watching=true; lost=0;
    pollIn(600);
  }
  // How long we have been out of contact, in words. The attempt COUNT was
  // meaningless to an operator — "attempt 97" says nothing about whether
  // anything is wrong, and reads like a failure report. Elapsed time is the
  // thing they are actually judging, and it lets the note say when the wait
  // has genuinely become unusual rather than leaving them to guess.
  var lostSince=0;
  function waitedFor(){
    var s = Math.max(0, Math.round((Date.now()-lostSince)/1000));
    if(s < 90) return s+'s';
    var m = Math.floor(s/60);
    return m+'m '+(s%60)+'s';
  }
  function unreachableJob(why){
    lost++;
    if(lost===1) lostSince=Date.now();
    var waited = waitedFor();
    // Past the point where a rebuild would normally be done, stop reassuring
    // and say so — but keep waiting, because the work is still running on the
    // host whatever this page can see.
    var longAgo = (Date.now()-lostSince) > 15*60*1000;
    var tail = longAgo
      ? 'Still waiting after '+waited+' — longer than a rebuild usually takes. '
        +'It is still running on the host; sysiblectl slop logs will say where '
        +'it has got to.'
      : 'Waiting for it to come back — '+waited+'.';
    var note = selfJob ? ['restart',tail] : ['lost',tail];
    if(lastJob) showJob(lastJob, note);
    pollIn(backoffMs(lost));
  }
  function pollOnce(){
    fetch('/admin/updates/job',{cache:'no-store'})
      .then(function(r){
        // The SESSION, not the updater. Restarting SLOP takes the IdP with it,
        // and if the session did not survive, the right destination is the
        // login page — not another poll that will be refused the same way.
        if(r.status===401||r.status===403){ stopWatch(); location.reload(); return null; }
        return r.ok ? r.json() : Promise.reject(new Error('HTTP '+r.status));
      })
      .then(function(d){
        if(!d)return;
        // A 200 carrying an error is the updater unreachable from the IdP,
        // which during a restart means the same thing as a dropped connection.
        if(d.error){ unreachableJob(d.error); return; }
        var j=d.job;
        if(!j){
          // It finished and aged out of the helper's reporting window while we
          // were away — the helper keeps a result for a bounded time so last
          // week's update does not greet someone who just opened the page.
          //
          // SAY SO. This used to stop and silently re-read the table, so an
          // update that outlasted the window ended with the panel vanishing
          // and no verdict at all — on the one screen whose entire job is to
          // report how it went. We were plainly watching something; it is
          // over; the table is the record now.
          stopWatch();
          if(lastJob){
            pushToast('The update finished while this page was out of contact — '
                      +'the versions below are what is installed now.',
                      {title:'Software & services', kind:'info', ttl:12000});
          }
          load(); return;
        }
        lost=0;
        selfJob = selfJob || !!j.self_update;
        showJob(j);
        if(j.state==='running'){ pollIn(2000); return; }
        finishJob(j);
      })
      .catch(function(e){ unreachableJob(String(e.message||e)); });
  }
  // ---- handing the operator back to the sign-in page -----------------------
  //
  // Both confirm dialogs promise the operator they will be signed out. This is
  // where that promise is kept, and it used to be kept by luck: a four-second
  // timer and a location.reload(). Two ways that lands somewhere other than the
  // sign-in page.
  //
  // THE TIMER IS A GUESS. A self-affecting job runs in a detached helper that
  // compose never touches -- that is exactly why its result survives the
  // restart -- so a finished job says the WORK is done, NOT that the gateway
  // and this console are back. Reloading on a timer can hit a stack still
  // coming up, and the operator lands on the browser's own cannot-connect page,
  // which says nothing about an update having just succeeded.
  //
  // AND A RELOAD IS NOT A SIGN-OUT. Sessions live in the IdP's data volume, so
  // they outlive the rebuild. login_get sends a request that still carries a
  // valid session straight back out again, so reloading leaves the operator on
  // the admin page they started from -- signed in, after being told twice that
  // they would not be.
  //
  // So: wait until this console actually answers, then sign out for real.
  var signingOut=false, signOutSince=0, signOutTries=0;

  function signOutNote(){
    if(!lastJob)return;
    var s=Math.max(0,Math.round((Date.now()-signOutSince)/1000));
    var waited=(s<90)?(s+'s'):(Math.floor(s/60)+'m '+(s%60)+'s');
    showJob(lastJob,['signout','Waiting for it \u2014 '+waited+'.']);
  }

  function goToSignIn(){
    // A real POST, submitted as a FORM so the browser navigates and follows the
    // 302 to /login. fetch() would follow that redirect itself and hand back the
    // sign-in HTML without ever leaving this document.
    //
    // No csrf field, deliberately. The token this page holds was issued before
    // the restart, and logout_post verifies a token only WHEN SUPPLIED while
    // always honouring a same-origin click. A stale token would be rejected and
    // redirect to /, stranding the operator on a signed-in page -- the precise
    // failure this function exists to prevent. Sending none takes the path the
    // portal's own static sign-out button already uses.
    var f=document.createElement('form');
    f.method='POST'; f.action='/logout';
    document.body.appendChild(f);
    f.submit();
  }

  function signOutWhenBack(){
    if(signingOut)return;
    signingOut=true; signOutSince=Date.now(); signOutTries=0;
    stopWatch();
    var probe=function(){
      signOutTries++;
      signOutNote();
      fetch('/login',{cache:'no-store'})
        .then(function(r){
          // r.ok is the test, not "it answered". The gateway renders 502/503/504
          // as its own HTML page while the stack comes up, so a reply is not the
          // same as the console being back.
          if(r.ok){ goToSignIn(); return; }
          setTimeout(probe,backoffMs(signOutTries));
        })
        .catch(function(){ setTimeout(probe,backoffMs(signOutTries)); });
    };
    probe();
  }

  function finishJob(j){
    stopWatch();
    var ok=(j.state==='succeeded');
    pushToast(j.message||('Update '+j.state),
              {title:'Software & services', kind:ok?'success':'error',
               ttl:ok?9000:0});
    load();
    // Only when this page's OWN code was replaced. The panel is the record of
    // what just happened, and reloading throws it away — so for an update of
    // something else, re-reading the table is enough and the result stays on
    // screen. For SLOP, this document and every asset it holds came from the
    // build that was just replaced, and looking at it is not the same as
    // having updated it.
    if(ok && selfJob){
      signOutWhenBack();
    }
    selfJob=false;
  }
  function startUpdate(key, b){
        if(key==='slop' && !confirm('Updating SLOP rebuilds the gateway and this console. '
            +'You will be signed out briefly. Continue?'))return;
        b.disabled=true;
        var fd=new FormData();
        fd.append('csrf',document.getElementById('csrf').value);
        fd.append('app',key);
        fetch('/admin/updates/apply',{method:'POST',body:fd})
          .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
          .then(function(res){
            if(!res.ok){pushToast(res.d.detail||'Could not start the update',
                                  {title:'Software & services',kind:'error',ttl:0});
              b.disabled=false; return;}
            pushToast(res.d.message||('Updating '+key),{title:'Software & services'});
            startWatch(key==='slop');
          })
          .catch(function(e){pushToast(String(e.message||e),
                {title:'Software & services',kind:'error',ttl:0}); b.disabled=false;});
  }
  function startUpdateAll(b){
    // SLOP is updated LAST by the server, so the sign-out comes at the end — but
    // it still happens, and it is the one consequence worth confirming.
    if(b.dataset.slop && !confirm('This updates every product, SLOP last. '
        +'Updating SLOP rebuilds the gateway and this console, so you will be '
        +'signed out briefly at the end. Continue?'))return;
    b.disabled=true;
    var fd=new FormData();
    fd.append('csrf',document.getElementById('csrf').value);
    fetch('/admin/updates/apply-all',{method:'POST',body:fd})
      .then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})
      .then(function(res){
        if(!res.ok){pushToast(res.d.detail||'Could not start the updates',
                              {title:'Software & services',kind:'error',ttl:0});
          b.disabled=false; return;}
        pushToast(res.d.message||'Updating everything',{title:'Software & services'});
        if((res.d.skipped||[]).length){
          pushToast('Skipped (blocked): '+res.d.skipped.join(', '),
                    {title:'Software & services',kind:'warn',ttl:0});
        }
        // Tell the watcher SLOP is in the batch, so losing the connection at
        // the end reads as the expected restart rather than a failure.
        startWatch((res.d.products||[]).indexOf('slop')>=0);
      })
      .catch(function(e){pushToast(String(e.message||e),
            {title:'Software & services',kind:'error',ttl:0}); b.disabled=false;});
  }
  document.addEventListener('DOMContentLoaded',function(){
    load();
    var ua=document.getElementById('updateall');
    if(ua)ua.addEventListener('click',function(){ startUpdateAll(ua); });
    // Only the Update buttons. This used to be button[data-app] — "any button
    // that knows which product it belongs to" — so any NEW control given that
    // attribute silently became an update trigger.
    document.querySelectorAll('button.btn[data-app][id^=\"b-\"]').forEach(function(b){
      // ONE ROW, so its Update button means "bring this platform forward" --
      // every checkout on the host, SLOP last. A per-product update here would
      // move SLOP and leave the Controller where it was, which is exactly how
      // three pushed fixes came to be invisible on a running host.
      if(b.dataset.all){ b.addEventListener('click',function(){ startUpdateAll(b); }); return; }
      b.addEventListener('click',function(){ startUpdate(b.getAttribute('data-app'), b); });
    });
    // The remote tip is memoised by the updater (browsing Administration would
    // otherwise cost a round-trip to GitHub per product per page). This is the
    // way to say "no, ask now" — so a cached answer is never the only answer.
    // The log, behind a disclosure. It starts closed because it is a reference
    // for when something looks wrong, not the progress display.
    var lt=document.getElementById('joblogtoggle');
    if(lt) lt.addEventListener('click',function(){
      var pre=document.getElementById('joblog'); if(!pre)return;
      pre.hidden=!pre.hidden;
      lt.setAttribute('aria-expanded', pre.hidden?'false':'true');
      if(lastJob) paintLog(lastJob);
      if(!pre.hidden) pre.scrollTop=pre.scrollHeight;
    });
    var chk=document.getElementById('checknow');
    if(chk) chk.addEventListener('click',function(){
      chk.disabled=true;
      var was=chk.textContent; chk.textContent='Checking\u2026';
      var done=function(){ chk.disabled=false; chk.textContent=was; };
      var p=load(true);
      if(p&&p.then){p.then(done,done);}else{done();}
    });
    initAutoUpdate();
  });

  // ---- automatic updates -------------------------------------------------
  // Off until someone turns it on. Updating the platform recreates the gateway,
  // this console and the updater itself, so a run in the middle of an afternoon
  // signs everyone out mid-task \u2014 not a thing to switch on for somebody.
  var AU_IDS=['enabled','cadence','hour','weekday','platform'];
  function auEl(n){ return document.getElementById('au-'+n); }
  function paintAutoUpdate(d){
    var box=document.getElementById('autoup'); if(!box) return;
    var s=(d&&d.autoupdate)||null;
    if(!s){ box.hidden=true; return; }
    box.hidden=false;
    auEl('enabled').checked = !!s.enabled;
    auEl('cadence').value = s.cadence || 'weekly';
    auEl('hour').value = String(s.hour);
    auEl('weekday').value = String(s.weekday);
    auEl('platform').checked = s.include_platform !== false;
    var when=document.getElementById('au-when');
    if(when) when.hidden = !s.enabled;
    var dayWrap=document.getElementById('au-day-wrap');
    if(dayWrap) dayWrap.hidden = (s.cadence !== 'weekly');
    var note=document.getElementById('au-note');
    if(!note) return;
    note.innerHTML=''; note.classList.remove('warn');
    var bits=[];
    if(s.enabled && d.next_run_text) bits.push('Next run '+d.next_run_text+'.');
    // SAY WHEN IT IS OFF, and say it FIRST.
    //
    // Two faults, one line. It used to read 'Nothing is updated unless you
    // press a button.' with no subject, directly beneath a checkbox labelled
    // 'Update automatically' -- so it read as a statement ABOUT automatic
    // updates ("automatic updates do not update anything?") rather than about
    // their current state. Reported as "doesn't make sense for automatic
    // updates".
    //
    // And it was gated on `!last`, so a host where the schedule had been
    // switched OFF after running showed only 'Last run ...: updated.' and
    // nothing else -- which reads exactly like a schedule that is still
    // running. The state is now stated whenever it is off, whatever the
    // history, and it leads so the history reads as history.
    if(!s.enabled) bits.push('Automatic updates are off \u2014 nothing is updated '
                             + 'unless you start it yourself.');
    // What the LAST run DID, in the words of the outcome it recorded. A
    // scheduler that reports "last run" without saying whether anything came of
    // it is the one that gets believed about a checkout which has been refusing
    // for three weeks.
    var last=s.last;
    if(last){
      var when2=new Date(last.at*1000);
      var said={updated:'updated', nothing:'found nothing to do',
                refused:'did not run', failed:'failed'}[last.outcome] || last.outcome;
      bits.push('Last run '+when2.toLocaleString()+': '+said
                + (last.detail ? ' \u2014 '+last.detail : '') + '.');
      if(last.outcome==='refused'||last.outcome==='failed') note.classList.add('warn');
    } else if(s.enabled){
      bits.push('It has not run yet.');
    }
    note.textContent = bits.join(' ');
  }
  function saveAutoUpdate(){
    var body=new URLSearchParams();
    body.set('csrf', document.getElementById('csrf').value);
    body.set('enabled', auEl('enabled').checked ? '1' : '0');
    body.set('cadence', auEl('cadence').value);
    body.set('hour', auEl('hour').value);
    body.set('weekday', auEl('weekday').value);
    body.set('include_platform', auEl('platform').checked ? '1' : '0');
    return fetch('/admin/updates/autoupdate',{method:'POST',body:body,
      headers:{'Content-Type':'application/x-www-form-urlencoded'}})
      .then(function(r){ return r.json().then(function(d){ return {ok:r.ok,d:d}; }); })
      .then(function(res){
        if(!res.ok){
          pushToast(res.d.detail||'Refused',
            {title:'Automatic updates',kind:'warn',ttl:0});
          // Put the controls back to what the SERVER has, not to what the click
          // wanted: a checkbox left showing "on" after the save was refused is
          // a page claiming a schedule that does not exist.
          return loadAutoUpdate();
        }
        paintAutoUpdate(res.d);
        pushToast(res.d.autoupdate.enabled
          ? ('Automatic updates on' + (res.d.next_run_text
              ? ' \u2014 next ' + res.d.next_run_text : ''))
          : 'Automatic updates off', {title:'Automatic updates'});
      })
      .catch(function(e){ pushToast(String(e.message||e),
        {title:'Automatic updates',kind:'error',ttl:0}); return loadAutoUpdate(); });
  }
  function loadAutoUpdate(){
    return fetch('/admin/updates/autoupdate',{headers:{'Accept':'application/json'}})
      .then(function(r){ return r.ok ? r.json() : null; })
      .then(function(d){ paintAutoUpdate(d); })
      .catch(function(){ /* the updater is unreachable; the rows already say so */ });
  }
  function initAutoUpdate(){
    AU_IDS.forEach(function(n){
      var e=auEl(n); if(!e) return;
      e.addEventListener('change', saveAutoUpdate);
    });
    loadAutoUpdate();
  }
})();
"""


# The modules inside each product, for the SERVER-RENDERED skeleton only.
#
# This duplicates updater/backend/apps.py:MODULES, as the product list above it
# already duplicates that file's ALLOWLIST, and for the same reason: the skeleton
# has to name what is installed before — or without ever — hearing from the
# updater, and the IdP deliberately cannot import from the updater's package.
# The updater's answer REPLACES all of it on the first successful poll, so the
# only thing that can go wrong is drift; tests/test_updates_modules.py compares
# the two tables and fails when they disagree.
# The three built from SLOP's own tree on an integrated host. Mirrors
# updater/backend/apps.py:VENDORED_KEYS, which tests/test_updates_modules.py
# compares against this file.
_VENDORED_KEYS = ("controller", "slep", "connect")


def _integrated() -> bool:
    """Whether this host runs the one-checkout layout.

    Set by install.sh in the compose .env, so it reaches both this process and
    the updater's. Read here rather than asked of the updater because the
    skeleton has to be right BEFORE the first poll -- the whole point of
    rendering it server-side is that the page is not wrong while it waits.
    """
    return (os.environ.get("SYSIBLE_INTEGRATED") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _skeleton_products() -> tuple[tuple[str, str], ...]:
    """The rows. There is ONE.

    Asked for about ten times, in these words: "I want everything under slop."

    This was briefly conditional on the integrated layout, which made the thing
    that was asked for depend on a flag the operator never set -- this host was
    installed with the server installer, so the flag is off and the screen went
    on showing four products. Mirrors updater/backend/apps.py:row_keys().
    """
    return (("slop", "Sysible Linux Operations Platform"),)


_SKELETON_MODULES: dict[str, tuple[tuple[str, str], ...]] = {
    "controller": (
        ("controller", "Controller"),
    ),
    "slep": (
        ("slep", "Engineering Platform"),
    ),
    "connect": (
        ("connect", "Connect"),
    ),
    "slop": (
        ("gateway", "Gateway"),
        ("idp", "Sign-in & accounts"),
        ("flashback", "Sysible Flashback"),
        ("baseline", "Sysible Baseline"),
        ("visualizer", "Sysible Visualizer"),
        ("updater", "Updater"),
    ),
}

# One line per product, saying what the thing IS. Three of these rows were a bare
# product name and the fourth was a name over a grid of six described cards, so
# the page read as three entries and one tree rather than four peers. A name like
# "Sysible Linux Engineering Platform" does not tell an operator what it does;
# the row has space for a line that does.
_BLURBS: dict[str, str] = {
    "controller": "Fleet management console",
    "slep": "Infrastructure automation \u2014 Ansible and Terraform",
    "connect": "Browser terminal workspace",
    "slop": "The single front door \u2014 gateway, sign-in and the platform's own tools",
}


def _skeleton_modules(key: str) -> str:
    """The services grid as flat HTML, COLLAPSED, plus the disclosure that opens
    it. No state and no buttons: both come from the updater, and inventing either
    here would mean the page claiming something it has not asked anything about
    yet.

    Every product gets both, the ones running a single service included. That is
    the point: the grid used to exist for SLOP alone, so SLOP's row was the only
    one with a shape, and this function returned an empty hidden box for the
    other three.
    """
    mods = _SKELETON_MODULES.get(key, ())
    if key == "slop":
        # The apps first: the row then reads as the three consoles an operator
        # opens, then the parts that serve them.
        mods = tuple(m for k in _VENDORED_KEYS
                     for m in _SKELETON_MODULES.get(k, ())) + mods
    disc = (f"<div class=prod-disc>"
            f"<button type=button class=svc-tw id='d-{key}' data-disc='{key}' "
            f"aria-expanded=true aria-controls='mods-{key}'>"
            f"<span id='sv-{key}'>Services"
            + (f" ({len(mods)})" if mods else "")
            + f"</span></button>"
            f"<span class=disc-note id='sn-{key}'></span>"
            f"</div>")
    if not mods:
        return disc + f"<div class=prod-mods id='mods-{key}' hidden></div>"  # nothing to open onto
    inner = "".join(
        f"<div class=mod id='mod-{key}-{mk}'>"
        f"<div class=mod-name>{escape(lbl)}</div>"
        f"<div class=mod-state><span class='st unk'><b>checking&hellip;</b></span></div>"
        f"</div>"
        for mk, lbl in mods)
    return disc + f"<div class=prod-mods id='mods-{key}'>{inner}</div>"


def _updates_page(sess: sqlite3.Row, tok: str) -> str:
    rows = []
    # The SLOP row deliberately carries no "— gateway, sign-in, Flashback, …"
    # suffix any more. That list went stale the moment Baseline shipped; the
    # module sections below each row name them, and are generated from one table.
    for key, lbl in _skeleton_products():
        rows.append(
            f"<div class=prod id='p-{key}'>"
            f"<div class=prod-name>{escape(lbl)}</div>"
            f"<div class=prod-state id='u-{key}'><span class=sub>checking&hellip;</span></div>"
            f"<div class=prod-act>"
            # data-all + data-slop: one row, one button, every checkout, and the
            # sign-out confirm because SLOP's own rebuild takes this console with it.
            f"<button class=btn id='b-{key}' data-app='{key}' data-all=1 data-slop=1 "
            f"hidden disabled>Update now</button>"
            # Restart, in the open. It was inside the Manage disclosure, which
            # is a reasonable place for Stop and Recreate and the wrong one for
            # the action an operator comes to this page wanting -- "there is no
            # way to restart everything from the GUI" was a true sentence about
            # a button that existed. One row means one platform, so the label
            # says what it does: the restart covers the Controller, SLEP and
            # Connect too, because they are services of this compose project.
            f"<button class='btn ghost' id='r-{key}' data-restart='{key}' "
            f"hidden>Restart everything</button>"
            # data-MANAGE, never data-app: the page binds startUpdate() to every
            # button[data-app], so a toggle carrying it would post an update —
            # on the platform row, behind the "you will be signed out" confirm.
            f"<button class='btn ghost sm' id='m-{key}' data-manage='{key}' "
            f"aria-expanded=false hidden>More actions</button>"
            f"</div>"
            # The one-line description, server-rendered: it is fixed copy, not
            # something to wait on the updater for. .prod-meta used to hold the
            # "N services: all running" line — which is now the label of the
            # disclosure below, on every row rather than three of them.
            f"<div class=prod-meta id='s-{key}'>{escape(_BLURBS.get(key, ''))}</div>"
            f"<div class=prod-controls id='a-{key}' hidden></div>"
            + _skeleton_modules(key)
            + "</div>")
    table = f"<div class=prods id=updtable>{''.join(rows)}</div>"

    # Two dense paragraphs used to sit between the operator and the page. They are
    # worth having — they are the difference between "Recreate" being a guess and
    # a decision — but not worth reading every visit, so they fold away.
    note = (
        "<p class=sub>Each product is a git checkout on this host, kept up to date "
        "from here or with <code>sysiblectl &lt;product&gt; update</code>.</p>"
        "<details class=help><summary>What do these controls do?</summary>"
        "<p><b>Update now</b> pulls the checkout and rebuilds its containers &mdash; "
        "the same thing <code>sysiblectl &lt;product&gt; update</code> does. A "
        "checkout with local changes is reported and refused rather than "
        "overwritten.</p>"
        "<p><b>Restart everything</b> restarts every container the platform "
        "runs &mdash; the Controller, SLEP and Connect included, since they are "
        "services of this same compose project. This console goes with them, so "
        "the page drops for a few seconds and comes back.</p>"
        "<p><b>More actions</b> stops, starts or recreates a product's "
        "containers, so a wedged service does not need a shell on the host. "
        "<b>Recreate</b> applies a compose or environment change using the images "
        "already built, so it is much quicker than a full update.</p>"
        "<p>The Operations Platform itself cannot be STOPPED from here: that would "
        "take down the gateway, this page and the updater together, leaving no way "
        "back except the host. Restart it instead.</p>"
        "<p>This screen groups by <b>what updates together</b>, which is not the "
        "same question as what is a product. A row is one git checkout on this "
        "host, and its <b>Services</b> disclosure lists what that checkout "
        "builds &mdash; one service for most rows, six for the Operations "
        "Platform. Flashback, Baseline and the Visualizer are products in their "
        "own right and appear inside that row because their source ships in the "
        "Operations Platform checkout; Connect and the Controller have checkouts "
        "of their own, so they get rows. There is no per-service <b>Update "
        "now</b> on purpose: a checkout is one git tree built by one compose "
        "file, so updating any of its services is updating all of them. "
        "Restart/stop/start/recreate <i>are</i> per-service for a checkout that "
        "builds more than one, and appear under <b>Manage</b> with the "
        "product&rsquo;s own; where a service has none, the reason is given in "
        "place of them &mdash; either acting on it would cut this console off "
        "from itself, or the row&rsquo;s own buttons already run exactly that "
        "command.</p>"
        "</details>")
    if not updates.configured():
        note += ("<p class=sub style='color:#e0a83a'>The updater service is not deployed, so "
                 "updates can only be applied on the host with "
                 "<code>sysiblectl &lt;product&gt; update</code>.</p>")

    body = (
        "<a class=back href='/'>&larr; Portal</a>"
        f"<div class=top><h1>Administration · Software &amp; services</h1>"
        f"<span class=pill>{escape(sess['username'])} · superuser</span></div>"
        + _admin_nav("updates")
        +         f"{note}"
        f"<input type=hidden id=csrf value='{escape(tok)}'>"
        # Shown when the updater cannot be reached. A toast was wrong for this:
        # it is a STATE the page is in, not an event that happened, and it has
        # an explanation worth keeping on screen while it is true.
        "<div class=framefail id=updfail hidden>"
        "<b>The updater is not answering.</b>"
        "<p class=sub id=updwhy></p>"
        "<p class=sub>This service is what carries out this page, and it lives "
        "inside the Operations Platform stack \u2014 so updating SLOP restarts it, "
        "and for a few seconds afterwards this is expected. "
        "<span id=updretry></span></p>"
        "<p class=sub>If it does not come back: "
        "<code>sysiblectl slop status</code> says whether the container is "
        "running, and <code>sysiblectl slop logs</code> gives its own words. "
        "Updates can always be applied on the host with "
        "<code>sysiblectl &lt;product&gt; update</code>.</p>"
        "</div>"
        # The remote tip is memoised by the updater — the header pill polls this
        # page's data endpoint from EVERY Administration page, and each product
        # costs a round-trip to its git remote. This button is how an operator says
        # "ask the remotes now" instead of taking the remembered answer.
        "<div class=toolbar><button class='btn ghost sm' id=checknow>Check now</button>"
        # Hidden until the status poll finds more than one updatable product —
        # with one, the row's own button is the clearer thing to press.
        "<button class='btn sm' id=updateall hidden>Update all</button>"
        "<span class=sub>Availability is remembered for a few minutes; this re-asks "
        "every product&rsquo;s git remote.</span></div>"
        # Automatic updates. Off until someone turns them on: updating the
        # platform recreates the gateway, this console and the updater, so a run
        # in the middle of an afternoon signs everyone out mid-task. The panel
        # says when the next one is due and what the LAST one actually did,
        # including when it refused — "last run: Tuesday 03:00" over a checkout
        # that has been refusing for three weeks is the kind of green that gets
        # believed.
        "<div class=autoup id=autoup hidden>"
        "<label class=autoup-on>"
        "<input type=checkbox id=au-enabled> <b>Update automatically</b></label>"
        "<div class=autoup-when id=au-when hidden>"
        "<label>Every <select id=au-cadence>"
        "<option value=weekly>week</option><option value=daily>day</option>"
        "</select></label>"
        "<label id=au-day-wrap> on <select id=au-weekday>"
        + "".join(f"<option value={i}>{d}</option>" for i, d in enumerate(
            ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday")))
        + "</select></label>"
        "<label> at <select id=au-hour>"
        + "".join(f"<option value={h}>{h:02d}:00</option>" for h in range(24))
        + "</select></label>"
        "<label class=autoup-plat>"
        "<input type=checkbox id=au-platform> include the Operations Platform"
        "</label>"
        "</div>"
        "<div class=sub id=au-note></div>"
        "</div>"
        # The progress panel, ABOVE the table. It used to sit after it — below
        # four product rows and up to six module cards each — so the thing the
        # operator had just started was off the bottom of the page and they
        # could not see it was running at all. It stays hidden until there is a
        # job, so a quiet page has nothing extra on it; everything in it is
        # written by showJob().
        "<div id=jobpanel class=jobpanel hidden "
        "role=status aria-live=polite aria-atomic=false>"
        "<div class=job-head>"
        "<div class=job-title id=jobtitle></div>"
        "<div class=job-meta><span id=jobcount></span><span id=jobtime></span></div>"
        "</div>"
        "<ol class=job-steps id=jobsteps></ol>"
        "<div class=job-say id=jobsay></div>"
        "<div class=job-done id=jobdone></div>"
        "<div class=job-tools>"
        "<button class='btn ghost sm' id=joblogtoggle aria-expanded=false "
        "aria-controls=joblog hidden>Show log</button>"
        "</div>"
        "<pre class=upd-log id=joblog hidden></pre>"
        "</div>"
        f"{table}"
        f"<script>{_UPDATES_JS}</script>"
    )
    # Not _PILL_POLL here: this page HAS the data, and paint() sets the badge
    # from it. Polling as well would be a second request for a number already
    # on screen.
    return _page("Software & services · SLOP", body, xl=True)


@app.get("/admin/updates", response_class=HTMLResponse)
def admin_updates(request: Request):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    return _csrf_html(_updates_page(sess, tok), tok)


@app.get("/admin/updates/status")
def admin_updates_status(request: Request, refresh: bool = False):
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"error": "Superuser access required."}, status_code=403)
    data, error = updates.status(sess["username"], "superuser", refresh=refresh)
    if error:
        return JSONResponse({"error": error, "apps": []})
    return JSONResponse(data)


@app.get("/admin/updates/job")
def admin_updates_job(request: Request):
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"error": "Superuser access required."}, status_code=403)
    data, error = updates.job(sess["username"], "superuser")
    if error:
        return JSONResponse({"error": error, "job": None})
    return JSONResponse(data)


@app.post("/admin/updates/apply")
def admin_updates_apply(request: Request, csrf: str = Form(""), app: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"detail": "Superuser access required."}, status_code=403)
    tok = _csrf_token(request)
    guard = _admin_guard(request, sess, csrf, tok)
    if guard is not None:
        return JSONResponse({"detail": "Request blocked (bad origin or token)."},
                            status_code=403)
    data, error = updates.apply(app, sess["username"], "superuser")
    if error:
        return JSONResponse({"detail": error}, status_code=409)
    return JSONResponse(data)


@app.post("/admin/updates/apply-all")
def admin_updates_apply_all(request: Request, csrf: str = Form("")):
    """Update everything that can be updated, in one sequential job."""
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"detail": "Superuser access required."}, status_code=403)
    tok = _csrf_token(request)
    guard = _admin_guard(request, sess, csrf, tok)
    if guard is not None:
        return JSONResponse({"detail": "Request blocked (bad origin or token)."},
                            status_code=403)
    data, error = updates.apply_all(sess["username"], "superuser")
    if error:
        return JSONResponse({"detail": error}, status_code=409)
    return JSONResponse(data)


@app.post("/admin/updates/action")
def admin_updates_action(request: Request, csrf: str = Form(""), app: str = Form(""),
                         action: str = Form("")):
    """Restart / stop / start / recreate a product from the console, so a wedged
    service does not require a shell on the host. Superuser-gated and carrying
    the same origin + CSRF guard as every other admin mutation."""
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"detail": "Superuser access required."}, status_code=403)
    tok = _csrf_token(request)
    guard = _admin_guard(request, sess, csrf, tok)
    if guard is not None:
        return JSONResponse({"detail": "Request blocked (bad origin or token)."},
                            status_code=403)
    data, error = updates.action(app, action, sess["username"], "superuser")
    if error:
        return JSONResponse({"detail": error}, status_code=409)
    return JSONResponse(data)


@app.get("/admin/updates/autoupdate")
def admin_autoupdate_get(request: Request):
    """The automatic-update schedule, for the control on Software & services."""
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"detail": "Superuser access required."}, status_code=403)
    data, error = updates.autoupdate(sess["username"], "superuser")
    if error:
        # 200 with nothing in it, not 409. An updater that is not deployed, or
        # is mid-restart because it is updating the platform, is a normal state
        # of this page and not a bad request from the browser -- and the panel's
        # correct response to it is to not show itself, which it does for a null
        # schedule. A 4xx here would put a red line in the console on every load
        # of a host that is working exactly as configured, and the product rows
        # already say the updater cannot be reached.
        return JSONResponse({"autoupdate": None, "reason": error})
    return JSONResponse(data)


@app.post("/admin/updates/autoupdate")
def admin_autoupdate_set(request: Request, csrf: str = Form(""),
                         enabled: str = Form(None), cadence: str = Form(None),
                         hour: str = Form(None), weekday: str = Form(None),
                         include_platform: str = Form(None)):
    """Change it. Superuser-gated and carrying the same origin + CSRF guard as
    every other admin mutation.

    Only the fields the form actually sent are forwarded, so a control that
    changes the hour cannot also, by omission, switch the schedule off.
    """
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"detail": "Superuser access required."}, status_code=403)
    tok = _csrf_token(request)
    guard = _admin_guard(request, sess, csrf, tok)
    if guard is not None:
        return JSONResponse({"detail": "Request blocked (bad origin or token)."},
                            status_code=403)
    changes: dict = {}
    for name, raw in (("enabled", enabled), ("include_platform", include_platform)):
        if raw is not None:
            changes[name] = raw.strip().lower() in ("1", "true", "yes", "on")
    if cadence is not None:
        changes["cadence"] = cadence.strip()
    for name, raw in (("hour", hour), ("weekday", weekday)):
        if raw is not None and raw.strip() != "":
            try:
                changes[name] = int(raw)
            except ValueError:
                return JSONResponse({"detail": f"{name} must be a number"},
                                    status_code=400)
    data, error = updates.set_autoupdate(changes, sess["username"], "superuser")
    if error:
        return JSONResponse({"detail": error}, status_code=409)
    return JSONResponse(data)


@app.post("/admin/updates/module-action")
def admin_updates_module_action(request: Request, csrf: str = Form(""),
                                app: str = Form(""), module: str = Form(""),
                                action: str = Form("")):
    """The same lifecycle controls, scoped to one module of a product — so a
    wedged Baseline can be restarted without restarting the platform around it.
    There is no module-scoped UPDATE to relay: the stack is one git checkout.
    Superuser-gated and carrying the same origin + CSRF guard as every other
    admin mutation."""
    sess, err = _require_super(request)
    if err:
        return JSONResponse({"detail": "Superuser access required."}, status_code=403)
    tok = _csrf_token(request)
    guard = _admin_guard(request, sess, csrf, tok)
    if guard is not None:
        return JSONResponse({"detail": "Request blocked (bad origin or token)."},
                            status_code=403)
    data, error = updates.module_action(app, module, action, sess["username"], "superuser")
    if error:
        return JSONResponse({"detail": error}, status_code=409)
    return JSONResponse(data)


# ---- Administration · TLS ---------------------------------------------------
# The certificate the platform's front door presents. See idp/tlsconfig.py for
# why this lives here and why the write order matters.
_TA = ("width:100%;min-height:9em;font-family:ui-monospace,SFMono-Regular,Menlo,"
       "Consolas,monospace;font-size:12px;background:var(--panel2);color:var(--text);"
       "border:1px solid var(--line);border-radius:10px;padding:10px")


def _tls_current() -> str:
    """What the gateway is serving, said plainly."""
    info = tlsconfig.describe()
    if info.get("broken"):
        return ("<p class=sub style='color:var(--err)'><b>A certificate is configured but "
                "its files are missing.</b> The gateway cannot start in this state. "
                "Remove it below to go back to the platform's own certificate.</p>")
    if not info:
        return ("<p class=sub>The platform is using the certificate the gateway mints for "
                "itself. It works, and every browser shows a warning on first visit "
                "because nothing issued it. Install a certificate for the name people "
                "actually reach this server by to stop that.</p>")
    warn = (" <b style='color:var(--err)'>This certificate has expired.</b>"
            if info.get("expired") else "")
    names = escape(", ".join(info.get("names") or [])) or "&mdash;"
    return ("<table class=cfg>"
            f"<tr><td>Subject</td><td>{escape(info.get('subject') or '')}</td></tr>"
            f"<tr><td>Issued by</td><td>{escape(info.get('issuer') or '')}</td></tr>"
            f"<tr><td>Valid until</td><td>{escape(info.get('not_after') or '')}{warn}</td></tr>"
            f"<tr><td>Covers</td><td>{names}</td></tr>"
            "</table>")


def _tls_page(sess, msg: str = "", kind: str = "err", csrf: str = "") -> str:
    installed = tlsconfig.installed()
    remove = ""
    if installed:
        remove = ("<fieldset><legend>Remove it</legend>"
                  "<p class=sub>Goes back to the certificate the gateway mints for itself. "
                  "The installed certificate and its private key are deleted.</p>"
                  "<form method=post action='/admin/tls/remove'>"
                  f"{_hidden_csrf(csrf)}"
                  "<button class='btn danger' type=submit>Remove the installed certificate"
                  "</button></form></fieldset>")
    body = (
        "<a class=back href='/'>&larr; Portal</a>"
        f"<div class=top><h1>Administration · TLS</h1>"
        f"<span class=pill>{escape(sess['username'])} · superuser</span></div>"
        + _admin_nav("tls")
        + "<p class=sub>SLOP terminates TLS for the whole platform. A browser only ever "
        "talks to this gateway &mdash; every app lives behind it on one origin, reached by "
        "path &mdash; so this is the only certificate anyone's browser judges, and the only "
        "one that decides whether they see a warning. The apps' own certificates are on the "
        "inside of that boundary and are never shown to a browser.</p>"
        + _msg(msg, kind)
        + "<fieldset><legend>What the front door is serving now</legend>"
        + _tls_current() + "</fieldset>"
        + "<fieldset><legend>Install a certificate</legend>"
        "<p class=sub>Paste the full chain (your certificate first, then any intermediates) "
        "and its private key, both PEM. The pair is checked before anything is changed, and "
        "the gateway is restarted to pick it up. A key with a passphrase cannot be used: the "
        "gateway starts unattended and has nobody to ask.</p>"
        "<form method=post action='/admin/tls/install'>"
        f"{_hidden_csrf(csrf)}"
        "<label>Certificate (PEM, full chain)</label>"
        f"<textarea name=cert style=\"{_TA}\" spellcheck=false required "
        "placeholder='-----BEGIN CERTIFICATE-----'></textarea>"
        "<label>Private key (PEM)</label>"
        f"<textarea name=key style=\"{_TA}\" spellcheck=false required "
        "placeholder='-----BEGIN PRIVATE KEY-----'></textarea>"
        "<button type=submit>Install and restart the gateway</button></form></fieldset>"
        + remove
    )
    return _page("TLS · SLOP", body, xl=True)   # see the note on Access: one width


def _tls_restart(sess) -> str:
    """Ask the updater to restart the gateway. Returns a sentence to append.

    The IdP holds no Docker socket on purpose; the updater sidecar does, with
    its own secret. Same path Software & services uses.
    """
    if not updates.configured():
        return (" The gateway must be restarted to serve it &mdash; run "
                "<code>sysiblectl slop restart gateway</code> on the host.")
    _data, error = updates.module_action("slop", "gateway", "restart",
                                         sess["username"], "superuser")
    if error:
        return (f" The gateway could not be restarted automatically ({escape(error)}); "
                "run <code>sysiblectl slop restart gateway</code> on the host.")
    return (" Restarting the gateway now &mdash; this page may drop for a moment, "
            "which is the front door reloading.")


@app.get("/admin/tls", response_class=HTMLResponse)
def admin_tls(request: Request):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    return _csrf_html(_tls_page(sess, csrf=tok), tok)


@app.post("/admin/tls/install")
def admin_tls_install(request: Request, cert: str = Form(""), key: str = Form(""),
                      csrf: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    blocked = _admin_guard(request, sess, csrf, tok)
    if blocked:
        return blocked
    ok, message = tlsconfig.install(cert, key)
    if not ok:
        return _csrf_html(_tls_page(sess, message, "err", csrf=tok), tok, 400)
    return _csrf_html(_tls_page(sess, message + _tls_restart(sess), "ok", csrf=tok), tok)


@app.post("/admin/tls/remove")
def admin_tls_remove(request: Request, csrf: str = Form("")):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    blocked = _admin_guard(request, sess, csrf, tok)
    if blocked:
        return blocked
    ok, message = tlsconfig.revert()
    if not ok:
        return _csrf_html(_tls_page(sess, message, "err", csrf=tok), tok, 400)
    return _csrf_html(_tls_page(sess, message + _tls_restart(sess), "ok", csrf=tok), tok)


# ---- Security: password policy, lockout, sessions, audit ------------------
#
# Asked for as "Sysible controller enterprise edition had mfa and bunch of other
# security controls. Add those to slop". The second factor shipped first; this is
# the rest of it on one screen, because a posture spread over four pages is a
# posture nobody can read.
#
# Every default is what the IdP already did, so an estate that never opens this
# page keeps exactly the rules it had — and each control that CAN lock people out
# says, next to the field, what happens when it fires.
def _ago(ts) -> str:
    """How long ago, in the roughest unit that is still true."""
    if not ts:
        return "never"
    secs = max(0, int(time.time()) - int(ts))
    for n, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= n:
            v = secs // n
            return f"{v} {unit}{'s' if v != 1 else ''} ago"
    return "just now"


def _when(ts) -> str:
    if not ts:
        return "\u2014"
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(ts))) + " UTC"


def _chk(name: str, label: str, on: bool, note: str = "") -> str:
    checked = " checked" if on else ""
    extra = f" <span class=sub>{note}</span>" if note else ""
    return (f"<label class=row><input type=checkbox name={name} value=1{checked}> "
            f"<span>{label}{extra}</span></label>")


def _num(name: str, label: str, value, note: str = "", lo: int = 0, hi: int = 100000) -> str:
    extra = f"<div class=sub>{note}</div>" if note else ""
    return (f"<label>{label}</label>"
            f"<input type=number name={name} value='{int(value)}' min={lo} max={hi}>{extra}")


def _security_page(sess, msg: str = "", kind: str = "ok", csrf: str = "",
                   event: str = "", subject: str = "") -> str:
    pw, lk, sp, au = pw_policy(), lock_policy(), sess_policy(), audit_retention()
    locked = locked_accounts()
    counts = audit_counts()
    rows = audit_rows(limit=200, event=event, subject=subject)
    hidden = f"<input type=hidden name=csrf value='{escape(csrf)}'>"

    locked_html = "<p class=sub>No account is locked.</p>"
    if locked:
        items = "".join(
            "<tr><td>" + escape(r["username"]) + "</td><td>"
            + escape(r["reason"] or "") + "</td><td>"
            + ("until an administrator unlocks it" if r["indefinite"]
               else f"{max(r['seconds_left'] // 60, 1)} minute(s) left")
            + "</td><td><form method=post action='/admin/security/unlock/"
            + quote(r["username"], safe="") + "'>" + hidden
            + "<button type=submit>Unlock</button></form></td></tr>"
            for r in locked)
        locked_html = ("<table><thead><tr><th>Account</th><th>Why</th><th>Lock</th>"
                       "<th></th></tr></thead><tbody>" + items + "</tbody></table>")

    # The audit trail. The filter is applied in SQL, and the counts are of the
    # whole retained table — a count of the page on screen answers a different
    # question from the one it appears to answer.
    opts = ["<option value=''>Every event</option>"]
    for group in ("signin.", "account.", "password.", "mfa.", "user.", "session.",
                  "policy.", "grant."):
        sel = " selected" if event == group else ""
        opts.append(f"<option value='{group}'{sel}>{group[:-1]} (all)</option>")
    for ev in security.AUDIT_EVENTS:
        sel = " selected" if event == ev else ""
        n = counts["events"].get(ev, 0)
        opts.append(f"<option value='{ev}'{sel}>{ev} ({n})</option>")
    trail = "".join(
        "<tr><td class=mono>" + _when(r["at"]) + "</td><td class=mono>"
        + escape(r["event"]) + "</td><td>" + escape(r["actor"] or "\u2014")
        + "</td><td>" + escape(r["subject"] or "\u2014") + "</td><td>"
        + escape(r["ip"] or "") + "</td><td>" + escape(r["detail"] or "") + "</td></tr>"
        for r in rows)
    if not trail:
        trail = ("<tr><td colspan=6 class=sub>Nothing recorded"
                 + (" for this filter." if (event or subject) else " yet.") + "</td></tr>")

    body = (
        f"<h1>Security</h1><p class=sub>Who may do what is on "
        f"<a href='/admin/access'>Access</a>. This is how hard it is to become them."
        f"</p>{_admin_nav('security')}{_msg(msg, kind)}"

        "<form method=post action='/admin/security/password'>" + hidden
        + "<fieldset><legend>Password policy</legend>"
        + "<p class=sub>Applies to every password on the platform, including the "
          "temporary one an administrator issues &mdash; it is a working "
          "credential until the person changes it.</p>"
        + _num("min_length", "Minimum length", pw["min_length"], "", 1, 256)
        + _chk("require_upper", "Require an upper-case letter", pw["require_upper"])
        + _chk("require_lower", "Require a lower-case letter", pw["require_lower"])
        + _chk("require_digit", "Require a digit", pw["require_digit"])
        + _chk("require_symbol", "Require a symbol", pw["require_symbol"])
        + _chk("reject_common", "Refuse the obvious ones", pw["reject_common"],
               "&mdash; Password123! passes a complexity rule and is the first thing tried")
        + _num("history", "Previous passwords to refuse", pw["history"],
               "0 refuses only the current one. Each remembered password costs one "
               "hash check when somebody changes theirs.", 0, 24)
        + _num("max_age_days", "Days before a password must be changed",
               pw["max_age_days"],
               "0 never expires. An expired password forces a change at the next "
               "sign-in &mdash; it does not refuse the sign-in.", 0, 3650)
        + "<button type=submit>Save password policy</button></fieldset></form>"

        "<form method=post action='/admin/security/lockout'>" + hidden
        + "<fieldset><legend>Account lockout</legend>"
        + "<p class=sub>Counted in the database, per account, so a restart does not "
          "hand an attacker a fresh allowance. A wrong second factor counts too: the "
          "password is already known to whoever is at the form.</p>"
        + _num("threshold", "Failed sign-ins before the account locks", lk["threshold"],
               "0 turns lockout off, which is the default.", 0, 100)
        + _num("window_minutes", "Counted over this many minutes", lk["window_minutes"],
               "", 1, 1440)
        + _num("duration_minutes", "Lock lasts this many minutes",
               lk["duration_minutes"],
               "0 means until an administrator unlocks it. Resetting somebody's "
               "password also lifts their lock, so there is always a way back that "
               "does not need the locked-out person.", 0, 10080)
        + "<button type=submit>Save lockout policy</button></fieldset></form>"

        + "<fieldset><legend>Locked accounts</legend>" + locked_html + "</fieldset>"

        "<form method=post action='/admin/security/sessions'>" + hidden
        + "<fieldset><legend>Sessions and devices</legend>"
        + f"<p class=sub>A session lasts at most {SESSION_TTL // 3600} hours "
          "(SLOP_SESSION_TTL). Everyone can see and end their own sessions on "
          "<a href='/account/sessions'>their account</a>.</p>"
        + _num("idle_minutes", "Sign out after this many minutes idle",
               sp["idle_minutes"],
               "0 leaves the maximum age as the only limit. This is the setting for a "
               "session left open on an unattended machine, which the maximum age "
               "cannot tell from one in active use.", 0, 10080)
        + _num("max_per_user", "Most sessions at once, per account", sp["max_per_user"],
               "0 is unlimited. Over the limit the OLDEST session is signed out, never "
               "the new one &mdash; refusing the new sign-in would lock somebody out of "
               "their own account from a new device.", 0, 100)
        + "<button type=submit>Save session policy</button></fieldset></form>"

        "<form method=post action='/admin/security/audit'>" + hidden
        + "<fieldset><legend>Audit retention</legend>"
        + f"<p class=sub>The trail holds {counts['total']} entries"
        + (f", from {_when(counts['oldest'])}." if counts["oldest"] else ".")
        + "</p>"
        + _num("retention_days", "Days of history to keep", au["retention_days"],
               "0 keeps everything. An upgrade never starts deleting an audit trail "
               "on its own.", 0, 3650)
        + _num("max_rows", "Hard ceiling on entries", au["max_rows"],
               "The oldest are removed first once the trail is over this. A ceiling "
               "stops an unattended estate filling its volume with sign-in records.",
               0, 5000000)
        + "<button type=submit>Save retention</button></fieldset></form>"

        + "<fieldset><legend>Audit trail</legend>"
        + "<form method=get action='/admin/security' class=row>"
        + "<select name=event>" + "".join(opts) + "</select>"
        + f"<input type=text name=subject value='{escape(subject)}' "
          "placeholder='account' size=16>"
        + "<button type=submit>Filter</button>"
        + f" <a href='/admin/security/audit.csv?{urlencode({'event': event, 'subject': subject})}'>"
          "Download CSV</a></form>"
        + "<table><thead><tr><th>When</th><th>Event</th><th>Actor</th>"
          "<th>Account</th><th>From</th><th>Detail</th></tr></thead><tbody>"
        + trail + "</tbody></table>"
        + f"<p class=sub>Newest 200 of {counts['total']} shown.</p>"
        + "</fieldset>"
    )
    return _page("Security \u00b7 SLOP", body, xl=True)


def _security_guard(request: Request, csrf: str):
    sess, err = _require_super(request)
    if err:
        return None, "", err
    tok = _csrf_token(request)
    if not _origin_ok(request):
        return None, tok, _csrf_html(
            _security_page(sess, "Request blocked (bad origin).", "err", csrf=tok), tok, 403)
    if not _csrf_ok(request, csrf):
        return None, tok, _csrf_html(
            _security_page(sess, "Request blocked (bad or missing token).", "err",
                           csrf=tok), tok, 403)
    return sess, tok, None


def _save_policy(sess, prefix: str, fields: dict, request: Request) -> str:
    """Write a group of settings and record WHAT CHANGED.

    The before/after is the point: "policy.changed" with no values is a note that
    something happened, which is the least useful thing an audit trail can hold.
    """
    changed = []
    for key, value in fields.items():
        before = _setting(prefix + key, "")
        after = "1" if value is True else ("0" if value is False else str(value))
        if before != after:
            changed.append(f"{key}: {before or 'default'} \u2192 {after}")
        _set_setting(prefix + key, after)
    if changed:
        audit("policy.changed", actor=sess["username"], ip=_client_ip(request),
              detail=prefix.rstrip("_") + " \u2014 " + "; ".join(changed))
    return "Saved." if changed else "Nothing changed."


@app.get("/admin/security", response_class=HTMLResponse)
def admin_security(request: Request, event: str = "", subject: str = ""):
    sess, err = _require_super(request)
    if err:
        return err
    tok = _csrf_token(request)
    return _csrf_html(_security_page(sess, csrf=tok, event=event.strip(),
                                     subject=subject.strip()), tok)


@app.post("/admin/security/password")
def admin_security_password(request: Request, csrf: str = Form(""),
                            min_length: int = Form(10),
                            require_upper: str = Form(""),
                            require_lower: str = Form(""),
                            require_digit: str = Form(""),
                            require_symbol: str = Form(""),
                            reject_common: str = Form(""),
                            history: int = Form(0),
                            max_age_days: int = Form(0)):
    sess, tok, err = _security_guard(request, csrf)
    if err:
        return err
    msg = _save_policy(sess, "pw_", {
        "min_length": max(1, min(int(min_length), 256)),
        "require_upper": bool(require_upper), "require_lower": bool(require_lower),
        "require_digit": bool(require_digit), "require_symbol": bool(require_symbol),
        "reject_common": bool(reject_common),
        "history": max(0, min(int(history), 24)),
        "max_age_days": max(0, min(int(max_age_days), 3650)),
    }, request)
    return _csrf_html(_security_page(sess, msg, "ok", csrf=tok), tok)


@app.post("/admin/security/lockout")
def admin_security_lockout(request: Request, csrf: str = Form(""),
                           threshold: int = Form(0), window_minutes: int = Form(15),
                           duration_minutes: int = Form(15)):
    sess, tok, err = _security_guard(request, csrf)
    if err:
        return err
    msg = _save_policy(sess, "lock_", {
        "threshold": max(0, min(int(threshold), 100)),
        "window_minutes": max(1, min(int(window_minutes), 1440)),
        "duration_minutes": max(0, min(int(duration_minutes), 10080)),
    }, request)
    if threshold and not duration_minutes:
        msg += (" Locks now last until an administrator lifts them. Resetting a "
                "password also lifts the lock.")
    return _csrf_html(_security_page(sess, msg, "ok", csrf=tok), tok)


@app.post("/admin/security/sessions")
def admin_security_sessions(request: Request, csrf: str = Form(""),
                            idle_minutes: int = Form(0), max_per_user: int = Form(0)):
    sess, tok, err = _security_guard(request, csrf)
    if err:
        return err
    msg = _save_policy(sess, "sess_", {
        "idle_minutes": max(0, min(int(idle_minutes), 10080)),
        "max_per_user": max(0, min(int(max_per_user), 100)),
    }, request)
    return _csrf_html(_security_page(sess, msg, "ok", csrf=tok), tok)


@app.post("/admin/security/audit")
def admin_security_audit(request: Request, csrf: str = Form(""),
                         retention_days: int = Form(0), max_rows: int = Form(200000)):
    sess, tok, err = _security_guard(request, csrf)
    if err:
        return err
    msg = _save_policy(sess, "audit_", {
        "retention_days": max(0, min(int(retention_days), 3650)),
        "max_rows": max(0, min(int(max_rows), 5000000)),
    }, request)
    # Apply it now rather than at the next hourly sweep: an administrator who has
    # just shortened retention expects the trail to be shorter when the page
    # comes back, not in fifty minutes.
    _prune_audit(force=True)
    return _csrf_html(_security_page(sess, msg, "ok", csrf=tok), tok)


@app.post("/admin/security/unlock/{username}")
def admin_security_unlock(request: Request, username: str, csrf: str = Form("")):
    sess, tok, err = _security_guard(request, csrf)
    if err:
        return err
    if not _get_user(username):
        return _csrf_html(_security_page(sess, "No such account.", "err", csrf=tok), tok, 404)
    _unlock_account(username, by=sess["username"], reason="unlocked by an administrator")
    return _csrf_html(_security_page(
        sess, f"Unlocked '{username}'. Their failed-attempt count is cleared too.",
        "ok", csrf=tok), tok)


@app.get("/admin/security/audit.csv")
def admin_security_audit_csv(request: Request, event: str = "", subject: str = ""):
    """The trail as a file. An audit record that can only be read 200 rows at a
    time in a browser is not evidence anybody can hand to anybody."""
    sess, err = _require_super(request)
    if err:
        return err
    import csv as _csv
    import io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf, lineterminator="\n")
    w.writerow(["at_utc", "epoch", "event", "actor", "account", "ip", "detail"])
    for r in audit_rows(limit=5000, event=event.strip(), subject=subject.strip()):
        w.writerow([_when(r["at"]), r["at"], r["event"], r["actor"], r["subject"],
                    r["ip"], r["detail"]])
    stamp = time.strftime("%Y%m%d", time.gmtime())
    return Response(
        content=buf.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="slop-security-audit-{stamp}.csv"'})


# ---- everyone: my own sessions --------------------------------------------
def _sessions_page(sess, token: str, msg: str = "", kind: str = "ok",
                   csrf: str = "") -> str:
    rows = sessions_for(sess["username"], token)
    sp = sess_policy()
    hidden = f"<input type=hidden name=csrf value='{escape(csrf)}'>"
    items = "".join(
        "<tr><td>" + ("<b>this browser</b>" if r["current"] else escape(r["device"]))
        + ("<div class=sub>" + escape(r["device"]) + "</div>" if r["current"] else "")
        + "</td><td class=mono>" + escape(r["ip"] or "\u2014")
        + "</td><td>" + _ago(r["last_seen"])
        + "</td><td>" + _when(r["expires_at"])
        + "</td><td>"
        + ("<span class=sub>in use</span>" if r["current"] else
           "<form method=post action='/account/sessions/revoke'>" + hidden
           + f"<input type=hidden name=token_hash value='{escape(r['token_hash'])}'>"
           + "<button type=submit>Sign out</button></form>")
        + "</td></tr>"
        for r in rows)
    body = (
        "<h1>Your sessions</h1>"
        "<p class=sub>Every browser signed in as "
        + escape(sess["username"]) + ". <b>Device</b> is what the browser says it "
        "is &mdash; a claim, not something SLOP can verify, so an unfamiliar row is "
        "worth ending even if the name looks ordinary.</p>"
        + _msg(msg, kind)
        + "<fieldset><legend>Signed in</legend>"
        + "<table><thead><tr><th>Device</th><th>From</th><th>Last used</th>"
          "<th>Expires</th><th></th></tr></thead><tbody>" + items + "</tbody></table>"
        + ("<form method=post action='/account/sessions/revoke-others'>" + hidden
           + "<button type=submit>Sign out everywhere else</button></form>"
           if len(rows) > 1 else "")
        + "</fieldset>"
        + "<p class=sub>"
        + (f"Sessions end after {sp['idle_minutes']} minutes idle, and " if sp["idle_minutes"]
           else "Sessions end ")
        + f"at most {SESSION_TTL // 3600} hours after signing in."
        + (f" This account keeps at most {sp['max_per_user']} at once." if sp["max_per_user"] else "")
        + " <a href='/account'>Your account \u2192</a></p>"
    )
    return _page("Your sessions \u00b7 SLOP", body, wide=True)


@app.get("/account/sessions", response_class=HTMLResponse)
def account_sessions(request: Request):
    sess = _current(request)
    if not sess:
        return RedirectResponse("/login?" + urlencode({"next": "/account/sessions"}),
                                status_code=302)
    tok = _csrf_token(request)
    return _csrf_html(
        _sessions_page(sess, request.cookies.get(COOKIE) or "", csrf=tok), tok)


@app.post("/account/sessions/revoke")
def account_sessions_revoke(request: Request, token_hash: str = Form(""),
                            csrf: str = Form("")):
    sess = _current(request)
    if not sess:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    mine = request.cookies.get(COOKIE) or ""
    if not _origin_ok(request) or not _csrf_ok(request, csrf):
        return _csrf_html(_sessions_page(sess, mine, "Request blocked.", "err", csrf=tok),
                          tok, 403)
    # Scoped to this account: a copied or guessed hash must not be usable to sign
    # somebody else out.
    if not revoke_session_hash(sess["username"], token_hash.strip()):
        return _csrf_html(_sessions_page(
            sess, "That session has already ended.", "err", csrf=tok), tok, 404)
    audit("session.revoked", actor=sess["username"], subject=sess["username"],
          ip=_client_ip(request), detail="one session signed out from the account page")
    return _csrf_html(_sessions_page(sess, mine, "Signed that session out.", "ok",
                                     csrf=tok), tok)


@app.post("/account/sessions/revoke-others")
def account_sessions_revoke_others(request: Request, csrf: str = Form("")):
    """Sign out everywhere else. The one control that matters when somebody
    thinks their password has been seen: it ends every other browser without
    ending the one they are using to do it."""
    sess = _current(request)
    if not sess:
        return RedirectResponse("/login", status_code=302)
    tok = _csrf_token(request)
    mine = request.cookies.get(COOKIE) or ""
    if not _origin_ok(request) or not _csrf_ok(request, csrf):
        return _csrf_html(_sessions_page(sess, mine, "Request blocked.", "err", csrf=tok),
                          tok, 403)
    with _db() as c:
        cur = c.execute("DELETE FROM sessions WHERE username=? AND token_hash<>?",
                        (sess["username"], _sha(mine)))
        gone = cur.rowcount
    audit("session.revoked_all", actor=sess["username"], subject=sess["username"],
          ip=_client_ip(request), detail=f"{gone} other session(s) signed out")
    return _csrf_html(_sessions_page(
        sess, f"Signed out {gone} other session(s).", "ok", csrf=tok), tok)


@app.get("/admin/settings", response_class=HTMLResponse)
def admin_settings(request: Request):
    sess, err = _require_super(request)
    if err:
        return err
    return HTMLResponse(_config_page(sess))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
