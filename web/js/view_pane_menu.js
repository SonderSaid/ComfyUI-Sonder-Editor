// The viewport pane menu (feature break Plan A): what a right-click on a pane
// offers. DOM-free: `paneMenuItems` turns a pane's model and the host's facts
// into rows for `openContextMenu`; the host (editor_widget.js) acts on the picked
// id. Phase 1: an output View pane offers Add to Gallery (Add this / Add all),
// In Gallery · Reveal once its file is an asset, and Save File…. A pane with
// nothing to offer opens no menu, so the browser's own menu shows.

// A Sonder save node's pane: its file is the project's already (Save Video's
// video), or a poster of one (Save Video's PNG-sequence thumbnail). Mirrors
// `output_assets.SAVE_NODE_CLASSES` (parity-tested).
export const SAVE_NODE_CLASSES = Object.freeze(["SonderSaveVideo", "SonderSaveBridge"]);
export const SAVE_NODE_NAMES = Object.freeze({ SonderSaveVideo: "Sonder Save Video", SonderSaveBridge: "Save Bridge" });

const ADDABLE_KINDS = new Set(["image", "animated_image", "video", "audio"]);
const KIND_WORDS = { image: "image", animated_image: "image", video: "video", audio: "audio" };

const fileOf = entry => (entry && typeof entry.file === "object" && entry.file) || null;

/**
 * Where a run output's file sits relative to this project, from its `/view`
 * descriptor: `{role: "media", sourcePath}` for a file in the project's media
 * (an asset's `source_path`), `{role: "bridge"}` for a Save Bridge cache file,
 * `{role: ""}` otherwise. `projectFolder` is the project's folder name
 * (`sonder-projects/<folder>`). A path match only: the server decides by real path.
 */
export function projectFileRole(file, projectFolder) {
    const folder = String(projectFolder || "");
    if (!file || file.type !== "output" || !folder) return { role: "" };
    const parts = String(file.subfolder || "").replace(/\\/g, "/").split("/").filter(Boolean);
    if (parts[0] !== "sonder-projects" || parts[1] !== folder) return { role: "" };
    const inside = parts.slice(2);
    if (inside[0] === "media") return { role: "media", sourcePath: [...inside, file.filename].join("/") };
    if (inside[0] === "cache" && inside[1] === "bridge_out") return { role: "bridge" };
    return { role: "" };
}

/** A project-relative path as the server compares it (`_normalize_asset_relpath`):
 *  `/` separators, no leading `./`, case-folded. An asset's stored path uses the
 *  platform's separator (`media\\x.mp4` on Windows); a `/view` descriptor gives `/`. */
export function projectPathKey(path) {
    let value = String(path || "").replace(/\\/g, "/").trim();
    while (value.startsWith("./")) value = value.slice(2);
    return value.toLowerCase();
}

/** The page's key for one added output: run, node and file (its revision when known). */
export function addedOutputKey(promptId, source, entry) {
    const file = fileOf(entry);
    if (!promptId || !source || !file) return "";
    return JSON.stringify([String(promptId), String(source), file.type || "", file.subfolder || "", file.filename || "",
        String(entry.revision || "")]);
}

/** What a request names for one entry: `{prompt_id, source, file, position}`, and
 *  `revision`, the bytes the pane shows, when known: the server refuses a file
 *  rewritten since (`changed`), whose bytes are not that run's. */
export function outputItem(model, entry, position) {
    const file = fileOf(entry);
    const item = {
        prompt_id: String(model?.result?.prompt_id || ""),
        source: String(model?.view?.path || entry?.source || ""),
        file: file ? { filename: file.filename, subfolder: file.subfolder || "", type: file.type || "output" } : null,
        position,
    };
    if (typeof entry?.revision === "string" && entry.revision) item.revision = entry.revision;
    return item;
}

/** The key of a pane's Add in flight: the pane and the node it shows, so a pane
 *  switched to another node mid-add does not read Adding…. */
export function addingKey(index, model) {
    return `${index}\u0000${model?.view?.path || ""}`;
}

/** Whether a pane's entry can be added: a run's file of a kind the gallery keeps. */
export function addableEntry(entry) {
    return !!fileOf(entry) && ADDABLE_KINDS.has(entry.kind);
}

/**
 * The menu rows for a pane. `facts` (from the host):
 * - `inGallery(entry)`: the asset id the entry's file already is, or "";
 * - `role(entry)`: `projectFileRole` of the entry's file;
 * - `adding`: an Add to Gallery from this pane is still being sent.
 * Rows: `{id, label, disabled?, reason?}` or `{type: "separator"}`; ids
 * `add`, `add-this`, `add-all`, `reveal`, `bridge-reveal`, `saved`, `save-file`.
 * An empty list means no menu (the browser's own shows).
 */
export function paneMenuItems(model, facts = {}) {
    if (!model || model.source?.kind !== "view" || model.sampling) return [];
    const entry = model.entry;
    if (!fileOf(entry) || !ADDABLE_KINDS.has(entry.kind)) return [];
    const rows = [];
    const unavailable = entry.available === false || !!model.unavailable;
    const gone = unavailable ? "This file is no longer available" : "";
    const role = facts.role?.(entry) || { role: "" };
    const inGallery = facts.inGallery?.(entry) || "";
    const saver = SAVE_NODE_CLASSES.includes(model.view?.class_type) ? model.view.class_type : "";
    const noRun = !model.result?.prompt_id ? "This output's run is not known" : "";
    const adding = facts.adding ? "Adding…" : "";
    const entries = (model.entries || []).filter(addableEntry);
    const several = entries.length > 1 && !model.held;
    if (inGallery) {
        rows.push({ id: "reveal", label: "In Gallery · Reveal" });
    } else if (role.role === "media" || saver) {
        // A save node's file the gallery does not list yet, or its poster.
        const name = SAVE_NODE_NAMES[saver] || "a save node";
        rows.push({ id: "saved", label: `Saved by ${name}`, disabled: true,
            reason: "This node saves to the project; nothing is copied from its pane" });
    } else if (role.role === "bridge") {
        rows.push({ id: "bridge-reveal", label: "Saved by Save Bridge · Reveal", disabled: unavailable, reason: gone });
    } else {
        const reason = adding || gone || noRun;
        rows.push(several
            ? { id: "add-this", label: adding || `Add this ${KIND_WORDS[entry.kind]} to Gallery`, disabled: !!reason, reason }
            : { id: "add", label: adding || "Add to Gallery", disabled: !!reason, reason });
    }
    // A save node's pane copies nothing, so it offers no Add all.
    if (several && !saver && role.role !== "media" && role.role !== "bridge") {
        // Offered even when the shown one is in the gallery: the server answers
        // `existing` for those, so only the rest are copied.
        const left = entries.filter((item) => !facts.inGallery?.(item)).length;
        const reason = adding || noRun || (left ? "" : `All ${entries.length} are in the gallery`);
        rows.push({ id: "add-all", label: adding || `Add all ${entries.length} to Gallery`, disabled: !!reason, reason });
    }
    rows.push({ type: "separator" });
    rows.push({ id: "save-file", label: "Save File…", disabled: unavailable, reason: gone });
    return rows;
}

/** A per-item refusal, worded for the one warning an Add to Gallery shows. */
export function addRefusalText(code) {
    switch (code) {
        case "not_in_run": return "is no longer kept by ComfyUI";
        case "missing_file":
        case "invalid_file": return "is no longer on disk";
        case "saved_by_save_node": return "is saved by its save node";
        case "probe_failed": return "could not be read";
        case "empty_file": return "is empty";
        case "changed": return "was rewritten after this pane showed it";
        case "copy_failed": return "could not be copied";
        default: return "could not be added";
    }
}

/** The request's failure as one written sentence; the server's own words go in
 *  the notice's detail, never here. */
export function addFailureText(error) {
    const code = error?.code || error?.payload?.code || "";
    if (code === "insufficient_storage" || error?.status === 507) return "Not enough free storage to add to the gallery.";
    if (code === "output_add_conflict") return "The project changed while the outputs were added. Try again.";
    if (code === "too_many") return "Too many outputs at once.";
    if (!Number.isInteger(error?.status)) {
        return "Add to Gallery got no answer from the server. Check the gallery before trying again.";
    }
    return "Add to Gallery failed.";
}

/** Saved by Save Bridge · Reveal when its asset is not found: true whether the
 *  bridge has not registered the file yet or registered a copy of it. */
export const BRIDGE_NOT_FOUND_TEXT = "Save Bridge saves this output to the gallery itself; its asset was not found from this pane.";
