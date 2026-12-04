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
