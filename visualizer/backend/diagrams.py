"""Sysible Visualizer — stored architecture diagrams.

THIS IS THE FILE THAT ENDED VISUALIZER'S READ-ONLY CONTRACT, so it starts by
saying why and what came with it.

Everything else here is fetched live from the app that owns it and forgotten.
A hand-drawn diagram has no owning app: the firewall, the ISP, the office and
the boxes somebody drew around them exist nowhere in the fleet, so there is
nothing to re-fetch them from. Asked for as "I want to be able to draw and
export architectural diagrams", which cannot be done without somewhere to keep
them.

tests/test_the_visualizer_only_reads.py named the three things that stop being
correct the moment the first mutating route appears -- no write guard, no role
floor, no CSRF defence -- and said the failure would be silent. So:

  * every route that reaches this module goes through app._require_writer,
    which is identity.Identity.can_write: superuser or operator, never auditor.
    That machinery was already in identity.py, written for Flashback and unused
    here; this is what it was for.
  * the cross-origin question is answered the way Flashback answers it for the
    same gateway: these are JSON endpoints, so a form POST from another origin
    cannot reach them, and a fetch() that could carries a Content-Type that
    forces a CORS preflight the gateway does not answer.
  * reads are still open to auditors. Looking at a diagram is reading.

What a diagram IS, on disk: one row, one JSON document. Deliberately opaque to
SQL -- this is a handful of shapes, not something to query across -- so adding a
shape type is a client change and no migration. The schema below pins only what
the server has to understand: who owns it, when it changed, and that it is not
unbounded.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

DATA_DIR = os.getenv("SYSIBLE_VISUALIZER_DATA_DIR", "/data")
DB_PATH = os.getenv("SYSIBLE_VISUALIZER_DB_PATH", "")

# A diagram is shapes and lines, not a dataset. 2 MB is far more than a drawing
# anyone will make by hand and far less than a browser can fill a volume with by
# posting in a loop. Enforced on the SERIALISED document, because that is what
# actually lands on disk.
MAX_DOC_BYTES = int(os.getenv("SYSIBLE_VISUALIZER_MAX_DOC_BYTES", str(2 * 1024 * 1024)))
MAX_NAME = 120
# Stops one account filling the volume with empty diagrams. Generous: this is a
# ceiling on accidents and runaway scripts, not a quota anyone should meet.
MAX_DIAGRAMS = int(os.getenv("SYSIBLE_VISUALIZER_MAX_DIAGRAMS", "500"))

# The only top-level keys a stored document may carry. An unknown key is dropped
# rather than refused, so an older server keeps working against a newer client --
# but it is dropped rather than stored, so this list stays the whole contract.
_DOC_KEYS = ("shapes", "edges", "view")


class DiagramError(ValueError):
    """Something the caller can fix, and the message says what."""


class Conflict(DiagramError):
    """Somebody else saved while this editor was open.

    Last-write-wins would be silent: two people with the same diagram open, and
    whoever saves second erases the other's work with no sign that anything was
    lost. The client sends back the `rev` it loaded; a mismatch comes here
    rather than overwriting.

    A COUNTER, NOT A TIMESTAMP. This was written against `updated_at` first and
    the smoke test walked straight through it: both saves landed in the same
    second, the timestamp had not changed, so the stale save matched and
    overwrote. Seconds are too coarse for the exact case this exists for -- two
    people editing at once -- and a timestamp is also hostage to clock skew and
    NTP steps. A counter that only ever goes up has none of those problems.
    """


def _path() -> str:
    return DB_PATH or os.path.join(DATA_DIR, "diagrams.db")


def _db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_path()) or ".", exist_ok=True)
    c = sqlite3.connect(_path(), timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db() -> None:
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS diagrams (
            id          INTEGER PRIMARY KEY,
            name        TEXT NOT NULL,
            doc         TEXT NOT NULL,
            created_at  INTEGER NOT NULL,
            created_by  TEXT NOT NULL DEFAULT '',
            updated_at  INTEGER NOT NULL,
            updated_by  TEXT NOT NULL DEFAULT '',
            rev         INTEGER NOT NULL DEFAULT 1,
            -- Ordering only, and separate from updated_at on purpose. The list
            -- promises "most recently changed first", and a seconds timestamp
            -- cannot keep that promise for two diagrams saved in the same
            -- second -- the same granularity that let a stale save overwrite a
            -- fresh one before `rev` replaced it. updated_at stays in seconds
            -- because it is what a person reads; this is what the sort reads.
            seq         INTEGER NOT NULL DEFAULT 0
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS diagrams_seq ON diagrams(seq DESC)")


def _next_seq(c: sqlite3.Connection) -> int:
    """The next ordering number, read inside the caller's transaction so two
    concurrent writers cannot be handed the same one."""
    return int(c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM diagrams").fetchone()[0])


# ----------------------------------------------------------------- validation
def clean_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise DiagramError("a diagram needs a name")
    if len(name) > MAX_NAME:
        raise DiagramError(f"that name is longer than {MAX_NAME} characters")
    # Control characters would make the name unprintable in the list and in an
    # export's title. Tab and newline included: a name is one line.
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise DiagramError("a name cannot contain control characters")
    return name


def clean_doc(doc) -> str:
    """Normalise a posted document to the string that gets stored.

    Accepts the parsed object the route hands over. Returns compact JSON, with
    unknown top-level keys dropped and the size checked against what will
    actually be written -- not against what was sent, which can differ once
    re-serialised.
    """
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise DiagramError("a diagram document must be an object")
    kept = {k: doc[k] for k in _DOC_KEYS if k in doc}
    for key in ("shapes", "edges"):
        if key in kept and not isinstance(kept[key], list):
            raise DiagramError(f"'{key}' must be a list")
    if "view" in kept and not isinstance(kept["view"], dict):
        raise DiagramError("'view' must be an object")
    try:
        text = json.dumps(kept, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise DiagramError("that diagram cannot be stored: " + str(exc)) from exc
    if len(text.encode("utf-8")) > MAX_DOC_BYTES:
        raise DiagramError(
            f"that diagram is larger than the {MAX_DOC_BYTES // 1024} KB limit")
    return text


def _row(r: sqlite3.Row, with_doc: bool = False) -> dict:
    out = {"id": r["id"], "name": r["name"], "rev": r["rev"],
           "created_at": r["created_at"], "created_by": r["created_by"],
           "updated_at": r["updated_at"], "updated_by": r["updated_by"]}
    if with_doc:
        try:
            out["doc"] = json.loads(r["doc"])
        except ValueError:
            # Unreadable JSON on disk is a bug, not a caller error. Hand back an
            # empty diagram and SAY SO rather than 500 -- an operator can then
            # see the diagram exists and is damaged instead of a blank page.
            out["doc"] = {}
            out["damaged"] = True
    return out


# -------------------------------------------------------------------- the API
def list_diagrams() -> list[dict]:
    with _db() as c:
        return [_row(r) for r in c.execute(
            "SELECT * FROM diagrams ORDER BY seq DESC, id DESC")]


def get_diagram(diagram_id: int) -> dict | None:
    with _db() as c:
        r = c.execute("SELECT * FROM diagrams WHERE id=?", (diagram_id,)).fetchone()
    return _row(r, with_doc=True) if r else None


def create_diagram(name: str, by: str, doc=None) -> dict:
    name, text, now = clean_name(name), clean_doc(doc), int(time.time())
    with _db() as c:
        n = c.execute("SELECT COUNT(*) FROM diagrams").fetchone()[0]
        if n >= MAX_DIAGRAMS:
            raise DiagramError(
                f"there are already {n} diagrams, which is the limit. "
                "Delete one before making another.")
        cur = c.execute(
            "INSERT INTO diagrams(name,doc,created_at,created_by,updated_at,"
            "updated_by,seq) VALUES(?,?,?,?,?,?,?)",
            (name, text, now, by, now, by, _next_seq(c)))
        new_id = cur.lastrowid
    return get_diagram(new_id)


def save_diagram(diagram_id: int, name: str, doc, by: str,
                 if_rev: int | None = None) -> dict:
    """Overwrite one diagram and bump its revision.

    `if_rev` is the rev the editor loaded. When it is given and no longer
    matches, this raises Conflict rather than overwriting. Omitting it is an
    explicit "overwrite whatever is there", which is what a client that never
    loaded the diagram wants -- an import, or a scripted write.

    The read and the write are in ONE transaction (the `with` block holds the
    connection), so two saves racing cannot both read the same rev and both
    decide they are current.
    """
    name, text, now = clean_name(name), clean_doc(doc), int(time.time())
    with _db() as c:
        r = c.execute("SELECT rev FROM diagrams WHERE id=?", (diagram_id,)).fetchone()
        if not r:
            raise DiagramError("no such diagram")
        if if_rev is not None and int(r["rev"]) != int(if_rev):
            raise Conflict(
                "somebody else saved this diagram while you had it open "
                f"(it is now at revision {r['rev']}, you loaded {int(if_rev)}). "
                "Reload it to see their version — saving now would erase it.")
        c.execute("UPDATE diagrams SET name=?,doc=?,updated_at=?,updated_by=?,"
                  "rev=rev+1,seq=? WHERE id=?",
                  (name, text, now, by, _next_seq(c), diagram_id))
    return get_diagram(diagram_id)


def rename_diagram(diagram_id: int, name: str, by: str) -> dict:
    name, now = clean_name(name), int(time.time())
    with _db() as c:
        if not c.execute("SELECT 1 FROM diagrams WHERE id=?", (diagram_id,)).fetchone():
            raise DiagramError("no such diagram")
        c.execute("UPDATE diagrams SET name=?,updated_at=?,updated_by=?,rev=rev+1,"
                  "seq=? WHERE id=?", (name, now, by, _next_seq(c), diagram_id))
    return get_diagram(diagram_id)


def delete_diagram(diagram_id: int) -> bool:
    with _db() as c:
        cur = c.execute("DELETE FROM diagrams WHERE id=?", (diagram_id,))
        return cur.rowcount > 0
