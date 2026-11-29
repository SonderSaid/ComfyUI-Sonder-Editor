// What changed in a scene's prompt sections between two server copies of it.
//
// Leaf module: DOM-free, host-free. Both sides of every comparison are the server's own
// serialization of a scene (`Scene.to_dict()`, the same in scenes reads and in mutation
// replies), compared through ONE projection here, so there is no second copy of this
// rule anywhere: the editor's change detector (`EditorWidget._noteServerScene`) and
// Writing Apply's report both read it.
//
// A section is compared by kind:
//   text        per channel: the text of the ordered document nodes and the attachments
//               anchored among them, with node ids left out (a legacy document mints new
//               ones on every load until it is saved, and a split text node reads the
//               same); `channels`/`prompt` only for a section that has no documents
//   chips       the section's attachments
//   muted
//   exceptions  `global_channel_exceptions`, as a set
//   bounds      start and end frame
// and as `added` or `removed` when only one side has it.

export const PROMPT_SECTION_CHANGE_KINDS = Object.freeze(
    ["text", "chips", "muted", "exceptions", "bounds", "added", "removed"]);

function isRecord(value) {
    return !!value && typeof value === "object" && !Array.isArray(value);
}

function stableJson(value) {
    if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`;
    if (isRecord(value)) {
        return `{${Object.keys(value).sort()
            .map((key) => `${JSON.stringify(key)}:${stableJson(value[key])}`).join(",")}}`;
    }
    return JSON.stringify(value ?? null);
}

// A section's attachments by position. The server mints a new id on every load for
// an attachment stored without one, or repeating another's, until the scene is saved
// (`prompt_context.normalize_attachments`), so ids are read as positions.
function attachmentOrdinals(section) {
    const ordinals = new Map();
    (Array.isArray(section?.attachments) ? section.attachments : []).forEach((value, index) => {
        const id = String(value?.attachment_id || "");
        if (id && !ordinals.has(id)) ordinals.set(id, `#${index}`);
    });
    return ordinals;
}

function documentText(documentValue, ordinals) {
    const nodes = Array.isArray(documentValue?.nodes) ? documentValue.nodes : [];
    let out = "";
    for (const node of nodes) {
        if (!isRecord(node)) continue;
        if (node.type === "text") {
            out += String(node.text ?? "");
        } else {
            const id = String(node.attachment_id || "");
            const anchor = (id && ordinals.get(id)) || id || String(node.capability_id || "");
            // U+0000 never appears in authored text, so an anchor cannot read as text.
            out += `\u0000${String(node.type || "")}:${anchor}\u0000`;
        }
    }
    return out;
}

function textProjection(section, ordinals) {
    const docs = isRecord(section?.channel_docs) ? section.channel_docs : null;
    const out = {};
    if (docs && Object.keys(docs).length) {
        for (const [key, value] of Object.entries(docs)) {
            const text = documentText(value, ordinals);
            if (text) out[key] = text;
        }
        return stableJson(out);
    }
    const channels = isRecord(section?.channels) ? section.channels : {};
    for (const [key, value] of Object.entries(channels)) {
        if (value) out[key] = String(value);
    }
    if (!Object.keys(out).length && section?.prompt) out[""] = String(section.prompt);
    return stableJson(out);
}

/** One section, by kind, as comparable strings. */
export function promptSectionProjection(section) {
    const exceptions = [...new Set((Array.isArray(section?.global_channel_exceptions)
        ? section.global_channel_exceptions : []).map(String))].sort();
    const ordinals = attachmentOrdinals(section);
    const chips = (Array.isArray(section?.attachments) ? section.attachments : [])
        .map((value, index) => (isRecord(value) ? {
            ...value, attachment_id: `#${index}`,
            emission_group_id: ordinals.get(String(value.emission_group_id || ""))
                || String(value.emission_group_id || ""),
        } : value));
    return {
        text: textProjection(section, ordinals),
        chips: stableJson(chips),
        muted: section?.muted === true ? "1" : "0",
        exceptions: stableJson(exceptions),
        bounds: `${Number(section?.start_frame) || 0}:${Number(section?.end_frame) || 0}`,
    };
}

/** A scene's sections as `Map(prompt_id -> { position, projection })`, in time order.
 *  A section with no id cannot be followed between two copies and is left out. */
export function promptSectionIndex(sections) {
    const list = (Array.isArray(sections) ? sections : [])
        .filter((section) => isRecord(section) && section.prompt_id)
        .map((section, order) => ({ section, order }))
        .sort((left, right) => (Number(left.section.start_frame) || 0)
            - (Number(right.section.start_frame) || 0) || left.order - right.order);
    const index = new Map();
    list.forEach(({ section }, position) => {
        index.set(String(section.prompt_id), {
            position, projection: promptSectionProjection(section),
        });
    });
    return index;
}

/** `[{ prompt_id, position, kinds }]` for every section whose projection differs, or that
 *  only one side has. `position` is 0-based in time order, on the `after` side when it
 *  has the section. Either argument may be a section list or a `promptSectionIndex`.
 *  Two copies from different loads that share no section id are not compared at all: a
 *  legacy scene mints new ids on every load until it is saved, so every section would
 *  read as replaced. `sameCommit` (both sides from one commit, nothing re-minted)
 *  compares them anyway. */
export function promptSectionDiff(before, after, { sameCommit = false } = {}) {
    const left = before instanceof Map ? before : promptSectionIndex(before);
    const right = after instanceof Map ? after : promptSectionIndex(after);
    if (!sameCommit && left.size && right.size
            && ![...left.keys()].some((id) => right.has(id))) return [];
    const changes = [];
    for (const [promptId, now] of right) {
        const was = left.get(promptId);
        if (!was) {
            changes.push({ prompt_id: promptId, position: now.position, kinds: ["added"] });
            continue;
        }
        const kinds = Object.keys(now.projection)
            .filter((kind) => now.projection[kind] !== was.projection[kind]);
        if (kinds.length) changes.push({ prompt_id: promptId, position: now.position, kinds });
    }
    for (const [promptId, was] of left) {
        if (!right.has(promptId)) {
            changes.push({ prompt_id: promptId, position: was.position, kinds: ["removed"] });
        }
    }
    return changes.sort((a, b) => a.position - b.position
        || String(a.prompt_id).localeCompare(String(b.prompt_id)));
}

/** Two kind lists as one, in `PROMPT_SECTION_CHANGE_KINDS` order. */
export function mergePromptChangeKinds(...lists) {
    const seen = new Set(lists.flat());
    return PROMPT_SECTION_CHANGE_KINDS.filter((kind) => seen.has(kind));
}
// How a kind reads in a notice; the rest read as their own name.
const KIND_LABELS = Object.freeze({ bounds: "timing" });

/** "section 2 (text), section 3 (muted, timing)" — 1-based, as the lane numbers them. */
export function describePromptSectionChanges(changes) {
    return (Array.isArray(changes) ? changes : [])
        .map((change) => `section ${Number(change.position) + 1} (${(change.kinds || [])
            .map((kind) => KIND_LABELS[kind] || kind).join(", ")})`)
        .join(", ");
}
