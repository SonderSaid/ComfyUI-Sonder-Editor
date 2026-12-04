"""Rollback Phase 4b: no frontend code writes the whole prompt-format list again.

A format step deletes or re-creates the one format it names. The server's
whole-list branch of the project PUT is kept only for older frontends (its
expiry comment in `server/routes.py`), so a new sender here would bring back the
data loss 4b removed: putting back a list this editor held drops every format
created elsewhere since.

The checks are lexical. They read the argument of every `JSON.stringify(...)`
(each project write body is serialized there) and every `_queuePromptProjectWrite(...)`
(the queued project PUT); browser-template data that merely carries a
`prompt_context_profiles` field without being sent to the project PUT is not
inside either, so it is not a hit. Planted fixtures pin what each check catches.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web" / "js"
# A key with a value, or a shorthand property (`{ prompt_context_profiles }`).
WHOLE_LIST_KEY = re.compile(r"""(?:^|[{,\s])(?:["']?prompt_context_profiles["']?\s*:|prompt_context_profiles\s*[,}])""")


def _call_arguments(source: str, callee: str):
    """The text inside each `callee(...)`, parentheses balanced, strings skipped."""
    for match in re.finditer(re.escape(callee) + r"\s*\(", source):
        depth, index, quote = 1, match.end(), None
        while index < len(source) and depth:
            char = source[index]
            if quote:
                if char == "\\":
                    index += 1
                elif char == quote:
                    quote = None
            elif char in "\"'`":
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        yield source[match.end():index - 1]


def _whole_list_senders(source: str) -> list[str]:
    hits = []
    for callee in ("JSON.stringify", "_queuePromptProjectWrite"):
        hits += [argument for argument in _call_arguments(source, callee)
                 if WHOLE_LIST_KEY.search(argument)]
    return hits


def _history_kind_hits(source: str) -> list[str]:
    return re.findall(r"""["']project_dependencies["']|\bproject_dependencies\b""", source)


def test_no_frontend_body_carries_the_whole_profile_list():
    offenders = {path.name: hits for path in sorted(WEB.glob("*.js"))
                 if (hits := _whole_list_senders(path.read_text(encoding="utf-8")))}
    assert offenders == {}, offenders


def test_no_history_step_restores_whole_project_lists():
    widget = (WEB / "editor_widget.js").read_text(encoding="utf-8")
    assert _history_kind_hits(widget) == []
    for gone in ("_captureProjectDependencies", "_pushProjectDependencyUndo",
                 "_restoreProjectDependencies", "heldByOrder"):
        assert gone not in widget, gone


def test_the_checks_catch_what_they_guard_against():
    # The 0.9.4 Undo's body, inline and through the queued project PUT.
    assert _whole_list_senders(
        'body: JSON.stringify({\n  prompt_context_profiles: snapshot?.list || [],\n})')
    assert _whole_list_senders(
        'body: JSON.stringify({ "prompt_context_profiles": [] })')
    assert _whole_list_senders(
        'this._queuePromptProjectWrite({ prompt_context_profiles: list }, { label })')
    # Shorthand properties, alone and among others.
    assert _whole_list_senders('JSON.stringify({ prompt_context_profiles })')
    assert _whole_list_senders('JSON.stringify({ scenes, prompt_context_profiles, references })')
    # A history kind by name, as a string or a property.
    assert _history_kind_hits('this._undoStack.push({ kind: "project_dependencies" })')
    # Not hits: template data outside any write body, a create, a read of the reply.
    assert not _whole_list_senders(
        'const template = { prompt_context_profiles: structuredClone(list) };')
    assert not _whole_list_senders(
        'JSON.stringify({ create_prompt_context_profile: attempted })')
    assert not _whole_list_senders(
        'JSON.stringify(payload?.prompt_context_profiles)')
