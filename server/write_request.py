"""The request id of the commit a project save published (write pipeline Phase 2, G7-F01).

An open editor must re-read the project when someone else changed it, and must not when
the change is its own save that it already shows. Deciding by version ("I have seen this
`modified_at`") was wrong both ways, because every response on the page records the
version it carries. So the editor now decides by *which request* caused the commit:

* The page sends a fresh RFC 4122 UUID in ``X-Sonder-Request-Id`` with every physical
  write attempt. The route middleware binds it for the request (`bind_request_id`).
* A route arms its own commit, per save attempt, with `commit_of_request` around the
  guarded save. The saved hook reads `request_id_for_saved` and puts the id on both
  alias `project_updated` events.
* The page's per-editor write ledger knows which ids it sent and whether the editor
  applied the answer, so an event naming an id the editor adopted refreshes nothing.

**Trust statement.** The id is not authority over anything. It lets a page skip a
refresh for a commit it already shows. A forged or replayed id can at most suppress one
refresh in the page that sent it: suppression also needs that page's own ledger entry
for the id, adopted at the same committed version. Another page, or the same page's
other editor, has no such entry and refreshes.

The server reads the id back for exactly two things, and only for scene mutations that
opt in with ``X-Sonder-Receipt: 1`` on this process (`request_receipts`, Rollback Phase
4a): admitting the request (a duplicate or tombstoned id is refused, and nothing is
done), and answering that request's outcome to a page that lost the reply. A forged id
can at most read one receipt for a request that already answered its caller, holding
only the scene that caller could read; make a not-yet-received request with that id
refuse; or abandon one still-queued request. Each needs the UUID first. The outcome
query is a GET with a side effect (it tombstones an unseen id, or abandons a queued
one), which the cross-origin check does not cover, since it guards mutating methods
only; without the UUID it can do nothing. Another server answers ``unknown``.

**Logical edits (Run Marks the Cutoff, Part 1.1).** A write the page's cutoff check
sealed also carries ``X-Sonder-Edit-Id`` (its logical edit, a UUID minted when the edit
was enqueued, kept across retries) and ``X-Sonder-Page-Id`` (the page, a UUID). A unit's
writes add ``X-Sonder-Edit-Write: <ordinal>`` and, on the write that completes it,
``X-Sonder-Edit-Last: 1``. The route middleware binds them beside the request id, only
on a run-reading route, and the commit point records the edit's commit in `sdk_runs`
(`edit_for_saved`, or an explicit record where a route commits without the saved hook).

**Trust statement for edit ids.** An edit id is not authority either. It lets a run wait
for that page's edit. A forged one needs the page's UUID, it can only mark that page's
item, and only from a write that really committed or answered a verified no-op; it can
never mark an item committed that did not, nor touch another page's items.

**Who wrote a root (Part 2.5).** The middleware also marks every run-reading request
that carries an authored edit (`bind_run_write`), with or without an edit id, and
`current_writer` names the writer of a root for the commit journal
(`project_commit_journal`). A write may name the runs its edit was made before
(``X-Sonder-Edit-Before``: submission ids): work continued from before a Run, which that
run's overlap notice must not call later. It only silences a notice about the sending
page's own edits (`sdk_runs.cutoff_note_overlap`).

**What is never tagged.** A save nobody armed carries ``""``: node, generated, export
and other-process saves, `assets/sync`'s phases, loader repairs, `repair_storage`,
`POST /project`. Absence means "someone else", so those refresh every open editor.

This module imports nothing from the project layer, so any writer may use it.
"""

from __future__ import annotations

import contextlib
import contextvars
import re

HEADER = "X-Sonder-Request-Id"
EVENT_KEY = "request_id"
# Sent as "1" beside the id by a scene mutation that wants a receipt of its outcome
# (`request_receipts`, Rollback Phase 4a).
RECEIPT_HEADER = "X-Sonder-Receipt"

# Lower-cased RFC 4122 shape, versions 1-8. Anything else binds nothing.
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

# The id the current request sent, bound by the route middleware for its handler.
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "sonder_write_request_id", default="")

# The logical edit the current request carries: {edit_id, page_id, ordinal, last, kind},
# bound by the route middleware on a run-reading route.
_edit: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "sonder_write_request_edit", default=None)

# Whether the current request is a run-reading route's authored write (Part 2.5).
_run_write: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "sonder_write_request_run_write", default=False)

EDIT_HEADER = "X-Sonder-Edit-Id"
PAGE_HEADER = "X-Sonder-Page-Id"
WRITE_HEADER = "X-Sonder-Edit-Write"
LAST_HEADER = "X-Sonder-Edit-Last"
BEFORE_HEADER = "X-Sonder-Edit-Before"
MAX_BEFORE = 8
_SUBMISSION_RE = re.compile(r"^[0-9a-z.]{1,64}$")
# A unit's writes are numbered from 1; anything larger is not a gesture's.
MAX_WRITE_ORDINAL = 1024

# The commit attempt the current request armed: {project_dir, base_modified_at}.
# Like `change_certificates.pending_certificate`, set only around one guarded save.
_armed_commit: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "sonder_write_request_armed_commit", default=None)


def normalize_request_id(value) -> str:
    """The id lower-cased when it is a UUID, else ``""``."""
    text = str(value or "").strip().lower()
    return text if _UUID_RE.fullmatch(text) else ""


def bind_request_id(value):
    """Bind the request's id for its handler; returns the reset token, or None.

    Only a UUID binds. Anything else (an older page's diagnostic id, a forged
    string) binds nothing, so its commit is untagged and refreshes everyone.
    """
    request_id = normalize_request_id(value)
    if not request_id:
        return None
    return _request_id.set(request_id)


def reset_request_id(token) -> None:
    if token is not None:
        _request_id.reset(token)


def current_request_id() -> str:
    return _request_id.get()


@contextlib.contextmanager
def commit_of_request(project_dir, base_modified_at):
    """Arm one save attempt of the current request's own commit.

    Used around exactly one guarded save, like `pending_certificate`, so a save
    the request did not arm (a nested repair, an unrelated writer in the same
    context) never borrows the id. Arming without a bound id is harmless: the
    saved hook then answers ``""``.
    """
    token = _armed_commit.set({
        "project_dir": str(project_dir or ""),
        "base_modified_at": str(base_modified_at or ""),
    })
    try:
        yield
    finally:
        _armed_commit.reset(token)


def run_as_request_commit(save_fn, project, *, expected_modified_at, **kwargs):
    """Call ``save_fn(project, expected_modified_at=...)`` armed as this request's commit.

    For a route that submits its save to the project pool as one call
    (`api_restore_scene`): the pool task runs in a copy of the submitter's context,
    so the bound id is there, and arming inside the task keeps the arm scoped to
    this one attempt.
    """
    with commit_of_request(getattr(project, "project_dir", ""), expected_modified_at):
        return save_fn(project, expected_modified_at=expected_modified_at, **kwargs)


def request_id_for_saved(project) -> str:
    """The id for the save that just published ``project``, or ``""``.

    Called from the saved hook. Answers only when a commit is armed for this
    project's directory, the version moved past the armed base (a save that did
    not bump is not the commit), and a request id is bound.
    """
    armed = _armed_commit.get()
    if not armed:
        return ""
    if str(getattr(project, "project_dir", "") or "") != armed["project_dir"]:
        return ""
    modified_at = str(getattr(project, "modified_at", "") or "")
    if not modified_at or modified_at == armed["base_modified_at"]:
        return ""
    return _request_id.get()


def parse_before(value) -> tuple[str, ...]:
    """The submission ids of ``X-Sonder-Edit-Before``; anything malformed names nothing."""
    ids = [part.strip() for part in str(value or "")[:1024].split(",") if part.strip()]
    if len(ids) > MAX_BEFORE or not all(_SUBMISSION_RE.fullmatch(part) for part in ids):
        return ()
    return tuple(ids)


def parse_edit(edit_id, page_id, write=None, last=None) -> dict | None:
    """The logical edit a request's headers name, or None when they name none.

    Only UUIDs count, for both ids. Without a write ordinal the request is a plain
    item (one write: ordinal 1, last). With one it is a unit's write: a small positive
    integer, *last* only when the header says ``1``. A malformed ordinal names nothing.
    """
    edit_id, page_id = normalize_request_id(edit_id), normalize_request_id(page_id)
    if not edit_id or not page_id:
        return None
    if write is None or str(write).strip() == "":
        return {"edit_id": edit_id, "page_id": page_id, "ordinal": 1, "last": True, "kind": "write"}
    text = str(write).strip()
    if not text.isdigit() or len(text) > 4:
        return None
    ordinal = int(text)
    if not 1 <= ordinal <= MAX_WRITE_ORDINAL:
        return None
    return {"edit_id": edit_id, "page_id": page_id, "ordinal": ordinal,
            "last": str(last or "").strip() == "1", "kind": "unit"}


def bind_edit(edit):
    """Bind a parsed logical edit for the request's handler; returns the reset token, or None."""
    if not isinstance(edit, dict):
        return None
    return _edit.set(dict(edit))


def reset_edit(token) -> None:
    if token is not None:
        _edit.reset(token)


def current_edit() -> dict | None:
    """A copy of the logical edit the current request carries, or None."""
    edit = _edit.get()
    return dict(edit) if edit else None


def bind_run_write():
    """Mark the request as a run-reading route's authored write; returns the reset token."""
    return _run_write.set(True)


def reset_run_write(token) -> None:
    if token is not None:
        _run_write.reset(token)


def current_writer() -> dict:
    """Who is writing a project now, for the commit journal: ``{"kind", "page_id",
    "edit_id", "before"}``. ``edit``: a page's tagged edit. ``client``: a run-reading
    write that names no page. ``""``: anything a run's notice never tells (a node, a
    generated commit, a write no run reads, an asset sync)."""
    if not _run_write.get():
        return {"kind": "", "page_id": "", "edit_id": "", "before": ()}
    edit = _edit.get()
    if not edit:
        return {"kind": "client", "page_id": "", "edit_id": "", "before": ()}
    return {"kind": "edit", "page_id": edit["page_id"], "edit_id": edit["edit_id"],
            "before": tuple(edit.get("before") or ())}


def edit_for_saved(project) -> dict | None:
    """The logical edit whose commit is the save that just published ``project``, or None.

    The same arming rule as `request_id_for_saved`: a commit is armed for this
    project's directory, and the version moved past the armed base.
    """
    armed = _armed_commit.get()
    if not armed:
        return None
    if str(getattr(project, "project_dir", "") or "") != armed["project_dir"]:
        return None
    modified_at = str(getattr(project, "modified_at", "") or "")
    if not modified_at or modified_at == armed["base_modified_at"]:
        return None
    return current_edit()
