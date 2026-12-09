"""In integrated mode the gateway was moved onto the apps' network. Nothing else was.

docker-compose.integrated.yml exists for one reason, and says so at the top: the
`-f` that turns the apps into services on this project's network is the `-f` that
repoints the gateway at them, so the easy-to-forget half of the switch cannot be
forgotten. It repoints the gateway. It repoints nothing else.

The gateway is not the only service that dials an app. Flashback and Baseline read
the Controller's enrolled-host list -- Flashback to show hosts that have not
captured yet, Baseline to list the fleet it can declare state for -- and the
Visualizer reads the activity feed of the Controller, SLEP and Connect. All of
them default to host.docker.internal:<port>, which in integrated mode is the
docker bridge gateway, i.e. the HOST, and in integrated mode the apps are services
that deliberately publish no console port there:

  controller  ports: 9000 (agent API) and the portal -- NOT 8800
  slep        expose: 8810  (no host port)
  connect     expose: 8700  (no host port)

So the dial lands on a closed port on the host. Flashback and Baseline report
"could not reach the Controller (ConnectError) -- no host can back anything up",
and the Visualizer shows three of its five sources down, on a platform that is
running perfectly well -- the exact failure the override file was written to
prevent, for every dialler except the one it covers.

This test derives both halves from the compose files, so a service added later is
covered without touching it: what the in-network address of each app IS comes from
the gateway's own override block, and whether the host address could work comes
from the merged `ports` of the app service it names.
"""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BASE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
OVER = yaml.safe_load((ROOT / "docker-compose.integrated.yml").read_text(encoding="utf-8"))

BASE_SVC = BASE.get("services") or {}
OVER_SVC = OVER.get("services") or {}


def _env(service: dict) -> dict:
    """compose `environment:` as a mapping, whichever of the two forms is used."""
    e = (service or {}).get("environment") or {}
    if isinstance(e, list):
        out = {}
        for item in e:
            k, _, v = str(item).partition("=")
            out[k] = v
        return out
    return {k: ("" if v is None else str(v)) for k, v in e.items()}


def _default_of(value: str) -> str:
    """Resolve `${VAR:-default}` to its default.

    That is the value integrated mode actually gets: install.sh --integrated
    writes COMPOSE_PROFILES and COMPOSE_FILE into .env and never writes a
    SLOP_*_UPSTREAM, so nothing supplies the variable. (.env.example sets them to
    the host address, so an operator who copied it gets the host address too --
    the default is the BEST case here, not the worst.)
    """
    v = (value or "").strip()
    if v.startswith("${") and v.endswith("}"):
        inner = v[2:-1]
        for sep in (":-", "-"):
            if sep in inner:
                return inner.split(sep, 1)[1]
        return ""
    return v


# What the gateway's own override block says each app's in-network address is.
# This is the authority: the override is where "the apps are services now" is
# written down, and it writes it for the gateway.
WANTED = {k: str(v) for k, v in _env(OVER_SVC.get("gateway") or {}).items()
          if k.endswith("_UPSTREAM")}


def _published_host_ports(app: str) -> set[int]:
    """Host ports the app service publishes in integrated mode (base + override)."""
    out: set[int] = set()
    for src in (BASE_SVC.get(app) or {}, OVER_SVC.get(app) or {}):
        for p in (src.get("ports") or []):
            # "9000:9000", "172.17.0.1:8770:8080", "${VAR:-8090}:${VAR:-8090}"
            parts = [_default_of(x) for x in str(p).split(":")]
            if len(parts) >= 2 and parts[-2].isdigit():
                out.add(int(parts[-2]))
    return out


def test_the_override_names_an_in_network_address_for_each_app():
    """Guard the guard: if the gateway block stopped naming service addresses
    there would be nothing to compare the other services against, and every
    assertion below would pass by vacuously agreeing with the bug."""
    assert WANTED, "the integrated override sets no SLOP_*_UPSTREAM at all"
    for var, value in WANTED.items():
        host, _, port = value.partition(":")
        assert host in BASE_SVC, f"{var}={value} does not name a compose service"
        assert port.isdigit(), f"{var}={value} has no port"


@pytest.mark.parametrize("var", sorted(WANTED))
def test_the_host_address_cannot_work_in_integrated_mode(var):
    """The premise. Each app's console port is NOT published on the host by the
    integrated stack, so a service left dialling host.docker.internal is dialling
    a closed port -- this is why the override has to reach every dialler and not
    just the gateway."""
    app, _, port = WANTED[var].partition(":")
    published = _published_host_ports(app)
    assert int(port) not in published, (
        f"{app} publishes {port} on the host in integrated mode, so this test's "
        f"premise is stale -- host.docker.internal:{port} would work and the "
        f"assertions below are no longer about anything")


DIALLERS = sorted(
    (svc, var)
    for svc, body in BASE_SVC.items()
    for var in _env(body)
    if var in WANTED
)


def test_there_is_more_than_one_dialler():
    """Without this the parametrize below could silently shrink to the gateway
    alone -- or to nothing -- and still look green."""
    others = {svc for svc, _ in DIALLERS} - {"gateway"}
    assert others, "no service other than the gateway reads a SLOP_*_UPSTREAM"


@pytest.mark.parametrize("svc,var", DIALLERS)
def test_every_service_that_dials_an_app_is_moved_with_the_gateway(svc, var):
    effective = _default_of(_env(OVER_SVC.get(svc) or {}).get(var)
                            or _env(BASE_SVC[svc]).get(var) or "")
    assert effective == WANTED[var], (
        f"in integrated mode {svc} dials {var}={effective or '(unset)'}, "
        f"but the apps are services on this network at {WANTED[var]}. "
        f"host.docker.internal is the host, and the integrated stack publishes "
        f"nothing there for this app.")
