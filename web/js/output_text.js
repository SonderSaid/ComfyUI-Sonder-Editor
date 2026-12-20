// Text a View pane shows (feature break Plan A, Phase 3). DOM-free.
//
// A text output is an inline string a node published (Preview Any), kept by the
// server and read through its text route by `text_key` or by a hold, or a text file
// a node saved (core SaveText), read through ComfyUI's `/view` with a Range. Either
// way a pane shows at most TEXT_SHOW_MAX_BYTES of it; past that it says so and
// offers the whole text, which is read on demand. Texts are cached per page by
// text key (an inline text) or file and revision (a file), so a pane remounting
// on a new layout reads nothing again.

export const TEXT_SHOW_MAX_BYTES = 1024 * 1024;
// What the cache keeps, oldest first past it. A whole text read for Copy or Open
// is not kept.
export const TEXT_CACHE_MAX_CHARS = 8 * 1024 * 1024;
const REPLACEMENT = "\uFFFD";

/** The size a `/view` file's revision (`size:mtime_ns`) names, or null. */
export function revisionSize(revision) {
    const size = Number(String(revision || "").split(":")[0]);
    return Number.isInteger(size) && size >= 0 && String(revision || "").includes(":") ? size : null;
}

/** How to read a text file: `{range, truncated}`. A Range only past the limit: a
 *  0-byte file answers 416 to `bytes=0-…`. Unknown size reads with the Range. */
export function fileTextRange(entry, max = TEXT_SHOW_MAX_BYTES) {
    const size = revisionSize(entry?.revision);
    if (size !== null && size <= max) return { range: null, truncated: false, size };
    return { range: `bytes=0-${max - 1}`, truncated: size === null ? null : true, size };
}

/** UTF-8 bytes as text. A cut text may end inside a character: its replacement goes. */
export function decodeTextBytes(buffer, truncated = false) {
    let text = new TextDecoder("utf-8", { fatal: false }).decode(buffer);
    if (truncated) {
        while (text.endsWith(REPLACEMENT)) text = text.slice(0, -1);
    }
    return text;
}

/**
 * Per-page text reads, cached by key. `fetchInline(request, {full, signal})` reads
 * an inline text through the run outputs client (`{ok, status, text, truncated,
 * bytes}`); `fetchFile(entry, {range, signal})` reads a file through `/view`
 * (`{ok, status, buffer, total}`, `total` the file's size when the answer says
 * it). `load(key, entry, request, {full})` resolves to `{text, truncated, bytes}`
 * or `{error: "unavailable" | "failed" | "aborted"}`; a failure is never kept.
 */
export function createOutputTextCache({ fetchInline, fetchFile, maxChars = TEXT_CACHE_MAX_CHARS } = {}) {
    const kept = new Map(); // key -> {text, truncated, bytes}, oldest first
    const pending = new Map(); // key -> promise
    let total = 0;
    let destroyed = false;

    const keep = (key, value) => {
        if (kept.has(key)) total -= kept.get(key).text.length;
        kept.set(key, value);
        total += value.text.length;
        while (total > maxChars && kept.size > 1) {
            const [oldest, record] = kept.entries().next().value;
            kept.delete(oldest);
            total -= record.text.length;
        }
    };

    async function read(entry, request, full, signal) {
        try {
            if (entry?.file) {
                const plan = full ? { range: null, size: null } : fileTextRange(entry);
                const answer = await fetchFile(entry, { range: plan.range, signal });
                // An empty file asked for with a Range (its size unknown) answers 416.
                if (answer?.status === 416) return { text: "", truncated: false, bytes: 0 };
                if (!answer?.ok) return { error: answer?.status === 404 ? "unavailable" : "failed" };
                let buffer = answer.buffer;
                // The file's whole size: Content-Range's total, else the read's, else the revision's.
                const total = Number.isFinite(answer.total) ? answer.total : plan.size ?? buffer.byteLength;
                // A server that ignored the Range sent it all: the pane shows the first part.
                if (plan.range && buffer.byteLength > TEXT_SHOW_MAX_BYTES) buffer = buffer.slice(0, TEXT_SHOW_MAX_BYTES);
                const truncated = buffer.byteLength < total;
                return { text: decodeTextBytes(buffer, truncated), truncated, bytes: total };
            }
            const answer = await fetchInline(request, { full, signal });
            if (!answer?.ok) return { error: answer?.status === 404 ? "unavailable" : "failed" };
            return { text: String(answer.text ?? ""), truncated: !!answer.truncated, bytes: Number(answer.bytes) || 0 };
        } catch (error) {
            return { error: error?.name === "AbortError" ? "aborted" : "failed" };
        }
    }

    return {
        /** The text for a pane (`full` false, cached) or the whole text (`full`, not kept). */
        load(key, entry, request, { full = false, signal = null } = {}) {
            if (destroyed || !key) return Promise.resolve({ error: "failed" });
            if (full) return read(entry, request, true, signal);
            const hit = kept.get(key);
            if (hit) {
                kept.delete(key);
                kept.set(key, hit);
                return Promise.resolve(hit);
            }
            if (pending.has(key)) return pending.get(key);
            const promise = read(entry, request, false, null).then((result) => {
                pending.delete(key);
                if (!result.error && !destroyed) keep(key, result);
                return result;
            });
            pending.set(key, promise);
            return promise;
        },
        snapshot: () => ({ entries: kept.size, chars: total }),
        destroy() {
            destroyed = true;
            kept.clear();
            pending.clear();
            total = 0;
        },
    };
}

/** A text as a plain-text blob: Copy, Save File… and Open the whole text. */
export function textBlob(text) {
    return new Blob([text], { type: "text/plain;charset=utf-8" });
}

/**
 * Copy a text to the clipboard. Called synchronously from a click (user activation
 * holds while `blobPromise` reads the whole text): the item takes the promise,
 * never an awaited blob. Resolves when the write settles.
 */
export function copyTextToClipboard(blobPromise, env = globalThis) {
    const item = new env.ClipboardItem({ "text/plain": blobPromise });
    return env.navigator.clipboard.write([item]);
}
