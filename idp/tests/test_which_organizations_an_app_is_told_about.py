"""SLOP can finally answer "which tenants, at what role" — and SLEP can ask.

The grant table has always had an org_id column, the admin page has always
offered an Organization selector, and effective_role has always taken an org_id.
Nothing ever passed one: /auth/verify asked effective_role(username, app), so a
grant scoped to an organization matched nothing and resolved to no access at all.
Meanwhile SLEP kept its OWN organizations, teams and team_members, because there
was no way to ask SLOP. Two models of the same thing, one of them inert.

org_roles() is the half that was missing, and /auth/verify stamps it as
X-Sysible-Orgs beside the identity the gateway already asserts — same shared
secret, no second round trip, no second trust boundary. The gateway strips a
client's attempt at that header in all three of its site blocks, the way it does
for X-Sysible-User and X-Sysible-Role.

Two rules decide everything below:

  * a grant with org_id NULL means that role in EVERY organization. It is not
    narrower than a grant naming one, and an app that reads it that way takes
    access away from the people who have the most.
  * names cross the wire, never ids. Two databases will never agree on
    numbering, and the app matches on what a human typed.

Run: pytest idp/tests/test_which_organizations_an_app_is_told_about.py
"""
import importlib
import os
import sys
from urllib.parse import unquote

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


@pytest.fixture()
def idp(tmp_path):
    os.environ.update(
        SLOP_DATA_DIR=str(tmp_path), SLOP_DB_PATH=str(tmp_path / "idp.db"),
        SLOP_ADMIN_USER="admin", SLOP_ADMIN_PASSWORD="Password123!",
        SLOP_ADMIN_FORCE_CHANGE="0", SLOP_ALLOW_INSECURE_COOKIE="1",
        SYSIBLE_SSO_SHARED_SECRET="s" * 32,
    )
    import app as mod
    mod = importlib.reload(mod)
    mod._init_db()
    for u in ("alice", "bob"):
        mod._upsert_user(u, "Password123!", "operator", False)
    for o in ("Acme", "Globex"):
        mod.create_org(o)
    return mod


def _org(idp, name):
    return [o["id"] for o in idp.list_orgs() if o["name"] == name][0]


# ------------------------------------------------------------- what it answers

def test_a_user_with_nothing_is_in_no_organization(idp):
    assert idp.org_roles("alice", "slep") == {}


def test_a_scoped_grant_names_only_its_own_organization(idp):
    idp.set_grant("user", "alice", "slep", "operator", _org(idp, "Acme"))
    assert idp.org_roles("alice", "slep") == {"Acme": "operator"}


def test_an_org_wide_grant_reaches_every_organization(idp):
    """"operator everywhere" must not read as narrower than "operator here" --
    getting this backwards takes access from the people who have the most."""
    idp.set_grant("user", "bob", "slep", "operator", None)
    assert idp.org_roles("bob", "slep") == {"Acme": "operator", "Globex": "operator"}


def test_the_most_privileged_grant_wins_per_organization(idp):
    idp.set_grant("user", "alice", "slep", "auditor", None)                 # everywhere
    idp.set_grant("user", "alice", "slep", "superuser", _org(idp, "Acme"))  # here
    assert idp.org_roles("alice", "slep") == {"Acme": "superuser", "Globex": "auditor"}


def test_a_grant_through_a_group_counts(idp):
    idp.create_group("ops")
    gid = [g["id"] for g in idp.list_groups() if g["name"] == "ops"][0]
    idp.add_group_member(gid, "alice")
    idp.set_grant("group", "ops", "slep", "operator", _org(idp, "Globex"))
    assert idp.org_roles("alice", "slep") == {"Globex": "operator"}


def test_a_wildcard_app_grant_counts_for_this_app(idp):
    idp.set_grant("user", "alice", idp.ANY_APP, "operator", _org(idp, "Acme"))
    assert idp.org_roles("alice", "slep") == {"Acme": "operator"}


def test_another_apps_grant_does_not(idp):
    idp.set_grant("user", "alice", "controller", "superuser", _org(idp, "Acme"))
    assert idp.org_roles("alice", "slep") == {}


def test_an_app_that_does_not_exist_is_told_nothing(idp):
    idp.set_grant("user", "alice", idp.ANY_APP, "superuser", None)
    assert idp.org_roles("alice", "no-such-app") == {}


# --------------------------------------------------------------- the wire form

def test_nothing_is_spelled_with_a_sentinel_not_an_empty_value(idp):
    """An empty header value is exactly what a proxy may drop, and "asserted,
    none" would then arrive looking like "nothing asserted" -- which the app
    falls back from. The two must stay distinguishable across the wire."""
    assert idp.encode_org_roles({}) == idp.NO_ORGS
    assert idp.NO_ORGS.strip() != ""


def test_a_name_a_human_typed_survives_the_header(idp):
    """Organization names are free text. A comma is the separator, an equals
    sign is the pair, and a header value may not carry a raw non-ASCII byte."""
    enc = idp.encode_org_roles({"Ac,me=1": "operator", "Ümlaut": "auditor"})
    assert "," in enc and enc.count("=") >= 2
    back = {}
    for pair in enc.split(","):
        k, _, v = pair.partition("=")
        back[unquote(k)] = unquote(v)
    assert back == {"Ac,me=1": "operator", "Ümlaut": "auditor"}
    assert enc.isascii(), enc


def test_the_order_is_stable(idp):
    """So a header does not churn between requests and defeat any caching."""
    m = {"b": "operator", "a": "auditor", "c": "superuser"}
    assert idp.encode_org_roles(m) == idp.encode_org_roles(dict(reversed(list(m.items()))))


# ------------------------------------------------------------- and it is sent

def test_auth_verify_stamps_it(idp):
    import inspect
    src = inspect.getsource(idp.auth_verify)
    assert "X-Sysible-Orgs" in src, "the gateway has nothing to copy"
    assert "org_roles(" in src, "the header is not computed from the grants"


def test_the_gateway_strips_a_clients_attempt_everywhere_it_strips_identity():
    caddy = open(os.path.join(os.path.dirname(HERE), "gateway", "Caddyfile"),
                 encoding="utf-8").read()
    assert caddy.count("request_header -X-Sysible-Orgs") == \
        caddy.count("request_header -X-Sysible-Role"), \
        "a site strips the asserted ROLE but not the asserted TENANCY"
    assert caddy.count("copy_headers X-Sysible-User X-Sysible-Role X-Sysible-Orgs") == \
        caddy.count("copy_headers"), "a site forwards identity without the tenancy"
