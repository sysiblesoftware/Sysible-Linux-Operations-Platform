"""Connect could not verify the Controller even after re-pinning it.

    certificate verify failed: unable to get local issuer certificate

Trust-on-first-use stored the certificate it was SERVED and handed that to
requests as the CA bundle. A certificate is only a trust anchor when it signed
itself -- which every Controller's did, until the Controller was given a local
CA. From then on the pin was a leaf with no issuer attached, verifiable by
nothing, and re-pinning fetched the same unverifiable leaf again. Reproduced
against real TLS before any of this was written:

    self-signed served, pin it   -> VERIFIES      (how it worked for years)
    CA leaf served,     pin leaf -> unable to get local issuer certificate
    CA leaf served,     pin CA   -> VERIFIES

So Connect pins the CA. That is also what the local CA is FOR: a reissued leaf
stops stranding anyone, which pinning a leaf would undo at every rotation.

The bundle arrives over a connection nothing has verified yet -- the same
assumption trust-on-first-use already makes about the leaf -- so it is accepted
only when it holds a certificate that actually SIGNED the leaf just served. By
signature, not by issuer name: the name only says who claims to have signed it.

Run: pytest tests/test_connect_pins_the_ca_not_the_leaf.py
"""
import datetime

import pytest

from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import backend.controller as c


def _mk(name, issuer=None, issuer_key=None, ca=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subj)
            .issuer_name(issuer.subject if issuer else subj)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .sign(issuer_key or key, hashes.SHA256()))
    return cert, key


def _pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


@pytest.fixture(scope="module")
def pki():
    ca, cakey = _mk("Sysible Local CA", ca=True)
    leaf, _ = _mk("controller", issuer=ca, issuer_key=cakey)
    other_ca, other_key = _mk("Sysible Local CA", ca=True)   # SAME NAME, different key
    selfsigned, _ = _mk("controller")
    return {"ca": ca, "leaf": leaf, "other_ca": other_ca, "selfsigned": selfsigned}


class _Resp:
    def __init__(self, status, body=b""):
        self.status_code, self.content = status, body


def _serving(monkeypatch, body, status=200, boom=False):
    calls = []

    def fake(method, url, *, headers=None, json_body=None, verify=None, timeout=20):
        calls.append({"url": url, "headers": headers, "verify": verify})
        if boom:
            raise RuntimeError("no route to host")
        return _Resp(status, body)
    monkeypatch.setattr(c, "_do_request", fake)
    return calls


# ------------------------------------------------- what gets pinned

def test_a_ca_signed_leaf_pins_the_ca(pki, monkeypatch):
    """THE REPORTED BUG."""
    _serving(monkeypatch, _pem(pki["ca"]).encode())
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got.strip() == _pem(pki["ca"]).strip(), got[:80]


def test_a_self_signed_leaf_still_pins_itself(pki, monkeypatch):
    """Unchanged behaviour for every Controller that has not migrated, and it
    must not even ask: the certificate IS its own anchor."""
    calls = _serving(monkeypatch, b"should not be fetched")
    got = c._trust_anchor("https://controller:9000", _pem(pki["selfsigned"]))
    assert got == _pem(pki["selfsigned"])
    assert calls == [], calls


def test_the_bundle_is_checked_by_signature_not_by_name(pki, monkeypatch):
    """A different CA with the SAME subject name must not be pinned. The issuer
    name says who CLAIMS to have signed it, and this arrives unverified."""
    _serving(monkeypatch, _pem(pki["other_ca"]).encode())
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got == _pem(pki["leaf"]), "pinned a CA that did not sign the leaf"


def test_an_unparseable_leaf_is_not_looked_up(pki, monkeypatch):
    """A cert that will not parse can never be matched against a bundle, so the
    fetch could only cost a round trip and tell us nothing. Found by an existing
    test whose stub counted _do_request calls."""
    calls = _serving(monkeypatch, _pem(pki["ca"]).encode())
    got = c._trust_anchor("https://controller:9000", "-----BEGIN CERTIFICATE-----\n")
    assert got == "-----BEGIN CERTIFICATE-----\n"
    assert calls == [], calls


def test_a_bundle_of_several_picks_the_one_that_signed_it(pki, monkeypatch):
    _serving(monkeypatch, (_pem(pki["other_ca"]) + _pem(pki["ca"])).encode())
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got.strip() == _pem(pki["ca"]).strip()


# ---------------------------------------------- when it cannot be had

@pytest.mark.parametrize("kw", [{"status": 404}, {"status": 401}, {"boom": True}])
def test_an_unreachable_bundle_falls_back_to_the_leaf(pki, monkeypatch, kw):
    """An older Controller, or no key for the route. Pinning the leaf is no
    worse than before and the caller's own error reporting says what failed --
    better than pinning something that was never checked."""
    _serving(monkeypatch, b"", **kw)
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got == _pem(pki["leaf"])


def test_rubbish_in_the_bundle_is_not_pinned(pki, monkeypatch):
    _serving(monkeypatch, b"-----BEGIN CERTIFICATE-----\nnope\n-----END CERTIFICATE-----\n")
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got == _pem(pki["leaf"])


# --------------------------------------------------------- the wiring

def test_it_asks_the_controller_for_its_trust_bundle(pki, monkeypatch):
    calls = _serving(monkeypatch, _pem(pki["ca"]).encode())
    c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert calls[0]["url"] == "https://controller:9000" + c._TRUST_BUNDLE_PATH


def test_no_credential_is_sent_on_the_bootstrap_hop(pki, monkeypatch):
    """The fetch cannot be verified -- establishing trust is what it is FOR --
    so anything sent with it goes to whoever is actually answering.

    An earlier version of this passed Connect's API key, because the route then
    required one. That put a credential on exactly the hop a man in the middle
    owns. The route is public now, so none is needed and none is sent."""
    calls = _serving(monkeypatch, _pem(pki["ca"]).encode())
    c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert calls[0]["headers"] in (None, {}), calls[0]


def test_the_first_connect_path_pins_the_ca_too(pki, monkeypatch):
    """THE PATH THAT HAD NO KEY. Adding a Controller with username and password
    happens before any API key exists, so this is the one that could not work
    while the anchor sat behind authentication -- and it is onboarding, the
    worst place to leave broken."""
    import requests
    url = "https://controller:9000"

    def fake(method, u, *, headers=None, json_body=None, verify=None, timeout=20):
        if u.endswith(c._TRUST_BUNDLE_PATH):
            return _Resp(200, _pem(pki["ca"]).encode())
        if verify is None:                      # the first, unpinned attempt
            raise requests.exceptions.SSLError("certificate verify failed")
        return _Resp(200, b"{}")

    monkeypatch.setattr(c, "_do_request", fake)
    monkeypatch.setattr(c, "_fetch_server_cert", lambda u: _pem(pki["leaf"]))
    monkeypatch.setattr(c, "_ca_path", lambda pem: "/tmp/pinned.pem")

    result, pem = c._with_tofu(
        url, lambda verify: fake("POST", url + "/auth/api-key", verify=verify))
    assert result.status_code == 200
    assert pem.strip() == _pem(pki["ca"]).strip(), pem[:80]


# ---------------------------------------------- when it cannot be had

@pytest.mark.parametrize("kw", [{"status": 404}, {"status": 401}, {"boom": True}])
def test_an_unreachable_bundle_falls_back_to_the_leaf(pki, monkeypatch, kw):
    """An older Controller, or no key for the route. Pinning the leaf is no
    worse than before and the caller's own error reporting says what failed --
    better than pinning something that was never checked."""
    _serving(monkeypatch, b"", **kw)
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got == _pem(pki["leaf"])


def test_rubbish_in_the_bundle_is_not_pinned(pki, monkeypatch):
    _serving(monkeypatch, b"-----BEGIN CERTIFICATE-----\nnope\n-----END CERTIFICATE-----\n")
    got = c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert got == _pem(pki["leaf"])


# --------------------------------------------------------- the wiring

def test_it_asks_the_controller_for_its_trust_bundle(pki, monkeypatch):
    calls = _serving(monkeypatch, _pem(pki["ca"]).encode())
    c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert calls[0]["url"] == "https://controller:9000" + c._TRUST_BUNDLE_PATH


def test_no_credential_is_sent_on_the_bootstrap_hop(pki, monkeypatch):
    """The fetch cannot be verified -- establishing trust is what it is FOR --
    so anything sent with it goes to whoever is actually answering.

    An earlier version of this passed Connect's API key, because the route then
    required one. That put a credential on exactly the hop a man in the middle
    owns. The route is public now, so none is needed and none is sent."""
    calls = _serving(monkeypatch, _pem(pki["ca"]).encode())
    c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert calls[0]["headers"] in (None, {}), calls[0]


def test_the_first_connect_path_pins_the_ca_too(pki, monkeypatch):
    """THE PATH THAT HAD NO KEY. Adding a Controller with username and password
    happens before any API key exists, so this is the one that could not have
    worked while the anchor was behind authentication -- and it is onboarding,
    the worst place to leave broken."""
    served = {"n": 0}

    def fake(method, url, *, headers=None, json_body=None, verify=None, timeout=20):
        if url.endswith(c._TRUST_BUNDLE_PATH):
            return _Resp(200, _pem(pki["ca"]).encode())
        served["n"] += 1
        served["verify"] = verify
        return _Resp(200, b"{}")
    monkeypatch.setattr(c, "_do_request", fake)
    monkeypatch.setattr(c, "_fetch_server_cert", lambda u: _pem(pki["leaf"]))
    pinned = {}
    monkeypatch.setattr(c, "_ca_path", lambda pem: pinned.setdefault("pem", pem) and "/tmp/ca")

    _, pem = c._with_tofu("https://controller:9000",
                          lambda verify: (_ for _ in ()).throw(
                              __import__("requests").exceptions.SSLError("untrusted"))
                          if verify is None else fake("POST", "https://controller:9000/auth/api-key"))
    assert pem.strip() == _pem(pki["ca"]).strip(), pem[:80]


def test_the_bundle_fetch_is_not_itself_verified(pki, monkeypatch):
    """It cannot be: establishing trust is what it is FOR. Which is exactly why
    the signature check above is the thing that makes it safe."""
    calls = _serving(monkeypatch, _pem(pki["ca"]).encode())
    c._trust_anchor("https://controller:9000", _pem(pki["leaf"]))
    assert calls[0]["verify"] is False, calls[0]


def test_the_retry_path_pins_the_anchor_not_the_served_cert():
    """The wiring. _with_tofu used to pin _fetch_server_cert()'s result
    directly, which is the whole bug."""
    src = open(c.__file__.replace(".pyc", ".py")).read()
    i = src.index("def _with_tofu(")
    body = src[i:src.index("\ndef ", i + 10)]
    assert "_trust_anchor(base_url, _fetch_server_cert(base_url)" in body, body[-600:]
