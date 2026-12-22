// A small window that stays above other programs, for the run card
// (plans/feature-break-c-2026-12.md, Phase 4). Document Picture-in-Picture: the
// browser allows it on localhost and https only, opens it from a click, keeps one at
// a time (a video's counts), and closes it with its page.
//
// This module opens and dresses the window. `run_card.js` moves its card in and out.

import { ensureToastStyle } from "./editor_toast_view.js";
import { THEME, injectSonderFontFaces } from "./editor_theme.js";

export const canPopOut = () => typeof window.documentPictureInPicture?.requestWindow === "function";

/** Rejects when the browser refuses, as without a click. */
export async function openRunWindow({ width, height }) {
    const win = await window.documentPictureInPicture.requestWindow({ width, height });
    try {
        const doc = win.document;
        doc.title = "Sonder Editor run";
        injectSonderFontFaces(undefined, doc);
        ensureToastStyle(doc);
        doc.body.style.cssText = `margin:0; background:${THEME.bg2}; color-scheme:dark;`;
    } catch (error) {
        win.close();
        throw error;
    }
    return win;
}
