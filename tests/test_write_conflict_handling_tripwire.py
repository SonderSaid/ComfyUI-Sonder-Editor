"""Every browser write to a project goes through the shared conflict handling, or is listed.

Write pipeline Phase 5. The server refuses a stale write (write pipelines 1a-1c); the
browser heals its version from the 409 and resends once through
`postProjectJsonWithReconcile` (`api_client.js`) or a helper over it
(`_runVersionedProjectMutation`, `_runGalleryAssetWrite`, `_runDormantAssetWrite`). A
raw `fetch` that writes a project fails on a stale page with nothing shown, which is
what this phase removed.

The call sites come from `tests/_web_write_sites.py`, shared with the ownership
tripwire. A mutating call passes when its URL is a literal that resolves to a `none`
route in `server/project_write_registry.py` (it writes no `project.json`) or to no
project route at all. **Everything else fails** -- an opaque URL builder, an opaque
init, a method held in a variable -- until it is listed in `RAW_WRITES` with its reason.
The shared helpers' own calls do not match the scan (their names hold no `fetch`).
"""

import re

from server.project_write_registry import ROUTES

from _web_write_sites import JS, call_sites, web_call_sites

# Writes that stay raw, each with its reason; keyed by file and a substring of the call.
RAW_WRITES = {
    # -- the shared handling itself -------------------------------------------------
    ("api_client.js", "fetch(input, nextInit)"): "fetchProjectJson's own send: the helper",
    ("api_client.js", "fetchProjectJson(url, attemptInit, { projectId })"):
        "postProjectJsonWithReconcile's own attempt: the helper",
    ("api_client.js", "nativeFetch(input, nextInit)"): "the version fetch patch forwarding every request",
    # -- multipart uploads (`self_reload`: commit against fresh state) ---------------
    ("editor_widget.js", "/assets/import`), init)"):
        "multipart import: `_streamed_import_commit` commits against fresh state (self_reload)",
    ("editor_widget.js", "/replace`), init)"):
        "multipart replace: `_streamed_replace_commit` checks type, path, content and frozen use per attempt",
    # -- project creation, storage repair, export, history -----------------------------
    ("project_create.js", 'apiURL("/sonder-editor/project"), {'):
        "creates a project (`create_or_configure`, expected absent): nothing to be stale against",
    ("project_create.js", "/scenes`), {"):
        "the new project's first scene, right after its creation in the same gesture",
    ("sdk_landing.js", "call(`${path}/repair`"):
        "storage repair (`repair_digest`): gated by the digest of the plan the user confirmed",
    ("editor_widget.js", "/render_timeline`), this._withOwnedMutationDiagnostics"):
        "timeline export: its version check is deliberate, an export renders the project the author saw",
    ("editor_widget.js", "/scenes/${encodedScene}/restore`)"):
        "history restore (`_restoreScene`): its own token and conflict handling (self_reload)",
    # -- routes that write no project.json, behind an opaque URL or init -------------
    ("editor_widget.js", "/render_timeline/${jobId}/cancel`"): "export job state only (`none`)",
    ("editor_widget.js", "/render_timeline/${this._exportJobId}/cancel`"): "export job state only (`none`)",
    ("editor_widget.js", "fetch(api.apiURL(tokenUrl)"): "history's restore token: an in-memory receipt (`none`)",
    ("editor_widget.js", "this._fetchPromptUsage("): "reads prompt usage (a read-shaped helper)",
    ("editor_session_client.js", "fetch(api.apiURL(path), {"): "session lifecycle routes: not project.json",
    ("editor_node_controller.js", "fetch(lane(path), {"): "run requests: the session lane, not project.json (`none`)",
    ("proxy_client.js", "fetch("): "proxy media and sidecars only (`none`)",
    ("controls_canvas_relay.js", "api.fetchApi(path(suffix) + query"): "mounted-session relay state (`none`)",
    ("controls_host_canvas.js", "api.fetchApi(DESCRIBE_URL"): "controls/describe: reads the posted graph, no project",
    ("controls_host_remote.js", "owner._fetch(controlsPath()"): "mounted-session relay state (`none`)",
    ("controls_host_remote.js", "fetchImpl(path(suffix), {"): "mounted-session relay state (`none`)",
    ("controls_host_remote.js", "fetch("): "the remote host's transport for relay routes (`none`)",
    ("run_outputs_client.js", "fetchImpl("): "runs routes: process state, never project.json (`none`)",
    ("run_registration.js", "fetchImpl("): "run registration: process state (`none`)",
    ("sdk_host.js", "this._fetch("): "Sonder App session routes: not project.json",
    ("sdk_host.js", "fetchImpl(apiURL(path)"): "Sonder App job routes (`jobs_client.js`): the job list, never project.json",
    ("sdk_host.js", "globalThis.fetch("): "Sonder App transport for its session routes",
    ("sdk_landing.js", "fetch(api.apiURL(path), controller"): "the launcher's transport (`call`): its callers are listed",
    ("sdk_landing.js", "fetch(api.apiURL(path), init)"): "the Launcher's job routes (`jobs_client.js`): the job list, never project.json",
    ("sdk_setup_client.js", "globalThis.fetch("): "SDK setup transport: not a project",
    ("tab_entry.js", "fetch("): "the mounted tab's session transport: not project.json",
    ("shared_asset_gallery.js", "fetch("): "media and thumbnail reads (blob loading)",
    ("extension.js", "fetch(...args)"): "a forwarding read wrapper",
    # -- forwarding read helpers whose second argument is not an init ------------------
    ("editor_node_controller.js", "fetchJson("): "the controller's read helper `fetchJson(url, signal)`",
    ("node_pack_mappings.js", "fetch"): "node pack mapping reads",
    ("output_media_cache.js", "globalThis.fetch("): "output media reads",
    ("output_text.js", "fetchImpl("): "text file reads through `/view` (`fetchTextFile`: a GET, at most a Range header)",
    ("playback_source_cache.js", "fetch"): "playback media reads",
    ("project_create.js", "globalThis.fetch(...args)"): "the default fetch, forwarded",
    ("views_coordinator.js", "fetch"): "Output Views frame reads",
    ("views_hosts.js", "globalThis.fetch("): "Output Views transport for run reads",
    ("waveform_peaks.js", "fetch"): "waveform reads",
}

# Shared helpers no raw write may come back as (write pipeline Phase 5 deleted them).
DELETED_RAW_HELPERS = ("_ownedAssetFetch", "_ownedWriteFetch")


def _route_patterns():
    patterns = []
    for key, record in ROUTES.items():
        method, path = key.split(" ", 1)
        regex = "^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(path)) + "$"
        patterns.append((method, re.compile(regex), record))
    return patterns


_PATTERNS = _route_patterns()


def _verdict(site):
    """None when the site passes on its own, else why it must be listed."""
    if not site.mutating:
        return None
    if not site.url:
        return "its URL is built elsewhere"
    path = site.url.split("?")[0]
    project = path == "/sonder-editor/project" or path.startswith("/sonder-editor/project/")
    if not project:
        return None
    if "?" in site.methods:
        return "its method or init is opaque"
    records = []
    for method in site.methods:
        found = [record for route_method, regex, record in _PATTERNS
                 if route_method == method and regex.match(path)]
        if not found:
            return f"{method} {path} matches no registered route"
        records.extend(found)
    if all(record.commit == "none" for record in records):
        return None
    return f"{'/'.join(sorted(site.methods))} {path} writes the project raw"


def _listed(site):
    """The keys that exempt ``site``. A site with a literal URL is exempted only by a
    key that names part of its path (holds a ``/``): a broad key such as
    ``("proxy_client.js", "fetch(")`` covers the file's opaque transports, never a
    new raw project write in that file (implementation audit #1)."""
    return [key for key in RAW_WRITES if key[0] == site.file and key[1] in site.text
            and (not site.url or "/" in key[1])]


def test_every_raw_project_write_is_listed_with_its_reason():
    unlisted, used = [], set()
    for site in web_call_sites():
        why = _verdict(site)
        if why is None:
            continue
        keys = _listed(site)
        if keys:
            used.update(keys)
            continue
        unlisted.append(f"{site.file}:{site.line} {site.receiver}{site.name}: {why}\n    {site.text[:140]!r}")
    assert not unlisted, ("a project write that bypasses the shared conflict handling "
                          "(send it through postProjectJsonWithReconcile, or list it with a reason):\n"
                          + "\n".join(unlisted))
    stale = sorted(set(RAW_WRITES) - used)
    assert not stale, f"listed but no longer present: {stale}"


def test_the_deleted_raw_helpers_do_not_come_back():
    for path in JS.rglob("*.js"):
        text = path.read_text(encoding="utf-8")
        for name in DELETED_RAW_HELPERS:
            assert name not in text, f"{path.name} uses {name}"


# -- planted fixtures: what the scan must catch ---------------------------------------

def _flagged(source):
    return [site for site in call_sites(source, "fixture.js") if _verdict(site)]


def test_the_scan_catches_a_multiline_raw_write():
    assert _flagged("""
        const resp = await fetch(
            api.apiURL(`/sonder-editor/project/${dir}/assets/bulk-move`),
            {
                method: "PUT",
                body: JSON.stringify({ asset_ids }),
            },
        );""")


def test_the_scan_catches_a_ternary_method():
    flagged = _flagged("""await fetch(api.apiURL(`/sonder-editor/project/${dir}/assets/folders`),
        { method: create ? "POST" : "PUT", body });""")
    assert flagged and flagged[0].methods == {"POST", "PUT"}


def test_the_scan_catches_an_opaque_init_and_a_variable_method():
    assert _flagged("await fetch(api.apiURL(`/sonder-editor/project/${dir}/scenes`), init);")
    assert _flagged("await fetch(api.apiURL(`/sonder-editor/project/${dir}/scenes`), { method, body });")
    assert _flagged("await this._fetch(url, { ...base });")


def test_the_scan_catches_a_helper_built_url_and_a_fetch_named_helper():
    assert _flagged('await fetch(buildProjectUrl(projectDir), { method: "PUT", body });')
    assert _flagged('await fetchProjectJson(api.apiURL(`/sonder-editor/project/${d}/scenes`), { method: "POST" });')
    assert _flagged('await owner.call(`/sonder-editor/project/${d}/scenes`, { method: "POST" });')


def test_a_broad_key_never_hides_a_literal_raw_project_write_in_its_file():
    planted = call_sites("await fetch(api.apiURL(`/sonder-editor/project/${d}/assets/bulk-move`), "
                         '{ method: "PUT", body });', "shared_asset_gallery.js")
    assert planted and _verdict(planted[0])
    assert not _listed(planted[0]), "the file-wide transport key must not exempt it"
    opaque = call_sites('await fetch(url, { method: "POST" });', "shared_asset_gallery.js")
    assert _verdict(opaque[0]) and _listed(opaque[0])


def test_the_scan_lets_reads_and_none_routes_through():
    assert not _flagged("await fetch(api.apiURL(`/sonder-editor/project/${d}/assets`));")
    assert not _flagged('await fetch(api.apiURL(`/sonder-editor/project/${d}/assets/bulk-usages`), { method: "POST" });')
    assert not _flagged('await fetch(api.apiURL("/sonder-editor/sdk/status"), { method: "POST" });')
    # Definitions and comments are not call sites.
    assert not call_sites("async function fetchJson(url, signal) {\n  return 1;\n}")
    assert not call_sites('    async _fetchAssets({ reason } = {}) {\n    }')
    assert not call_sites('// await fetch(url, { method: "POST" });')
    assert not call_sites('widget.callback?.call(widget, value); Object.prototype.hasOwnProperty.call(o, "k");')
