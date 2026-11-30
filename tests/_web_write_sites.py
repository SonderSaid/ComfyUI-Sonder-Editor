"""One enumerator of the browser's request call sites, shared by both write tripwires.

`test_write_ownership_tripwire.py` (every own write is owned) and
`test_write_conflict_handling_tripwire.py` (every project write goes through the shared
conflict handling) read the same list, so they cannot drift into two inventories
(write pipeline Phase 5).

A call site is any call to a function whose name contains ``fetch`` (``fetch``,
``fetchJson``, ``fetchProjectJson``, ``this._fetch``, ``api.fetchApi``, ...) or a bare
``call(`` / ``this.call(`` / ``owner.call(`` (the session and launcher helpers), across
``web/js``, receivers included and arguments over several lines. For each it reports:

* ``method``: read from the second argument when it is an object literal: a string
  literal, or every string a ternary can produce. A method held in a variable, an
  initializer that is not an object literal (a variable, a helper's result) and an
  object literal with a spread and no ``method`` all count as mutating: what the
  scanner cannot see is assumed to write.
* ``url``: the first string or template literal of the first argument, with each
  ``${...}`` turned into ``{}``, or ``""`` when the URL is built elsewhere (opaque).

Definitions (``function fetchJson(``, a class method ``_fetchAssets(...) {``) and calls
in comments are not call sites. It is a lexical scan, not a parser: the planted
fixtures in the conflict-handling tripwire pin what it must catch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
OPAQUE = "?"

_CALL = re.compile(
    r"(?<![\w$])(?P<receiver>(?:[A-Za-z_$][\w$]*\??\.)*)"
    r"(?P<name>(?:[A-Za-z_$][\w$]*)?[fF]etch[\w$]*|call)\s*\(")


@dataclass
class CallSite:
    file: str
    line: int
    start: int           # offset of the call in its source (CRLF folded to LF)
    name: str
    receiver: str
    text: str            # the whole call, name to closing paren
    args: list[str]
    methods: set[str] = field(default_factory=set)   # {"GET"} for a read; OPAQUE when unknown
    url: str = ""                                     # "" when opaque

    @property
    def mutating(self) -> bool:
        return bool(self.methods & (MUTATING | {OPAQUE}))


def _skip_string(source: str, index: int) -> int:
    """Index just past the string or template literal that starts at ``index``."""
    quote = source[index]
    i = index + 1
    depth = 0
    while i < len(source):
        char = source[i]
        if char == "\\":
            i += 2
            continue
        if quote == "`":
            if char == "$" and source[i + 1:i + 2] == "{":
                depth += 1
                i += 2
                continue
            if char == "}" and depth:
                depth -= 1
                i += 1
                continue
            if char == "`" and depth:
                i = _skip_string(source, i)
                continue
        if char == quote and not depth:
            return i + 1
        i += 1
    return i


def _call_text(source: str, open_paren: int) -> tuple[str, list[str]]:
    """The arguments between ``open_paren`` and its match, split at top-level commas."""
    depth = 0
    i = open_paren
    args, start = [], open_paren + 1
    while i < len(source):
        char = source[i]
        if char in "'\"`":
            i = _skip_string(source, i)
            continue
        if source.startswith("//", i):
            i = source.find("\n", i)
            i = len(source) if i < 0 else i
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = len(source) if end < 0 else end + 2
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                args.append(source[start:i])
                return source[open_paren:i + 1], [arg.strip() for arg in args if arg.strip()]
        elif char == "," and depth == 1:
            args.append(source[start:i])
            start = i + 1
        i += 1
    return source[open_paren:], []


def _in_comment(source: str, index: int) -> bool:
    line_start = source.rfind("\n", 0, index) + 1
    prefix = source[line_start:index]
    stripped = prefix.lstrip()
    if stripped.startswith(("//", "*", "/*")):
        return True
    # A `//` in the line before the call, outside a string (a URL's `://` is not one).
    quotes = 0
    for position, char in enumerate(prefix):
        if char in "'\"`":
            quotes += 1
        if prefix.startswith("//", position) and quotes % 2 == 0 and (position == 0 or prefix[position - 1] != ":"):
            return True
    return False


def _is_definition(source: str, match: re.Match, close: int) -> bool:
    before = source[max(0, match.start() - 40):match.start()]
    if re.search(r"\bfunction\s*\*?\s*$", before):
        return True
    line_start = source.rfind("\n", 0, match.start()) + 1
    head = source[line_start:match.start()]
    after = source[close + 1:close + 40].lstrip()
    # A class method: `    async _fetchAssets(...) {` or `    fetchFoo(...) {`.
    return (not match.group("receiver") and re.fullmatch(r"\s*(?:static\s+)?(?:async\s+)?", head) is not None
            and after.startswith("{"))


_STRING = re.compile(r"""(?P<q>["'`])(?P<body>(?:\\.|(?!(?P=q)).)*)(?P=q)""", re.S)


def _string_values(expression: str) -> list[str] | None:
    """Every value a string literal or a ternary of string literals can take."""
    expression = expression.strip().rstrip(",").strip()
    if re.fullmatch(r"""(["'`])[^"'`$]*\1""", expression):
        return [expression[1:-1]]
    if "?" in expression and ":" in expression:
        literals = [m.group("body") for m in _STRING.finditer(expression)]
        remainder = _STRING.sub("", expression)
        # Only a condition and string branches: anything else is opaque.
        if literals and re.fullmatch(r"[\w$.!&|=<>()\s?:'\"\[\]-]*", remainder):
            return literals
    return None


def _top_level_entries(literal: str) -> list[str]:
    """The comma-separated entries of an object literal ``{...}``."""
    _text, entries = _call_text("(" + literal.strip()[1:-1] + ")", 0)
    return entries


def _method_of(init: str | None) -> set[str]:
    if init is None:
        return {"GET"}
    init = init.strip()
    if not init.startswith("{"):
        return {OPAQUE}
    has_spread = False
    for entry in _top_level_entries(init):
        if entry.startswith("..."):
            has_spread = True
            continue
        key = re.match(r"""(?:["']?method["']?)\s*:\s*(.*)$""", entry, re.S)
        if key:
            values = _string_values(key.group(1))
            if values is None:
                return {OPAQUE}
            return {value.upper() for value in values}
        if entry.strip() == "method":   # shorthand `{ method }`: a variable
            return {OPAQUE}
    return {OPAQUE} if has_spread else {"GET"}


def _literal_body(literal: str) -> str:
    """A string or template literal's text, each `${...}` (nested literals included)
    turned into ``{}``."""
    out, i, quote = [], 1, literal[0]
    while i < len(literal) - 1:
        if literal[i] == "\\":
            out.append(literal[i:i + 2])
            i += 2
            continue
        if quote == "`" and literal.startswith("${", i):
            depth, j = 1, i + 2
            while j < len(literal) and depth:
                if literal[j] in "'\"`":
                    j = _skip_string(literal, j)
                    continue
                depth += {"{": 1, "}": -1}.get(literal[j], 0)
                j += 1
            out.append("{}")
            i = j
            continue
        out.append(literal[i])
        i += 1
    return "".join(out)


def _url_of(first_arg: str) -> str:
    """The URL literal the first argument names, or "" when it is built elsewhere."""
    for index, char in enumerate(first_arg):
        if char in "'\"`":
            body = _literal_body(first_arg[index:_skip_string(first_arg, index)])
            if body.startswith("/") or "/sonder-editor/" in body:
                return body
            return ""
    return ""


def call_sites(source: str, file: str = "<source>") -> list[CallSite]:
    sites = []
    for match in _CALL.finditer(source):
        name = match.group("name")
        receiver = match.group("receiver") or ""
        if name == "call" and receiver not in ("", "this.", "owner."):
            continue   # `fn.call(thisArg, ...)`, `widget.callback?.call(...)`
        if receiver and receiver.rstrip(".?").endswith("prototype"):
            continue
        if _in_comment(source, match.start()):
            continue
        open_paren = match.end() - 1
        text, args = _call_text(source, open_paren)
        close = open_paren + len(text) - 1
        if _is_definition(source, match, close):
            continue
        init = args[1] if len(args) > 1 else None
        if any(arg.startswith("...") for arg in args):
            init = "...forwarded"   # a forwarding wrapper: nothing to read
        site = CallSite(file=file, line=source.count("\n", 0, match.start()) + 1,
                        start=match.start(), name=name,
                        receiver=receiver, text=source[match.start():close + 1], args=args)
        site.methods = _method_of(init)
        site.url = _url_of(args[0]) if args else ""
        sites.append(site)
    return sites


def web_call_sites() -> list[CallSite]:
    sites = []
    for path in sorted(JS.rglob("*.js")):
        source = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        sites.extend(call_sites(source, path.relative_to(JS).as_posix()))
    return sites
