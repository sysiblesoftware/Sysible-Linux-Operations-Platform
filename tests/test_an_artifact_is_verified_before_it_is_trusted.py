"""A cached image is only as good as the checksum it was checked against.

artifacts/bin/sysible-artifacts streams each image THROUGH the local cache and
compares its sha256 with the checksum file upstream publishes beside it. That
comparison is the only thing standing between "we have a copy" and "we have the
right copy", so the function deciding it is pure and tested here without a
network or a disk.

The Ubuntu sample below is VERBATIM from
https://cloud-images.ubuntu.com/noble/current/SHA256SUMS (trimmed to a handful of
its 66 lines). Real upstream data, because the format detail that matters -- the
'*' binary marker between the digest and the name -- is exactly the kind of thing
an invented fixture gets wrong in the direction that makes the test pass.

Run: pytest tests/test_an_artifact_is_verified_before_it_is_trusted.py
"""
import importlib.machinery
import importlib.util
import os

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(HERE, "artifacts", "bin", "sysible-artifacts")

# Verbatim, including the single space and the '*'.
UBUNTU = """\
00b9709d33192c8cfb987fd9522e9a035c73fd125c5a479b125b5d26ffafec67 *noble-server-cloudimg-amd64.squashfs
013ae0e6f18948862f66c90ffe1cad79ad0aaa1b8c1b2392bf224fd7632104bf *noble-server-cloudimg-armhf-lxd.tar.xz
04aa61036e4da8d35f23435ceaaa15de4e2cf313057a382818c8718b1e1e2b00 *noble-server-cloudimg-arm64.squashfs
04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94 *noble-server-cloudimg-amd64.img
204cc31acb0cc3400857e4f550d0ee5dec74bbeff989df39d8d4264f2d559ced *noble-server-cloudimg-ppc64el.img
"""
AMD64 = "04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94"


@pytest.fixture(scope="module")
def cli():
    """The CLI has no .py extension, so it needs an explicit source loader --
    and exec'ing the text instead leaves __file__ undefined, which the module
    uses to find its own catalog."""
    loader = importlib.machinery.SourceFileLoader("sysible_artifacts", CLI)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def test_the_binary_marker_format_upstream_actually_uses(cli):
    """Ubuntu writes "<digest> *<name>". A parser expecting two spaces finds
    nothing here, and "finds nothing" must never read as "nothing to check"."""
    assert cli.expected_digest(UBUNTU, "noble-server-cloudimg-amd64.img") == AMD64


def test_the_right_line_out_of_many(cli):
    """Five similar names, four of them wrong. Picking by prefix or by the first
    match would take the squashfs digest for the .img."""
    assert cli.expected_digest(UBUNTU, "noble-server-cloudimg-ppc64el.img") == \
        "204cc31acb0cc3400857e4f550d0ee5dec74bbeff989df39d8d4264f2d559ced"


def test_a_name_the_file_does_not_mention_is_a_refusal_not_a_pass(cli):
    """The case that decides whether an unverifiable download is accepted. An
    upstream that reorganises its checksum file must stop the warm, not sail
    through it."""
    assert cli.expected_digest(UBUNTU, "noble-server-cloudimg-s390x.img") is None


def test_the_bsd_spelling_rocky_uses(cli):
    assert cli.expected_digest(
        "SHA256 (Rocky-9-GenericCloud.latest.x86_64.qcow2) = " + "b" * 64,
        "Rocky-9-GenericCloud.latest.x86_64.qcow2") == "b" * 64


def test_the_plain_two_space_spelling(cli):
    assert cli.expected_digest("c" * 64 + "  image.qcow2", "image.qcow2") == "c" * 64


def test_comments_and_blank_lines_are_not_entries(cli):
    text = "# openSUSE\n\n" + "d" * 64 + "  image.qcow2\n"
    assert cli.expected_digest(text, "image.qcow2") == "d" * 64


def test_a_path_in_the_checksum_file_still_matches_the_name(cli):
    """Some publishers write "./name" or a directory prefix."""
    assert cli.expected_digest("e" * 64 + "  ./images/image.qcow2", "image.qcow2") == "e" * 64


def test_an_uppercase_digest_is_normalised(cli):
    """Compared against hashlib's lowercase hexdigest, so a publisher shouting
    must not read as a mismatch."""
    assert cli.expected_digest("F" * 64 + "  image.qcow2", "image.qcow2") == "f" * 64


# --- the catalog itself -------------------------------------------------------
def _catalog(cli):
    return cli.load_catalog(os.path.join(HERE, "artifacts", "catalog.yaml"))


def test_every_catalog_entry_has_what_warming_needs(cli):
    for e in _catalog(cli)["images"]:
        for key in ("id", "url", "checksum_url", "checksum_name", "upstream", "verified"):
            assert key in e, f"{e.get('id')} has no {key}"
        assert isinstance(e["verified"], bool), e["id"]


def test_catalog_urls_are_relative_so_they_go_THROUGH_the_cache(cli):
    """An absolute upstream URL here would fetch direct and silently never touch
    the cache -- the same failure the nginx config's mirror-redirect handling
    exists to prevent, arriving by a different door."""
    for e in _catalog(cli)["images"]:
        for key in ("url", "checksum_url"):
            assert e[key].startswith("/"), f"{e['id']}.{key} is not cache-relative"
            assert "://" not in e[key], f"{e['id']}.{key} points straight at upstream"


def test_catalog_ids_are_unique(cli):
    ids = [e["id"] for e in _catalog(cli)["images"]]
    assert len(ids) == len(set(ids)), ids
