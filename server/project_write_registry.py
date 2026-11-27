"""Every route that can write a project, and every function that saves one.

A `project.json` write goes through one guarded, registered path or it is
listed here with a reason. `tests/test_project_write_registry.py` enforces
this by reading the code:

* `ROUTES` names every mutating route under ``/sonder-editor/project`` (POST,
  PUT, PATCH, DELETE), keyed ``"METHOD /path/template"`` exactly as the route
  table spells it. A route missing here, or an entry with no route, fails.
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
# * unguarded: a bare save, compare-and-swap only when the client sent
#   `If-Match`. Transitional: every entry expires in write pipeline 1c, which
#   converts them and deletes this kind.
#
# A versionless project is not an exception to any of these: an empty expected
# version is the precondition "the file has no version yet", and the first guarded
# save gives the project its version (`project_manager._require_stored_version`).
# * none: writes no `project.json` (it may write other files or process state).
COMMITS = frozenset({
    "versioned", "queue_rebase", "self_reload", "create_or_configure",
    "repair_digest", "deferred_job", "unguarded", "none",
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
# The write pipeline subphase by which an entry must change.
SUBPHASES = frozenset({"1c"})


@dataclass(frozen=True)
class WriteRoute:
    commit: str
    addressing: str = "n/a"
    evidence: str = "uncertified"
    # Whether a ComfyUI run reads what this route writes. Step 3b ("runs wait
    # for saves") consumes it; it refines the relay routes, which reach a run
    # only through the canvas widgets.
    run_reads: bool = False
    history: str = "none"
    # Whether the route loads with the loader's repair save on: a deterministic
    # back-fill that writes `project.json` without a version bump. The helper
    # routes do, through `_apply_project_versioned_sync`'s load.
    repair_load: bool = False
    reason: str = ""
    expires: str = ""
    # A deliberate tolerance's own end, in words (not a subphase).
    # `expires` is required for an `unguarded` route and for any non-helper route
    # that loads with the repair save; forbidden otherwise.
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
    expires: str = ""
    # For a bare writer no subphase retires: the condition that does, in words.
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
    "a render every queue gesture arrives stale through no fault of the client. Three "
    "callers name a durable job_id or a status predicate, so rebasing cannot touch a "
    "row they did not name. The two enqueue callers are creates that freeze the scene "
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


def _unguarded(reason: str, **values) -> WriteRoute:
    return WriteRoute(commit="unguarded", repair_load=True, expires="1c",
                      reason=reason, **values)


def _none(reason: str, **values) -> WriteRoute:
    return WriteRoute(commit="none", reason=reason, **values)


_PROXY = "Proxy media files and their sidecars only; `proxy_media` never writes project.json."
_RELAY = "Mounted-session relay state in `session_registry`; never project.json."
_RUNS = "Run holds, run requests and cancellation in process state; never project.json."

ROUTES: dict[str, WriteRoute] = {
    # -- mounted session relay --------------------------------------------------
    f"PUT {P}/controls": _none(_RELAY),
    f"POST {P}/control_changes": _none(_RELAY, run_reads=True),
    f"PUT {P}/controls_visibility": _none(_RELAY),
    f"PUT {P}/widget_state": _none(_RELAY, run_reads=True),
    # -- prompt context reads that are POSTs ------------------------------------
    f"POST {P}/prompt-context/profiles/verify": _none(
        "Read-shaped POST: verifies a profile against a version-unchecked load."),
    f"POST {SCENE}/prompt-context/compile": _none(
        "Read-shaped POST: compiles a candidate without writing."),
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
    f"PUT {P}": _unguarded(
        "Bare save of project fields; 1c converts it with derived addressing and "
        "template guards on the heal saves.",
        run_reads=True, history="client_snapshot"),
    f"POST {P}/storage/repair": WriteRoute(
        commit="repair_digest", run_reads=True,
        reason="`project_repair.repair_storage` writes the repaired root under the commit "
               "lock, only if the plan's digest still matches what the user confirmed."),
    f"POST {P}/reveal": _none(
        "Opens the project folder in the OS file manager.",
        repair_load=True, expires="1c"),
    f"POST {P}/render_timeline": WriteRoute(
        commit="deferred_job", run_reads=True, repair_load=True, expires="1c",
        reason="Submits a timeline export; the job commits its result through "
               "`save_generated_project`. Its submission load runs the repair save, "
               "which 1c replaces with an in-memory back-fill."),
    f"POST {P}/render_timeline/{{job_id}}/cancel": _none("Export job state only."),
    f"POST {P}/cache/renders/sweep": _none("Render-cache files only."),
    f"DELETE {P}/cache/renders/{{filename}}": _none("Render-cache files only."),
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
        reason="Multipart upload: `_streamed_import_commit` reloads and commits against "
               "fresh state; the bytes are not derived from a client version."),
    f"POST {P}/assets/folders": _unguarded("Bare save of a new folder."),
    f"PUT {P}/assets/folders": _unguarded("Bare save of a folder rename."),
    # Acts on the asset ids the dialog showed, checked on every attempt.
    f"DELETE {P}/assets/folders": WriteRoute(
        commit="versioned", addressing="identity", repair_load=True),
    f"POST {P}/assets/viewport_snapshot": _unguarded(
        "Bare save of a new asset; 1c converts it with streamed-import ownership."),
    f"POST {P}/assets/extract_frame": _unguarded(
        "Bare save of a new asset; 1c converts it with streamed-import ownership."),
    f"PUT {P}/assets/bulk-move": _unguarded("Bare save of folder moves."),
    f"POST {P}/assets/bulk-usages": _none(
        "Read-shaped POST: aggregates usages.", repair_load=True, expires="1c"),
    f"POST {P}/assets/bulk-delete": _unguarded("Bare save of trash flags."),
    f"POST {P}/assets/restore": _unguarded("Bare save of a restore from Trash."),
    f"POST {P}/assets/bulk-restore": _unguarded("Bare save of restores from Trash."),
    f"POST {P}/assets/permanent": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"POST {P}/assets/bulk-permanent-delete": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"POST {P}/assets/empty-trash": WriteRoute(
        commit="versioned", addressing="identity", run_reads=True, repair_load=True),
    f"PUT {P}/assets/{{asset_id}}": _unguarded(
        "Bare save of an asset's name, folder or favorite, none of which a render reads."),
    f"DELETE {P}/assets/{{asset_id}}": _unguarded("Bare save of a trash flag."),
    f"POST {P}/assets/{{asset_id}}/replace": WriteRoute(
        commit="self_reload", run_reads=True,
        reason="Multipart upload: `_streamed_replace_commit` reloads and commits, checking "
               "the asset's type, path, content and frozen use on every attempt."),
    # -- proxies ------------------------------------------------------------------
    f"POST {P}/proxies/build": _none(_PROXY),
    f"POST {P}/proxies/regenerate": _none(_PROXY),
    f"POST {P}/proxies/delete": _none(_PROXY),
    f"POST {P}/proxies/cancel": _none(_PROXY),
    f"POST {P}/proxies/demand": _none(_PROXY),
    f"POST {P}/proxies/runtime-undecodable": _none(_PROXY),
    f"POST {P}/proxies/reconcile": _none(_PROXY),
    # -- scenes -------------------------------------------------------------------
    f"POST {P}/scenes": _unguarded("Bare save of a new scene.", run_reads=True),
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
        history="client_snapshot"),
    f"PUT {SCENE}/restore": WriteRoute(
        commit="self_reload", run_reads=True, history="scene_delta",
        reason="Scene restore runs its own compare-and-swap loop over the merged scene "
               "and records a durable receipt."),
    f"POST {SCENE}/saved_selections": _unguarded("Bare save of a new saved selection."),
    f"PUT {SCENE}/saved_selections/{{index}}": WriteRoute(
        commit="versioned", addressing="derived:saved_selection_snapshot",
        repair_load=True),
    f"DELETE {SCENE}/saved_selections/{{index}}": WriteRoute(
        commit="versioned", addressing="derived:saved_selection_snapshot",
        repair_load=True),
    # -- render queue -------------------------------------------------------------
    f"POST {P}/queue": _queue(),
    f"POST {P}/queue/batch": _queue(),
    f"POST {P}/queue/mutations": _queue(),
    f"DELETE {P}/queue/{{job_id}}": _queue(),
    f"DELETE {P}/queue": _queue(),
    # -- runs (server/run_output_routes.py) ---------------------------------------
    f"POST {P}/runs/hold": _none(_RUNS),
    f"POST {P}/runs/release": _none(_RUNS),
    f"POST {P}/runs/requests": _none(_RUNS),
    f"POST {P}/runs/requests/claim": _none(_RUNS),
    f"POST {P}/runs/requests/{{request_id}}/report": _none(_RUNS),
    f"POST {P}/runs/{{prompt_id}}/cancel": _none(_RUNS),
}

# The transitional bare route saves, each of which 1c converts.
_BARE_HANDLERS = {
    "api_update_project": f"PUT {P}",
    "api_create_asset_folder": f"POST {P}/assets/folders",
    "api_rename_asset_folder": f"PUT {P}/assets/folders",
    "api_viewport_snapshot_asset": f"POST {P}/assets/viewport_snapshot",
    "api_extract_frame": f"POST {P}/assets/extract_frame",
    "api_bulk_move_assets": f"PUT {P}/assets/bulk-move",
    "api_bulk_delete_assets": f"POST {P}/assets/bulk-delete",
    "api_restore_asset": f"POST {P}/assets/restore",
    "api_bulk_restore_assets": f"POST {P}/assets/bulk-restore",
    "api_update_asset": f"PUT {P}/assets/{{asset_id}}",
    "api_delete_asset": f"DELETE {P}/assets/{{asset_id}}",
    "api_create_scene": f"POST {P}/scenes",
    "api_add_saved_selection": f"POST {SCENE}/saved_selections",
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
        reason="The generated-output commit. Its base-less branch saves bare.",
        expiry_condition="A generated commit always carries its run's base.",
        routes=(f"POST {P}/render_timeline",)),
    # -- self-reloading commits ---------------------------------------------------
    "server.routes:_save_versioned_sync_phase": Writer(
        sites=2, reason="Media sync's discovery, back-fill and replacement save." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/sync",)),
    "server.routes:_commit_sync_purge": Writer(
        sites=1, reason="Media sync's Trash purge: staged media, a bumping save, and the "
                        "unlink only after it commits." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/sync",)),
    "server.routes:_streamed_import_commit": Writer(
        sites=1, reason="Streamed import's fresh-state commit." + _EMPTY_VERSION,
        routes=(f"POST {P}/assets/import",)),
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
    # -- bare, transitional (1c) --------------------------------------------------
    **{f"server.routes:{name}": Writer(
        sites=1, kind="bare", expires="1c", reason="A bare route save; 1c converts it.",
        routes=(key,))
       for name, key in _BARE_HANDLERS.items()},
    # -- node writers -------------------------------------------------------------
    "nodes.editor_node:SonderEditor._consume_queue_job": Writer(
        sites=2, kind="bare", expires="1c",
        reason="Flips a job to running against the version it loaded; its fallback "
               "saves bare, and 1c makes it refuse loudly."),
    "nodes.editor_node:SonderEditor._mark_queue_job_failed": Writer(
        sites=2, kind="bare", expires="1c",
        reason="Marks a job failed against the version it loaded; its fallback saves "
               "bare, and 1c makes it refuse loudly."),
    "nodes.io_nodes:_return_leased_job_to_pending": Writer(
        sites=1, reason="Returns a leased job to pending against the version it loaded."
                        + _EMPTY_VERSION),
    "nodes.io_nodes:_save_generated_project": Writer(
        sites=1, kind="bare",
        reason="Save Bridge's generated commit with no base.",
        expiry_condition="A generated commit always carries its run's base."),
}

# The routes still allowed to be `unguarded`. The set can only shrink: 1b moved folder
# delete, the saved-selection edit and the Reference batch onto the helper, and 1c
# empties it and deletes the kind.
UNGUARDED_AT_1A = frozenset(_BARE_HANDLERS.values())


def route_record(route_key: str) -> WriteRoute:
    """The registered record for ``route_key``; a KeyError is a programming error."""
    return ROUTES[route_key]
