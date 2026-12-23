"""Every route that can write a project, and every function that saves one.

A `project.json` write goes through one guarded, registered path or it is
listed here with a reason. `tests/test_project_write_registry.py` enforces
this by reading the code:

* `ROUTES` names every mutating route under ``/sonder-editor/project`` (POST,
  PUT, PATCH, DELETE), keyed ``"METHOD /path/template"`` exactly as the route
  table spells it. A route missing here, or an entry with no route, fails.
* `SDK_ROUTES` names every mutating Sonder App route (``/sonder-editor/sdk/...``)
  the same way; none writes `project.json`. Each record states ``run_reads``.
* `WRITERS` names every function that references a project sink
  (`project_manager.save_project`, `project_manager.write_project_root`),
  keyed by qualified name (``module:Outer.inner``), with the exact number of
  references. An unlisted writer, or a listed one whose sites changed, fails.
* Each route's handler must reach exactly the writers listed for it.

The ``versioned`` and ``queue_rebase`` routes commit through
`routes._commit_registered_write`, which takes their re-application policy
from this table and never from its caller (`durable_rules.md`: "A mutation's
re-application policy is decided by the evidence in the request").

Data only: no aiohttp import, so tests and tools can read it without a server.
"""

from __future__ import annotations

from dataclasses import dataclass

# How a route commits.
# * versioned: through `_commit_registered_write`, a compare-and-swap against
#   the version this request loaded, with the addressing below.
# * queue_rebase: the same helper, rebasing a stale `If-Match` (see the entries).
# * self_reload: the route reloads and saves its own project under its own CAS
#   (streamed uploads, scene restore, media sync).
# * create_or_configure: `POST /project`, which creates a project or opens an
#   existing one and saves its configuration.
# * repair_digest: `POST storage/repair`, gated by the digest of the plan the
#   user confirmed, under the commit lock.
# * deferred_job: the handler submits a job that commits later through
#   `project_commit.save_generated_project`.
# * none: writes no `project.json` (it may write other files or process state).
#
# There is no bare route kind (write pipeline 1c deleted `unguarded`): every route
# write is a compare-and-swap. A versionless project is not an exception to any of
# these: an empty expected version is the precondition "the file has no version yet",
# and the first guarded save gives the project its version
# (`project_manager._require_stored_version`).
COMMITS = frozenset({
    "versioned", "queue_rebase", "self_reload", "create_or_configure",
    "repair_digest", "deferred_job", "none",
})
HELPER_COMMITS = frozenset({"versioned", "queue_rebase"})
# Helper commits whose no-op answers from the document it loaded, without re-checking
# the version under the write lock (`_apply_project_versioned_sync`'s
# `verify_unchanged`). A queue no-op writes nothing, its reply is only the queue list
# (which the other writer's `project_updated` refreshes) and a version the client's
# monotonic map cannot move backwards; the check would cost a wait on
# `_project_write_lock` behind every concurrent load (measured 5.7 s -> 13.7 s median
# while a page re-reads, write pipeline 1a), and the editor's single write queue holds
# its next edit behind it. Expiry: with `_QUEUE_EXPIRY` -- when queue writes commit as
# `versioned`, their no-ops verify like every other write.
NOOP_UNVERIFIED_COMMITS = frozenset({"queue_rebase"})
# `derived:<name>` names an entry of `routes._ADDRESSING_DERIVATIONS`.
ADDRESSING = frozenset({"identity", "positional", "n/a"})
DERIVED_PREFIX = "derived:"
EVIDENCE = frozenset({"scene_certificate", "uncertified"})
HISTORY = frozenset({"scene_delta", "client_snapshot", "none"})


@dataclass(frozen=True)
class WriteRoute:
    commit: str
    # Whether a ComfyUI run reads what this route writes. Stated by every entry, no
    # default (step 3b, Run Marks the Cutoff): an edit to a run-reading route made
    # before a Run's cutoff is waited for at each Editor's read. The server binds a
    # write's logical edit id only on a run-reading route (`routes._route_timing_middleware`),
    # and the page takes the flag through the parity-tested mirror
    # `web/js/run_reading_routes.js` (Part 1.2). The relay routes are run-reading,
    # but reach a run only through the canvas widgets, which the canvas page sets
    # synchronously, so the canvas page does not seal them.
    run_reads: bool
    addressing: str = "n/a"
    evidence: str = "uncertified"
    history: str = "none"
    # Whether the route loads with the loader's repair save on: a deterministic
    # back-fill that writes `project.json` without a version bump. Only the helper
    # routes may, through `_apply_project_versioned_sync`'s load (the test enforces
    # it): a route that only reads, or commits by itself, never writes on its load.
    repair_load: bool = False
    reason: str = ""
    # A deliberate tolerance's own end, in words.
    expiry_condition: str = ""


# What a writer's saves are.
# * machinery: a guarded commit path (compare-and-swap, create-if-absent, digest),
#   an empty version included.
# * bare: at least one save carries no precondition at all.
WRITER_KINDS = frozenset({"machinery", "bare"})


@dataclass(frozen=True)
class Writer:
    sites: int
    reason: str
    kind: str = "machinery"
    # For a bare writer: the condition that retires it, in words.
    expiry_condition: str = ""
    # Route keys allowed to reach this writer. `()` for a writer no route
    # reaches directly: node and generated-commit writers, and the machinery
    # reached only through opaque paths (the helper, the loader's repair load),
    # whose reachability the `repair_load` field and the helper check instead.
    routes: tuple[str, ...] = ()


P = "/sonder-editor/project/{project_id}"
SCENE = f"{P}/scenes/{{scene_id}}"

_QUEUE_REASON = (
    "Queue mutations rebase a stale If-Match instead of refusing it: the ComfyUI "
    "prompt worker writes job status outside the request cycle (`_consume_queue_job` "
    "flips pending to running and saves, and its failure path saves again), so during "
    "a render every queue gesture arrives stale through no fault of the client. "
    "`queue/mutations` names a durable job_id or a status predicate in every operation, "
    "so rebasing cannot touch a row it did not name. The two enqueue callers are creates "
    "that freeze the scene "
    "of whatever document they loaded: benign for an out-of-band status write, not if "
    "another editor changed the scene in the same window, which nothing here can tell "
    "apart.")
_QUEUE_EXPIRY = (
    "Commit these as versioned once queue status transitions stop being written "
    "outside the request cycle, or once the client can observe them before its next "
    "gesture; a stale version then means what it says and should be refused.")


def _queue(**values) -> WriteRoute:
    return WriteRoute(commit="queue_rebase", addressing="identity", run_reads=True,
                      repair_load=True, reason=_QUEUE_REASON,
                      expiry_condition=_QUEUE_EXPIRY, **values)


def _versioned(addressing: str = "identity", *, run_reads: bool, **values) -> WriteRoute:
    return WriteRoute(commit="versioned", addressing=addressing, run_reads=run_reads,
                      repair_load=True, **values)


def _none(reason: str, *, run_reads: bool, **values) -> WriteRoute:
    return WriteRoute(commit="none", reason=reason, run_reads=run_reads, **values)


_PROXY = "Proxy media files and their sidecars only; `proxy_media` never writes project.json."
_RELAY = "Mounted-session relay state in `session_registry`; never project.json."
_RUNS = "Run holds, run requests and cancellation in process state; never project.json."

ROUTES: dict[str, WriteRoute] = {
    # -- mounted session relay --------------------------------------------------
    f"PUT {P}/controls": _none(_RELAY, run_reads=False),
    f"POST {P}/control_changes": _none(_RELAY, run_reads=True),
    f"PUT {P}/controls_visibility": _none(_RELAY, run_reads=False),
    f"PUT {P}/widget_state": _none(_RELAY, run_reads=True),
    # -- prompt context reads that are POSTs ------------------------------------
    f"POST {P}/prompt-context/profiles/verify": _none(
        "Read-shaped POST: verifies a profile against a version-unchecked load.", run_reads=False),
    f"POST {SCENE}/prompt-context/compile": _none(
        "Read-shaped POST: compiles a candidate without writing.", run_reads=False),
    # -- project ------------------------------------------------------------------
    # Every operation names its target by id and checks its `expected` prior values on
    # each attempt; the destructive ones confirm member content and cascade usages too.
    f"POST {P}/references/mutations": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True,
        history="client_snapshot", repair_load=True),
    "POST /sonder-editor/project": WriteRoute(
        commit="create_or_configure", run_reads=True,
        reason="Creates a project (`create_project`, expected absent) or opens an existing "
               "one and saves its configuration against the version it opened."),
    # Positional for whole-list, channel-template and unguarded-constraint bodies;
    # identity otherwise, the heals re-checking their template guard on every attempt.
    f"PUT {P}": _versioned("derived:project_update", run_reads=True, history="client_snapshot"),
    f"POST {P}/storage/repair": WriteRoute(
        commit="repair_digest", run_reads=True,
        reason="`project_repair.repair_storage` writes the repaired root under the commit "
               "lock, only if the plan's digest still matches what the user confirmed."),
    f"POST {P}/reveal": _none(
        "Opens the project folder in the OS file manager; resolves it without a model.", run_reads=False),
    f"POST {P}/render_timeline": WriteRoute(
        commit="deferred_job", run_reads=True,
        reason="Submits a timeline export; the job commits its result through "
               "`save_generated_project`. Its submission load is version-checked and "
               "writes nothing."),
    f"POST {P}/render_timeline/{{job_id}}/cancel": _none("Export job state only.", run_reads=False),
    f"POST {P}/cache/renders/sweep": _none("Render-cache files only.", run_reads=False),
    f"DELETE {P}/cache/renders/{{filename}}": _none("Render-cache files only.", run_reads=False),
    # -- assets -------------------------------------------------------------------
    f"POST {P}/assets/sync": WriteRoute(
        commit="self_reload", run_reads=True,
        reason="Split by kind of work, each phase against the version it loaded: "
               "discovery and back-fill in a silent save and media replacement in a "
               "notifying one (`_save_versioned_sync_phase`), then the Trash purge as its "
               "own staged commit (`_commit_sync_purge`). Its loads skip the loader's repair "
               "save, which the next ordinary load makes."),
    f"POST {P}/assets/import": WriteRoute(
        commit="self_reload",
        reason="Multipart upload: `_commit_staged_registrations` reloads and commits against "
               "fresh state; the bytes are not derived from a client version.", run_reads=False),
    # Add to Gallery from a View pane (feature break Plan A).
    f"POST {P}/assets/from-output": WriteRoute(
        commit="self_reload",
        reason="Copies named run outputs: `_commit_staged_registrations` reloads and commits "
               "against fresh state, checking each output's origin key on every attempt; the "
               "body names run outputs, not a project version.", run_reads=False),
    # The gallery's writes name assets and folders by id or name, checked on every
    # attempt's document; a no-op is verified.
    f"POST {P}/assets/folders": _versioned(run_reads=False),
    f"PUT {P}/assets/folders": _versioned(run_reads=False),
    # Acts on the asset ids the dialog showed, checked on every attempt.
    f"DELETE {P}/assets/folders": WriteRoute(
        commit="versioned", addressing="identity", repair_load=True, run_reads=False),
    # Add Frame to Guides: `_commit_derived_image` owns the staged and published image
    # and commits a fresh load through the helper (`first_project`).
    f"POST {P}/assets/viewport_snapshot": _versioned(run_reads=False),
    # A View pane's Add Frame to Guides (feature break Plan A): the same commit.
    f"POST {P}/assets/output-frame": _versioned(run_reads=False),
    f"POST {P}/assets/extract_frame": _versioned(run_reads=False),
    f"PUT {P}/assets/bulk-move": _versioned(run_reads=False),
    f"POST {P}/assets/bulk-usages": _none(
        "Read-shaped POST: aggregates usages from a load that writes nothing.", run_reads=False),
    f"POST {P}/assets/bulk-delete": _versioned(run_reads=False),
    f"POST {P}/assets/restore": _versioned(run_reads=False),
    f"POST {P}/assets/bulk-restore": _versioned(run_reads=False),
    f"POST {P}/assets/permanent": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"POST {P}/assets/bulk-permanent-delete": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"POST {P}/assets/empty-trash": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"PUT {P}/assets/{{asset_id}}": _versioned(run_reads=False),
    f"DELETE {P}/assets/{{asset_id}}": _versioned(run_reads=False),
    f"POST {P}/assets/{{asset_id}}/replace": WriteRoute(
        commit="self_reload", run_reads=True,
        reason="Multipart upload: `_streamed_replace_commit` reloads and commits, checking "
               "the asset's type, path, content and frozen use on every attempt."),
    # -- proxies ------------------------------------------------------------------
    f"POST {P}/proxies/build": _none(_PROXY, run_reads=False),
    f"POST {P}/proxies/regenerate": _none(_PROXY, run_reads=False),
    f"POST {P}/proxies/delete": _none(_PROXY, run_reads=False),
    f"POST {P}/proxies/cancel": _none(_PROXY, run_reads=False),
    f"POST {P}/proxies/demand": _none(_PROXY, run_reads=False),
    f"POST {P}/proxies/runtime-undecodable": _none(_PROXY, run_reads=False),
    f"POST {P}/proxies/reconcile": _none(_PROXY, run_reads=False),
    # -- scenes -------------------------------------------------------------------
    f"POST {P}/scenes": _versioned(run_reads=True),
    f"POST {SCENE}/duplicate": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"POST {SCENE}/mutations": WriteRoute(
        commit="versioned", addressing="derived:scene_mutation_batch",
        evidence="scene_certificate", run_reads=True, history="scene_delta",
        repair_load=True),
    f"DELETE {SCENE}": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"POST {SCENE}/restore-token": _none(
        "Issues an in-memory restore receipt for a client-held Undo step.",
        history="client_snapshot", run_reads=False),
    f"PUT {SCENE}/restore": WriteRoute(
        commit="self_reload", run_reads=True, history="scene_delta",
        reason="Scene restore runs its own compare-and-swap loop over the merged scene "
               "and records a durable receipt."),
    f"POST {SCENE}/saved_selections": _versioned(run_reads=False),
    f"PUT {SCENE}/saved_selections/{{index}}": WriteRoute(
        commit="versioned", addressing="derived:saved_selection_snapshot",
        repair_load=True, run_reads=False),
    f"DELETE {SCENE}/saved_selections/{{index}}": WriteRoute(
        commit="versioned", addressing="derived:saved_selection_snapshot",
        repair_load=True, run_reads=False),
    # -- render queue -------------------------------------------------------------
    f"POST {P}/queue": _queue(),
    f"POST {P}/queue/batch": _queue(),
    f"POST {P}/queue/mutations": _queue(),
    # -- runs (server/run_output_routes.py) ---------------------------------------
    f"POST {P}/runs/hold": _none(_RUNS, run_reads=False),
    f"POST {P}/runs/release": _none(_RUNS, run_reads=False),
    f"POST {P}/runs/requests": _none(_RUNS, run_reads=False),
    f"POST {P}/runs/requests/claim": _none(_RUNS, run_reads=False),
    f"POST {P}/runs/requests/{{request_id}}/report": _none(_RUNS, run_reads=False),
    f"DELETE {P}/runs/requests/{{request_id}}": _none(_RUNS, run_reads=False),
    f"POST {P}/runs/{{prompt_id}}/cancel": _none(_RUNS, run_reads=False),
}

# Every mutating Sonder App route (``/sonder-editor/sdk/...``). None writes
# `project.json`: they write template, sidecar and session state, so each is
# ``commit="none"``. The run-reading ones feed Generate (its stored Controls, the
# Editor values it submits, the workflow it builds) and are waited for at a Generate's
# cutoff (Part 1.4); their commit is recorded explicitly where the write returns
# (`sdk_runs.record_edit_committed`). Generate and branch are the runs themselves.
SDK = "/sonder-editor/sdk"
SDK_SESSION = f"{SDK}/session/{{session_id}}"
_SDK_STATE = "Sonder App template, sidecar or session state; never project.json."
_SDK_RUN = "Submits or controls a run; it is the cutoff, not an edit a run waits for."

SDK_ROUTES: dict[str, WriteRoute] = {
    f"POST {SDK}/install": _none("Installs the Sonder App packages.", run_reads=False),
    f"POST {SDK}/uninstall": _none("Uninstalls the Sonder App packages.", run_reads=False),
    f"POST {SDK}/templates": _none(_SDK_STATE, run_reads=False),
    f"PUT {SDK}/templates/{{template_id}}": _none(_SDK_STATE, run_reads=False),
    f"PATCH {SDK}/templates/{{template_id}}": _none(_SDK_STATE, run_reads=False),
    f"DELETE {SDK}/templates/{{template_id}}": _none(_SDK_STATE, run_reads=False),
    f"POST {SDK}/session/open": _none(_SDK_STATE, run_reads=False),
    # The workflow a Generate builds.
    f"POST {SDK_SESSION}/workflow": _none(_SDK_STATE, run_reads=True),
    # The stored Controls a Generate builds from.
    f"PUT {SDK_SESSION}/controls": _none(_SDK_STATE, run_reads=True),
    # The Editor values a Generate submits.
    f"PUT {SDK_SESSION}/values": _none(_SDK_STATE, run_reads=True),
    f"POST {SDK_SESSION}/generate": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK_SESSION}/branch": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK_SESSION}/runs/hold": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK_SESSION}/runs/release": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK_SESSION}/runs/{{run_id}}/cancel": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK_SESSION}/cancel": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK}/jobs/{{action}}": _none(_SDK_RUN, run_reads=False),
    f"POST {SDK}/jobs/{{job_id}}/move": _none(_SDK_RUN, run_reads=False),
}


_EMPTY_VERSION = (
    " An empty version is its precondition too, so a versionless project gets its first "
    "version here instead of a bare save.")

WRITERS: dict[str, Writer] = {
    # -- the guarded machinery ----------------------------------------------------
    "server.routes:_apply_project_versioned_sync": Writer(
        sites=2, reason="The one compare-and-swap commit, called only by "
                        "`_commit_registered_write`."),
    "server.project_manager:save_project": Writer(
        sites=1, reason="The sink itself: publishes the root through `write_project_root`."),
    "server.project_manager:create_project": Writer(
        sites=1, reason="Creates a project with `expected_absent`.",
        routes=("POST /sonder-editor/project",)),
    "server.routes:api_create_project.create_configured_project": Writer(
        sites=1, reason="Saves an opened project's configuration against the version "
                        "it opened.",
        routes=("POST /sonder-editor/project",)),
    "server.project_repair:repair_storage": Writer(
        sites=1, reason="Writes the repaired root under the commit lock, gated by the "
                        "confirmed plan's digest.",
        routes=(f"POST {P}/storage/repair",)),
    "server.project_commit:save_generated_project": Writer(
        sites=3, kind="bare",
        reason="The generated-output commit, against the run's base (`\"\"` included); "
               "only a `None` base saves bare, and no caller passes one.",
        expiry_condition="Nothing outside the pack can call it without a base.",
        routes=(f"POST {P}/render_timeline",)),
    # -- self-reloading commits ---------------------------------------------------
    "server.routes:_save_versioned_sync_phase": Writer(
        sites=2, reason="Media sync's discovery, back-fill and replacement save." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/sync",)),
    "server.routes:_commit_sync_purge": Writer(
        sites=1, reason="Media sync's Trash purge: staged media, a bumping save, and the "
                        "unlink only after it commits." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/sync",)),
    "server.routes:_commit_staged_registrations": Writer(
        sites=1, reason="Streamed import's and Add to Gallery's fresh-state commit." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/import", f"POST {P}/assets/from-output")),
    "server.routes:_streamed_replace_commit": Writer(
        sites=1, reason="Streamed replace's commit." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/{{asset_id}}/replace",)),
    "server.routes:api_restore_scene": Writer(
        sites=1, reason="Scene restore's own compare-and-swap loop." + _EMPTY_VERSION,
        routes=(f"PUT {SCENE}/restore",)),
    "server.routes:_load_project_from_request": Writer(
        sites=1,
        reason="The loader's repair save: a non-bumping back-fill against the version it "
               "loaded, reached by every load that keeps `repair_missing_frames` on."
               + _EMPTY_VERSION),
    # -- node writers -------------------------------------------------------------
    "server.project_commit:claim_queue_job": Writer(
        sites=1,
        reason="The Editor's queue claim: flips one job to running on the live project, by "
               "id, against the version it read (never a pin); a save that did not land "
               "drops its lease." + _EMPTY_VERSION),
    "server.project_commit:fail_queue_job": Writer(
        sites=1,
        reason="Marks a run's job failed on the live project, by id, against the version it "
               "read; a removed project settles the lease and refuses." + _EMPTY_VERSION),
    "nodes.io_nodes:_return_leased_job_to_pending": Writer(
        sites=1, reason="Returns a leased job to pending against the version it loaded."
                        + _EMPTY_VERSION),
}


# Run-reading routes a run says nothing about (Part 2.5): the media sync commits what it
# found on disk, on its own schedule, and `queue/mutations` only removes jobs. A job
# another window stages (`queue`, `queue/batch`) is its edit, and is told (contract 6).
UNAUTHORED_RUN_READING = frozenset({f"POST {P}/assets/sync", f"POST {P}/queue/mutations"})


def authored_run_write(route_key: str) -> bool:
    """Whether a commit of ``route_key`` is someone's edit that a run reads (Part 2.5)."""
    return run_reads(route_key) and route_key not in UNAUTHORED_RUN_READING


def route_record(route_key: str) -> WriteRoute:
    """The registered record for ``route_key``; a KeyError is a programming error."""
    return ROUTES[route_key]


def run_reads(route_key: str) -> bool:
    """Whether a run reads what the route ``"METHOD /template"`` writes; False when unregistered.

    The route middleware binds a write's logical edit id only on a run-reading route
    (Run Marks the Cutoff, Part 1.1), and marks the request as one (`authored_run_write`,
    Part 2.5).
    """
    record = ROUTES.get(route_key) or SDK_ROUTES.get(route_key)
    return bool(record is not None and record.run_reads)
