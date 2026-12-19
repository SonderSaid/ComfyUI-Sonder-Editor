// Tracked-metadata renderer registry.
//
// Sections produced by the SonderMetadataCollector backend can carry an explicit
// `display_type` tag; the gallery dispatches the field-body render and the
// per-field matcher through this map. Generic flat-field sections (no display_type)
// fall through to the gallery's default 2-col grid + JSON.stringify.includes matcher.
//
// To add a new node-pack compat:
//   1. Backend: add an entry to COMPAT_HANDLERS in nodes/metadata_collector.py with
//      a predicate, display_type, and transform.
//   2. Frontend: register here with `registerTrackedRenderer(display_type, { render, matchField })`
//      (or add directly to TRACKED_RENDERERS).
//
// Renderer contract:
//   render(entry, ctx) -> { dom: HTMLElement | null, consumedFields?: string[] } | HTMLElement | null
//     Returns the section's BODY DOM (between the title/source-line chrome and the
//     raw_widget_text details). Returning the bare DOM means "I rendered everything; do
//     not render a generic grid below me." Returning the structured object lets the
//     renderer advertise which `entry.fields` keys it consumed; the gallery renders any
//     remaining field keys in a generic 2-col grid below the renderer body. Null falls
//     back fully to the generic field grid.
//
//   renderField(entry, fieldKey, ctx) -> HTMLElement | null
//     Optional field-specific body for the pinned panel; null uses existing fallback.
//
//   matchField(entry, fieldKey, value, raw) -> boolean | null
//     For the given field-name search token, returns a definitive match decision.
//     `raw` is the token's lowercased value before percent-decoding (a readable LoRA
//     row escapes its own separators). Null/undefined means "no opinion — fall
//     through to the generic substring matcher."
//
//   searchLines(entry, ctx) -> [{ text, short, value? }]
//     What `any:` searches: one line per row or field as drawn, read from the same
//     model the body draws from. A `short` line (LoRA, model, sampler names) also
//     answers plain words through its `value` alone (the name, not the line's
//     labels, keys or on/off). ctx: { keptText(bindingId) }. Without it the
//     generic lines below are used.
//
// ctx (gallery-provided) bag:
//   { style, CHROME, formatGenerationValue, fieldSearchToken,
//     tokenActiveA, tokenActiveB, onFieldClick, onFieldContextMenu }
//
// tokenActiveA / tokenActiveB are compare-mode-aware booleans. Outside compare,
// tokenActiveA reflects the gallery's main search; tokenActiveB is always false.
// Inside compare, A reflects comparePickerQuery and B reflects comparePickerQueryB,
// so the visual highlight tracks the per-side compare filters.

import { CONTROLS_TRUNCATED_MARKER, TRUNCATED_MARKER } from "./gallery_copy_values.js";

export const TRACKED_RENDERERS = {};

// How a tracked value reads in a cell: the one formatter for drawing and search lines.
export function formatTrackedValue(value) {
    if (value == null || value === "") return "-";
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    if (typeof value === "string") return value;
    try {
        return JSON.stringify(value);
    } catch {
        return String(value);
    }
}

export function registerTrackedRenderer(displayType, handler) {
    if (!displayType || !handler) return;
    TRACKED_RENDERERS[String(displayType)] = handler;
}

// Legacy sniffing: assets saved before the display_type field was introduced still carry the
// magic `fields.power_loras` shape from Phase 6 v1. Match it so they render through the
// registered renderer instead of falling through to the JSON-stringified generic grid. Sniffers
// only fire when entry.display_type is missing; explicit tags always win.
const LEGACY_SNIFFERS = [
    {
        display_type: "power_loras",
        match: (entry) => Array.isArray(entry?.fields?.power_loras),
    },
];

export function resolveDisplayType(entry) {
    if (entry?.display_type) return String(entry.display_type);
    for (const sniffer of LEGACY_SNIFFERS) {
        try {
            if (sniffer.match(entry)) return sniffer.display_type;
        } catch (_err) {
            // ignore and continue
        }
    }
    return null;
}

export function renderTrackedSectionBody(entry, ctx) {
    const displayType = resolveDisplayType(entry);
    const handler = displayType ? TRACKED_RENDERERS[displayType] : null;
    if (!handler || typeof handler.render !== "function") return null;
    try {
        return handler.render(entry, ctx);
    } catch (err) {
        console.warn("[tracked_metadata_renderers] render failed for", displayType, err);
        return null;
    }
}

export function renderTrackedFieldBody(entry, fieldKey, ctx) {
    const handler = TRACKED_RENDERERS[resolveDisplayType(entry)];
    if (typeof handler?.renderField !== "function") return null;
    try {
        return handler.renderField(entry, fieldKey, ctx);
    } catch (err) {
        console.warn("[tracked_metadata_renderers] field render failed", err);
        return null;
    }
}

export function trackedFieldMatchForEntry(entry, fieldKey, value, raw = undefined) {
    const displayType = resolveDisplayType(entry);
    const handler = displayType ? TRACKED_RENDERERS[displayType] : null;
    if (!handler || typeof handler.matchField !== "function") return null;
    try {
        const result = handler.matchField(entry, fieldKey, value, raw);
        if (typeof result === "boolean") return result;
    } catch (err) {
        console.warn("[tracked_metadata_renderers] matchField failed for", displayType, err);
    }
    return null;
}

// ---------- Power LoRA (rgthree) ----------

function powerLoraRowName(row) {
    return String(row?.name || row?.lora || row?.label || "-");
}

// Strength values are usually numbers but can arrive as strings; normalize so 0.80 and 0.8
// (or 1 and 1.0) compare equal. Non-numeric values pass through lowercased for stable matching.
function normPowerLoraStrength(value) {
    const num = Number(value);
    return Number.isFinite(num) ? String(num) : String(value).toLowerCase();
}

// [row key, JSON short key, readable word, drawn label]
const POWER_LORA_STRENGTH_KEYS = [
    ["strength", "s", "strength", "strength"],
    ["model_strength", "m", "model", "model"],
    ["clip_strength", "c", "clip", "clip"],
];
const READABLE_STRENGTH_KEYS = Object.fromEntries(POWER_LORA_STRENGTH_KEYS.map(([, short, word]) => [word, short]));

// A readable filter part: only what would break the token is escaped (whitespace
// ends a query token, `|` separates the parts, `%` is the escape itself).
const escapeFilterPart = (text) => String(text).replace(/[%|\s]/g, (ch) => encodeURIComponent(ch));
const decodeFilterPart = (text) => {
    try { return decodeURIComponent(text); } catch { return text; }
};

// The token value a clicked LoRA row writes after `field:power_loras=`: an exact
// filter (same LoRA, same strengths, same on/off) that reads like text, e.g.
// `H3\H3%20Cinematic.safetensors|strength=1|off`. Already escaped: the token is
// written as is (`fieldSearchToken(key, value, { encoded: true })`).
export function encodePowerLoraFilterValue(row) {
    const parts = [escapeFilterPart(powerLoraRowName(row))];
    for (const [key, , word] of POWER_LORA_STRENGTH_KEYS) {
        if (row && row[key] != null && row[key] !== "") parts.push(`${word}=${escapeFilterPart(normPowerLoraStrength(row[key]))}`);
    }
    parts.push(row?.enabled === false ? "off" : "on");
    return parts.join("|");
}

// The readable form from the token's raw (lowercased, undecoded) value, or null.
function parseReadablePowerLoraFilter(raw) {
    const parts = String(raw || "").trim().split("|");
    const state = parts[parts.length - 1];
    if (parts.length < 2 || (state !== "on" && state !== "off") || !parts[0]) return null;
    const parsed = { n: decodeFilterPart(parts[0]).toLowerCase(), e: state === "on" ? 1 : 0 };
    for (const part of parts.slice(1, -1)) {
        const eq = part.indexOf("=");
        const short = eq > 0 ? READABLE_STRENGTH_KEYS[part.slice(0, eq)] : null;
        if (!short) return null;
        parsed[short] = decodeFilterPart(part.slice(eq + 1));
    }
    return parsed;
}

// A structured power_loras filter value: the readable form (from `raw`), or the
// older compact JSON (`{"n":…,"e":…}`, decoded and lowercased by the query
// parser). Null for a plain name (manually typed `field:power_loras=name`).
// Compatibility: the JSON form is only in tokens copied before 0.11 (the box
// starts empty on load); remove its parse in the first release after 0.11.
function parsePowerLoraFilterValue(value, raw = undefined) {
    const readable = parseReadablePowerLoraFilter(raw);
    if (readable) return readable;
    const text = String(value || "").trim();
    if (!text.startsWith("{")) return null;
    try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === "object" && typeof parsed.n === "string") return parsed;
    } catch (_err) {
        // not structured — fall through to legacy name matching
    }
    return null;
}

// One LoRA row as drawn and as searched: the row's title, strengths and status
// come from here in both, so a search line says what the row shows.
export function powerLoraRowModel(row) {
    const enabled = row?.enabled !== false;
    const skipped = row?.skipped === true;
    const parts = [];
    for (const [key, , , label] of POWER_LORA_STRENGTH_KEYS) {
        if (row?.[key] != null && row[key] !== "") parts.push([label, formatTrackedValue(row[key])]);
    }
    return {
        name: powerLoraRowName(row),
        slot: row?.slot,
        parts,
        enabled,
        skipped,
        status: !enabled ? "Off" : skipped ? "Skipped" : "On",
        filterValue: encodePowerLoraFilterValue(row),
    };
}

// `lora <name> strength <s> [model <m>] [clip <c>] on|off|skipped` (the slot
// number is left out: it would answer a strength).
export function powerLoraSearchLine(model) {
    return ["lora", model.name, ...model.parts.flat(), model.status.toLowerCase()].join(" ");
}

function renderPowerLoraBody(entry, ctx, heading = "Power LoRAs", fieldKey = "power_loras", counts = false) {
    const rows = Array.isArray(entry?.fields?.[fieldKey])
        ? entry.fields[fieldKey].map((row, index) => ({ row, index }))
            .filter(({ row }) => row && typeof row === "object")
        : [];
    if (!rows.length && !counts) return null;

    const { style, CHROME, fieldSearchToken,
        tokenActiveA, tokenActiveB, onFieldClick, onFieldContextMenu, rowCopy, onFieldCopy, copyOnHover } = ctx;

    const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:5px;min-width:0;`);
    const label = style(document.createElement("div"), `color:${CHROME.textSecondary};font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;`);
    label.textContent = counts
        ? `${heading} · ${rows.length} LoRA${rows.length === 1 ? "" : "s"} · ${rows.filter(({ row }) => row.enabled).length} on`
        : heading;
    const supplied = ctx.controlSupplied?.(entry, fieldKey);
    if (supplied) {
        const chip = style(document.createElement("span"), `margin-left:6px;padding:0 4px;border-radius:3px;border:1px solid rgba(143,192,240,0.4);color:#8fc0f0;font-size:9px;text-transform:none;letter-spacing:0;`);
        chip.textContent = "Control";
        chip.title = `Set by the Control “${supplied.label}”`;
        label.appendChild(chip);
    }
    wrap.appendChild(label);

    for (const { row, index } of rows) {
        const model = powerLoraRowModel(row);
        const name = model.name;
        const filterValue = model.filterValue;
        const token = fieldSearchToken("power_loras", filterValue, { encoded: true });
        const activeA = tokenActiveA ? tokenActiveA(token) : false;
        const activeB = tokenActiveB ? tokenActiveB(token) : false;
        const enabled = model.enabled;
        // A native stack row the node does not apply (off or strength 0).
        const skipped = model.skipped;
        // Two-tone in compare mode (A=blue left half, B=amber right half), single-tone otherwise.
        let bg = "rgba(255,255,255,0.03)";
        let border = CHROME.borderSoft;
        let shadow = "none";
        if (activeA && activeB) {
            bg = "linear-gradient(90deg, rgba(143,192,240,0.16) 0%, rgba(143,192,240,0.16) 50%, rgba(232,184,109,0.18) 50%, rgba(232,184,109,0.18) 100%)";
            border = "rgba(187,176,170,0.55)";
            shadow = "inset 0 0 0 1px rgba(187,176,170,0.22)";
        } else if (activeA) {
            bg = "rgba(143,192,240,0.16)";
            border = "rgba(143,192,240,0.58)";
            shadow = "inset 0 0 0 1px rgba(143,192,240,0.22)";
        } else if (activeB) {
            bg = "rgba(232,184,109,0.16)";
            border = "rgba(232,184,109,0.58)";
            shadow = "inset 0 0 0 1px rgba(232,184,109,0.22)";
        }
        const line = style(document.createElement("button"), `
            appearance:none;text-align:left;width:100%;min-width:0;
            display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:center;
            padding:7px 48px 7px 8px;border-radius:6px;border:1px solid ${border};
            background:${bg};
            color:${enabled && !skipped ? CHROME.text : CHROME.textSecondary};cursor:pointer;
            box-shadow:${shadow};
        `);
        const main = style(document.createElement("div"), `min-width:0;display:flex;flex-direction:column;gap:2px;`);
        const title = style(document.createElement("div"), `font-size:10px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        title.textContent = `${model.slot != null ? `${model.slot}. ` : ""}${name}`;
        title.title = name;
        line.title = name;
        const sub = style(document.createElement("div"), `color:${CHROME.textSecondary};font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;`);
        sub.textContent = model.parts.length ? model.parts.map(([label, value]) => `${label} ${value}`).join(" | ") : "-";
        main.append(title, sub);
        // Coloured pill so a long stack can be scanned for what applied: green on,
        // red off, amber for a row that is on but applies nothing.
        const tone = !enabled ? "danger" : skipped ? "warning" : "success";
        const status = style(document.createElement("div"), `font-size:9px;font-weight:800;text-transform:uppercase;letter-spacing:0.05em;`
            + `padding:1px 5px;border-radius:3px;border:1px solid ${CHROME[`${tone}Border`]};`
            + `background:${CHROME[`${tone}Soft`]};color:${CHROME[`${tone}Text`]};`);
        status.textContent = model.status;
        line.append(main, status);

        const cellInfo = {
            entry,
            fieldKey,
            filterFieldKey: "power_loras",
            value: filterValue,
            valueEncoded: true,
            displayKind: "power_lora_row",
            rowMeta: row,
            rowIndex: index,
        };
        line.addEventListener("click", (event) => onFieldClick?.(event, cellInfo));
        line.addEventListener("contextmenu", (event) => onFieldContextMenu?.(event, cellInfo));
        const rowWrap = style(document.createElement("div"), `position:relative;min-width:0;`);
        const copy = rowCopy?.(entry, index, fieldKey);
        const copyButton = style(document.createElement("button"), `appearance:none;position:absolute;right:6px;top:7px;padding:2px 4px;border-radius:4px;border:1px solid ${CHROME.accentBorder};background:${CHROME.panelRaised};color:${CHROME.text};font-size:9px;cursor:pointer;opacity:0;pointer-events:none;transition:opacity 120ms;`);
        copyButton.type = "button";
        copyButton.textContent = "Copy";
        copyButton.title = copy?.label || "Copy row JSON";
        copyButton.setAttribute("aria-label", copy?.kind === "raw" ? "Copy whole raw widget text" : "Copy LoRA row JSON");
        copyButton.disabled = !copy || copy.kind === "unavailable";
        copyButton.addEventListener("mousedown", (event) => event.stopPropagation());
        copyButton.addEventListener("click", (event) => {
            event.preventDefault();
            event.stopPropagation();
            onFieldCopy?.(copy);
        });
        copyButton.addEventListener("contextmenu", (event) => {
            onFieldContextMenu?.(event, cellInfo);
        });
        let hovered = false;
        const syncCopy = () => {
            // Hover reveals the row's Copy only in Compare; right-click copies elsewhere.
            const visible = (hovered && !!copyOnHover?.()) || rowWrap.contains(document.activeElement);
            copyButton.style.opacity = visible ? "1" : "0";
            copyButton.style.pointerEvents = visible ? "auto" : "none";
        };
        rowWrap.addEventListener("mouseenter", () => { hovered = true; syncCopy(); });
        rowWrap.addEventListener("mouseleave", () => { hovered = false; syncCopy(); });
        rowWrap.addEventListener("focusin", syncCopy);
        rowWrap.addEventListener("focusout", () => queueMicrotask(syncCopy));
        rowWrap.append(line, copyButton);
        wrap.appendChild(rowWrap);
    }
    // Tell the gallery we consumed only the structured `power_loras` list; let the generic
    // grid render any sibling count fields (enabled_lora_count, total_lora_count, etc.) so
    // the at-a-glance summary cells don't disappear when the rich rows take over.
    return { dom: wrap, consumedFields: [fieldKey] };
}

function matchPowerLoraField(entry, fieldKey, value, raw = undefined) {
    if (fieldKey !== "power_loras") return null; // generic matcher handles enabled_lora_count etc.
    const rows = entry?.fields?.power_loras;
    if (!Array.isArray(rows)) return null;
    const structured = parsePowerLoraFilterValue(value, raw);
    if (structured) {
        // Strict config match: same LoRA name, same on/off state, and every strength present in the
        // token must match. Returning false here intentionally blocks the generic fallback for this
        // entry — the structured matcher is authoritative for the power_loras field.
        for (const row of rows) {
            if (!row) continue;
            if (powerLoraRowName(row).toLowerCase() !== structured.n) continue;
            if ((row.enabled === false ? 0 : 1) !== (structured.e ? 1 : 0)) continue;
            let strengthMatch = true;
            for (const [key, short] of POWER_LORA_STRENGTH_KEYS) {
                if (structured[short] == null) continue;
                const rowVal = (row[key] != null && row[key] !== "") ? normPowerLoraStrength(row[key]) : null;
                if (rowVal !== normPowerLoraStrength(structured[short])) { strengthMatch = false; break; }
            }
            if (strengthMatch) return true;
        }
        return false;
    }
    // Legacy / manually-typed `field:power_loras=name`: substring match on the LoRA name only.
    const needle = String(value || "").toLowerCase();
    if (!needle) return false;
    for (const row of rows) {
        if (!row) continue;
        const name = powerLoraRowName(row).toLowerCase();
        if (name.includes(needle)) return true;
    }
    return false;
}

// ---------- Search lines ----------

const SHORT_LINE_LIMIT = 200;
const SHORT_FIELD_KEY = /lora|model|ckpt|checkpoint|unet|clip|vae|sampler|scheduler/i;
// A field named like a model input that holds a prompt (CLIP text inputs) is not short.
const TEXT_FIELD_KEY = /prompt|text|caption|^clip_[lg]$|t5xxl/i;
const MODEL_FILE = /\.(?:safetensors|ckpt|pt|pth|gguf)\b/i;

// The capped-value markers are the pack's words, not the asset's: never searched.
function withoutMarker(text) {
    for (const marker of [CONTROLS_TRUNCATED_MARKER, TRUNCATED_MARKER]) {
        if (text.endsWith(marker)) return text.slice(0, -marker.length);
    }
    return text;
}

// Plain words also search a short line: a LoRA, model, checkpoint, UNet, CLIP or
// VAE file, a sampler or scheduler name; never a prompt, a long value, or a number
// (`enabled_lora_count 1`, `model_strength 0.8`: numbers are for `any:`).
function isShortLine(key, text) {
    if (text.length > SHORT_LINE_LIMIT || !/\p{L}/u.test(text)) return false;
    return MODEL_FILE.test(text) || (SHORT_FIELD_KEY.test(key) && !TEXT_FIELD_KEY.test(key));
}

function fieldLines(prefix, key, value) {
    const values = Array.isArray(value) ? value : [value];
    return values.map((item) => {
        const text = withoutMarker(formatTrackedValue(item));
        return { text: [prefix, key, text].filter(Boolean).join(" "), short: isShortLine(String(key), text), value: text };
    });
}

function genericSearchLines(entry, skip = new Set()) {
    const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
    return Object.entries(fields).filter(([key]) => !skip.has(key))
        .flatMap(([key, value]) => fieldLines(String(entry?.label || ""), key, value));
}

function powerLoraLines(rows) {
    return rows.filter((row) => row && typeof row === "object")
        .map((row) => {
            const model = powerLoraRowModel(row);
            return { text: powerLoraSearchLine(model), short: true, value: model.name };
        });
}

function powerLoraSearchLines(entry) {
    const rows = Array.isArray(entry?.fields?.power_loras) ? entry.fields.power_loras : [];
    return [...powerLoraLines(rows), ...genericSearchLines(entry, new Set(["power_loras"]))];
}

registerTrackedRenderer("power_loras", {
    render: renderPowerLoraBody,
    matchField: matchPowerLoraField,
    searchLines: powerLoraSearchLines,
});

// ComfyUI's native LoRA stack (LoadLoraModel / LoadLoraTextEncoder): the same
// rows, search and Copy as Power LoRA, under its own heading.
registerTrackedRenderer("native_lora_stack", {
    render: (entry, ctx) => renderPowerLoraBody(entry, ctx, "LoRAs"),
    matchField: matchPowerLoraField,
    searchLines: powerLoraSearchLines,
});

// A subgraph section's fields are its interface values, keyed by input label.
// The body only says which outputs were tapped; every field stays in the generic
// grid, so pins, Copy and field search work unchanged.
function renderSubgraphBody(entry, ctx) {
    const names = Array.isArray(entry?.subgraph?.output_names) ? entry.subgraph.output_names : [];
    const outputs = names.map((name) => String(name || "").trim()).filter(Boolean);
    const { style, CHROME } = ctx;
    const line = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;`);
    line.textContent = outputs.length
        ? `Subgraph · ${outputs.join(", ")} output${outputs.length > 1 ? "s" : ""}`
        : "Subgraph";
    return { dom: line, consumedFields: [] };
}

registerTrackedRenderer("subgraph", {
    render: renderSubgraphBody,
});

// ---------- Controls at run (server/controls_snapshot.py) ----------
//
// One section per asset: the Controls in effect for its run, keyed in `fields` by
// label so search, pins and Copy treat it like any collector section. `controls`
// carries the detail (group, seed mode, binding id) and `supplied` names the
// generic collector fields a Control set: those stay in their own section and
// carry a Control chip (maintainer choice at the Phase 3C gate, 2026-10-08).

function controlsOf(entry) {
    return Array.isArray(entry?.controls)
        ? entry.controls.filter((control) => control && typeof control === "object"
            && typeof control.field === "string")
        : [];
}

// Map<collector entry, Map<field, {binding_id, label}>>. Indices refer to the
// stored tracked_metadata list; an index whose section no longer names the
// target is ignored.
export function controlsSuppliedLookup(entries) {
    const list = Array.isArray(entries) ? entries : [];
    const byEntry = new Map();
    for (const controlsEntry of list) {
        if (controlsEntry?.display_type !== "controls" || !Array.isArray(controlsEntry.supplied)) continue;
        const byId = new Map(controlsOf(controlsEntry).map((control) => [control.binding_id, control]));
        for (const item of controlsEntry.supplied) {
            const target = list[item?.section_index];
            const control = byId.get(item?.binding_id);
            if (!target || target === controlsEntry || !control) continue;
            const field = String(item.field ?? "");
            const fields = target.fields && typeof target.fields === "object" ? target.fields : {};
            if (!Object.prototype.hasOwnProperty.call(fields, field)) continue;
            // A structured section is marked only through its row group (a native
            // LoRA stack's rows); server controls_snapshot._supplied mirrors it.
            const input = target.display_type ? (field === "power_loras" ? target.source_group : null) : field;
            if (!input || !control.targets?.some?.((t) => t?.path === target.source_node_id && t?.input === input)) continue;
            if (!byEntry.has(target)) byEntry.set(target, new Map());
            byEntry.get(target).set(field, {
                binding_id: control.binding_id,
                label: String(control.label || control.field),
            });
        }
    }
    return {
        supplied: (entry, field) => byEntry.get(entry)?.get(String(field)) || null,
    };
}

const SEED_MODE_TEXT = {
    fixed: "fixed",
    increment: "increment",
    decrement: "decrement",
    randomize: "randomize",
};

// A display annotation alone cannot turn arbitrary stored JSON into LoRA rows.
function nativeControlRows(entry, control) {
    const rows = entry?.fields?.[control?.field];
    if (control?.kind !== "ROWS" || control.display_type !== "native_lora_stack" || !Array.isArray(rows)) return null;
    return rows.every((row) => row && typeof row === "object" && typeof row.name === "string"
        && typeof row.enabled === "boolean" && typeof row.strength === "number" && Number.isFinite(row.strength)
        && Number.isSafeInteger(row.slot) && row.slot > 0) ? rows : null;
}

function decorateControl(cell, control, ctx) {
    const { style, CHROME } = ctx;
    const parts = [`Control ${control.binding_id || ""}`.trim()];
    if (control.origin === "local") parts.push("App only");
    if (control.advanced === true) parts.push("Advanced");
    const mode = SEED_MODE_TEXT[control.seed_mode];
    if (mode) parts.push(`seed ${mode}`);
    cell.title = [cell.title, parts.join(" · ")].filter(Boolean).join("\n");
    const titleEl = cell.firstChild;
    if (titleEl && mode) {
        const note = style(document.createElement("span"), `color:${CHROME.textSecondary};margin-left:6px;`);
        note.textContent = `· ${mode}`;
        titleEl.appendChild(note);
    }
    if (titleEl && control.advanced === true) {
        const tag = style(document.createElement("span"),
            `margin-left:6px;padding:0 4px;border:1px solid ${CHROME.border};border-radius:3px;color:${CHROME.textDim};font-size:9px;`);
        tag.textContent = "Adv";
        tag.dataset.controlsAdvanced = "true";
        titleEl.appendChild(tag);
    }
    if (control.rows_omitted === true) {
        const note = style(document.createElement("div"), `color:${CHROME.textSecondary};font-size:10px;line-height:1.4;`);
        note.textContent = "LoRA rows were not recorded because this metadata section exceeded its size limit.";
        cell.appendChild(note);
    }
}

function renderControlField(entry, fieldKey, ctx) {
    const control = controlsOf(entry).find((item) => item.field === fieldKey);
    if (nativeControlRows(entry, control) === null) return null;
    const body = renderPowerLoraBody(entry, ctx, String(control.field), fieldKey, true).dom;
    decorateControl(body, control, ctx);
    return body;
}

function matchControlsField(entry, fieldKey, value, raw = undefined) {
    if (fieldKey !== "power_loras") return null;
    let hasRows = false;
    const typedFields = new Set();
    for (const control of controlsOf(entry)) {
        const rows = nativeControlRows(entry, control);
        if (rows === null) continue;
        hasRows = true;
        typedFields.add(control.field);
        if (matchPowerLoraField({ fields: { power_loras: rows } }, fieldKey, value, raw)) return true;
    }
    // An actual scalar Control may use the same name as the virtual row field.
    for (const [key, literal] of Object.entries(entry?.fields || {})) {
        if (key.toLowerCase() !== fieldKey || typedFields.has(key)) continue;
        const text = literal == null || literal === "" ? "-"
            : typeof literal === "object" ? JSON.stringify(literal) : String(literal);
        if (text.toLowerCase().includes(String(value).toLowerCase())) return true;
    }
    return hasRows ? false : null;
}

function renderControlsBody(entry, ctx) {
    const { style, CHROME } = ctx;
    const controls = controlsOf(entry);
    const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;min-width:0;`);
    const help = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;line-height:1.4;`);
    const truncated = Number.isSafeInteger(entry?.truncated) && entry.truncated > 0 ? entry.truncated : 0;
    help.textContent = "The Controls' values when this run started. A Control on a connected branch "
        + "that was switched off during the run is still listed."
        + (truncated ? ` ${truncated} more Control${truncated === 1 ? " was" : "s were"} not recorded.` : "");
    wrap.appendChild(help);
    if (!controls.length || typeof ctx.renderFieldGrid !== "function") {
        return { dom: wrap, consumedFields: [] };
    }
    const groups = [];
    const bySection = new Map();
    for (const control of controls) {
        const section = control.section === "editor" ? "Editor" : "";
        const group = String(control.group || "");
        const name = section && group ? `${section} › ${group}` : (section || group);
        if (!bySection.has(name)) {
            bySection.set(name, []);
            groups.push(name);
        }
        bySection.get(name).push(control);
    }
    for (const name of groups) {
        if (name) {
            const heading = style(document.createElement("div"), `color:#8fa4b6;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;margin-top:2px;`);
            heading.textContent = name;
            wrap.appendChild(heading);
        }
        const members = bySection.get(name);
        const byField = new Map(members.map((control) => [control.field, control]));
        let pending = [];
        const flush = () => {
            if (!pending.length) return;
            const grid = ctx.renderFieldGrid(entry, pending.map((control) => control.field), (cell, field) => {
                decorateControl(cell, byField.get(field), ctx);
            });
            if (grid) wrap.appendChild(grid);
            pending = [];
        };
        for (const control of members) {
            const body = renderControlField(entry, control.field, ctx);
            if (body) {
                flush();
                wrap.appendChild(body);
            } else {
                pending.push(control);
            }
        }
        flush();
    }
    // Scalars use gallery cells; native stacks have a field-specific pin body.
    const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
    const consumed = controls.map((control) => control.field)
        .filter((field) => Object.prototype.hasOwnProperty.call(fields, field));
    return { dom: wrap, consumedFields: consumed, pinnedFieldsGeneric: true };
}

// One line per Control as drawn: its LoRA rows, or `<label> <value>` where the
// value is the kept full text when the asset holds it (`keptText`, the projection's
// `controls_text` source) and the stored preview otherwise.
function controlsSearchLines(entry, ctx = {}) {
    const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
    const lines = [];
    const covered = new Set();
    for (const control of controlsOf(entry)) {
        if (!Object.prototype.hasOwnProperty.call(fields, control.field)) continue;
        covered.add(control.field);
        const rows = nativeControlRows(entry, control);
        if (rows !== null) {
            lines.push(...powerLoraLines(rows));
            continue;
        }
        const kept = ctx.keptText?.(control.binding_id);
        lines.push(...(typeof kept === "string"
            ? [{ text: `${control.field} ${kept}`, short: isShortLine(control.field, kept), value: kept }]
            : fieldLines("", control.field, fields[control.field])));
    }
    for (const [key, value] of Object.entries(fields)) {
        if (!covered.has(key)) lines.push(...fieldLines("", key, value));
    }
    return lines;
}

registerTrackedRenderer("controls", {
    render: renderControlsBody,
    renderField: renderControlField,
    matchField: matchControlsField,
    searchLines: controlsSearchLines,
});

// ---------- Modes at run (server/controls_snapshot.py modes_section) ----------
//
// Which choice each Mode category was on when the run was queued: the run
// notification's own record, kept on the asset (Hardening Phase 10). `fields`
// maps each category to its choice, Custom, "Matches A, B" or Unavailable, so
// search, pins and Copy stay generic; `modes` holds each row's status. An older
// pack draws it as a plain field grid.

const MODE_STATUS_TEXT = {
    selected: "",
    custom: "Changed after choosing, or set by hand: matches no choice.",
    ambiguous: "Matched more than one choice.",
    unavailable: "No choice could be used.",
};

function renderModesBody(entry, ctx) {
    const { style, CHROME } = ctx;
    const wrap = style(document.createElement("div"), `display:flex;flex-direction:column;gap:6px;min-width:0;`);
    const help = style(document.createElement("div"), `color:${CHROME.textDim};font-size:10px;line-height:1.4;`);
    if (entry?.status === "not_recorded") {
        help.textContent = "Modes weren't recorded for this run.";
        wrap.appendChild(help);
        return { dom: wrap, consumedFields: [] };
    }
    const truncated = Number.isSafeInteger(entry?.truncated) && entry.truncated > 0 ? entry.truncated : 0;
    help.textContent = "The Mode choices this run was queued with."
        + (truncated ? ` ${truncated} more categor${truncated === 1 ? "y was" : "ies were"} not recorded.` : "");
    wrap.appendChild(help);
    const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
    const keys = Object.keys(fields);
    if (!keys.length || typeof ctx.renderFieldGrid !== "function") return { dom: wrap, consumedFields: [] };
    const statusByField = new Map((Array.isArray(entry?.modes) ? entry.modes : [])
        .filter((row) => row && typeof row.field === "string").map((row) => [row.field, row.status]));
    const grid = ctx.renderFieldGrid(entry, keys, (cell, field) => {
        const note = MODE_STATUS_TEXT[statusByField.get(field)];
        if (note) cell.title = [cell.title, note].filter(Boolean).join("\n");
    });
    if (grid) wrap.appendChild(grid);
    return { dom: wrap, consumedFields: keys, pinnedFieldsGeneric: true };
}

// `<category> <choice>` per Mode, as its cell shows it.
function modesSearchLines(entry) {
    const fields = entry?.fields && typeof entry.fields === "object" ? entry.fields : {};
    return Object.entries(fields).flatMap(([key, value]) => fieldLines("", key, value));
}

registerTrackedRenderer("modes", { render: renderModesBody, searchLines: modesSearchLines });

const SOURCE_LINE_PREFIX = { prompt: "prompt", prompt_relay: "prompt relay", scene_name: "scene" };

// Every search line of an asset: its tracked entries' rows and fields (each
// renderer's own lines, else the generic `<section> <field> <value>`) and its
// other sources (`prompt …`, `prompt relay …`, `scene …`; never short). A
// Control's kept full text replaces its preview line rather than adding one.
export function trackedSearchLines(entries, sources = []) {
    const list = Array.isArray(sources) ? sources : [];
    const kept = new Map(list.filter((source) => source?.source === "controls_text")
        .map((source) => [source.key, source.text]));
    const ctx = { keptText: (bindingId) => kept.get(bindingId) };
    const lines = [];
    for (const entry of Array.isArray(entries) ? entries : []) {
        const handler = TRACKED_RENDERERS[resolveDisplayType(entry)];
        let own = null;
        if (typeof handler?.searchLines === "function") {
            try {
                own = handler.searchLines(entry, ctx);
            } catch (err) {
                console.warn("[tracked_metadata_renderers] searchLines failed", err);
            }
        }
        lines.push(...(Array.isArray(own) ? own : genericSearchLines(entry)));
    }
    for (const source of list) {
        const prefix = SOURCE_LINE_PREFIX[source?.source];
        if (prefix && typeof source.text === "string") lines.push({ text: `${prefix} ${source.text}`, short: false });
    }
    return lines;
}
