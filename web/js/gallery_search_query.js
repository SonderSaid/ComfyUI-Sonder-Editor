// The gallery search grammar and word matching (DOM-free). Feature break Plan B,
// Phase 4. One parser serves the main search and both Compare pickers.
//
// Three kinds of term:
//   - plain words: each must be in the asset's name (substring, as before) or match
//     a short metadata line (LoRA, model, sampler names; never prompts). Name
//     matches show at once; metadata matches join when the projection is ready. A
//     plain word that is only a number matches names only: `1` would otherwise list
//     every take with a LoRA at strength 1 (numbers in metadata are for `any:`).
//   - `any:` clauses, `tracked:`, `field:`: metadata, nothing before the first full
//     read; later reads (a new take) keep the known matches up.
//     `any:` starts a clause that runs to the next `any:` or prefixed token; it
//     matches when one search line holds all its words. Every clause must match.
//   - `kind:`, `ext:`: no metadata.
//
// Word matching on metadata lines ignores case, accents and separators. Numbers
// are read before splitting, so `0.7`, `-0.5` and `1e-3` stay whole. A word matches
// a line word by prefix (`cinema` -> `cinematic`); a number matches by value
// (`1` = `1.0`, never `10`, `0.15` or `0.75` for `0.7`); a non-numeric word of four
// or more characters also matches inside the line with separators removed
// (`StaticShotH3` finds `static_shot_h3`).

const PREFIXES = ["kind:", "ext:", "tracked:", "field:"];

// A number stands alone: no letter or digit right before its sign or after it.
const WORD_PATTERN = /(?<![\p{L}\p{N}.])-?\d+(?:\.\d+)?(?:e[-+]?\d+)?(?![\p{L}\p{N}_])|[\p{L}\p{N}]+/gu;
const NUMBER_PATTERN = /^-?\d+(?:\.\d+)?(?:e[-+]?\d+)?$/;

export function foldSearchText(text) {
    return String(text ?? "").toLowerCase().normalize("NFKD").replace(/\p{M}+/gu, "");
}

// [{ t: text, n: number | null }] for a piece of text.
export function searchWords(text) {
    const words = [];
    for (const match of foldSearchText(text).matchAll(WORD_PATTERN)) {
        const t = match[0];
        const n = NUMBER_PATTERN.test(t) ? Number(t) : null;
        words.push({ t, n: Number.isFinite(n) ? n : null });
    }
    return words;
}

// Normalized once per distinct string: one prompt shared by two hundred takes is
// folded and split once. Bounded; cleared whole when full.
const LINE_CACHE_LIMIT = 50000;
const lineCache = new Map();

export function normalizeSearchLine(text) {
    const key = String(text ?? "");
    let line = lineCache.get(key);
    if (!line) {
        const words = searchWords(key);
        line = { words, squashed: words.map((word) => word.t).join("") };
        if (lineCache.size >= LINE_CACHE_LIMIT) lineCache.clear();
        lineCache.set(key, line);
    }
    return line;
}

// Per line and query word, since the same normalized line is asked about for
// every take that shares it. Each line keeps the last few words only: a settled
// prefix per pause (`c`, `ci`, `cin`…) would otherwise add entries forever.
const wordMatchMemo = new WeakMap();
const WORD_MEMO_LIMIT = 32;

export function wordMatchesLine(line, word) {
    let memo = wordMatchMemo.get(line);
    if (!memo) {
        memo = new Map();
        wordMatchMemo.set(line, memo);
    }
    const key = word.n !== null ? `#${word.n}` : word.t;
    let hit = memo.get(key);
    if (hit === undefined) {
        if (word.n !== null) {
            hit = line.words.some((entry) => entry.n === word.n);
        } else {
            hit = line.words.some((entry) => entry.t.startsWith(word.t))
                || (word.t.length >= 4 && line.squashed.includes(word.t));
        }
        if (memo.size >= WORD_MEMO_LIMIT) memo.clear();
        memo.set(key, hit);
    }
    return hit;
}

// True when one line holds every word. An empty word list matches nothing.
export function lineMatchesWords(line, words) {
    return words.length > 0 && words.every((word) => wordMatchesLine(line, word));
}

function decodeFieldPart(value) {
    try { return decodeURIComponent(value); } catch { return value; }
}

// { nameTerms, plainWords, anyClauses, kindTerms, extTerms, trackedTerms, fieldTerms }.
// nameTerms are the lowercased plain tokens (name substring); plainWords pairs each
// with its words for the metadata lines (`metadata` false for a number-only token);
// anyClauses holds each clause's words.
// fieldTerms carry `raw`, the lowercased undecoded value, for formats that escape
// their own separators (a readable LoRA row).
export function parseGallerySearch(rawQuery) {
    const result = {
        nameTerms: [], plainWords: [], anyClauses: [],
        kindTerms: [], extTerms: [], trackedTerms: [], fieldTerms: [],
    };
    let clause = null;
    for (const token of String(rawQuery || "").trim().split(/\s+/).filter(Boolean)) {
        const lowerToken = token.toLowerCase();
        if (lowerToken.startsWith("any:")) {
            clause = [];
            result.anyClauses.push(clause);
            clause.push(...searchWords(token.slice(4)));
            continue;
        }
        if (PREFIXES.some((prefix) => lowerToken.startsWith(prefix))) clause = null;
        if (lowerToken.startsWith("kind:")) {
            const kind = lowerToken.slice(5).trim();
            if (kind) result.kindTerms.push(kind);
            continue;
        }
        if (lowerToken.startsWith("ext:")) {
            const ext = lowerToken.slice(4).replace(/^\./, "").trim();
            if (ext) result.extTerms.push(ext);
            continue;
        }
        if (lowerToken.startsWith("tracked:")) {
            const term = lowerToken.slice(8).trim();
            if (term) result.trackedTerms.push(term);
            continue;
        }
        if (lowerToken.startsWith("field:")) {
            const rawField = token.slice(6);
            const eqIndex = rawField.indexOf("=");
            if (eqIndex > 0) {
                const rawValue = rawField.slice(eqIndex + 1);
                result.fieldTerms.push({
                    name: decodeFieldPart(rawField.slice(0, eqIndex)).toLowerCase(),
                    value: decodeFieldPart(rawValue).toLowerCase(),
                    raw: rawValue.toLowerCase(),
                });
            }
            continue;
        }
        if (clause) {
            clause.push(...searchWords(token));
            continue;
        }
        result.nameTerms.push(lowerToken);
        const words = searchWords(token);
        result.plainWords.push({ term: lowerToken, words, metadata: words.some((word) => word.n === null) });
    }
    result.anyClauses = result.anyClauses.filter((words) => words.length > 0);
    return result;
}

// Terms that answer only once the projection has covered the project's list.
export function queryIsStrict(query) {
    return !!(query?.trackedTerms?.length || query?.fieldTerms?.length || query?.anyClauses?.length);
}

// What a query asks of the search projection: `search` (a strict term), `background`
// (plain words: names now, metadata when ready), or null.
export function queryDemand(query) {
    if (queryIsStrict(query)) return "search";
    return query?.plainWords?.some((entry) => entry.metadata) ? "background" : null;
}

// The strongest of several demands.
export function strongestDemand(demands) {
    if (demands.includes("search")) return "search";
    return demands.includes("background") ? "background" : null;
}
