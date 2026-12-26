"""Every project write is registered, or the suite fails (write pipeline 1a).

`server/project_write_registry.py` names every mutating route under
``/sonder-editor/project`` and every function that saves a project. This file
checks it against the code, both ways:

* the route table and `ROUTES` agree exactly;
* every function referencing a sink is in `WRITERS` with its exact site count;
* every route handler reaches exactly the writers its record allows, and a route
  outside the registry, or a GET, reaches none (`tests/write_site_scan.py`);
* the routes that commit through `_commit_registered_write` behave as their
  record says on real projects on disk: a concurrent writer is never lost, an
  identity write re-applies, a positional one is refused, a no-op re-checks its
  version.

The scan is a tripwire with stated limits (see `write_site_scan.py`), backed by the
behavior tests below for the commit path itself.
"""

import asyncio
import importlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

import server
from server import project_manager as pm
from server import project_write_registry as registry
from server.timeline_state import Asset, GenerationJob, Scene

import write_site_scan as scanner

ROOT = Path(__file__).resolve().parents[1]
P = "/sonder-editor/project/{project_id}"
SCENE = f"{P}/scenes/{{scene_id}}"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _load_route_module(monkeypatch):
    fake = SimpleNamespace(instance=SimpleNamespace(routes=web.RouteTableDef()))
    monkeypatch.setattr(server, "PromptServer", fake, raising=False)
    from server import routes
    return importlib.reload(routes)


@pytest.fixture(scope="module")
def scan():
    return scanner.Scan(scanner.repo_sources(str(ROOT)))


def _is_project_route(path):
    return path == "/sonder-editor/project" or path.startswith("/sonder-editor/project/")


# -- 1. completeness ------------------------------------------------------------------

def test_the_registry_names_exactly_the_mutating_project_routes(monkeypatch):
    routes = _load_route_module(monkeypatch)
    table = {f"{route.method} {route.path}" for route in routes.routes
             if route.method in MUTATING and _is_project_route(route.path)}
    assert table - registry.ROUTES.keys() == set(), "unregistered routes"
    assert registry.ROUTES.keys() - table == set(), "registered routes that no longer exist"


def test_the_run_routes_are_registered_onto_the_same_table(monkeypatch):
    """`register_run_output_routes` runs inside a `try` that only logs, so a broken
    import would drop these silently; completeness above would then fail."""
    routes = _load_route_module(monkeypatch)
    paths = {route.path for route in routes.routes}
    assert f"{P}/runs/hold" in paths


# -- 2. vocabulary ----------------------------------------------------------------------

@pytest.mark.parametrize("key", sorted(registry.ROUTES))
def test_each_route_record_is_well_formed(key):
    record = registry.ROUTES[key]
    assert record.commit in registry.COMMITS
    assert record.evidence in registry.EVIDENCE
    assert record.history in registry.HISTORY
    assert isinstance(record.run_reads, bool) and isinstance(record.repair_load, bool)
    if record.addressing.startswith(registry.DERIVED_PREFIX):
        assert record.commit in registry.HELPER_COMMITS
    elif record.commit in registry.HELPER_COMMITS:
        assert record.addressing in {"identity", "positional"}
    else:
        assert record.addressing == "n/a"
    if record.evidence == "scene_certificate":
        assert record.commit == "versioned"
    if record.commit != "versioned":
        assert record.reason.strip(), "a non-versioned commit states its reason"
    # The helper loads through `_apply_project_versioned_sync`, repair on; nothing else
    # may load with the repair save (a read or a self-committing route never writes on
    # its load).
    assert record.repair_load == (record.commit in registry.HELPER_COMMITS)
    if record.expiry_condition:
        assert record.commit == "queue_rebase"


def test_every_derived_addressing_has_exactly_one_derivation(monkeypatch):
    routes = _load_route_module(monkeypatch)
    named = {record.addressing[len(registry.DERIVED_PREFIX):]
             for record in registry.ROUTES.values()
             if record.addressing.startswith(registry.DERIVED_PREFIX)}
    assert named == set(routes._ADDRESSING_DERIVATIONS)


@pytest.mark.parametrize("qual", sorted(registry.WRITERS))
def test_each_writer_record_is_well_formed(qual):
    writer = registry.WRITERS[qual]
    assert writer.sites >= 1 and writer.reason.strip()
    assert writer.kind in registry.WRITER_KINDS
    assert set(writer.routes) <= registry.ROUTES.keys()
    if writer.kind == "machinery":
        assert not writer.expiry_condition
    else:
        assert writer.expiry_condition.strip(), "a bare writer says what retires it"


# -- 3. write sites ------------------------------------------------------------------

def test_every_writer_is_listed_with_its_exact_sites(scan):
    found = scan.writers()
    unlisted = {qual: count for qual, count in found.items() if qual not in registry.WRITERS}
    assert unlisted == {}, "a new project writer: register it or route it through the helper"
    changed = {qual: (registry.WRITERS[qual].sites, found.get(qual, 0))
               for qual in registry.WRITERS if found.get(qual, 0) != registry.WRITERS[qual].sites}
    assert changed == {}, "(listed, found) sites; a dead or grown writer"


def test_only_the_helper_calls_the_versioned_commit(scan):
    callers = {qual for qual, targets in scan.edges.items()
               if "server.routes:_apply_project_versioned_sync" in targets}
    assert callers == {"server.routes:_commit_registered_write"}


# -- 4. handler conformance ----------------------------------------------------------

def _handler_qual(scan, handler):
    code = handler.__code__
    qual = scan.function_at(code.co_filename, code.co_firstlineno)
    assert qual, f"no scanned function at {code.co_filename}:{code.co_firstlineno}"
    return qual


def test_every_route_reaches_exactly_what_its_record_allows(scan, monkeypatch):
    routes = _load_route_module(monkeypatch)
    problems = []
    for route in routes.routes:
        key = f"{route.method} {route.path}"
        reached = scan.reach(_handler_qual(scan, route.handler))
        record = registry.ROUTES.get(key)
        if record is None:
            if route.method in MUTATING and (reached["writers"] or reached["helper"]
                                             or reached["repair"]):
                problems.append((key, "an unregistered route writes", reached))
            elif route.method not in MUTATING and (reached["writers"] or reached["helper"]):
                problems.append((key, "a read route writes", reached))
            continue
        allowed = {qual for qual, writer in registry.WRITERS.items() if key in writer.routes}
        if record.commit in registry.HELPER_COMMITS:
            if not reached["helper"] or reached["writers"]:
                problems.append((key, "a helper route must reach only the helper", reached))
            continue
        if reached["helper"]:
            problems.append((key, "reaches the helper without a helper commit", reached))
        if reached["writers"] != allowed:
            problems.append((key, f"writers {sorted(allowed)} expected", reached))
        if reached["repair"] != record.repair_load:
            problems.append((key, f"repair_load {record.repair_load} declared", reached))
        if record.commit == "none" and reached["checked_load"]:
            # A read-shaped POST loads without the version gate: it states no
            # precondition, and a stale page's read is not a conflict.
            problems.append((key, "a none route loads version-checked", reached))
    assert problems == []


def test_the_export_job_commits_through_the_generated_commit(scan):
    reached = scan.reach("server.routes:api_start_render_timeline")
    assert reached["writers"] == {"server.project_commit:save_generated_project"}


# -- 4b. project.json literals ---------------------------------------------------------

PROJECT_JSON_LITERALS = {
    "nodes.editor_node:_list_project_choices": "Lists folders holding a project.",
    "nodes.editor_node:_project_file_exists": "Tells a removed project from another missing file.",
    "server.external_links:preview_link_target": "Checks a link target is a project.",
    "server.external_links:validate_link_target": "Checks a link target is a project.",
    "server.launcher_thumbnails:ThumbnailWorker._process": "Checks a folder is a project.",
    "server.project_manager:create_project": "The new project's path.",
    "server.project_manager:load_project": "Reads the root.",
    "server.project_manager:read_project_document": "Reads the root.",
    "server.project_manager:save_project": "The sink: writes the root.",
    "server.project_manager:scan_projects": "Lists projects.",
    "server.project_manager:verify_project_version": "Reads the root's version.",
    "server.project_manager:write_project_root": "The sink: publishes the root.",
    "server.project_repair:_Plan.__init__": "Reads the root for the repair check.",
    "server.project_commit:_project_root_exists": "Tells a removed project from another missing file.",
    "server.project_run_pins:take": "Links (or copies) the root into a run pin; never writes it.",
    "server.run_takes:live_is_pin": "Compares the live root's identity with a run pin's; never writes it.",
    "server.project_storage:assemble_for_save": "Reads the stored root during a save.",
    "server.project_storage:collect_unreferenced_components": "Reads the root for GC.",
    "server.project_storage:read_asset_provenance_batch": "Reads the root.",
    "server.project_storage:read_prompt_history": "Reads the root.",
    "server.proxy_media:ProxyWorker._resolved": "Checks a folder is a project.",
    "server.proxy_media:_project_file_stamp": "Stats the root.",
    "server.routes:_StagedMediaBatch._recorded_media_paths": "Reads the root.",
    "server.routes:_find_project_dir_in_base": "Finds a project folder.",
    "server.routes:_project_dir_for_folder": "Finds a project folder.",
    "server.routes:_resolve_cutoff_project.find": "Checks a cached folder still holds a project.",
    "server.routes:_sdk_locate_project.locate": "Finds a project folder.",
}


# Functions naming the file more than once; every other entry names it once.
PROJECT_JSON_LITERAL_COUNTS = {"server.routes:_find_project_dir_in_base": 2}


def test_every_project_json_literal_is_allowlisted(scan):
    """A raw writer of the root (`atomic_replace` or `open(..., "w")` on it) cannot
    pass the sink scan silently: naming the file puts the function here."""
    found = {qual: len(lines) for qual, lines in scan.literal_sites.items()}
    expected = {qual: PROJECT_JSON_LITERAL_COUNTS.get(qual, 1) for qual in PROJECT_JSON_LITERALS}
    assert found == expected, "a new, moved or stale project.json reference"


# -- 5. the commit kinds, frozen ------------------------------------------------------

def test_there_is_no_bare_route_kind():
    """Write pipeline 1c converted the last bare route saves and deleted the kind."""
    assert "unguarded" not in registry.COMMITS
    assert not hasattr(registry, "UNGUARDED_AT_1A")


# Every route that commits outside the helper, and every writer, frozen by kind: a
# new one, of any kind, is a reviewed edit here, never only a registry entry. (A bare
# save registered as `self_reload` would otherwise pass every other check.)
FROZEN_SELF_COMMITTING = {
    "self_reload": {f"POST {P}/assets/sync", f"POST {P}/assets/import", f"POST {P}/assets/from-output",
                    f"POST {P}/assets/{{asset_id}}/replace", f"PUT {SCENE}/restore"},
    "create_or_configure": {"POST /sonder-editor/project"},
    "repair_digest": {f"POST {P}/storage/repair"},
    "deferred_job": {f"POST {P}/render_timeline"},
}
FROZEN_WRITERS = {
    "machinery": {
        "server.routes:_apply_project_versioned_sync",
        "server.project_manager:save_project",
        "server.project_manager:create_project",
        "server.routes:api_create_project.create_configured_project",
        "server.project_repair:repair_storage",
        "server.routes:_save_versioned_sync_phase",
        "server.routes:_commit_sync_purge",
        "server.routes:_commit_staged_registrations",
        "server.routes:_streamed_replace_commit",
        "server.routes:api_restore_scene",
        "server.routes:_load_project_from_request",
        "nodes.io_nodes:_return_leased_job_to_pending",
        "server.project_commit:claim_queue_job",
        "server.project_commit:fail_queue_job",
    },
    "bare": {
        # Only its `None` base, which no caller passes.
        "server.project_commit:save_generated_project",
    },
}


def test_the_routes_that_commit_outside_the_helper_are_frozen_by_kind():
    actual = {}
    for key, record in registry.ROUTES.items():
        if record.commit not in registry.HELPER_COMMITS and record.commit != "none":
            actual.setdefault(record.commit, set()).add(key)
    assert actual == FROZEN_SELF_COMMITTING


def test_the_writers_are_frozen_by_kind():
    actual = {}
    for qual, writer in registry.WRITERS.items():
        actual.setdefault(writer.kind, set()).add(qual)
    assert actual == FROZEN_WRITERS


# -- 6. guard the guard ----------------------------------------------------------------

_SINK_MODULE = '''
def save_project(project, **kwargs):
    write_project_root(project)

def write_project_root(project):
    pass
'''


def _synthetic(sources):
    files = {"server.project_manager": ("server/project_manager.py", _SINK_MODULE)}
    files.update({name: (f"{name.replace('.', '/')}.py", text) for name, text in sources.items()})
    return scanner.Scan(files)


@pytest.mark.parametrize("body", [
    "save_project(p)",
    "run(lambda: save_project(p))",
    "await run_project_io(save_project, p)",
    "executor.submit(save_project, p)",
    "s = save_project\n    s(p)",
    "pm.save_project(p)",
    "sp(p)",
])
def test_the_scan_sees_each_way_of_naming_a_sink(body):
    scan = _synthetic({"server.routes": f'''
from .project_manager import save_project
from . import project_manager as pm
from .project_manager import save_project as sp

async def handler(p):
    {body}
'''})
    assert scan.writers().get("server.routes:handler")


def test_the_scan_sees_a_function_local_import_and_a_nodes_import():
    scan = _synthetic({
        "server.routes": '''
def handler(p):
    from .project_manager import write_project_root
    write_project_root(p)
''',
        "nodes.io_nodes": '''
from ..server.project_manager import save_project

def commit(p):
    save_project(p)
''',
    })
    assert scan.writers() == {"server.project_manager:save_project": 1,
                              "server.routes:handler": 1, "nodes.io_nodes:commit": 1}


def test_the_scan_counts_module_level_aliases():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project
SAVERS = {"default": save_project}
'''})
    assert scan.writers().get("server.routes:SAVERS") == 1


@pytest.mark.parametrize("body", [
    "import server.project_manager\n    server.project_manager.save_project(p)",
    "pm = project_manager\n    pm.save_project(p)",
    "commit(project_manager, p)",
])
def test_the_scan_counts_a_sink_named_on_any_object(body):
    scan = _synthetic({"server.routes": f'''
from . import project_manager

def commit(mod, p):
    mod.save_project(p)

def handler(p):
    {body}
'''})
    assert scan.reach("server.routes:handler")["writers"], "the write is reachable"


def test_the_scan_follows_module_level_aliases_and_dispatch_tables_of_a_writer():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project

def commit(p):
    save_project(p)

_COMMIT = commit
_OPS = {"x": commit}

def via_alias(p):
    _COMMIT(p)

def via_table(p):
    _OPS["x"](p)
'''})
    assert scan.reach("server.routes:via_alias")["writers"] == {"server.routes:commit"}
    assert scan.reach("server.routes:via_table")["writers"] == {"server.routes:commit"}


def test_the_scan_follows_inherited_methods_and_counts_class_bodies():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project

class Base:
    def commit(self, p):
        save_project(p)

class Child(Base):
    def handle(self, p):
        self.commit(p)

class Holder:
    saver = save_project
'''})
    assert scan.reach("server.routes:Child.handle")["writers"] == {"server.routes:Base.commit"}
    assert scan.writers().get("server.routes:<module>") == 1


def test_the_scan_follows_wrappers_and_keeps_nested_names_apart():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project

def wrapper(p):
    save_project(p)

def first(p):
    def apply(project):
        wrapper(project)
    return apply

def second(p):
    def apply(project):
        return project
    return apply
'''})
    assert scan.reach("server.routes:first")["writers"] == {"server.routes:wrapper"}
    assert scan.reach("server.routes:second")["writers"] == set()


def test_the_scan_unions_same_named_definitions():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project
if FLAG:
    def commit(p):
        return p
else:
    def commit(p):
        save_project(p)
'''})
    assert scan.writers().get("server.routes:commit") == 1


def test_the_scan_resolves_an_imported_singleton_of_a_class_with_no_direct_sink():
    scan = _synthetic({"server.commit": '''
from .project_manager import save_project

def commit(p):
    save_project(p)
''', "server.jobs": '''
from .commit import commit

class Jobs:
    def submit_job(self, p):
        self._run(p)

    def _run(self, p):
        commit(p)

JOBS = Jobs()
''', "server.routes": '''
from .jobs import JOBS

def via_singleton(p):
    JOBS.submit_job(p)

def via_unknown(manager, p):
    manager._run(p)

def via_generic(thread):
    thread.start()
'''})
    assert scan.reach("server.routes:via_singleton")["writers"] == {"server.commit:commit"}
    # Transitive: `_run` reaches a writer one call away, so an unknown `x._run` does too.
    assert scan.reach("server.routes:via_unknown")["writers"] == {"server.commit:commit"}
    assert scan.reach("server.routes:via_generic")["writers"] == set()


def test_the_scan_models_the_loaders_repair_save():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project

def _load_project_from_request(request, repair_missing_frames=True):
    save_project(request)

async def repair_on(request):
    return await run_project_io(_load_project_from_request, request)

async def repair_off(request):
    return await run_project_io(_load_project_from_request, request,
                                repair_missing_frames=False, version_checked=False)

def repair_off_call(request):
    return _load_project_from_request(request, repair_missing_frames=False)
'''})
    assert scan.reach("server.routes:repair_on") == {
        "writers": set(), "repair": True, "checked_load": True, "helper": False}
    assert scan.reach("server.routes:repair_off")["repair"] is False
    assert scan.reach("server.routes:repair_off")["checked_load"] is False
    assert scan.reach("server.routes:repair_off_call")["repair"] is False
    assert scan.reach("server.routes:repair_off_call")["checked_load"] is True


def test_the_scan_treats_a_version_unchecked_load_as_repair_free():
    """The loader refuses a version-unchecked load that repairs, so
    `version_checked=False` alone turns the repair off."""
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project

def _load_project_from_request(request, repair_missing_frames=True, version_checked=True):
    save_project(request)

def unchecked(request):
    return _load_project_from_request(request, version_checked=False)
'''})
    assert scan.reach("server.routes:unchecked") == {
        "writers": set(), "repair": False, "checked_load": False, "helper": False}


def test_an_unlisted_writer_fails_the_allowlist():
    scan = _synthetic({"server.routes": '''
from .project_manager import save_project

def sneaky(p):
    save_project(p)
'''})
    assert "server.routes:sneaky" in set(scan.writers()) - registry.WRITERS.keys()


# -- 7. behavior of the helper routes on projects on disk ----------------------------

def _request(dir_name, *, match=None, body=None, method="POST", query=None):
    request = _Request(match_info={"project_id": dir_name, **(match or {})},
                       body=body, method=method, query=query)
    return request


class _Request(dict):
    def __init__(self, *, match_info, body=None, method="POST", query=None, headers=None):
        super().__init__()
        self.match_info = match_info
        self.query = query or {}
        self.headers = dict(headers or {})
        self.method = method
        self.path = "/sonder-editor/project/test"
        self._body = body

    async def json(self):
        if self._body is None:
            raise json.JSONDecodeError("empty", "", 0)
        return self._body

    async def multipart(self):
        """A multipart body given as ``{"multipart": {name: bytes | str}}``."""
        return _Multipart(self._body["multipart"])


class _Part:
    def __init__(self, name, value):
        self.name = name
        self._value = value

    async def read(self, decode=False):
        return self._value if isinstance(self._value, bytes) else self._value.encode()

    async def text(self):
        return self._value if isinstance(self._value, str) else self._value.decode()


class _Multipart:
    def __init__(self, fields):
        self._parts = [_Part(name, value) for name, value in fields.items()]

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for part in self._parts:
            yield part


def _png_bytes(size=(4, 3)):
    from io import BytesIO
    from PIL import Image
    buffer = BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _fixture(tmp_path):
    project = pm.create_project("Registry", 24, 512, 512, "free", str(tmp_path))
    project = pm.load_project(project.project_dir)
    media = Path(project.project_dir) / "media"
    media.mkdir(exist_ok=True)
    trashed = datetime.now().isoformat()
    for asset_id in ("gone-1", "gone-2"):
        (media / f"{asset_id}.png").write_bytes(b"png")
        project.assets.append(Asset(asset_id=asset_id, name=f"{asset_id}.png", asset_type="image",
                                    path=f"media/{asset_id}.png", trashed_at=trashed))
    (media / "shot-1.png").write_bytes(b"png")
    project.assets.append(Asset(asset_id="shot-1", name="shot-1.png", asset_type="image",
                                path="media/shot-1.png", folder="Shots"))
    # The source of Add Frame to Guides; the tests stub the decode.
    (media / "clip-1.mp4").write_bytes(b"not really a video")
    project.assets.append(Asset(asset_id="clip-1", name="clip-1.mp4", asset_type="video",
                                path="media/clip-1.mp4"))
    scene = Scene(scene_id="s1", name="One", duration_frames=48)
    scene.saved_selections = [{"name": "Keep", "start": 0, "end": 10},
                              {"name": "Drop", "start": 10, "end": 20}]
    project.scenes = [scene, Scene(scene_id="s2", name="Two", duration_frames=48)]
    project.generation_queue = [
        GenerationJob(job_id="done", scene_id="s1", status="completed"),
        GenerationJob(job_id="waiting", scene_id="s1", status="pending"),
    ]
    pm.save_project(project, notify=False)
    return project.project_dir


def _write_concurrently(project_dir, token, mutate=None):
    other = pm.load_project(project_dir)
    other.metadata.setdefault("concurrent", []).append(token)
    if mutate:
        mutate(other)
    pm.save_project(other, notify=False)


def _arm(monkeypatch, routes, project_dir, *, at="first", mutate=None):
    """Commit an unrelated change once, right after the chosen load.

    ``first`` wraps the request loader; ``retry`` wraps the reload a re-application
    uses, so a no-op that only a retry reaches meets a moved disk too.
    """
    armed = {"left": 1}
    name = "_load_project_from_request" if at == "first" else "_load_project_after_queue_conflict"
    real = getattr(routes, name)

    def wrapped(*args, **kwargs):
        loaded = real(*args, **kwargs)
        if armed["left"]:
            armed["left"] -= 1
            _write_concurrently(project_dir, f"after-{at}-load", mutate)
        return loaded

    monkeypatch.setattr(routes, name, wrapped)
    return armed


def _spy_helper(monkeypatch, routes):
    keys = []
    real = routes._commit_registered_write

    def spy(request, route_key, apply_fn, **kwargs):
        keys.append(route_key)
        return real(request, route_key, apply_fn, **kwargs)

    monkeypatch.setattr(routes, "_commit_registered_write", spy)
    return keys


def _records_agree(payload, disk):
    """Trash and Restore answer with the committed records (write pipeline Phase 2)."""
    return all(record["trashed_at"] == (disk.get_asset(record["asset_id"]).trashed_at or "")
               and record["folder"] == (disk.get_asset(record["asset_id"]).folder or "")
               for record in payload["assets"]) and bool(payload["assets"])


def _run(routes, key, request):
    method, path = key.split(" ", 1)
    handler = next(route.handler for route in routes.routes
                   if route.method == method and route.path == path)
    return asyncio.run(handler(request))


def _payload(response):
    return json.loads(response.body.decode("utf-8"))


# Each helper route with a production-shaped body, and what its success leaves on disk.
_ROUTE_CASES = {
    f"POST {SCENE}/mutations": dict(
        match={"scene_id": "s1"},
        body={"operations": [{"type": "update_scene_fields", "fields": {"name": "Renamed"}}]},
        applied=lambda p: p.get_scene("s1").name == "Renamed"),
    f"POST {SCENE}/duplicate": dict(
        match={"scene_id": "s1"}, body={},
        applied=lambda p: len(p.scenes) == 3),
    f"DELETE {SCENE}": dict(
        match={"scene_id": "s2"}, method="DELETE",
        applied=lambda p: p.get_scene("s2") is None),
    f"DELETE {SCENE}/saved_selections/{{index}}": dict(
        match={"scene_id": "s1", "index": "1"}, method="DELETE",
        body={"expected": {"name": "Drop", "start": 10, "end": 20}},
        applied=lambda p: [s["name"] for s in p.get_scene("s1").saved_selections] == ["Keep"]),
    f"POST {P}/assets/permanent": dict(
        body={"asset_id": "gone-1", "confirmed_usage_keys": []},
        applied=lambda p: p.get_asset("gone-1") is None),
    f"POST {P}/assets/bulk-permanent-delete": dict(
        body={"asset_ids": ["gone-1", "gone-2"], "confirmed_usage_keys": []},
        applied=lambda p: p.get_asset("gone-1") is None and p.get_asset("gone-2") is None),
    f"POST {P}/assets/empty-trash": dict(
        body={"asset_ids": ["gone-1", "gone-2"]},
        applied=lambda p: not [a for a in p.assets if a.trashed_at]),
    f"DELETE {P}/assets/folders": dict(
        method="DELETE", body={"folder": "Shots", "force": False, "asset_ids": ["shot-1"]},
        applied=lambda p: bool(p.get_asset("shot-1").trashed_at)),
    f"PUT {SCENE}/saved_selections/{{index}}": dict(
        match={"scene_id": "s1", "index": "1"}, method="PUT",
        body={"name": "Renamed", "expected": {"name": "Drop", "start": 10, "end": 20},
              "expected_list": [{"name": "Keep", "start": 0, "end": 10},
                                {"name": "Drop", "start": 10, "end": 20}]},
        applied=lambda p: [s["name"] for s in p.get_scene("s1").saved_selections]
        == ["Keep", "Renamed"]),
    f"POST {P}/references/mutations": dict(
        body={"operations": [{"type": "create_reference", "reference_id": "ref-registry",
                              "fields": {"name": "Created", "kind": "character",
                                         "reference_class": "subject"}}]},
        applied=lambda p: [r.reference_id for r in p.references] == ["ref-registry"]),
    f"POST {P}/queue": dict(
        body={"scene_id": "s1", "prompt": "registry",
              "prompt_sections": [{"start_frame": 0, "end_frame": 24, "prompt": "registry"}]},
        applied=lambda p: len(p.generation_queue) == 3),
    f"POST {P}/queue/batch": dict(
        body={"jobs": [{"scene_id": "s1", "prompt": "registry",
                        "prompt_sections": [{"start_frame": 0, "end_frame": 24, "prompt": "registry"}]}]},
        applied=lambda p: len(p.generation_queue) == 3),
    f"POST {P}/queue/mutations": dict(
        body={"operations": [{"type": "delete_job", "job_id": "waiting"}]},
        applied=lambda p: [j.job_id for j in p.generation_queue] == ["done"]),
    # -- converted in write pipeline 1c. `agrees(payload, disk)`: the answer describes
    # the document that committed, not the first attempt's.
    f"PUT {P}": dict(
        method="PUT", body={"name": "Renamed", "metadata": {"registry_key": "set"}},
        applied=lambda p: p.name == "Renamed" and p.metadata["registry_key"] == "set",
        agrees=lambda payload, disk: payload["modified_at"] == disk.modified_at
        and payload["metadata"]["concurrent"] == ["after-first-load"]),
    f"POST {P}/assets/folders": dict(
        body={"folder": "New"},
        applied=lambda p: "New" in p.metadata["asset_folders"],
        agrees=lambda payload, disk: "New" in payload["folders"]),
    f"PUT {P}/assets/folders": dict(
        method="PUT", body={"old_folder": "Shots", "new_folder": "Takes"},
        applied=lambda p: p.get_asset("shot-1").folder == "Takes",
        agrees=lambda payload, disk: {k: v for k, v in payload.items() if k != "assets"}
            == {"folders": ["Takes"], "assets_moved": 1}
            and [r["asset_id"] for r in payload["assets"]] == ["shot-1"] and _records_agree(payload, disk)),
    f"PUT {P}/assets/bulk-move": dict(
        method="PUT", body={"asset_ids": ["shot-1"], "folder": "Moved"},
        applied=lambda p: p.get_asset("shot-1").folder == "Moved",
        agrees=lambda payload, disk: payload["updated"] == 1 and "Moved" in payload["folders"]
            and [r["asset_id"] for r in payload["assets"]] == ["shot-1"] and _records_agree(payload, disk)),
    f"POST {P}/assets/bulk-delete": dict(
        body={"asset_ids": ["shot-1"]},
        applied=lambda p: bool(p.get_asset("shot-1").trashed_at),
        agrees=lambda payload, disk: {k: v for k, v in payload.items() if k != "assets"} == {"trashed": ["shot-1"]}
            and _records_agree(payload, disk)),
    f"POST {P}/assets/restore": dict(
        body={"asset_id": "gone-1"},
        applied=lambda p: not p.get_asset("gone-1").trashed_at,
        agrees=lambda payload, disk: payload["restored"] is True
        and payload["asset"]["trashed_at"] == ""),
    f"POST {P}/assets/bulk-restore": dict(
        body={"asset_ids": ["gone-1", "gone-2"]},
        applied=lambda p: not p.get_asset("gone-1").trashed_at and not p.get_asset("gone-2").trashed_at,
        agrees=lambda payload, disk: {k: v for k, v in payload.items() if k != "assets"}
            == {"restored": ["gone-1", "gone-2"], "unchanged": []} and _records_agree(payload, disk)),
    f"PUT {P}/assets/{{asset_id}}": dict(
        match={"asset_id": "shot-1"}, method="PUT", body={"favorite": True, "name": "Fav"},
        applied=lambda p: p.get_asset("shot-1").favorite and p.get_asset("shot-1").name == "Fav",
        agrees=lambda payload, disk: payload["favorite"] is True and payload["name"] == "Fav"),
    f"DELETE {P}/assets/{{asset_id}}": dict(
        match={"asset_id": "shot-1"}, method="DELETE", body={"force": False},
        applied=lambda p: bool(p.get_asset("shot-1").trashed_at),
        agrees=lambda payload, disk: payload["trashed_at"] == disk.get_asset("shot-1").trashed_at),
    f"POST {P}/scenes": dict(
        body={"name": "Three", "duration_frames": 48},
        applied=lambda p: [s.name for s in p.scenes] == ["One", "Two", "Three"],
        agrees=lambda payload, disk: payload == disk.get_scene(payload["scene_id"]).to_dict()),
    f"POST {SCENE}/saved_selections": dict(
        match={"scene_id": "s1"}, body={"start": 30, "end": 40},
        applied=lambda p: [s["name"] for s in p.get_scene("s1").saved_selections]
        == ["Keep", "Drop", "Selection 3"],
        agrees=lambda payload, disk: payload["index"] == 2
        and payload["entry"] == disk.get_scene("s1").saved_selections[2]),
    # Add Frame to Guides commits a load taken after its file is published, so the
    # concurrent writer lands after that load instead (`fresh`).
    f"POST {P}/assets/viewport_snapshot": dict(
        fresh=True,
        body={"multipart": {"file": _png_bytes(),
                            "metadata": json.dumps({"source_path": "media/clip-1.mp4",
                                                    "timeline_frame_index": 7})}},
        applied=lambda p: [a.name for a in p.assets if a.name.startswith("Viewport Snapshot")]
        == ["Viewport Snapshot 7"],
        agrees=lambda payload, disk: disk.get_asset(payload["asset_id"]).name == "Viewport Snapshot 7"),
    # A View pane's frame: the run output is checked by `_check_output_item`, stubbed
    # here (its own tests are in test_view_output_frame.py).
    f"POST {P}/assets/output-frame": dict(
        fresh=True,
        prepare=lambda routes, monkeypatch: monkeypatch.setattr(routes, "_check_output_item", lambda _raw: {
            "code": "", "revision": "3:4", "resolved": routes.output_assets.Resolved(
                prompt_id="p1", source="9", real_node="9", found_in="run", title="Hero",
                entry={"channel": "images", "file": {"filename": "a.mp4", "subfolder": "", "type": "temp"}})}),
        body={"multipart": {"file": _png_bytes(),
                            "metadata": json.dumps({"item": {"prompt_id": "p1", "source": "9"},
                                                    "position": 1, "frame": 12, "media_time": 0.5})}},
        applied=lambda p: [a.name.endswith("_0001_f12.png") for a in p.assets if a.name.startswith("Hero_")]
        == [True],
        agrees=lambda payload, disk: disk.get_asset(payload["asset_id"]).folder == "Previews"),
    f"POST {P}/assets/extract_frame": dict(
        fresh=True, body={"asset_id": "clip-1", "frame_index": 3},
        applied=lambda p: [a.name for a in p.assets if a.name.startswith("Frame ")] == ["Frame 3"],
        agrees=lambda payload, disk: disk.get_asset(payload["asset_id"]).name == "Frame 3"),
}

HELPER_ROUTES = sorted(key for key, record in registry.ROUTES.items()
                       if record.commit in registry.HELPER_COMMITS)


def test_every_helper_route_has_a_behavior_case():
    assert sorted(_ROUTE_CASES) == HELPER_ROUTES


def _setup(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir = _fixture(tmp_path)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(routes, "_regenerate_thumbnail_if_current", lambda *a, **k: None,
                        raising=False)
    # Add Frame to Guides' decode: a small frame instead of ffmpeg on a fake video.
    import numpy as np
    monkeypatch.setattr(routes, "read_original_frame",
                        lambda *a, **k: (np.zeros((6, 8, 3), dtype=np.uint8), "ffmpeg"))
    monkeypatch.setattr(routes, "resolve_source_color_interpretation", lambda *a, **k: None)
    return routes, project_dir, Path(project_dir).name


def _arm_after_fresh_load(monkeypatch, routes, project_dir):
    """Commit an unrelated change once, right after `_commit_derived_image`'s fresh
    load: its attempt 1 then conflicts and re-applies."""
    real = routes._commit_registered_write
    armed = {"left": 1}

    def wrapped(request, route_key, apply_fn, **kwargs):
        if kwargs.get("first_project") is not None and armed["left"]:
            armed["left"] -= 1
            _write_concurrently(project_dir, "after-first-load")
        return real(request, route_key, apply_fn, **kwargs)

    monkeypatch.setattr(routes, "_commit_registered_write", wrapped)


@pytest.mark.parametrize("key", HELPER_ROUTES)
def test_a_header_less_identity_write_keeps_a_concurrent_writers_change(key, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    case = _ROUTE_CASES[key]
    if case.get("prepare"):
        case["prepare"](routes, monkeypatch)
    if case.get("fresh"):
        _arm_after_fresh_load(monkeypatch, routes, project_dir)
    keys = _spy_helper(monkeypatch, routes)
    if not case.get("fresh"):
        _arm(monkeypatch, routes, project_dir)
    reloads = []
    real_reload = routes._load_project_after_queue_conflict
    monkeypatch.setattr(routes, "_load_project_after_queue_conflict",
                        lambda *a, **k: reloads.append(1) or real_reload(*a, **k))
    request = _request(dir_name, match=case.get("match"), body=case.get("body"),
                       method=case.get("method", "POST"))

    response = _run(routes, key, request)

    assert response.status in (200, 201), _payload(response)
    assert keys == [key], "the handler names its own registry key"
    disk = pm.load_project(project_dir)
    assert case["applied"](disk)
    assert disk.metadata["concurrent"] == ["after-first-load"]
    # The version the response advertises is the one that committed.
    assert request["sonder_editor_project"].modified_at == disk.modified_at
    assert len(reloads) == 1, "the concurrent write was met by one re-application"
    if "scene" in (payload := _payload(response)) and isinstance(payload["scene"], dict):
        assert payload["scene"] == disk.get_scene(payload["scene"]["scene_id"]).to_dict()
    if "agrees" in case:
        assert case["agrees"](payload, disk), payload


_DECLINED = "declined"


@pytest.mark.parametrize("key, body", [
    (f"DELETE {SCENE}/saved_selections/{{index}}", {}),
    (f"DELETE {SCENE}/saved_selections/{{index}}", []),
    (f"POST {SCENE}/mutations",
     {"operations": [{"type": "set_lane_count", "lane_type": "video", "count": 3,
                      "lane_ids": ["new-lane-1", "new-lane-2"], "expected": {"lane_count": 1}}]}),
    # `derived:project_update`: each positional body class.
    (f"PUT {P}", {"prompt_semantic_units": []}),
    (f"PUT {P}", {"prompt_context_profiles": []}),
    (f"PUT {P}", {"metadata": {"prompt_channel_template": "default"}}),
    (f"PUT {P}", {"frame_constraint": {"step": 8, "offset": 1}}),
    (f"PUT {P}", {"audio_constraint": {"step": 2}}),
    (f"PUT {P}", {"name": "Declined", _DECLINED: True}),
])
def test_a_positional_write_is_refused_and_the_concurrent_change_stands(
        key, body, tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    case = _ROUTE_CASES[key]
    headers = {}
    if isinstance(body, dict) and body.pop(_DECLINED, False):
        headers[routes.scene_mutation_addressing.REPLAY_DECLINED_HEADER] = (
            routes.scene_mutation_addressing.REPLAY_DECLINED_VALUE)
    if key == f"PUT {P}" and "metadata" in body:
        body["metadata"]["prompt_channel_template"] = (
            routes.prompt_channel_templates.DEFAULT_NEW_PROJECT_CHANNEL_TEMPLATE_ID)
    before = pm.load_project(project_dir)
    _arm(monkeypatch, routes, project_dir)
    request = _Request(match_info={"project_id": dir_name, **(case.get("match") or {})},
                       body=body, method=case.get("method", "POST"), headers=headers)

    with pytest.raises(pm.ProjectVersionConflict):
        _run(routes, key, request)

    disk = pm.load_project(project_dir)
    assert disk.metadata["concurrent"] == ["after-first-load"]
    assert [s["name"] for s in disk.get_scene("s1").saved_selections] == ["Keep", "Drop"]
    assert disk.get_scene("s1").video_lane_count != 3
    assert disk.name == before.name
    assert (disk.frame_constraint, disk.audio_constraint) == (before.frame_constraint,
                                                              before.audio_constraint)


def _spy_verify(monkeypatch, routes):
    verified = []
    real_verify = routes.verify_project_version

    def spy(project, **kwargs):
        verified.append(kwargs.get("expected_modified_at"))
        return real_verify(project, **kwargs)

    monkeypatch.setattr(routes, "verify_project_version", spy)
    return verified


def test_a_scene_no_op_rechecks_its_version_and_answers_from_the_current_document(
        tmp_path, monkeypatch):
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    verified = _spy_verify(monkeypatch, routes)
    _arm(monkeypatch, routes, project_dir)
    request = _request(dir_name, match={"scene_id": "s1"}, body={"operations": [
        {"type": "update_scene_fields", "fields": {"name": "One"}}]})

    response = _run(routes, f"POST {SCENE}/mutations", request)

    assert response.status == 200
    assert len(verified) == 2, "the stale no-op was checked, refused and re-applied"
    disk = pm.load_project(project_dir)
    assert request["sonder_editor_project"].modified_at == disk.modified_at
    assert disk.metadata["concurrent"] == ["after-first-load"]


@pytest.mark.parametrize("key, match, body, method, clear_completed_first", [
    (f"POST {P}/queue/mutations", None,
     {"operations": [{"type": "delete_job", "job_id": "missing"}]}, "POST", False),
    # Clear completed, the dormant card's `DELETE /queue` until write pipeline Phase 5.
    (f"POST {P}/queue/mutations", None,
     {"operations": [{"type": "clear_completed"}]}, "POST", True),
])
def test_a_queue_no_op_answers_from_its_own_load_without_the_lock_check(
        key, match, body, method, clear_completed_first, tmp_path, monkeypatch):
    """`NOOP_UNVERIFIED_COMMITS`: a queue no-op writes nothing and skips the in-lock
    version check, so it never waits behind concurrent loads. It answers from the
    document it loaded, as 0.9.4 did."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    if clear_completed_first:
        disk = pm.load_project(project_dir)
        disk.generation_queue = [job for job in disk.generation_queue if job.status != "completed"]
        pm.save_project(disk, notify=False)
    loaded = pm.load_project(project_dir).modified_at
    verified = _spy_verify(monkeypatch, routes)
    _arm(monkeypatch, routes, project_dir)
    request = _request(dir_name, match=match, body=body, method=method)

    response = _run(routes, key, request)

    assert response.status == 200
    assert verified == []
    assert request["sonder_editor_project"].modified_at == loaded
    disk = pm.load_project(project_dir)
    assert disk.metadata["concurrent"] == ["after-first-load"]


@pytest.mark.parametrize("key", HELPER_ROUTES)
def test_the_helper_takes_the_no_op_check_from_the_registry(key, monkeypatch):
    routes = _load_route_module(monkeypatch)
    seen = {}
    monkeypatch.setattr(routes, "_apply_project_versioned_sync",
                        lambda request, apply_fn, **kwargs: seen.update(kwargs) or (None, {}))
    body = {"operations": []} if registry.ROUTES[key].addressing.startswith(
        registry.DERIVED_PREFIX) else None
    routes._commit_registered_write(SimpleNamespace(headers={}), key, lambda p: (False, {}),
                                    body=body)
    record = registry.ROUTES[key]
    assert seen["verify_unchanged"] is (record.commit not in registry.NOOP_UNVERIFIED_COMMITS)
    assert seen["rebase_stale_precondition"] is (record.commit == "queue_rebase")


def test_a_scene_delete_that_a_retry_finds_done_still_checks_its_version(tmp_path, monkeypatch):
    """The scene delete no-ops only on its second attempt: another writer removed
    the scene first. That no-op re-checks the version too."""
    routes, project_dir, dir_name = _setup(tmp_path, monkeypatch)
    verified = []
    real_verify = routes.verify_project_version
    monkeypatch.setattr(routes, "verify_project_version",
                        lambda project, **kw: verified.append(1) or real_verify(project, **kw))
    _arm(monkeypatch, routes, project_dir,
         mutate=lambda other: other.scenes.remove(other.get_scene("s2")))
    _arm(monkeypatch, routes, project_dir, at="retry")

    response = _run(routes, f"DELETE {SCENE}",
                    _request(dir_name, match={"scene_id": "s2"}, method="DELETE"))

    assert response.status == 200 and _payload(response) == {"status": "deleted"}
    assert len(verified) == 2
    disk = pm.load_project(project_dir)
    assert disk.get_scene("s2") is None
    assert disk.metadata["concurrent"] == ["after-first-load", "after-retry-load"]


def test_the_derivations_follow_the_evidence(monkeypatch):
    routes = _load_route_module(monkeypatch)
    derive = routes._ADDRESSING_DERIVATIONS
    request = SimpleNamespace(headers={})
    assert derive["saved_selection_snapshot"](request, {"expected": {"name": "x"}}) == "identity"
    assert derive["saved_selection_snapshot"](request, {"expected": None}) == "positional"
    assert derive["scene_mutation_batch"](request, {"operations": [
        {"type": "update_scene_fields", "fields": {"name": "x"}}]}) == "identity"
    assert derive["scene_mutation_batch"](request, {"operations": [
        {"type": "set_lane_count", "lane_type": "video", "count": 2}]}) == "positional"
    declined = SimpleNamespace(headers={
        routes.scene_mutation_addressing.REPLAY_DECLINED_HEADER:
            routes.scene_mutation_addressing.REPLAY_DECLINED_VALUE})
    assert derive["scene_mutation_batch"](declined, {"operations": [
        {"type": "update_scene_fields", "fields": {"name": "x"}}]}) == "positional"


@pytest.mark.parametrize("body, addressing", [
    ({"name": "x"}, "identity"),
    ({"fps": 24, "resolution": [512, 512]}, "identity"),
    ({"metadata": {"reference_fit_mode": "contain"}}, "identity"),
    ({"template_id": "ltx", "frame_constraint": {"step": 8, "offset": 1},
      "audio_constraint": None}, "identity"),
    ({"create_prompt_context_profile": {"name": "x"}}, "identity"),
    ({"frame_constraint": {"step": 8}, "frame_constraint_template_id": "free"}, "identity"),
    ({"dimension_constraint": {"multiple": 32}, "dimension_constraint_template_id": "free"}, "identity"),
    ({"audio_constraint": {"step": 2}, "audio_constraint_template_id": "free"}, "identity"),
    ({"frame_constraint": {"step": 8}}, "positional"),
    ({"dimension_constraint": {"multiple": 32}}, "positional"),
    ({"audio_constraint": {"step": 2}, "frame_constraint": {"step": 8},
      "frame_constraint_template_id": "free"}, "positional"),
    ({"prompt_semantic_units": []}, "positional"),
    ({"prompt_context_profiles": []}, "positional"),
    ({"metadata": {"prompt_channel_template": "default"}}, "positional"),
])
def test_the_project_update_derivation_follows_the_body(body, addressing, monkeypatch):
    routes = _load_route_module(monkeypatch)
    derive = routes._ADDRESSING_DERIVATIONS["project_update"]
    assert derive(SimpleNamespace(headers={}), body) == addressing
    declined = SimpleNamespace(headers={
        routes.scene_mutation_addressing.REPLAY_DECLINED_HEADER:
            routes.scene_mutation_addressing.REPLAY_DECLINED_VALUE})
    assert derive(declined, body) == "positional"


def test_the_helper_refuses_a_route_that_does_not_commit_through_it(monkeypatch):
    routes = _load_route_module(monkeypatch)
    with pytest.raises(RuntimeError):
        routes._commit_registered_write(object(), f"POST {P}/assets/sync", lambda p: (False, {}))
    with pytest.raises(RuntimeError):
        routes._commit_registered_write(
            object(), f"POST {SCENE}/duplicate", lambda p: (False, {}),
            change_evidence=lambda: None)
