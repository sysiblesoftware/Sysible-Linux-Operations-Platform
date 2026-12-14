"""A grant that cannot be honoured must not be accepted.

`grants` has had an `org_id` column, the admin page has had an Organization
selector, and `effective_role` has had an `org_id` argument -- but no caller ever
passed one. /auth/verify, the only place access is decided, asks
`effective_role(username, app)`, because the gateway has no organization to pass
and no app has one to scope to.

With `org_id=None` the filter `(g.org_id IS NULL OR g.org_id = ?)` matches only
org-wide grants, since `g.org_id = NULL` is never true in SQL. So a grant scoped
to an organization resolved to None, and auth_verify turns None into 403:

    grant: alice controller operator org_id = 1    ("operator, in Acme")
    grant: bob   controller operator org_id = None ("operator everywhere")

    alice -- as /auth/verify asks it -> None      -> locked out of the Controller
    bob   -- as /auth/verify asks it -> operator

An administrator who believed they had narrowed Alice's access had instead
removed it, with nothing anywhere saying so. The platform has no host-level
scoping either -- no owner or organization on a host record, and no route that
filters hosts by caller -- so "operator" means operator of the whole fleet and
there is no middle setting to express.

Scoped grants STAY creatable -- tests/test_a_role_is_held_per_app.py says in as
many words that "operator everywhere" and "superuser in acme" are two separate,
legitimate grants, and overturning that would be overturning a decision somebody
made on purpose. What is fixed is the lie told downstream: the no-access page
said "This account holds no role in any app yet" to an administrator looking at a
grant table full of that account's roles, which sends them to grant a role it
already has. It now says the roles are scoped to an organization and that no app
can honour that yet.

What is pinned below is the resolution contract an app that CAN scope will have
to satisfy.

Run: pytest idp/tests/test_a_grant_means_what_it_says.py
"""
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


@pytest.fixture()
def idp(tmp_path):
    """Per-test store. The variable is SLOP_DATA_DIR / SLOP_DB_PATH -- the first
    version of this fixture invented SLOP_IDP_DATA, which exists nowhere, so
    every test ran against the container's real /data/slop-idp.db and saw each
    other's rows. Same shape as tests/test_a_role_is_held_per_app.py's."""
    os.environ.update(
        SLOP_DATA_DIR=str(tmp_path),
        SLOP_DB_PATH=str(tmp_path / "idp.db"),
        SLOP_ADMIN_USER="admin",
        SLOP_ADMIN_PASSWORD="Password123!",
        SLOP_ADMIN_FORCE_CHANGE="0",
        SLOP_ALLOW_INSECURE_COOKIE="1",
        SYSIBLE_SSO_SHARED_SECRET="s" * 32,
    )
    import app as mod
    mod = importlib.reload(mod)
    mod._init_db()          # the app's own startup event does this; no client here
    mod._upsert_user("alice", "Password123!", "operator", False)
    mod._upsert_user("bob", "Password123!", "operator", False)
    mod.create_org("Acme")
    return mod


def _acme(idp):
    return [o["id"] for o in idp.list_orgs() if o["name"] == "Acme"][0]


def _rows(idp):
    """The grant table as a comparable set. Not empty to start with: the RBAC
    migration carries today's administrators into it."""
    return {(g["subject_kind"], g["subject"], g["app"], g["role"], g["org_id"])
            for g in idp.list_grants()}


# ------------------------------- the grant that is kept, and seen for what it is

def test_an_organization_scoped_grant_is_still_creatable(idp):
    """Deliberate, and tested elsewhere. This fix must not quietly remove it."""
    before = _rows(idp)
    idp.set_grant("user", "alice", "controller", "operator", _acme(idp))
    assert _rows(idp) - before == {("user", "alice", "controller", "operator",
                                    _acme(idp))}


def test_a_scoped_grant_is_found_as_one(idp):
    """What the no-access page asks so it can stop saying "no role in any app"."""
    assert idp.scoped_grants("alice") == []
    idp.set_grant("user", "alice", "controller", "operator", _acme(idp))
    assert [g["subject"] for g in idp.scoped_grants("alice")] == ["alice"]
    idp.set_grant("user", "bob", "controller", "operator", None)
    assert idp.scoped_grants("bob") == [], "an org-wide grant is not a scoped one"


def test_a_scoped_grant_through_a_group_counts_too(idp):
    """A grant reaches a user through a group, so the explanation has to follow
    the same path effective_role does, or it is right only half the time."""
    idp.create_group("ops")                 # returns None; look the id up
    gid = [g["id"] for g in idp.list_groups() if g["name"] == "ops"][0]
    idp.add_group_member(gid, "alice")
    idp.set_grant("group", "ops", "controller", "operator", _acme(idp))
    assert [g["subject"] for g in idp.scoped_grants("alice")] == ["ops"]
    assert idp.effective_role("alice", "controller") is None, (
        "the grant resolves to nothing, which is the whole reason the page has to "
        "explain itself")


def test_the_page_tells_an_administrator_what_is_actually_there(idp):
    """The defect: "holds no role in any app yet" sends them to grant a role the
    account already holds."""
    src = open(os.path.join(HERE, "app.py"), encoding="utf-8").read()
    i = src.index("def _no_access_page")
    body = src[i:src.index("\n@app.", i)]
    assert "scoped_grants(" in body, "the page never asks whether there ARE grants"
    assert "within one " in body and "organization" in body, body[-600:]


# ------------------------------- the contract real scoping will have to meet

def test_an_org_wide_grant_answers_for_any_organization(idp):
    """"operator everywhere" must never be narrower than "operator here"."""
    idp.set_grant("user", "bob", "controller", "operator", None)
    assert idp.effective_role("bob", "controller") == "operator"
    assert idp.effective_role("bob", "controller", _acme(idp)) == "operator"


def test_a_scoped_grant_already_in_the_table_still_resolves_only_in_its_org(idp):
    """Installs that made one before the refusal keep the documented behaviour,
    and this is the behaviour an org-aware caller would rely on. Written straight
    to the table, because set_grant will not make one any more."""
    org = _acme(idp)
    with idp._db() as c:
        c.execute("INSERT OR REPLACE INTO grants"
                  "(subject_kind,subject,org_id,app,role,created_at) "
                  "VALUES('user','carol',?,'controller','operator',0)", (org,))
    assert idp.effective_role("carol", "controller", org) == "operator"
    assert idp.effective_role("carol", "controller") is None, (
        "this is the silent lockout -- kept as the known behaviour, and the reason "
        "the grant can no longer be created")


def test_an_unknown_app_grants_nothing(idp):
    assert idp.effective_role("bob", "no-such-app") is None


def test_the_most_privileged_grant_wins(idp):
    idp.set_grant("user", "bob", idp.ANY_APP, "auditor", None)
    idp.set_grant("user", "bob", "controller", "superuser", None)
    assert idp.effective_role("bob", "controller") == "superuser"


# --------------------------------------------------- and the page says so

def test_the_admin_page_says_what_a_scoped_grant_will_do(idp):
    """This asserted the opposite until SLEP started honouring the scope.

    It read: a scoped grant is "recorded" but "opens nothing", and every scoped
    row in the list is labelled "not enforced". Both were true when no app was
    told which organization a request was about. SLEP is told now, so the old
    copy would tell an administrator that a grant which works is inert -- and
    the fix is not to delete the warning, because it is still exactly right for
    every other app. It has to be said per app.
    """
    src = open(os.path.join(HERE, "app.py"), encoding="utf-8").read()
    assert "_ORG_AWARE_APPS" in src, \
        "nothing records which apps can honour an org-scoped grant"
    assert "slep" in src.split("_ORG_AWARE_APPS")[1][:120], \
        "SLEP reads the organization assertion and must be in that set"
    assert "not enforced" in src, \
        "the warning must survive for the apps it is still true of"
    # And it must be reachable only from the branch that checked the app.
    row = src.split("# What the scope actually DOES, per row.")[1][:900]
    assert "_ORG_AWARE_APPS" in row and "not enforced" in row, \
        "the label is applied without asking which app the grant is for"


def test_an_org_aware_app_is_not_told_its_grant_is_inert(idp):
    """The row for a SLEP grant scoped to an organization carries no warning."""
    src = open(os.path.join(HERE, "app.py"), encoding="utf-8").read()
    row = src.split("# What the scope actually DOES, per row.")[1][:900]
    aware = row.split('elif g["app"] in _ORG_AWARE_APPS:')[1][:160]
    assert "not enforced" not in aware and "only" not in aware, \
        "a grant in an app that honours the scope is still labelled as not working"


# ------------------------------- Administration does not point at itself

def test_slep_has_no_organizations_tab_inside_administration(idp):
    """Reported as "a strange tab... redundant", and it was.

    Administration owns organizations: the IdP holds them, /auth/verify answers
    which ones a user is in, and the gateway stamps it. SLEP reads that and
    keeps its own orgs and teams only as a fallback for a standalone install.

    So Apps -> SLEP -> Organizations opened a panel whose own first paragraph
    says "Who is in which organization is set in Sysible Administration, not
    here" -- a tab, inside Administration, telling you to go to Administration.
    """
    import app as m
    tabs = [t for t, _label, _desc in m._APP_ADMIN["slep"][2]]
    assert "organizations" not in tabs, tabs
    assert tabs, "removing it must not leave SLEP with no embedded admin at all"


def test_access_is_still_where_organizations_live(idp):
    """The other half: it is only redundant because Administration has it."""
    import app as m
    assert any(key == "access" for key, _href, _label in m._ADMIN_SECTIONS)
