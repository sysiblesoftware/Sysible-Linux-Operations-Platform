"""SLOP decides who is in which organization. SLEP stops deciding it twice.

SLEP grew organizations, teams and team_members; SLOP's IdP grew organizations,
groups and org-scoped grants. Neither could see the other, so a platform
administrator who put somebody in a tenant in SLOP Administration changed nothing
in SLEP, and the org dimension of SLOP's grants resolved to no access at all
because nothing ever asked for it.

/auth/verify now answers "which organizations, at what role, for this app", the
gateway stamps it as X-Sysible-Orgs beside the identity it already asserts, and
SLEP matches those NAMES to its own organizations. Names, not ids: two databases
will never agree on numbering, and keeping SLEP's own ids means no project, run,
inventory, credential, template or schedule row is renumbered by this change.

THE THREE STATES, which is where this is easy to get wrong:

    header absent   nothing asserted -- a standalone SLEP, or a gateway not yet
                    carrying it. Fall back to teams, or a half-finished upgrade
                    locks every tenant out of their own projects.
    header "-"      asserted, and the answer is none. Honour it, or a user whose
                    grant was revoked in SLOP keeps working off a stale local
                    team row.
    header pairs    asserted membership, and it is authoritative.

Run: pytest tests/test_slep_takes_its_tenancy_from_slop.py
"""
import pytest
from fastapi.testclient import TestClient

import backend.app as app_mod
import backend.db as db
from backend.app import app

SECRET = "shared-gateway-secret-abc123"


@pytest.fixture()
def gw(client):
    return TestClient(app)


@pytest.fixture()
def trust_on(monkeypatch):
    monkeypatch.setattr(app_mod, "_TRUST_GATEWAY_AUTH", True)
    monkeypatch.setattr(app_mod, "_SSO_SHARED_SECRET", SECRET)


@pytest.fixture()
def orgs(client):
    """Two SLEP organizations, and the ids they keep."""
    made = {}
    for name in ("TenantA", "TenantB"):
        existing = [o for o in db.list_orgs() if o["name"] == name]
        made[name] = existing[0]["id"] if existing else db.create_org(name, name.lower())
    return made


def _req(user="sso-op", role="operator", orgs=None, auth=SECRET):
    """A fake request carrying exactly what the gateway would stamp."""
    h = {"x-sysible-user": user, "x-sysible-role": role}
    if auth is not None:
        h["x-sysible-auth"] = auth
    if orgs is not None:
        h["x-sysible-orgs"] = orgs

    class _R:
        headers = h
    return _R()


# --------------------------------------------------------------- the decoder

def test_nothing_asserted_is_not_the_same_as_asserted_nothing():
    assert app_mod._decode_org_roles(None) is None
    assert app_mod._decode_org_roles("") is None
    assert app_mod._decode_org_roles("   ") is None
    assert app_mod._decode_org_roles("-") == {}


def test_pairs_decode_with_their_names_intact():
    got = app_mod._decode_org_roles("Ac%2Cme%3D1=operator,%C3%9Cmlaut=auditor")
    assert got == {"Ac,me=1": "operator", "Ümlaut": "auditor"}


def test_an_unparsable_pair_is_dropped_not_fatal():
    """The identity is already proven; refusing the whole session over one bad
    name turns a cosmetic fault into an outage."""
    assert app_mod._decode_org_roles("good=operator,rubbish,bad=notarole") == \
        {"good": "operator"}


def test_a_role_slep_does_not_know_is_not_invented():
    assert app_mod._decode_org_roles("x=root") == {}


# ------------------------------------------------------- names become SLEP ids

def test_an_asserted_name_maps_to_slep_s_own_id(trust_on, orgs):
    got = app_mod._asserted_org_roles(_req(orgs="TenantA=operator"))
    assert got == {orgs["TenantA"]: "operator"}


def test_a_tenant_slop_knows_and_slep_does_not_grants_nothing(trust_on, orgs):
    got = app_mod._asserted_org_roles(_req(orgs="TenantA=operator,Nowhere=superuser"))
    assert got == {orgs["TenantA"]: "operator"}


@pytest.mark.parametrize("slop,slep", [("superuser", "admin"),
                                       ("operator", "operator"),
                                       ("auditor", "viewer")])
def test_each_slop_role_lands_on_the_slep_role_it_means(trust_on, orgs, slop, slep):
    got = app_mod._asserted_org_roles(_req(orgs=f"TenantB={slop}"))
    assert got == {orgs["TenantB"]: slep}


# ------------------------------------------------------------- the three states

def test_no_assertion_falls_back_to_slep_s_own_teams(trust_on, orgs):
    """A standalone SLEP, or a gateway not yet carrying the header. Falling back
    is what stops a half-finished upgrade locking every tenant out."""
    assert app_mod._asserted_org_roles(_req(orgs=None)) is None


def test_asserted_none_is_honoured_rather_than_fallen_back_from(trust_on, orgs):
    """A membership revoked in SLOP must not keep working off a stale team row."""
    assert app_mod._asserted_org_roles(_req(orgs="-")) == {}


def test_an_unverified_header_asserts_nothing(trust_on, orgs):
    """The tenancy rides on the same proof as the identity. Without the shared
    secret it is a string a client sent."""
    assert app_mod._asserted_org_roles(_req(orgs="TenantA=superuser", auth=None)) is None
    assert app_mod._asserted_org_roles(_req(orgs="TenantA=superuser", auth="wrong")) is None


def test_trust_off_asserts_nothing(monkeypatch, orgs):
    monkeypatch.setattr(app_mod, "_TRUST_GATEWAY_AUTH", False)
    assert app_mod._asserted_org_roles(_req(orgs="TenantA=superuser")) is None


# ------------------------------------------------- and the guards actually use it

def test_the_org_guard_reads_the_assertion(trust_on, orgs):
    import inspect
    src = inspect.getsource(app_mod._effective_org_role)
    assert "_asserted_org_roles" in src
    assert src.index("_asserted_org_roles") < src.index("db.effective_org_role"), \
        "the local teams table is consulted before the assertion"


def test_the_visibility_filter_reads_the_assertion(trust_on, orgs):
    import inspect
    src = inspect.getsource(app_mod._visible_org_ids)
    assert "_asserted_org_roles" in src
    assert src.index("_asserted_org_roles") < src.index("db.orgs_for_user")


def test_a_system_admin_still_sees_everything(trust_on, orgs):
    """Unchanged, and deliberately: a platform superuser is not scoped by tenant."""
    import inspect
    assert "_is_system_admin" in inspect.getsource(app_mod._visible_org_ids)


# ------------------------------------------------------------------ end to end
#
# The decoder and the mapping are machinery; this is the behaviour. A user the
# gateway places in one tenant must see that tenant's projects through the real
# route, and must not reach the other one's by guessing an id.

@pytest.fixture()
def two_tenants(client, orgs):
    """Created through the real API while the bearer session still works -- it
    must be built BEFORE trust_on, which switches SLEP to SSO-only and refuses
    a SLEP-issued token outright. Hence the argument order in every test below."""
    a = client.post("/projects", json={"name": "a-proj", "org_id": orgs["TenantA"]})
    b = client.post("/projects", json={"name": "b-proj", "org_id": orgs["TenantB"]})
    assert a.status_code in (200, 201), a.text
    assert b.status_code in (200, 201), b.text
    return {"a": a.json()["id"], "b": b.json()["id"], **orgs}


def _hdrs(orgs_hdr, user="tenant-op", role="operator"):
    h = {"X-Sysible-User": user, "X-Sysible-Role": role, "X-Sysible-Auth": SECRET}
    if orgs_hdr is not None:
        h["X-Sysible-Orgs"] = orgs_hdr
    return h


def test_a_user_placed_in_one_tenant_sees_only_that_tenant(gw, two_tenants, trust_on):
    r = gw.get("/projects", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text
    ids = {p["id"] for p in r.json()["projects"]}
    assert two_tenants["a"] in ids
    assert two_tenants["b"] not in ids, "the other tenant's project is listed"


def test_the_other_tenants_project_cannot_be_opened_by_id(gw, two_tenants, trust_on):
    r = gw.get(f"/projects/{two_tenants['b']}", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 403, r.text


def test_its_own_tenants_project_opens(gw, two_tenants, trust_on):
    r = gw.get(f"/projects/{two_tenants['a']}", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text


def test_a_revoked_membership_closes_the_door_at_once(gw, two_tenants, trust_on):
    """The header says none. Nothing may be inherited from a local team row --
    this is the whole reason "asserted none" is spelled differently from
    "nothing asserted"."""
    r = gw.get(f"/projects/{two_tenants['a']}", headers=_hdrs("-"))
    assert r.status_code == 403, r.text
    assert gw.get("/projects", headers=_hdrs("-")).json()["projects"] == []


def test_an_auditor_in_a_tenant_may_look_and_not_touch(gw, two_tenants, trust_on):
    pid = two_tenants["a"]
    assert gw.get(f"/projects/{pid}", headers=_hdrs("TenantA=auditor", role="auditor")
                  ).status_code == 200
    assert gw.delete(f"/projects/{pid}", headers=_hdrs("TenantA=auditor", role="auditor")
                     ).status_code == 403


def test_a_platform_superuser_is_not_scoped_by_tenant(gw, two_tenants, trust_on):
    r = gw.get("/projects", headers=_hdrs("-", user="plat-su", role="superuser"))
    ids = {p["id"] for p in r.json()["projects"]}
    assert {two_tenants["a"], two_tenants["b"]} <= ids, r.text
