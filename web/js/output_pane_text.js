// One text output in an Output View pane (feature break Plan A, Phase 3): a
// scrolling, selectable box filled only through `textContent`, so markup in a
// model's answer shows as characters. Wrap is the pane's option. Past
// TEXT_SHOW_MAX_BYTES the box shows the first part, says so, and offers the
// whole text. The pane owns the container; this module owns its elements, its
// read and its listeners, and returns cleanup (output_pane_media.js's shape).
//
// `load({full, signal})` reads the text (views_coordinator `loadText`): the
// pane's part, cached, or the whole text for Copy and Open, never kept.
//
// The gallery's Inspect (Phase 4) mounts the same box for a text asset or a
// pane's text, with its own words (`words`): the cut note, the button, the
// notice when the browser blocks the tab.
import { TEXT_SHOW_MAX_BYTES, copyTextToClipboard, textBlob } from "./output_text.js";
import { EDITOR_COLORS as COLORS, FONT, SPACE, TYPE, chromeButtonCss } from "./editor_theme.js";

const make = (tag, css = "") => {
    const el = document.createElement(tag);
    if (css) el.style.cssText = css;
    return el;
};
const MB = Math.round(TEXT_SHOW_MAX_BYTES / (1024 * 1024));
export const TRUNCATED_NOTE = `Showing the first ${MB} MB`;
export const PANE_TEXT_SELECTOR = "[data-sonder-pane-text]";
const SAVE_HINT = "Use Save File… from the pane's menu instead.";
// A pane's words; Inspect passes its own.
export const PANE_TEXT_WORDS = Object.freeze({
    note: () => TRUNCATED_NOTE,
    whole: "Open the whole text",
    wholeTitle: "Open the whole text in a new browser tab",
    blocked: `The browser blocked the new tab. ${SAVE_HINT}`,
    unreadable: "The whole text could not be read.",
    label: "Text output",
    empty: "Empty text",
    longCopy: `Copying a text longer than 1 MB needs a secure page (localhost or https). ${SAVE_HINT}`,
});

/** The text box a key acts in: the first element given that is, or is inside, one. */
export function paneTextBoxFor(...elements) {
    for (const element of elements) {
        const box = element?.closest?.(PANE_TEXT_SELECTOR);
        if (box) return box;
    }
    return null;
}

/** Select all of one text box's text (Ctrl/Cmd+A in a text pane). */
export function selectPaneText(box, doc = globalThis.document) {
    const selection = doc?.getSelection?.();
    const range = doc?.createRange?.();
    if (!selection || !range) return;
    range.selectNodeContents(box);
    selection.removeAllRanges();
    selection.addRange(range);
}

export function mountOutputText({ container, load, wrap = true, onCondition = () => {}, onLoaded = () => {},
    notify = () => {}, words = PANE_TEXT_WORDS }) {
    const say = { ...PANE_TEXT_WORDS, ...(words || {}) };
    const controller = new AbortController();
    let destroyed = false;
    let loaded = false;
    let shown = null; // {text, truncated, bytes}
    const stage = make("div", "position:relative;flex:1 1 auto;min-height:0;display:flex;flex-direction:column;"
        + `background:${COLORS.panelMuted};`);
    const note = make("div", `display:none;align-items:center;gap:${SPACE.s2}px;flex:0 0 auto;`
        + `padding:${SPACE.s1}px ${SPACE.s2}px;font:${TYPE.t11}px ${FONT.sans};color:${COLORS.textDim};`);
    const noteText = make("span");
    noteText.textContent = TRUNCATED_NOTE;
    const whole = make("button", chromeButtonCss({ padding: `1px ${SPACE.s2}px`, fontSize: `${TYPE.t11}px` }));
    whole.type = "button";
    whole.textContent = say.whole;
    whole.title = say.wholeTitle;
    whole.dataset.sonderTextWhole = "true";
    note.append(noteText, whole);
    const box = make("div", "flex:1 1 auto;min-height:0;overflow:auto;user-select:text;-webkit-user-select:text;"
        + `padding:${SPACE.s2}px ${SPACE.s3}px;color:${COLORS.text};font:${TYPE.t12}px/1.5 ${FONT.mono};`
        + "tab-size:4;cursor:text;");
    box.dataset.sonderPaneText = "true";
    // Focusable, so a click in it makes it the key target: Ctrl/Cmd+C copies its
    // selection and Ctrl/Cmd+A selects its text (editor_widget's key consumer).
    box.tabIndex = 0;
    box.setAttribute("role", "document");
    box.setAttribute("aria-label", say.label);
    stage.append(note, box);
    container.append(stage);

    const applyWrap = (value) => {
        box.style.whiteSpace = value ? "pre-wrap" : "pre";
        box.style.overflowWrap = value ? "anywhere" : "normal";
    };
    applyWrap(wrap);

    const condition = (value) => {
        if (destroyed) return;
        const was = loaded;
        loaded = value === null;
        onCondition(value);
        if (loaded !== was) onLoaded(loaded);
    };

    void load({ signal: controller.signal }).then((result) => {
        if (destroyed) return;
        if (!result || result.error) {
            if (result?.error !== "aborted") condition(result?.error === "unavailable" ? "text_unavailable" : "failed");
            return;
        }
        shown = result;
        // textContent only: a model's `<script>` is characters here.
        box.textContent = result.text;
        if (!result.text) {
            const empty = make("span", `color:${COLORS.textDim};font-style:italic;`);
            empty.textContent = say.empty;
            box.append(empty);
        }
        noteText.textContent = say.note(result);
        note.style.display = result.truncated ? "flex" : "none";
        condition(null);
    });

    // The whole text, as a blob promise: the shown text when it is all of it.
    const wholeBlob = () => {
        if (shown && !shown.truncated) return Promise.resolve(textBlob(shown.text));
        return load({ full: true }).then((result) => {
            if (!result || result.error) throw new Error("The whole text could not be read");
            return textBlob(result.text);
        });
    };

    whole.addEventListener("click", () => {
        // Opened now, while the click allows a new tab; filled once the text is read.
        const tab = globalThis.window?.open?.("about:blank", "_blank");
        if (tab) {
            try { tab.opener = null; } catch (_error) { /* cross-origin: none to clear */ }
        }
        wholeBlob().then((blob) => {
            const url = URL.createObjectURL(blob);
            setTimeout(() => URL.revokeObjectURL(url), 60_000);
            if (tab && !tab.closed) tab.location.href = url;
            else notify(say.blocked);
        }, (error) => {
            try { tab?.close?.(); } catch (_error) { /* gone */ }
            notify(say.unreadable, error?.message || null);
        });
    }, { signal: controller.signal });

    return {
        el: stage,
        setFit() {},
        setLink() {},
        pause() {},
        setWrap(value) { applyWrap(!!value); },
        loaded: () => loaded && !destroyed,
        currentTime: () => 0,
        captureFrame: () => null,
        // What the pane menu acts on: the shown text, and the whole text on demand.
        textHandle: () => (loaded && shown ? {
            shown: { text: shown.text, truncated: !!shown.truncated, bytes: shown.bytes || 0 },
            wholeBlob,
            longCopy: say.longCopy,
        } : null),
        /** The box itself (Inspect's keys select in it). */
        box: () => box,
        /** Copy the whole text. Synchronous from a click; failures are one notice. */
        copyAll() {
            if (!shown) return;
            copyText({ shown, wholeBlob, longCopy: say.longCopy }, notify);
        },
        destroy() {
            if (destroyed) return;
            destroyed = true;
            controller.abort();
            stage.remove();
        },
    };
}

/** Whether the page can write a blob to the clipboard (a secure page). */
const canWriteItems = env => !!env?.isSecureContext && typeof env?.ClipboardItem === "function"
    && typeof env?.navigator?.clipboard?.write === "function";

/** The shown text through a hidden textarea: a page that is not secure (LAN http). */
function copyShownText(text, env) {
    const doc = env?.document;
    const area = doc?.createElement?.("textarea");
    if (!area) return false;
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none;";
    doc.body.appendChild(area);
    try {
        area.select();
        return !!doc.execCommand?.("copy");
    } catch (_error) {
        return false;
    } finally {
        area.remove();
    }
}

/**
 * Copy a text pane's whole text from inside a click (`handle`: `{shown, wholeBlob}`,
 * `output_pane_text` `textHandle`); one notice on failure. A secure page writes
 * the whole text, read on demand. Elsewhere only a text shown whole can be copied
 * (a hidden textarea); a longer one says to save it instead.
 */
export function copyText(handle, notify = () => {}, env = globalThis) {
    const { shown, wholeBlob, longCopy = PANE_TEXT_WORDS.longCopy } = handle || {};
    if (!canWriteItems(env)) {
        if (shown && !shown.truncated) {
            if (!copyShownText(shown.text, env)) notify("The text could not be copied.");
        } else {
            notify(longCopy);
        }
        return;
    }
    let readFailure = null;
    const blob = wholeBlob().catch((error) => { readFailure = error; throw error; });
    blob.catch(() => {}); // reported by `fail`, whichever way the write ends
    const fail = (error) => {
        console.warn("[Sonder] Text copy failed:", readFailure || error);
        notify(!readFailure && error?.name === "NotAllowedError"
            ? "The browser did not allow copying to the clipboard, so the text was not copied."
            : "The text could not be copied.", (readFailure || error)?.message || null);
    };
    try {
        copyTextToClipboard(blob, env).catch(fail);
    } catch (error) {
        fail(error);
    }
}
