"""A scene edit whose reply was lost is told once (Rollback Phase 4a).

When a scene mutation's reply is lost and its request receipt cannot say what
became of it, the resolver (`_resolveSceneMutationReceipt`) shows one warning and
marks the error (`replyLostTold`). Every site that tells a scene-mutation failure
in its own words skips such an error through one guard, `_replyLostTold`, or else
the user reads "may have saved" and "was refused" about the same edit.

Two checks:
* the named sites in the plan each test the guard;
* a lexical rule: every `catch` whose `try` holds `_runSceneMutation(` or
  `queueDropMutation(` and that calls `notifyError`, `notifyWarning` or
  `notifyInfo` either tests `_replyLostTold`, or belongs to a call that passes
  `replyLost: "caller"` (a write inside Undo or Redo, whose own wording says the
  outcome is unknown).

Plus the poster contract: both posters to the scene-mutations route call
`_postSceneMutation(`, which asks for a receipt and installs the resolver.
Plan: Memories/plans/write-pipeline-part2-4a-2026-12.md.
"""

import re
from pathlib import Path

from test_scene_mutation_registration import _code_mask, _match_delimiter
from test_scene_mutation_retry_policy import _scene_mutation_posters

ROOT = Path(__file__).resolve().parents[1]
WIDGET_JS = ROOT / "web/js/editor_widget.js"
MODULES = ("editor_widget.js", "editor_prompt_panel.js", "editor_reference_panel.js",
           "prompt_context_chips.js", "prompt_identity_transactions.js")

_WRITE_CALL_RE = re.compile(r"\b(?:_runSceneMutation|queueDropMutation)\s*\(")
_NOTIFY_RE = re.compile(r"\bnotify(?:Error|Warning|Info)\s*\(")
_TRY_RE = re.compile(r"\btry\s*\{")
_CATCH_RE = re.compile(r"\s*catch\s*(?:\([^)]*\))?\s*\{")


def _code_matches(pattern, text, mask, offset=0):
    return [match for match in pattern.finditer(text) if mask[offset + match.start()]]


def _try_catches(source, mask):
    """`(line, try_body, catch_body, try_start)` for every try with a catch."""
    found = []
    for match in _code_matches(_TRY_RE, source, mask):
        brace = source.index("{", match.start())
        end = _match_delimiter(source, brace, "{", "}", mask)
        if end < 0:
            continue
        catch = _CATCH_RE.match(source, end + 1)
        if not catch:
            continue
        catch_brace = catch.end() - 1
        catch_end = _match_delimiter(source, catch_brace, "{", "}", mask)
        if catch_end < 0:
            continue
        found.append((source.count("\n", 0, match.start()) + 1,
                      (brace, end), (catch_brace, catch_end)))
    return found


def _call_extents(source, mask, start, end):
    """The argument lists of the scene-write calls between `start` and `end`."""
    extents = []
    for match in _WRITE_CALL_RE.finditer(source, start, end):
        if not mask[match.start()]:
            continue
        paren = source.index("(", match.start())
        close = _match_delimiter(source, paren, "(", ")", mask)
        if close > 0:
            extents.append(source[paren:close + 1])
    return extents


def test_every_catch_that_tells_a_scene_write_failure_tests_the_guard():
    offenders = []
    checked = 0
    for module in MODULES:
        source = (ROOT / "web/js" / module).read_text(encoding="utf-8")
        mask = _code_mask(source)
        for line, (try_start, try_end), (catch_start, catch_end) in _try_catches(source, mask):
            extents = _call_extents(source, mask, try_start, try_end)
            if not extents:
                continue
            catch_body = source[catch_start:catch_end + 1]
            if not _code_matches(_NOTIFY_RE, catch_body, mask, catch_start):
                continue
            checked += 1
            if "_replyLostTold" in catch_body:
                continue
            if all(re.search(r"replyLost:\s*\"caller\"", extent) for extent in extents):
                continue
            offenders.append(f"{module}:{line}")
    assert checked >= 8, f"the scan found only {checked} catches; is it still reading the code?"
    assert not offenders, (
        "a catch tells a scene-write failure in its own words without testing "
        f"`_replyLostTold(error)`: {offenders}. A lost reply the resolver already "
        "told would be told twice, the second time as a refusal.")


# The named sites (plan, *Sites that tell a scene-mutation failure in their own words*),
# each by a line of the notice it guards.
NAMED_SITES = {
    "editor_widget.js": [
        "notifyError(message, { source: \"timeline-drop\" });",
        "\"Move was refused — timeline restored.\"",
        # A trim is told by the row-field chain (validation fixes Phase 3), below.
        "\"Prompt section was refused.\"",
        "\"Prompt delete was refused.\"",
        "\"Linked Context edit conflicted with newer state.\"",
        "\"The Reference lane move was refused.\"",
        "\"Apply may have completed, but its outcome could not be verified.",
        "\"Apply prompt setup was refused.\",",
        "const refusal = e?.message || \"Apply prompt setup was refused.\";",
        "\"Apply may not have saved — checking the project.\"",
        "may not have saved — checking the project.`",
    ],
    "editor_prompt_panel.js": ["\"Prompt Context change was refused.\""],
}


def test_each_named_site_tests_the_guard():
    missing = []
    for module, markers in NAMED_SITES.items():
        source = (ROOT / "web/js" / module).read_text(encoding="utf-8")
        for marker in markers:
            positions = [match.start() for match in re.finditer(re.escape(marker), source)]
            assert positions, f"{module}: the site {marker!r} is gone; update this list"
            for position in positions:
                # The guard sits on the notice's line, the line after it, or in a
                # `told` flag read within the few lines before.
                line_end = source.find("\n", source.find("\n", position) + 1)
                window = source[max(0, position - 400):line_end]
                # The row-field chain records the guard at failure time and reads
                # it beside the notice, when the row is idle (`site.replyLostTold`).
                if ("_replyLostTold" not in window and "if (!told)" not in window
                        and "site.replyLostTold" not in window):
                    missing.append(f"{module}:{source.count(chr(10), 0, position) + 1}")
    assert not missing, f"named reply-lost sites without the guard: {missing}"


def test_the_queue_failure_notice_skips_a_told_error():
    source = WIDGET_JS.read_text(encoding="utf-8")
    start = source.index("console.warn(`[Sonder] Project mutation failed (")
    window = source[start:start + 4000]
    window = window.replace("\r\n", "\n")
    assert ("const replyLostTold = this._replyLostTold(error) "
            "|| error?.replyLostClaimed === true\n") in window
    # After Exit's Leave anyway the page's teller tells what was left (Exit wait
    # Phase 1); a staged job's refusal is still said here (audit H1).
    assert '|| (this._exitLeftAnyway === true && error?.stageMessage === undefined);' in window
    assert "!replyLostTold && message !== null" in window


def test_both_posters_post_through_post_scene_mutation():
    posters = _scene_mutation_posters()
    assert len(posters) == 2, posters
    source = WIDGET_JS.read_text(encoding="utf-8")
    for module, line, extent in posters:
        assert module == "editor_widget.js"
        offset = source.index(extent)
        head = source[max(0, offset - 40):offset]
        assert head.rstrip().endswith("this._postSceneMutation"), (
            f"{module}:{line} posts scene mutations without `_postSceneMutation`, so "
            "it asks for no receipt and a lost reply loses its Undo step")


def test_post_scene_mutation_asks_for_a_receipt_and_installs_the_resolver():
    source = WIDGET_JS.read_text(encoding="utf-8")
    start = source.index("    _postSceneMutation(path, init = {}, {")
    end = source.index("\n    _replyLostTold(", start)
    body = source[start:end]
    assert "SCENE_RECEIPT_HEADER" in body and "\"1\"" in body
    assert "resolveLostReply:" in body and "_resolveSceneMutationReceipt(" in body
    assert "const SCENE_RECEIPT_HEADER = \"X-Sonder-Receipt\";" in source
