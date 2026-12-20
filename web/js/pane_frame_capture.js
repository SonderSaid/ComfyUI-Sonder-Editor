// A viewport pane's frame, captured when its menu opens (feature break Plan A,
// Phase 2): the pane's <img> or <video> drawn at its own size onto a canvas at
// once, so playback that goes on while the menu is open changes nothing. The PNG
// is encoded only when a frame action is picked (`capturePng`). The menu's
// `onClose` drops the capture. Pane media are same-origin blob URLs, so the
// canvas is never tainted; a drawImage that throws reads as "cannot be read".

/** Why a frame cannot be captured from `el` now, or "" when it can. */
export function frameNotReady(el) {
    if (!el) return "Nothing is shown yet";
    if (el.tagName === "VIDEO") {
        if (el.seeking || (Number(el.readyState) || 0) < 2) return "The video is still loading this frame";
        return Number(el.videoWidth) > 0 ? "" : "Nothing is shown yet";
    }
    if (el.tagName === "IMG") {
        return el.complete && Number(el.naturalWidth) > 0 ? "" : "The image is still loading";
    }
    return "This pane has no frame";
}

function makeCanvas(width, height) {
    if (typeof OffscreenCanvas === "function") return new OffscreenCanvas(width, height);
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    return canvas;
}

/**
 * The frame `el` (an <img> or <video>) shows now, at its intrinsic size:
 * `{ready: true, canvas, width, height, mediaTime}`, or `{ready: false, reason}`.
 * A video is drawn now (it keeps playing); an image is only referenced
 * (`source`) and drawn at the pick, since it cannot change and a full-size
 * canvas on every right-click would cost memory for nothing.
 * Audio and anything else: null (no frame actions).
 */
export function captureElementFrame(el) {
    if (!el || (el.tagName !== "VIDEO" && el.tagName !== "IMG")) return null;
    const reason = frameNotReady(el);
    if (reason) return { ready: false, reason };
    const video = el.tagName === "VIDEO";
    const width = Math.round(Number(video ? el.videoWidth : el.naturalWidth) || 0);
    const height = Math.round(Number(video ? el.videoHeight : el.naturalHeight) || 0);
    if (!(width > 0 && height > 0)) return { ready: false, reason: "Nothing is shown yet" };
    if (!video) return { ready: true, source: el, width, height, mediaTime: 0 };
    const canvas = makeCanvas(width, height);
    const ctx = canvas.getContext("2d");
    if (!ctx) return { ready: false, reason: "This frame cannot be read" };
    try {
        ctx.drawImage(el, 0, 0, width, height);
    } catch (_error) {
        return { ready: false, reason: "This frame cannot be read" };
    }
    return { ready: true, canvas, width, height, mediaTime: video ? Math.max(0, Number(el.currentTime) || 0) : 0 };
}

/** The long edge a capture is encoded at: its own, or `maxLongEdge` when that is
 *  set and smaller (Settings ▸ Guides ▸ Snapshot Max Long Edge, guides only). */
export function cappedSize(width, height, maxLongEdge = 0) {
    const long = Math.max(width, height);
    const cap = Math.max(0, Math.round(Number(maxLongEdge) || 0));
    if (!cap || long <= cap) return { width, height };
    const scale = cap / long;
    return { width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)) };
}

/** A capture as a PNG Blob, scaled down to `maxLongEdge` when that is set. */
export async function capturePng(capture, maxLongEdge = 0) {
    const source = capture?.canvas || capture?.source;
    if (!capture?.ready || !source) throw new Error("No frame was captured");
    const size = cappedSize(capture.width, capture.height, maxLongEdge);
    let canvas = capture.canvas;
    if (!canvas || size.width !== capture.width || size.height !== capture.height) {
        // Drawn before the first wait: the pick's capture is read synchronously.
        canvas = makeCanvas(size.width, size.height);
        const ctx = canvas.getContext("2d");
        if (!ctx) throw new Error("The frame could not be drawn");
        ctx.imageSmoothingQuality = "high";
        ctx.drawImage(source, 0, 0, size.width, size.height);
    }
    if (typeof canvas.convertToBlob === "function") return canvas.convertToBlob({ type: "image/png" });
    return new Promise((resolve, reject) => canvas.toBlob(
        (blob) => (blob ? resolve(blob) : reject(new Error("The frame could not be encoded"))), "image/png"));
}

/** Why Copy is not offered on this page, or "": the async clipboard needs a
 *  secure context (localhost or https) and `ClipboardItem`. */
export function clipboardUnavailable(env = globalThis) {
    const ok = !!env?.isSecureContext && typeof env?.ClipboardItem === "function"
        && typeof env?.navigator?.clipboard?.write === "function";
    return ok ? "" : "Copy needs a secure page (localhost or https)";
}

/**
 * Copy a PNG to the clipboard. Called synchronously from the menu pick (user
 * activation holds while `pngPromise` is captured and encoded): the item takes
 * the promise, never an awaited blob. Resolves when the write settles.
 */
export function copyPngToClipboard(pngPromise, env = globalThis) {
    const item = new env.ClipboardItem({ "image/png": pngPromise });
    return env.navigator.clipboard.write([item]);
}

/** Download a Blob under `filename` through an anchor (Firefox follows its own
 *  download setting). The object URL is revoked after the click. */
export function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.rel = "noopener";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
}
