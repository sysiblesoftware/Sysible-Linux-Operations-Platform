"""The diagram store: what it accepts, what it refuses, and what it will not lose.

Visualizer stores exactly one thing, so the whole of its persistence risk is in
this file. Three of these tests exist because the code was wrong first:

  * SAVING TWICE IN ONE SECOND. The conflict check was written against
    `updated_at`, and the smoke test walked straight through it: both saves
    landed in the same second, the timestamp had not moved, so the stale save
    matched and overwrote. It is a revision counter now, and
    test_two_saves_in_the_same_second_still_conflict is that bug.

  * UNREADABLE JSON ON DISK is a bug, not a caller error, and must not 500 the
    whole list. The diagram comes back empty and flagged, so an operator sees a
    damaged diagram rather than a blank page or a stack trace.

  * SIZE IS CHECKED ON WHAT GETS WRITTEN, not on what was posted. Those differ
    once the document is re-serialised, and the one that matters is the one that
    lands on the volume.

Run: pytest visualizer/tests/
"""
import json
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


@pytest.fixture()
def store(tmp_path, monkeypatch):
    import backend.diagrams as d
    monkeypatch.setattr(d, "DB_PATH", str(tmp_path / "diagrams.db"))
    d.init_db()
    return d


# ------------------------------------------------------------------- naming

def test_a_diagram_keeps_the_name_it_was_given(store):
    made = store.create_diagram("Edge network", "dana")
    assert made["name"] == "Edge network"
    assert store.get_diagram(made["id"])["name"] == "Edge network"


@pytest.mark.parametrize("name", ["", "   ", "\t"])
def test_a_nameless_diagram_is_refused(store, name):
    with pytest.raises(store.DiagramError, match="needs a name"):
        store.create_diagram(name, "dana")


def test_a_name_is_one_line(store):
    """A newline in a name breaks the list and every export's title."""
    with pytest.raises(store.DiagramError, match="control characters"):
        store.create_diagram("Edge\nnetwork", "dana")


def test_an_enormous_name_is_refused(store):
    with pytest.raises(store.DiagramError):
        store.create_diagram("x" * (store.MAX_NAME + 1), "dana")


def test_a_name_is_trimmed_not_rejected(store):
    assert store.create_diagram("  Edge network  ", "dana")["name"] == "Edge network"


# ---------------------------------------------------------------- documents

def test_the_shapes_come_back_exactly_as_they_went_in(store):
    doc = {"shapes": [{"id": "s1", "x": 10, "y": 20, "w": 160, "h": 70,
                       "label": "Firewall", "kind": "box"}],
           "edges": [{"from": "s1", "to": "s2", "label": "trunk"}],
           "view": {"zoom": 1.25, "panX": -40}}
    made = store.create_diagram("Edge", "dana", doc)
    assert store.get_diagram(made["id"])["doc"] == doc


def test_an_unknown_top_level_key_is_dropped_not_stored(store):
    """The key list IS the contract. Storing whatever a client sends makes the
    document shape unknowable a version later."""
    made = store.create_diagram("Edge", "dana",
                                {"shapes": [], "mystery": {"anything": 1}})
    assert "mystery" not in store.get_diagram(made["id"])["doc"]


@pytest.mark.parametrize("doc", [[], "a string", 7])
def test_a_document_that_is_not_an_object_is_refused(store, doc):
    with pytest.raises(store.DiagramError, match="must be an object"):
        store.create_diagram("Edge", "dana", doc)


@pytest.mark.parametrize("key", ["shapes", "edges"])
def test_shapes_and_edges_must_be_lists(store, key):
    with pytest.raises(store.DiagramError, match="must be a list"):
        store.create_diagram("Edge", "dana", {key: {"not": "a list"}})


def test_a_missing_document_is_an_empty_diagram_not_an_error(store):
    """Creating a diagram and then drawing on it is the normal order."""
    assert store.get_diagram(store.create_diagram("Edge", "dana")["id"])["doc"] == {}


def test_a_document_over_the_size_cap_is_refused(store):
    big = {"shapes": [{"id": str(i), "label": "x" * 200} for i in range(20000)]}
    with pytest.raises(store.DiagramError, match="larger than"):
        store.create_diagram("Edge", "dana", big)


def test_the_cap_is_measured_on_what_would_be_written(store, monkeypatch):
    """Not on the posted bytes. A document padded with whitespace and unknown
    keys shrinks on the way in, and the limit is about the volume."""
    monkeypatch.setattr(store, "MAX_DOC_BYTES", 200)
    doc = {"shapes": [{"id": "s1"}], "ignored": "y" * 5000}
    assert store.create_diagram("Edge", "dana", doc)["id"]


def test_a_document_that_cannot_be_serialised_says_so(store):
    with pytest.raises(store.DiagramError, match="cannot be stored"):
        store.create_diagram("Edge", "dana", {"shapes": [{"when": {1, 2}}]})


# -------------------------------------------------------- the conflict check

def test_a_save_bumps_the_revision(store):
    made = store.create_diagram("Edge", "dana")
    assert made["rev"] == 1
    assert store.save_diagram(made["id"], "Edge", {"shapes": []}, "dana")["rev"] == 2


def test_a_stale_revision_is_refused(store):
    made = store.create_diagram("Edge", "dana")
    store.save_diagram(made["id"], "Edge", {"shapes": [{"id": "a"}]}, "dana",
                       if_rev=made["rev"])
    with pytest.raises(store.Conflict):
        store.save_diagram(made["id"], "Edge", {"shapes": []}, "erin",
                           if_rev=made["rev"])


def test_two_saves_in_the_same_second_still_conflict(store):
    """THE BUG THIS FILE EXISTS FOR.

    The check was `updated_at` first. Two people editing at once is exactly the
    case it guards, and exactly the case where both saves land in the same
    second -- so the second one matched the timestamp it had loaded and erased
    the first with no error. A counter has no granularity to fall through.
    """
    made = store.create_diagram("Edge", "dana")
    first = store.save_diagram(made["id"], "Edge", {"shapes": [{"id": "dana"}]},
                               "dana", if_rev=made["rev"])
    assert first["updated_at"] == made["updated_at"], (
        "this test is meaningless unless both writes are in the same second")
    with pytest.raises(store.Conflict):
        store.save_diagram(made["id"], "Edge", {"shapes": [{"id": "erin"}]},
                           "erin", if_rev=made["rev"])
    assert store.get_diagram(made["id"])["doc"]["shapes"][0]["id"] == "dana", (
        "the losing save overwrote the winning one")


def test_the_conflict_says_which_revision_is_current(store):
    made = store.create_diagram("Edge", "dana")
    store.save_diagram(made["id"], "Edge", {}, "dana", if_rev=1)
    with pytest.raises(store.Conflict, match="revision 2"):
        store.save_diagram(made["id"], "Edge", {}, "erin", if_rev=1)


def test_omitting_the_revision_overwrites_on_purpose(store):
    """A client that never loaded the diagram -- an import, a script -- has no
    revision to send and means "whatever is there"."""
    made = store.create_diagram("Edge", "dana")
    store.save_diagram(made["id"], "Edge", {"shapes": [{"id": "a"}]}, "dana")
    assert store.save_diagram(made["id"], "Edge", {"shapes": []}, "erin")["rev"] == 3


def test_a_rename_also_bumps_the_revision(store):
    """Otherwise an editor that renamed and an editor that drew could each
    believe they were current."""
    made = store.create_diagram("Edge", "dana")
    assert store.rename_diagram(made["id"], "Edge network", "dana")["rev"] == 2


# ----------------------------------------------------------------- damaged

def test_unreadable_json_on_disk_is_flagged_not_fatal(store):
    made = store.create_diagram("Edge", "dana")
    with sqlite3.connect(store._path()) as c:
        c.execute("UPDATE diagrams SET doc='{not json' WHERE id=?", (made["id"],))
    got = store.get_diagram(made["id"])
    assert got["damaged"] is True
    assert got["doc"] == {}
    assert got["name"] == "Edge", "the row is still readable even if its document is not"


def test_a_damaged_diagram_does_not_break_the_list(store):
    store.create_diagram("Fine", "dana")
    bad = store.create_diagram("Broken", "dana")
    with sqlite3.connect(store._path()) as c:
        c.execute("UPDATE diagrams SET doc='{' WHERE id=?", (bad["id"],))
    assert len(store.list_diagrams()) == 2


# -------------------------------------------------------------------- limits

def test_the_number_of_diagrams_is_capped(store, monkeypatch):
    monkeypatch.setattr(store, "MAX_DIAGRAMS", 2)
    store.create_diagram("one", "dana")
    store.create_diagram("two", "dana")
    with pytest.raises(store.DiagramError, match="limit"):
        store.create_diagram("three", "dana")


def test_the_cap_is_a_ceiling_not_a_wall_after_a_delete(store, monkeypatch):
    monkeypatch.setattr(store, "MAX_DIAGRAMS", 1)
    made = store.create_diagram("one", "dana")
    store.delete_diagram(made["id"])
    assert store.create_diagram("two", "dana")["id"]


# ----------------------------------------------------------------- the rest

def test_deleting_one_leaves_the_others(store):
    a = store.create_diagram("a", "dana")
    b = store.create_diagram("b", "dana")
    assert store.delete_diagram(a["id"]) is True
    assert [d["name"] for d in store.list_diagrams()] == ["b"]
    assert store.get_diagram(a["id"]) is None
    assert store.get_diagram(b["id"]) is not None


def test_deleting_what_is_not_there_says_so_rather_than_raising(store):
    assert store.delete_diagram(999) is False


def test_saving_what_is_not_there_is_refused(store):
    with pytest.raises(store.DiagramError, match="no such diagram"):
        store.save_diagram(999, "Edge", {}, "dana")


def test_the_list_is_most_recently_changed_first(store):
    """And within the same second, which is when it was wrong.

    Ordering by a seconds timestamp put these in id order -- so saving the
    older diagram did not move it to the top, and the list quietly stopped
    meaning what it says. Same granularity as the conflict bug above; separate
    column, because updated_at is what a person reads.
    """
    a = store.create_diagram("a", "dana")
    b = store.create_diagram("b", "dana")
    store.save_diagram(a["id"], "a", {"shapes": []}, "dana")

    names = [d["name"] for d in store.list_diagrams()]
    assert names == ["a", "b"], names
    assert store.get_diagram(a["id"])["updated_at"] == b["updated_at"], (
        "this test is meaningless unless both landed in the same second")


def test_who_touched_it_is_recorded(store):
    made = store.create_diagram("Edge", "dana")
    assert made["created_by"] == "dana"
    assert store.save_diagram(made["id"], "Edge", {}, "erin")["updated_by"] == "erin"
    assert store.get_diagram(made["id"])["created_by"] == "dana", (
        "a save rewrote who created it")
