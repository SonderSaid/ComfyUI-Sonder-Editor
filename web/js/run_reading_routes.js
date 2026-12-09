// The routes a ComfyUI run reads what they write: the page's mirror of
// `server/project_write_registry.py` (`ROUTES` and `SDK_ROUTES`, every entry whose
// `run_reads` is true). `tests/test_run_reading_routes_js.py` compares the two.
// No imports: `api_client.js` and the node tests load it on its own.
//
// Run Marks the Cutoff, Part 1.2: a write to one of these routes made before a Run is
// sealed into that Run's cutoff, and each Editor waits for it at its project read.
// Each route has a category, the word a seal's item label uses when the write site
// gives none.
//
// @server-mirror server/project_write_registry.py::ROUTES
// @server-mirror server/project_write_registry.py::SDK_ROUTES

const P = "/sonder-editor/project/{project_id}";
const SCENE = `${P}/scenes/{scene_id}`;
const SDK_SESSION = "/sonder-editor/sdk/session/{session_id}";
// The App's `PUT values` category: an App Generate never seals these (its body carries the values).
export const SDK_VALUES_CATEGORY = "editor values";

export const RUN_READING_ROUTES = Object.freeze([
    ["POST", `${P}/control_changes`, "controls"],
    ["PUT", `${P}/widget_state`, "controls"],
    ["POST", `${P}/references/mutations`, "reference edit"],
    ["POST", "/sonder-editor/project", "project open"],
    ["PUT", P, "project setting"],
    ["POST", `${P}/storage/repair`, "storage repair"],
    ["POST", `${P}/render_timeline`, "timeline export"],
    ["POST", `${P}/assets/sync`, "media sync"],
    ["POST", `${P}/assets/permanent`, "asset delete"],
    ["POST", `${P}/assets/bulk-permanent-delete`, "asset delete"],
    ["POST", `${P}/assets/empty-trash`, "empty trash"],
    ["POST", `${P}/assets/{asset_id}/replace`, "asset replace"],
    ["POST", `${P}/scenes`, "scene create"],
    ["POST", `${SCENE}/duplicate`, "scene duplicate"],
    ["POST", `${SCENE}/mutations`, "timeline edit"],
    ["DELETE", SCENE, "scene delete"],
    ["PUT", `${SCENE}/restore`, "undo"],
    ["POST", `${P}/queue`, "queue edit"],
    ["POST", `${P}/queue/batch`, "queue edit"],
    ["POST", `${P}/queue/mutations`, "queue edit"],
    ["POST", `${SDK_SESSION}/workflow`, "workflow switch"],
    ["PUT", `${SDK_SESSION}/controls`, "controls"],
    ["PUT", `${SDK_SESSION}/values`, SDK_VALUES_CATEGORY],
].map(([method, template, category]) => Object.freeze({ method, template, category })));

// Sonder App session routes (Run cutoff Part 1.4 R3): the server reads them before
// any prompt exists, so the App's Generate waits for them itself before it builds.
// Their items are listed with `scope: "session"`. `PUT values` is not here: the
// Generate body carries every value.
export const SESSION_SCOPED = Object.freeze(new Set([
    `POST ${SDK_SESSION}/workflow`,
    `PUT ${SDK_SESSION}/controls`,
]));

// Run-reading routes the canvas page never seals, with why.
export const CANVAS_EXCLUSIONS = Object.freeze({
    // The graph widget is the run's input and is set synchronously on the canvas
    // page; these PUTs only publish it to mounted tabs (Phase 1 refinement 5). A
    // mounted tab's own publishes are left out too (Phase 1b.2 refinement 6): the
    // canvas applies them through its relay, and a Run reads the canvas widget.
    [`POST ${P}/control_changes`]: "relay publish; the canvas widget is the run's input",
    [`PUT ${P}/widget_state`]: "relay publish; the canvas widget is the run's input",
    // A deferred job: accepted is not committed, and a run never waits on an export.
    [`POST ${P}/render_timeline`]: "deferred job; a run never waits on an export",
});

const compile = (template) => new RegExp(`^${template
    .replace(/[.*+?^$()|[\]\\]/g, "\\$&")
    .replace(/\{[a-z_]+\}/g, "[^/]+")}$`);

const MATCHERS = RUN_READING_ROUTES.map((route) => ({
    ...route,
    key: `${route.method} ${route.template}`,
    pattern: compile(route.template),
}));

/** The `/sonder-editor/...` path of a request URL: no origin, prefix or query. */
export function sonderPath(url) {
    const text = String(url || "");
    const at = text.indexOf("/sonder-editor/");
    const exact = text.indexOf("/sonder-editor/project");
    const start = at >= 0 ? at : exact;
    if (start < 0) return "";
    const rest = text.slice(start);
    const end = rest.search(/[?#]/);
    return end >= 0 ? rest.slice(0, end) : rest;
}

/**
 * The run-reading route a request names, or null: `{method, template, category,
 * key, scope}` (`scope` is "session" for the App's session routes). With `canvas` (the default) the canvas exclusions answer null.
 */
export function matchRunReading(method, url, { canvas = true } = {}) {
    const verb = String(method || "GET").toUpperCase();
    if (verb === "GET" || verb === "HEAD" || verb === "OPTIONS") return null;
    const path = sonderPath(url);
    if (!path) return null;
    for (const matcher of MATCHERS) {
        if (matcher.method !== verb || !matcher.pattern.test(path)) continue;
        if (canvas && CANVAS_EXCLUSIONS[matcher.key]) return null;
        return { method: matcher.method, template: matcher.template, category: matcher.category, key: matcher.key,
            scope: SESSION_SCOPED.has(matcher.key) ? "session" : "" };
    }
    return null;
}
