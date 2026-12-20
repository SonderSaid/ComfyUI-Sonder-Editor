// The viewport pane menu (feature break Plan A): what a right-click on a pane
// offers. DOM-free: `paneMenuItems` turns a pane's model and the host's facts
// into rows for `openContextMenu`; the host (editor_widget.js) acts on the picked
// id. Phase 1: an output View pane offers Add to Gallery (Add this / Add all),
// In Gallery · Reveal once its file is an asset, and Save File…. Phase 2: frame
// actions — Add to Guides and Copy Image on an image, Add Frame to Guides, Save
// Frame as PNG… and Copy Frame on a video, Save and Copy only on a sampling
// preview, and the same three on the timeline pane for its top clip. Phase 3: a
// text pane offers Add to Gallery (a `.txt`), Copy Text and Save File…. A pane
// with nothing to offer opens no menu, so the browser's own menu shows.

// A Sonder save node's pane: its file is the project's already (Save Video's
// video), or a poster of one (Save Video's PNG-sequence thumbnail). Mirrors
// `output_assets.SAVE_NODE_CLASSES` (parity-tested).
export const SAVE_NODE_CLASSES = Object.freeze(["SonderSaveVideo", "SonderSaveBridge"]);

// The image files the gallery registers as images (`timeline_state.IMAGE_ASSET_EXTS`,
// parity-tested): only these can be a guide. A .bmp or .tif output is an artifact.
export const GUIDE_IMAGE_EXTS = Object.freeze([".png", ".jpg", ".jpeg", ".webp", ".gif"]);

/** Whether a pane entry's file is one the gallery stores as an image. */
export function guideableImage(entry) {
    const name = String(entry?.file?.filename || "").toLowerCase();
    return GUIDE_IMAGE_EXTS.some((ext) => name.endsWith(ext));
}
export const SAVE_NODE_NAMES = Object.freeze({ SonderSaveVideo: "Sonder Save Video", SonderSaveBridge: "Save Bridge" });

const ADDABLE_KINDS = new Set(["image", "animated_image", "video", "audio", "text"]);
const KIND_WORDS = { image: "image", animated_image: "image", video: "video", audio: "audio", text: "text" };

const fileOf = entry => (entry && typeof entry.file === "object" && entry.file) || null;
/** A text a node published as a string (Preview Any): no file, named by its `text_key`. */
export const inlineText = entry => !!entry && entry.kind === "text" && !fileOf(entry) && !!entry.text_key;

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
    if (promptId && source && inlineText(entry)) return JSON.stringify([String(promptId), String(source), "text", entry.text_key]);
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
    // An inline text is named by its key; the server writes it as a `.txt`.
    if (inlineText(entry)) item.key = entry.text_key;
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
    return (!!fileOf(entry) || inlineText(entry)) && ADDABLE_KINDS.has(entry.kind);
}

const PROXY_REASON = "This file is played through a proxy; use Add Frame to Guides";

const guideLabel = (label, locked) => (locked ? `${label} (locked)` : label);

/** The frame rows: `kinds` names which; `capture` is the pane's frame at the
 *  right-click (`{ready, reason}`), `clipboard` why Copy is unavailable or "". */
function frameRows({ guide = null, save = true, copy = true, capture, clipboard = "", locked = false,
    guideBlocked = "", copyLabel = "Copy Frame", saveBlocked = "" }) {
    const rows = [];
    const notReady = capture?.ready ? "" : (capture?.reason || "Nothing is shown yet");
    if (guide) {
        // An image's Add to Guides places its file, so it needs no captured frame.
        const reason = locked ? "The Guides track is locked"
            : (guideBlocked || (guide.fromCapture === false ? "" : notReady));
        rows.push({ id: guide.id, label: guideLabel(guide.label, locked), disabled: !!reason, reason });
    }
    if (save) {
        const reason = saveBlocked || notReady;
        rows.push({ id: "frame-save", label: "Save Frame as PNG…", disabled: !!reason, reason });
    }
    if (copy) {
        const reason = clipboard || saveBlocked || notReady;
        rows.push({ id: "frame-copy", label: copyLabel, disabled: !!reason, reason });
    }
    return rows;
}

/** The timeline pane's rows: its top clip at the playhead (`facts.timeline`:
 *  `{clip: {name} | null, proxy}`), with the clip's name first. */
function timelineRows(facts) {
    const timeline = facts.timeline;
    if (!timeline) return [];
    const clip = timeline.clip;
    const none = clip ? "" : "No clip at the playhead";
    const rows = [{ id: "clip-name", label: clip ? `Top clip: ${clip.name}` : "No clip at the playhead", disabled: true }];
    const ready = { ready: !none, reason: none };
    rows.push(...frameRows({
        guide: { id: "frame-guide", label: "Add Frame to Guides" }, capture: ready, clipboard: facts.clipboard || "",
        locked: !!facts.guidesLocked, saveBlocked: clip && timeline.proxy ? PROXY_REASON : "",
    }));
    return rows;
}

/**
 * The menu rows for a pane. `facts` (from the host):
 * - `inGallery(entry)`: the asset id the entry's file already is, or "";
 * - `role(entry)`: `projectFileRole` of the entry's file;
 * - `adding`: an Add to Gallery from this pane is still being sent;
 * - `capture`: the frame at the right-click (`pane_frame_capture.js`), or null;
 * - `clipboard`: why Copy is unavailable, or "";
 * - `guidesLocked`: the scene's Guides track is locked;
 * - `timeline`: the timeline pane's top clip (`timelineRows`);
 * - `text`: a text pane's loaded text (`output_pane_text.js` `textHandle`), or null.
 * Rows: `{id, label, disabled?, reason?}` or `{type: "separator"}`; ids
 * `add`, `add-this`, `add-all`, `reveal`, `bridge-reveal`, `saved`, `add-guide`,
 * `copy-image`, `frame-guide`, `frame-save`, `frame-copy`, `clip-name`, `copy-text`, `save-file`.
 * An empty list means no menu (the browser's own shows).
 */
export function paneMenuItems(model, facts = {}) {
    if (!model) return [];
    if (model.source?.kind === "composite") return timelineRows(facts);
    if (model.source?.kind !== "view") return [];
    if (model.sampling) {
        // A live sampling preview: Save and Copy only, never project data.
        return facts.capture ? frameRows({ capture: facts.capture, clipboard: facts.clipboard || "" }) : [];
    }
    const entry = model.entry;
    if (!addableEntry(entry)) return [];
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
    const player = entry.kind === "video" ? "video" : entry.kind === "audio" || entry.kind === "text" ? "" : "image";
    // Text: Copy Text, the whole text (read on demand when the pane shows a part).
    const notLoaded = entry.kind === "text" && !facts.text ? "The text has not loaded yet" : "";
    if (entry.kind === "text") {
        rows.push({ type: "separator" });
        // Off a secure page only a text shown whole can be copied.
        const reason = notLoaded || (facts.text?.shown?.truncated ? facts.clipboard || "" : "");
        rows.push({ id: "copy-text", label: "Copy Text", disabled: !!reason, reason });
    }
    if (player) {
        rows.push({ type: "separator" });
        const common = { capture: facts.capture, clipboard: facts.clipboard || "", locked: !!facts.guidesLocked };
        if (player === "image") {
            // Add to Guides places the gallery asset this image is, adding it first.
            const savedOnly = !inGallery && (role.role === "media" || saver)
                ? "This node saves to the project; nothing is copied from its pane" : "";
            const notImage = guideableImage(entry) ? "" : "Only a PNG, JPEG, WebP or GIF image can be a guide";
            const guideBlocked = notImage || savedOnly || gone || adding || (inGallery ? "" : noRun);
            rows.push(...frameRows({ ...common, guide: { id: "add-guide", label: "Add to Guides", fromCapture: false }, guideBlocked,
                save: false, copyLabel: "Copy Image" }).map((row) => (row.id === "frame-copy" ? { ...row, id: "copy-image" } : row)));
        } else {
            rows.push(...frameRows({ ...common, guide: { id: "frame-guide", label: "Add Frame to Guides" },
                guideBlocked: gone || noRun }));
        }
    }
    rows.push({ type: "separator" });
    // An inline text is saved from the page (its whole text), so it waits for the text.
    const saveBlocked = gone || (inlineText(entry) ? notLoaded : "");
    rows.push({ id: "save-file", label: "Save File…", disabled: !!saveBlocked, reason: saveBlocked });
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
        case "empty_text": return "is an empty text";
        case "copy_failed": return "could not be copied";
        default: return "could not be added";
    }
}

/** The request's failure as one written sentence; the server's own words go in
 *  the notice's detail, never here. */
export function addFailureText(error, action = "Add to Gallery") {
    const code = error?.code || error?.payload?.code || "";
    if (code === "insufficient_storage" || error?.status === 507) return "Not enough free storage to add to the gallery.";
    if (code === "output_add_conflict") return "The project changed while the outputs were added. Try again.";
    if (code === "too_many") return "Too many outputs at once.";
    if (!Number.isInteger(error?.status)) {
        return `${action} got no answer from the server. Check the gallery before trying again.`;
    }
    return `${action} failed.`;
}

/** Saved by Save Bridge · Reveal when its asset is not found: true whether the
 *  bridge has not registered the file yet or registered a copy of it. */
export const BRIDGE_NOT_FOUND_TEXT = "Save Bridge saves this output to the gallery itself; its asset was not found from this pane.";


// `media_naming.sanitize_component`, so a saved frame reads like Save Bridge's names.
const namePart = (value) => String(value || "").replace(/[^A-Za-z0-9_-]+/g, "_").replace(/_{2,}/g, "_")
    .replace(/^_+|_+$/g, "");

/** Save Frame as PNG…'s file name: `<title or clip>_<project>_<scene>_<YYYYMMDD-HHMMSS>_f<frame>.png`,
 *  Save Bridge's order; empty parts are left out. A frame number nobody knows
 *  (`frame` null: an output without a frame rate) is named by its time, `_t<ms>ms`. */
export function frameFileName(prefix, project, scene, frame, when = new Date(), mediaTime = 0) {
    const pad = (n) => String(n).padStart(2, "0");
    const stamp = `${when.getFullYear()}${pad(when.getMonth() + 1)}${pad(when.getDate())}`
        + `-${pad(when.getHours())}${pad(when.getMinutes())}${pad(when.getSeconds())}`;
    const parts = [namePart(prefix) || "frame", namePart(project), namePart(scene), stamp]
        .filter(Boolean);
    const tail = frame === null || frame === undefined
        ? `t${Math.max(0, Math.round((Number(mediaTime) || 0) * 1000))}ms`
        : `f${Math.max(0, Math.round(Number(frame) || 0))}`;
    return `${parts.join("_")}_${tail}.png`;
}

/** Save File…'s name for an inline text: `<title>_<project>_<scene>_<YYYYMMDD-HHMMSS>_NNNN.txt`,
 *  the order Add to Gallery names it in (`output_assets.display_name`); empty parts left out. */
export function textFileName(prefix, project, scene, position = 1, when = new Date()) {
    const pad = (n) => String(n).padStart(2, "0");
    const stamp = `${when.getFullYear()}${pad(when.getMonth() + 1)}${pad(when.getDate())}`
        + `-${pad(when.getHours())}${pad(when.getMinutes())}${pad(when.getSeconds())}`;
    const parts = [namePart(prefix) || "text", namePart(project), namePart(scene), stamp].filter(Boolean);
    return `${parts.join("_")}_${String(Math.max(1, Math.round(Number(position) || 1))).padStart(4, "0")}.txt`;
}

/** A video output's frame number at `mediaTime` at its own rate, or null when the
 *  output carries no rate (core video previews): a guessed rate would name a wrong
 *  frame in the image's provenance. */
export function frameAt(mediaTime, fps) {
    const rate = Number(fps);
    if (!(rate > 0)) return null;
    return Math.max(0, Math.floor(Math.max(0, Number(mediaTime) || 0) * rate + 1e-6));
}
