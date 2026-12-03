"""Is the controller's TLS identity actually usable by the fleet?

THE CERT AND THE ADDRESS ARE DECIDED IN TWO DIFFERENT PLACES AND NOTHING
RECONCILED THEM.

  docker/entrypoint.sh mints the self-signed cert from what the CONTAINER can
  see -- localhost, 127.0.0.1, its own hostname, its own docker-bridge IPs.
  The address agents are told to call comes from Controller Configuration,
  which is the HOST's address and is never any of those.

The result is a controller that looks healthy from every angle: the cert is
valid, the config is saved, the console works (it connects as `controller` or
`localhost`, which the cert DOES cover), and the agent bundle downloads. Then
every remote agent installs cleanly, fails the TLS name check against the
certificate it was told to pin, and crash-loops for ever. Observed as
"0/4 enrolled", four times, on four distributions, with nothing anywhere in the
product saying the word "certificate".

`agent_bundle.cert_uncovered_addresses` now refuses to mint such a bundle, but a
refusal at download time is the LAST place to find out. This module is the
check: it compares, in one pass,

  * the certificate uvicorn serves against every address it must authenticate,
  * the trust anchor handed to new agents against the certificate it is supposed
    to anchor (a stale trust.crt pins agents to a cert that no longer exists),
  * expiry, which breaks a correctly-named cert just as completely.

and `repair()` fixes what it finds. The CLI (`sysiblectl certs`) adds the sides
that live outside this container -- SLEP's pinned copy and the local agent's --
because they are in other containers and on the host.

Everything here is read-only except `repair()`.
"""

from pathlib import Path

from backend import tls_manager
from backend.agent_bundle import (bundle_addresses, cert_uncovered_addresses,
                                  required_cert_addresses, _trust_cert_path,
                                  IN_STACK_NAMES)

# Shown when a cert cannot be parsed at all, so the caller prints something
# truthful instead of an empty field that reads as "fine".
UNREADABLE = "unreadable"


def _leaf(path):
    """The leaf certificate at `path`, or None if it cannot be read/parsed."""
    try:
        from cryptography import x509
        blocks = tls_manager._split_pem_blocks(Path(path).read_bytes(), "CERTIFICATE")
        if not blocks:
            return None
        return x509.load_pem_x509_certificate(blocks[0])
    except Exception:    # noqa: BLE001 - missing, truncated, DER, garbage
        return None


def _san(leaf):
    """(dns_names, ip_strings) from the leaf's SAN, or ([], []) if it has none."""
    try:
        from cryptography import x509
        san = leaf.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        return (sorted(d for d in san.get_values_for_type(x509.DNSName)),
                sorted(str(i) for i in san.get_values_for_type(x509.IPAddress)))
    except Exception:    # noqa: BLE001 - no SAN extension at all
        return ([], [])


def report(config: dict = None) -> dict:
    """Everything the controller itself can say about its TLS identity.

    JSON-able on purpose: `sysiblectl certs` runs this through `docker exec` and
    reads the result, so the logic lives here (testable, one copy) and the shell
    only formats it.

    `problems` is the answer. It is a list of {code, detail} and it is empty when
    there is nothing to fix -- NOT a severity score, because every entry here
    means some part of the fleet cannot complete a TLS handshake.
    """
    from backend.db import get_controller_config
    config = get_controller_config() if config is None else config

    out = {
        "cert_path": str(tls_manager.CERT_FILE),
        "trust_path": str(_trust_cert_path() or ""),
        "installed": False,
        "self_signed": None,
        "fingerprint": "",
        "san_dns": [],
        "san_ips": [],
        "required": required_cert_addresses(config),
        "bundle": list(bundle_addresses(config)),
        "uncovered": [],
        "bundle_uncovered": [],
        "trust_fingerprint": "",
        "expires": "",
        "days_remaining": None,
        "problems": [],
    }

    leaf = _leaf(tls_manager.CERT_FILE)
    if leaf is None:
        out["fingerprint"] = UNREADABLE
        out["problems"].append({
            "code": "no_cert",
            "detail": "there is no readable certificate at %s, so nothing can "
                      "connect over TLS" % out["cert_path"]})
        return out

    meta = tls_manager._cert_metadata(leaf)
    out["installed"] = True
    # current_is_self_signed(), NOT meta["is_self_signed"]: repair() and the
    # Regenerate route gate on that function, and it deliberately fails CLOSED
    # on a cert it cannot read so a transiently-corrupt PKI cert is never
    # regenerated over. Deciding it a second way here let the report offer
    # --fix for a certificate the repair would then refuse to touch.
    out["self_signed"] = tls_manager.current_is_self_signed()
    out["fingerprint"] = meta["sha256_fingerprint"]
    out["expires"] = meta["not_valid_after"]
    out["days_remaining"] = meta["days_remaining"]
    out["san_dns"], out["san_ips"] = _san(leaf)

    # 1. THE ONE THAT STOPS ENROLMENT. Addresses baked into agent bundles that
    #    the pinned cert cannot authenticate: the agent installs and never
    #    registers. Checked against the TRUST anchor, which is what the agent
    #    actually verifies against -- not against server.crt.
    pin = _trust_cert_path()
    if pin:
        out["bundle_uncovered"] = cert_uncovered_addresses(pin, out["bundle"])
        if out["bundle_uncovered"]:
            out["problems"].append({
                "code": "bundle_uncovered",
                "detail": "agent bundles tell hosts to call %s, which this "
                          "certificate does not cover -- every agent will "
                          "install and then fail the TLS name check"
                          % ", ".join(out["bundle_uncovered"])})

    # 2. Addresses the cert must cover but does not, beyond the bundle's: the
    #    console, the BFF and in-cluster callers use these names too.
    out["uncovered"] = cert_uncovered_addresses(tls_manager.CERT_FILE, out["required"])
    extra = [a for a in out["uncovered"] if a not in out["bundle_uncovered"]]
    if extra:
        out["problems"].append({
            "code": "uncovered",
            "detail": "the certificate does not cover %s" % ", ".join(extra)})

    # 3. A trust anchor that no longer anchors this cert. New agents pin a cert
    #    the controller does not serve -- same crash-loop, different cause, and
    #    invisible because BOTH files parse perfectly.
    trust_leaf = _leaf(pin) if pin else None
    if trust_leaf is not None:
        out["trust_fingerprint"] = tls_manager._sha256_fingerprint(trust_leaf)
        if (out["self_signed"]
                and out["trust_fingerprint"] != out["fingerprint"]):
            out["problems"].append({
                "code": "stale_trust",
                "detail": "the trust anchor handed to new agents is not the "
                          "certificate this controller serves, so a freshly "
                          "enrolled agent pins the wrong one"})
    elif pin:
        out["trust_fingerprint"] = UNREADABLE

    # 4. Expiry. A perfectly named cert that has run out fails exactly as hard.
    if meta["is_expired"]:
        out["problems"].append({
            "code": "expired",
            "detail": "the certificate expired on %s" % meta["not_valid_after"]})
    elif meta["days_remaining"] <= 30:
        out["problems"].append({
            "code": "expiring",
            "detail": "the certificate expires in %d day(s), on %s"
                      % (meta["days_remaining"], meta["not_valid_after"])})

    return out


def repair(config: dict = None) -> dict:
    """Reissue the self-signed cert so it covers every required address, re-trust
    this controller's own agent, and restart uvicorn to serve it.

    Refuses on an imported PKI certificate: regenerating would REPLACE the
    admin's real cert with a self-signed one, which is a downgrade dressed up as
    a fix. Reissue that from the CA instead.

    Returns {"fixed": bool, "reason"/"addresses"/...}. The caller restarts
    nothing and re-pins nothing -- it is all done here -- but REMOTE agents still
    have to be re-pointed at the new cert, because a self-signed rotation
    invalidates every pin by design. `sysiblectl certs --fix` does that part.
    """
    from backend.db import get_controller_config
    config = get_controller_config() if config is None else config

    if not tls_manager.current_is_self_signed():
        return {"fixed": False, "reason": "pki",
                "detail": "a custom (PKI) certificate is installed; regenerating "
                          "would replace it with a self-signed one. Reissue it "
                          "from your CA for the addresses listed above."}

    addresses = required_cert_addresses(config)
    # Ignore the in-stack names when asking "is there anything to cover?".
    # They are ALWAYS present now (a cert without them fails verification for
    # every co-located app), so a bare `not addresses` can no longer detect a
    # controller with no configured address: it would quietly reissue a cert
    # covering only the compose aliases and report success, while the fleet still
    # had no address to reach. The existing test caught exactly that.
    if not [a for a in addresses if a not in IN_STACK_NAMES]:
        return {"fixed": False, "reason": "no_address",
                "detail": "the controller has no configured address, so there is "
                          "nothing for a certificate to cover. Set one in "
                          "Controller Configuration first."}

    info = tls_manager.regenerate_self_signed(hostnames=addresses)
    retrusted = tls_manager.refresh_local_agent_trust()
    tls_manager.restart_backend()
    return {"fixed": True, "addresses": addresses,
            "fingerprint": info.get("sha256_fingerprint", ""),
            "local_agent_retrusted": retrusted}


# Codes whose remedy is NOT `--fix`: reissuing a self-signed cert over an
# admin's PKI cert is a downgrade, and a controller with no configured address
# has nothing for any cert to cover.
UNFIXABLE = ("pki", "no_address")


def render(data: dict = None) -> str:
    """report() as tagged lines for `sysiblectl certs`: "TAG\\tTEXT", one per line.

    The shell colours TAG and prints TEXT. All the wording lives here -- on the
    Python side, where a test can read it -- because the last round of this bug
    was invisible for weeks precisely because no component said the word
    "certificate" out loud.

    The last line is always "COUNT\\t<n>" so the caller gets an exit status
    without re-deriving anything.
    """
    data = report() if data is None else data
    out = []
    add = lambda tag, text: out.append("%s\t%s" % (tag, text))   # noqa: E731

    if not data["installed"]:
        add("BAD", "no certificate: %s cannot be read" % data["cert_path"])
        add("COUNT", "1")
        return "\n".join(out)

    kind = "self-signed" if data["self_signed"] else "CA-issued (PKI)"
    add("INFO", "certificate: %s, expires %s (%s day(s) left)"
        % (kind, (data["expires"] or "?")[:10], data["days_remaining"]))
    add("INFO", "  covers: %s" % (", ".join(data["san_dns"] + data["san_ips"]) or "nothing"))
    if data["bundle"]:
        add("INFO", "  agents are told to call: %s" % ", ".join(data["bundle"]))

    codes = {p["code"] for p in data["problems"]}
    for p in data["problems"]:
        add("WARN" if p["code"] == "expiring" else "BAD", p["detail"])
    if not data["problems"]:
        add("OK", "the certificate authenticates every address this controller "
                  "publishes")
    elif data["self_signed"]:
        if not codes - set(UNFIXABLE):
            pass          # nothing --fix can do; the detail already says why
        else:
            add("FIX", "reissue the certificate for %s"
                % ", ".join(data["required"]))
    else:
        add("INFO", "this is a CA-issued certificate, so it cannot be reissued "
                    "here -- get one from your CA covering: %s"
            % ", ".join(data["required"]))

    add("FINGERPRINT", data["fingerprint"])
    add("COUNT", str(len([p for p in data["problems"] if p["code"] != "expiring"])))
    return "\n".join(out)
