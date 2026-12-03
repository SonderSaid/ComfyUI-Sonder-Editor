"""Derived media a scene batch publishes before its commit.

A dual drop or an audio-only drop of a video extracts its audio inside the batch's
apply: what to extract depends on the loaded scene and on the operations before it.
The file is staged, then published under a fresh name before the commit, so the
commit that references it never names a file that does not exist yet. Every file
published that way is recorded here, and `_apply_scene_mutations_sync` removes each
one the commit did not end up referencing: a refusal, a version conflict, an
exception, or a retry that chose another file.

The ledger is a `ContextVar` holding a list. It lives in its own module, which tests
do not reload (as `change_certificates._pending` does), so a test that reloads
`routes` still sees the ledger the code under test opened. Publishing outside a
ledger is a programming error: `current_ledger` raises instead of letting a file go
untracked.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class PublishedFile:
    """One derived file published inside a ledger: where, and its signature then."""
    project_dir: str
    rel_path: str
    abs_path: str
    signature: str


_ledger: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "sonder_derived_media_ledger", default=None)


@contextmanager
def derived_media_ledger():
    """Open a ledger for one commit; yields the list every publish appends to."""
    published: list[PublishedFile] = []
    token = _ledger.set(published)
    try:
        yield published
    finally:
        _ledger.reset(token)


def current_ledger() -> list:
    """The open ledger. Raises `RuntimeError` when none is open: a derived file
    published outside one would never be cleaned up."""
    published = _ledger.get()
    if published is None:
        raise RuntimeError("Derived media may only be published inside derived_media_ledger()")
    return published
