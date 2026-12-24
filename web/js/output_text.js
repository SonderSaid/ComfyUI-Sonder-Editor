// Text a View pane shows (feature break Plan A, Phase 3). DOM-free.
//
// A text output is an inline string a node published (Preview Any), kept by the
// server and read through its text route by `text_key` or by a hold, or a text file
// a node saved (core SaveText), read through ComfyUI's `/view` with a Range. Either
// way a pane shows at most TEXT_SHOW_MAX_BYTES of it; past that it says so and
// offers the whole text, which is read on demand. Texts are cached per page by
// text key (an inline text) or file and revision (a file), so a pane remounting
// on a new layout reads nothing again.
//
// The gallery's Inspect (Phase 4) reads a text asset's file the same way: the
// first TEXT_SHOW_MAX_BYTES through `/view`, the whole file on demand.

export const TEXT_SHOW_MAX_BYTES = 1024 * 1024;
// What the cache keeps, oldest first past it. A whole text read for Copy or Open
// is not kept.
export const TEXT_CACHE_MAX_CHARS = 8 * 1024 * 1024;
const REPLACEMENT = "\uFFFD";
// Artifacts Inspect reads as text, by extension (the server's artifact kind
// names only .txt and .json).
export const TEXT_ARTIFACT_EXTS = Object.freeze(new Set(["txt", "md", "json", "csv", "log"]));

/** An asset's extension, lower case, from its path or else its name. */
function extensionOf(asset) {
    const name = String(asset?.path || asset?.name || "").split(/[/\\]/).pop() || "";
    const dot = name.lastIndexOf(".");
    return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

/** Whether Inspect reads this gallery asset as text. */
export function isTextArtifact(asset) {
    return asset?.asset_type === "artifact" && TEXT_ARTIFACT_EXTS.has(extensionOf(asset));
}

const sizeWords = (bytes) => {
    const mb = bytes / (1024 * 1024);
    return mb >= 10 ? `${Math.round(mb)} MB` : `${Math.round(mb * 10) / 10} MB`;
};

/** What a cut text says: "Showing the first 1 MB", and "of N MB" when its size is known. */
export function textCutNote(bytes = 0, max = TEXT_SHOW_MAX_BYTES) {
    const head = `Showing the first ${sizeWords(max)}`;
    if (!(Number(bytes) > max)) return head;
    const total = sizeWords(Number(bytes));
    // Just past the limit both round alike: "of 1 MB" would say nothing is missing.
    return total === sizeWords(max) ? `${head} of more than ${total}` : `${head} of ${total}`;
}

/**
 * One read of a text file (`fetchImpl(url, init)`, a `/view` URL), the shape
 * `createOutputTextCache`'s `fetchFile` answers: `{ok, status, buffer, total}`,
 * `total` the file's size when Content-Range names it.
 */
export async function fetchTextFile(fetchImpl, url, { range = null, signal = null } = {}) {
    const resp = await fetchImpl(url, { ...(range ? { headers: { Range: range } } : {}), ...(signal ? { signal } : {}) });
    if (!resp.ok) return { ok: false, status: resp.status };
    const span = /\/(\d+)\s*$/.exec(resp.headers?.get?.("Content-Range") || "");
    return { ok: true, status: resp.status, buffer: await resp.arrayBuffer(), total: span ? Number(span[1]) : undefined };
}

/** The size a `/view` file's revision (`size:mtime_ns`) names, or null. */
export function revisionSize(revision) {
    const size = Number(String(revision || "").split(":")[0]);
    return Number.isInteger(size) && size >= 0 && String(revision || "").includes(":") ? size : null;
}

/** How to read a text file: `{range, truncated}`. A Range only past the limit: a
 *  0-byte file answers 416 to `bytes=0-…`. Unknown size reads with the Range.
 *  The size is the revision's (a pane's file), else the entry's own `size` (an asset). */
export function fileTextRange(entry, max = TEXT_SHOW_MAX_BYTES) {
    const own = Number(entry?.size);
    const size = revisionSize(entry?.revision) ?? (entry?.size != null && Number.isInteger(own) && own >= 0 ? own : null);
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
                // The file's whole size: Content-Range's total, else what a read without
                // a Range got, else the size the read was planned with.
                const total = Number.isFinite(answer.total) ? answer.total
                    : plan.range ? Math.max(plan.size ?? 0, buffer.byteLength) : buffer.byteLength;
                // A server that ignored the Range, or a file that grew past its known
                // size, sent more: the pane shows the first part.
                if (!full && buffer.byteLength > TEXT_SHOW_MAX_BYTES) buffer = buffer.slice(0, TEXT_SHOW_MAX_BYTES);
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
    // Firefox refuses a blob whose type is not exactly the item's: a charset is enough.
    const plain = blobPromise.then((blob) => new Blob([blob], { type: "text/plain" }));
    plain.catch(() => {}); // the write reports it
    const item = new env.ClipboardItem({ "text/plain": plain });
    return env.navigator.clipboard.write([item]);
}
