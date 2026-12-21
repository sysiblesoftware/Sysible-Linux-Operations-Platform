"""Ask the Controller to apply a host's desired state.

Baseline does not talk to hosts. The Controller holds the only authenticated
channel to every enrolled agent, so "Apply now" in this console is a request TO
the Controller, not an action on a host.

IDENTITY. The caller's OWN identity, as the SLOP gateway asserted it, is
re-stamped onto the upstream request along with the shared secret — never
anything the browser sent us. The Controller then applies its own RBAC to the
real human, so this cannot be used to configure a host you could not already
configure. Exactly the rule Flashback's controller client follows.

Never raises. A Controller that is down costs the button, not the page.
"""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import quote

# DEFENSIVE, for the same reason Flashback's is: this module is one BUTTON. A
# missing dependency must never stop Baseline serving — that exact mistake once
# made every Flashback page a 502 at the gateway.
try:
    import httpx
except ImportError:                                  # pragma: no cover
    httpx = None

_log = logging.getLogger("sysible.baseline")

_CONTROLLER = os.getenv("SLOP_CONTROLLER_UPSTREAM", "host.docker.internal:8800")
_SSO_SECRET = os.getenv("SYSIBLE_SSO_SHARED_SECRET", "")
# TWO timeouts, because the two calls this module makes are nothing alike.
#
# Reading the fleet is a database query at the far end and 20s is generous. An
# APPLY runs salt-call on the host, over the agent channel, and does not answer
# until it has finished — the Controller allows up to 60s for a single agent
# task, and a state that installs packages uses it. So 20s here gave up on work
# that was still running and reported "the Controller is unreachable", which is
# the worst answer available: it happened, and the console said it failed.
#
# The ceiling is per HOST now (the console sends one request each), so this is
# "how long may one host take", not "how long may the fleet take".
_TIMEOUT = 20.0
_APPLY_TIMEOUT = float(os.getenv("SYSIBLE_BASELINE_APPLY_TIMEOUT_S", "180"))
# Installing a package is minutes on a cold metadata cache, not the seconds an
# apply takes. Sharing the apply timeout meant the console gave up while the
# install was still going and told the operator it had failed.
_INSTALL_TIMEOUT = float(os.getenv("SYSIBLE_BASELINE_INSTALL_TIMEOUT_S", "900"))
# Preparing the FLEET: the Controller installs in parallel, so this is not
# nine times the single-host budget — but it is more than one of them, because
# the slowest host decides when the batch is done.
_PREPARE_TIMEOUT = float(os.getenv("SYSIBLE_BASELINE_PREPARE_TIMEOUT_S", "1200"))

# What the Controller accepts as a host id, plus our env: form. Anything else is
# refused HERE rather than interpolated into a URL.
_TARGET_RE = re.compile(r"^(env:)?[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def configured() -> bool:
    return bool(httpx and _SSO_SECRET and _CONTROLLER)


def _url() -> str:
    """The Controller's base url. HTTPS unless told otherwise.

    The Controller serves its own self-signed cert — `uvicorn webgui.server:app`
    on :8800 is TLS, which is why the gateway proxies to it as https:// with
    tls_insecure_skip_verify, and why Flashback's client does the same.

    This used to read `https:// if ":443" in upstream else http://`, so the
    default upstream (host.docker.internal:8800) was addressed as PLAIN HTTP.
    Sending a plaintext request to a TLS listener gets the connection closed
    mid-request, which surfaces as httpx.RemoteProtocolError — reported on the
    console as "could not reach the Controller (RemoteProtocolError)". It looked
    like a network or firewall problem; the Controller was up the whole time and
    answering the gateway perfectly well on the same port.

    It cost both of this module's calls, not just one: the host list AND Apply.
    """
    u = (_CONTROLLER or "").strip().rstrip("/")
    return u if u.startswith(("http://", "https://")) else f"https://{u}"


def list_targets(identity) -> tuple[list, list, str | None]:
    """(hosts, environments, note) — what an operator can assign a state TO.

    The assign box used to be a free-text field you typed a host id into, which
    means knowing the fleet by heart and getting it exactly right: a typo
    assigns a state to a host that does not exist, and nothing says so until
    somebody notices the host was never configured.

    Baseline does not know the fleet — the Controller does, and this is the
    same host list its own console uses. Both agent and SSH hosts are offered,
    because the Controller dispatches a Baseline apply over either.

    Never raises, and a note rather than an error: a Controller that is down
    costs the LIST, not the ability to assign. The console keeps its free-text
    box for exactly that case.
    """
    if not configured():
        return [], [], unavailable_reason()
    headers = {"Accept": "application/json",
               "X-Sysible-Auth": _SSO_SECRET,
               "X-Sysible-User": identity.user,
               "X-Sysible-Role": identity.role}
    try:
        with httpx.Client(timeout=_TIMEOUT, verify=False, follow_redirects=False) as c:
            r = c.get(f"{_url()}/api/hosts", headers=headers)
    except Exception as e:
        return [], [], (f"could not reach the Controller ({type(e).__name__}), so this "
                        "is the fleet it knows about rather than a list — type the "
                        "target instead")
    if r.status_code in (401, 403):
        return [], [], (f"the Controller did not permit a host list for role "
                        f"'{identity.role}' — type the target instead")
    if r.status_code >= 400:
        return [], [], (f"the Controller returned HTTP {r.status_code} for its host "
                        "list — type the target instead")
    try:
        data = r.json()
    except Exception:
        return [], [], "the Controller returned a malformed host list"
    rows = (data or {}).get("hosts") if isinstance(data, dict) else data
    hosts, envs = [], set()
    for h in rows or []:
        if not isinstance(h, dict):
            continue
        hid = str(h.get("id") or "").strip()
        if not hid or not _TARGET_RE.match(hid):
            # A host the Controller would accept but this service would refuse
            # to build a URL from is not one to offer.
            continue
        env = str(h.get("environment") or "").strip()
        if env and _TARGET_RE.match(f"env:{env}"):
            envs.add(env)
        hosts.append({"id": hid, "label": str(h.get("label") or hid),
                      "environment": env, "kind": str(h.get("kind") or ""),
                      "address": str(h.get("address") or ""),
                      "online": h.get("online")})
    hosts.sort(key=lambda h: ((h["environment"] or "~").lower(), h["label"].lower()))
    return hosts, sorted(envs, key=str.lower), None


def unavailable_reason() -> str | None:
    if httpx is None:                                # pragma: no cover
        return ("this build of Baseline has no HTTP client, so it cannot ask the "
                "Controller anything")
    if not _SSO_SECRET:
        return ("Baseline has no SLOP shared secret, so it cannot prove to the "
                "Controller who is asking. Re-run install.sh.")
    if not _CONTROLLER:                              # pragma: no cover
        return "no Controller address is configured"
    return None


def request_install_salt(identity, host_id: str) -> tuple[bool, str]:
    """(ok, message). Ask the Controller to put Salt on one host.

    A HOST ID, AND NOTHING ELSE. Baseline does not build the install command or
    send one: the Controller owns the only authenticated root channel to the
    fleet and builds every command it runs. Posting shell to it from here would
    make this service a second root on every managed host, which is precisely
    the thing its own updater refuses to allow.

    Slower than everything else Baseline asks for — a cold package cache on a
    distribution that has to fetch metadata first is minutes, not seconds — so
    it gets its own budget rather than the apply timeout.
    """
    if not _TARGET_RE.match(host_id or ""):
        return False, "That host name is not one this controller would accept."
    if host_id.startswith("env:"):
        # One host at a time. "Install Salt on a whole environment" is a
        # reasonable thing to want and a different thing to build: it needs the
        # per-host reporting the apply panel does, not one timeout covering
        # sixteen package managers.
        return False, "Install Salt on one host at a time."
    if httpx is None:
        return False, ("Baseline cannot reach the Controller from this build "
                       "(httpx is missing).")
    if not _SSO_SECRET:
        return False, ("Baseline has no SLOP shared secret, so it cannot prove "
                       "to the Controller who is asking. Re-run install.sh.")
    try:
        with httpx.Client(timeout=_INSTALL_TIMEOUT, verify=False) as c:
            r = c.post(f"{_url()}/api/host/{quote(host_id, safe='')}"
                       "/baseline-install-salt",
                       json={},
                       headers={"X-Sysible-User": identity.user,
                                "X-Sysible-Role": identity.role,
                                "X-Sysible-Auth": _SSO_SECRET})
    except Exception as e:
        if "Timeout" in type(e).__name__:
            return False, (f"The install did not finish within "
                           f"{int(_INSTALL_TIMEOUT)}s. It is still running on "
                           "the host — check again in a moment rather than "
                           "starting a second one.")
        return False, f"The Controller is unreachable ({type(e).__name__})."
    if r.status_code == 404:
        return False, f"The Controller does not know a host called {host_id!r}."
    if r.status_code in (401, 403):
        return False, "The Controller refused this request for your account."
    if r.status_code >= 400:
        try:
            return False, (r.json() or {}).get("detail") or f"HTTP {r.status_code}."
        except Exception:
            return False, f"The Controller returned HTTP {r.status_code}."
    try:
        body = r.json() or {}
    except Exception:
        body = {}
    return bool(body.get("ok")), (body.get("detail") or "Salt installed.")


def request_prepare(identity, host_ids) -> tuple[bool, dict | str]:
    """(ok, payload). Ask the Controller to prepare hosts for Baseline.

    HOST NAMES, AND NOTHING ELSE — the same contract as request_install_salt:
    the Controller owns the only authenticated root channel to the fleet and
    builds every command it runs. Posting shell to it from here would make this
    service a second root on every managed host.

    Empty `host_ids` means every host the Controller knows, which is what the
    enrollment button sends: "prepare the fleet" is the question being asked,
    and making the console enumerate the fleet first would just be a second,
    staler copy of the Controller's own inventory.

    Generous timeout: this is a package install across a fleet with possibly
    cold metadata caches, in parallel at the far end.
    """
    ids = [str(h) for h in (host_ids or []) if str(h).strip()]
    for h in ids:
        if not _TARGET_RE.match(h):
            return False, f"{h!r} is not a host name this controller would accept."
    if httpx is None:
        return False, ("Baseline cannot reach the Controller from this build "
                       "(httpx is missing).")
    if not _SSO_SECRET:
        return False, ("Baseline has no SLOP shared secret, so it cannot prove "
                       "to the Controller who is asking. Re-run install.sh.")
    try:
        with httpx.Client(timeout=_PREPARE_TIMEOUT, verify=False) as c:
            r = c.post(f"{_url()}/api/baseline/prepare",
                       json={"hosts": ids},
                       headers={"X-Sysible-User": identity.user,
                                "X-Sysible-Role": identity.role,
                                "X-Sysible-Auth": _SSO_SECRET})
    except Exception as e:
        _log.warning("prepare failed: %s: %s", type(e).__name__, e)
        if "Timeout" in type(e).__name__:
            return False, (f"Preparing the hosts did not finish within "
                           f"{int(_PREPARE_TIMEOUT)}s. The installs are still "
                           "running \u2014 wait and apply again rather than "
                           "starting a second round.")
        return False, f"The Controller is unreachable ({type(e).__name__})."
    if r.status_code in (401, 403):
        _log.warning("prepare -> HTTP %s (refused for this account)", r.status_code)
        return False, "The Controller refused this request for your account."
    if r.status_code >= 400:
        try:
            detail = (r.json() or {}).get("detail") or f"HTTP {r.status_code}."
        except Exception:
            detail = f"The Controller returned HTTP {r.status_code}."
        _log.warning("prepare -> HTTP %s: %s", r.status_code,
                     " ".join(str(detail).split())[:300])
        return False, detail
    try:
        payload = r.json() or {}
    except Exception:
        _log.warning("prepare -> HTTP %s with a malformed body", r.status_code)
        return False, "The Controller returned a malformed reply."
    # Per-host, and only the ones that did not work: a log that repeats every
    # success is a log nobody scrolls to the end of.
    _log.info("prepare -> prepared %s of %s%s", payload.get("prepared"),
              payload.get("total"),
              "".join(f"; {x.get('host')}: "
                      f"{' '.join(str(x.get('detail') or '').split())[:160]}"
                      for x in (payload.get("results") or []) if not x.get("ok")))
    return True, payload


def request_apply(identity, target: str, preview: bool = False) -> tuple[bool, str]:
    """(ok, message). Asks the Controller to run this target's desired state."""
    if not _TARGET_RE.match(target or ""):
        return False, "That target name is not one this controller would accept."
    if httpx is None:
        return False, ("Baseline cannot reach the Controller from this build "
                       "(httpx is missing), so Apply has to be run from the "
                       "Controller's own console.")
    if not _SSO_SECRET:
        return False, ("Baseline has no SLOP shared secret, so it cannot prove "
                       "to the Controller who is asking. Re-run install.sh.")
    url = _url()
    try:
        with httpx.Client(timeout=_APPLY_TIMEOUT, verify=False) as c:
            r = c.post(f"{url}/api/host/{quote(target, safe='')}/baseline-apply",
                       json={"preview": bool(preview)},
                       headers={"X-Sysible-User": identity.user,
                                "X-Sysible-Role": identity.role,
                                "X-Sysible-Auth": _SSO_SECRET})
    except Exception as e:
        # A timeout is not unreachability, and saying so sends the operator to
        # look at the wrong thing. The work is still running on the host when
        # this happens — the Controller does not stop because we stopped
        # waiting — so the message has to say that too, or the next thing they
        # do is run it again.
        _log.warning("apply %s failed: %s: %s", target, type(e).__name__, e)
        if "Timeout" in type(e).__name__:
            return False, (f"{target} did not finish within "
                           f"{int(_APPLY_TIMEOUT)}s. The Controller is still "
                           "running it — check the run list in a moment rather "
                           "than applying again.")
        return False, f"The Controller is unreachable ({type(e).__name__})."
    if r.status_code == 404:
        return False, (f"The Controller does not know a host called {target!r}, "
                       "or it is not running a build that supports Baseline yet.")
    if r.status_code in (401, 403):
        return False, "The Controller refused this request for your account."
    if r.status_code >= 400:
        try:
            return False, (r.json() or {}).get("detail") or f"HTTP {r.status_code}."
        except Exception:
            return False, f"The Controller returned HTTP {r.status_code}."
    try:
        body = r.json() or {}
    except Exception:
        body = {}
    _log.info("apply %s -> HTTP %s: %s", target, r.status_code,
              " ".join(str(body.get("detail") or "").split())[:300])
    return True, body.get("detail") or ("Preview requested." if preview
                                        else "Apply requested.")
