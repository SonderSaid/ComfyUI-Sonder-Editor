"""How each scene mutation names its target, and therefore whether the server may
re-apply it after a compare-and-swap conflict.

`durable_rules.md`: *a mutation's re-application policy is decided by the evidence
in the request, and a weaker request can only get the weaker policy.* This module
is the server's reading of that rule for `POST .../scenes/{id}/mutations`, and it
decides the addressing that the registry's `derived:scene_mutation_batch`
(`routes._derive_scene_mutation_batch`) gives `_commit_registered_write`:

* ``"identity"`` -- every operation names its row by a durable id, or by a value
  snapshot a branch validator compares where it resolves the row, so a batch that
  lost a save race may be reloaded and re-applied.
* ``"positional"`` -- at least one operation names a list position, a lane index
  or an absolute count read from the caller's own document. One attempt, under a
  compare-and-swap against the version this request loaded.

`web/js/scene_mutation_addressing.js` is the declared mirror of this module and
carries the traced evidence for each entry: the validator each promotion relies
on, the decoys, and why each positional operation stays positional. That prose
stays beside the table the browser loads because
`tests/test_scene_mutation_retry_policy.py` checks every citation in it against
`routes.py` and `GUARD_CONTRACTS`. The decisions are duplicated deliberately, and
`tests/test_scene_mutation_addressing_parity.py` holds both halves to one table
of payloads. **Change one side only together with the other.**

Media-I/O creates (`create_clip` / `create_audio_track`) are positional here, so a
batch that can invoke ffmpeg is never re-applied: `_media_io_operation_count`'s
extraction would run a second time against a reloaded document. The parity suite
pins that every operation the media budget can count stays positional.
"""

from __future__ import annotations

from dataclasses import dataclass

from .lane_registry import descriptor_for_lane_type

DURABLE = "durable"
POSITIONAL = "positional"

# A caller may decline a replay the addressing would grant (the JS mirror says
# why). Demote-only: `derive_batch_addressing` reads the header only to weaken
# its own answer, so no header value can acquire a replay.
REPLAY_DECLINED_HEADER = "X-Sonder-Mutation-Replay"
REPLAY_DECLINED_VALUE = "declined"
COLLECTION = "collection"
PER_ITEM = "per_item"
UNADDRESSED = "unaddressed"


@dataclass(frozen=True)
class Guard:
    """One `expected*` bag a branch validator compares, and what must be in it."""
    bag: str
    identifying: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    validator: str = ""


@dataclass(frozen=True)
class Entry:
    addressing: str
    ids: tuple[str, ...] = ()
    promoted_by: tuple[Guard, ...] = ()
    refine: str = ""    # name of a payload-dependent refinement below


# A durable row id says WHAT moves, not WHERE it lands; see the JS mirror. The
# lane it lands on is now compared (`REQUIRED_LANE_EVIDENCE`), but that evidence
# is refusal-only: it never makes a lane move replayable, so this degrade stays.
# Never delete it to promote lane moves (write pipeline Phase 4).
LANE_DESTINATION_FIELD = {
    "update_clip": ("track_index", "role"),
    "update_audio_track": ("lane_index",),
    "update_reference_item": ("lane_index",),
}


# --- Evidence an operation must carry (write pipeline Phase 4) ----------------
#
# A lane, guide or prompt section named by POSITION must also name the durable id
# of what its author saw there, read from the same scene as the index. The server
# compares it where it resolves the index (`routes._require_lane_evidence`,
# `routes._require_identity_evidence`): missing -> 400 `evidence_required` (an
# editor page older than the server), different -> 409 `identity_mismatch`.
# Refusal-only: none of it promotes an operation to replayable. The JS mirror is
# `REQUIRED_LANE_EVIDENCE` / `REQUIRED_IDENTITY` in `scene_mutation_addressing.js`,
# held to the same decisions by `tests/test_scene_mutation_addressing_parity.py`.

@dataclass(frozen=True)
class LaneEvidence:
    """One lane index an operation names: `expected_lanes[key]` must name that lane.

    `when` says when the index is named at all: ``always`` (the resolver reads it,
    defaulting to 0), ``named`` (only when `fields` names the key, or `role` for
    `update_clip`, whose role moves the clip to the other family), ``dual_drop``
    (`fields.dual_drop` is true) or ``move_items`` (`item_policy` is ``move_items``).
    `source` is where the index is read: ``fields`` or the operation itself.
    """
    key: str
    when: str = "always"
    source: str = "fields"


REQUIRED_LANE_EVIDENCE: dict[str, tuple[LaneEvidence, ...]] = {
    "create_clip": (LaneEvidence("track_index"),
                    LaneEvidence("audio_lane_index", "dual_drop")),
    "create_audio_track": (LaneEvidence("lane_index"),),
    "create_reference_item": (LaneEvidence("lane_index"),),
    "update_clip": (LaneEvidence("track_index", "named"),),
    "update_audio_track": (LaneEvidence("lane_index", "named"),),
    "update_reference_item": (LaneEvidence("lane_index", "named"),),
    "consolidate_items": (LaneEvidence("target_lane", source="op"),),
    "remove_lane": (LaneEvidence("target_lane", "move_items", source="op"),),
}


@dataclass(frozen=True)
class IdentityEvidence:
    """One `expected*` key an operation must carry, non-blank.

    `bag` is the operation key that holds it (``items[].expected`` for each member
    of a per-item operation whose `type` is `member`). `kind` is ``id`` (a non-blank
    string), ``count`` (an integer) or ``ids`` (a list of strings). `when` narrows it:
    ``delete_items`` (`item_policy` is ``delete_items``) or ``variable`` (the
    `lane_type` is a variable lane family).
    """
    bag: str
    key: str
    kind: str = "id"
    member: str = ""
    when: str = "always"


_GUIDE = IdentityEvidence("expected", "guide_id")
_PROMPT = IdentityEvidence("expected", "prompt_id")
_MEMBERS = (IdentityEvidence("items[].expected", "guide_id", member="guide"),
            IdentityEvidence("items[].expected", "prompt_id", member="prompt"))

REQUIRED_IDENTITY: dict[str, tuple[IdentityEvidence, ...]] = {
    "update_guide": (_GUIDE,),
    "delete_guide": (_GUIDE,),
    "move_guide": (_GUIDE,),
    "swap_guides": (IdentityEvidence("expected_a", "guide_id"),
                    IdentityEvidence("expected_b", "guide_id")),
    "update_prompt_section": (_PROMPT,),
    "delete_prompt_section": (_PROMPT,),
    "split_prompt_section": (_PROMPT,),
    "swap_prompt_sections": (IdentityEvidence("expected_a", "prompt_id"),
                             IdentityEvidence("expected_b", "prompt_id")),
    "bulk_delete_items": _MEMBERS,
    "create_link_group": _MEMBERS,
    "unlink_items": _MEMBERS,
    "remove_lane": (IdentityEvidence("expected", "lane_id"),
                    IdentityEvidence("expected", "item_ids", "ids", when="delete_items")),
    "update_lane_config": (IdentityEvidence("expected", "lane_id", when="variable"),),
    "set_lane_count": (IdentityEvidence("expected", "lane_count", "count"),),
}


def _lane_evidence_applies(rule: LaneEvidence, operation: dict) -> bool:
    fields = operation.get("fields")
    fields = fields if isinstance(fields, dict) else {}
    if rule.when == "always":
        return True
    if rule.when == "named":
        named = (rule.key,) + (("role",) if operation.get("type") == "update_clip" else ())
        return any(key in fields for key in named)
    if rule.when == "dual_drop":
        return bool(fields.get("dual_drop"))
    if rule.when == "move_items":
        return str(operation.get("item_policy") or "require_empty") == "move_items"
    raise KeyError(rule.when)


def required_lane_evidence(operation) -> list[str]:
    """The `expected_lanes` keys this operation must name, in table order."""
    if not isinstance(operation, dict):
        return []
    return [rule.key for rule in REQUIRED_LANE_EVIDENCE.get(str(operation.get("type") or ""), ())
            if _lane_evidence_applies(rule, operation)]


def _evidence_present(value, kind: str) -> bool:
    if kind == "id":
        return isinstance(value, str) and not _is_blank(value)
    if kind == "count":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "ids":
        return isinstance(value, list) and all(isinstance(one, str) for one in value)
    raise KeyError(kind)


def _identity_applies(rule: IdentityEvidence, operation: dict) -> bool:
    if rule.when == "always":
        return True
    if rule.when == "delete_items":
        return str(operation.get("item_policy") or "require_empty") == "delete_items"
    if rule.when == "variable":
        descriptor = descriptor_for_lane_type(str(operation.get("lane_type") or ""))
        return descriptor is not None and not descriptor.fixed_config_attr and descriptor.variable
    raise KeyError(rule.when)


def missing_required_evidence(operation) -> list[str]:
    """What this operation must carry and does not, as `bag.key` paths.

    Empty means the operation carries every piece of evidence the server requires.
    The server answers a non-empty list with `400 evidence_required`; the editor's
    posters refuse to send such an operation at all.
    """
    if not isinstance(operation, dict):
        return []
    missing = []
    lanes = operation.get("expected_lanes")
    for key in required_lane_evidence(operation):
        if not (isinstance(lanes, dict) and _evidence_present(lanes.get(key), "id")):
            missing.append(f"expected_lanes.{key}")
    for rule in REQUIRED_IDENTITY.get(str(operation.get("type") or ""), ()):
        if not _identity_applies(rule, operation):
            continue
        if rule.member:
            items = operation.get("items")
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict) or str(item.get("type") or "") != rule.member:
                    continue
                bag = item.get("expected")
                if not (isinstance(bag, dict) and _evidence_present(bag.get(rule.key), rule.kind)):
                    missing.append(f"{rule.bag}.{rule.key}")
                    break
            continue
        bag = operation.get(rule.bag)
        if not (isinstance(bag, dict) and _evidence_present(bag.get(rule.key), rule.kind)):
            missing.append(f"{rule.bag}.{rule.key}")
    return missing

SCENE_MUTATION_ADDRESSING: dict[str, Entry] = {
    # --- named by a durable id ---------------------------------------------
    "update_clip": Entry(DURABLE, ids=("clip_id",), refine="lane_destination"),
    "delete_clip": Entry(DURABLE, ids=("clip_id",)),
    "replace_clip_source": Entry(DURABLE, ids=("clip_id", "asset_id")),
    "split_clip": Entry(DURABLE, ids=("clip_id",)),
    "update_audio_track": Entry(DURABLE, ids=("track_id",), refine="lane_destination"),
    "delete_audio_track": Entry(DURABLE, ids=("track_id",)),
    "replace_audio_source": Entry(DURABLE, ids=("track_id", "asset_id")),
    "split_audio_track": Entry(DURABLE, ids=("track_id",)),
    "update_reference_item": Entry(DURABLE, ids=("reference_item_id",),
                                   refine="lane_destination"),
    "delete_reference_item": Entry(DURABLE, ids=("reference_item_id",)),
    "split_reference_item": Entry(DURABLE, ids=("reference_item_id",)),
    "delete_link_group": Entry(DURABLE, ids=("group_id",)),
    "delete_prompt_semantic_unit_if_unreferenced": Entry(
        DURABLE, ids=("semantic_unit_id",)),
    "create_prompt_semantic_unit": Entry(DURABLE, ids=("unit.semantic_unit_id",)),
    "create_prompt_identity_with_sources": Entry(DURABLE, ids=("unit.semantic_unit_id",)),

    # --- names no row and no document-derived destination ------------------
    "update_scene_fields": Entry(UNADDRESSED),
    "import_prompt_context_dependencies": Entry(UNADDRESSED),

    # --- positional, promoted by a snapshot the server compares ------------
    "update_guide": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("guide_id",),
              validator="_validate_guide_identity"),)),
    "delete_guide": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("guide_id",),
              validator="_validate_guide_identity"),)),
    "move_guide": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("guide_id",), required=("replaces_guide_id",),
              validator="_validate_guide_destination"),)),
    "create_guide": Entry(POSITIONAL, promoted_by=(
        Guard("expected", required=("replaces_guide_id",),
              validator="_validate_guide_creation_identity"),)),
    "update_prompt_section": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("prompt_id",),
              validator="_validate_prompt_identity"),)),
    "delete_prompt_section": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("prompt_id",),
              validator="_validate_prompt_identity"),)),
    "split_prompt_section": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("prompt_id",),
              validator="_validate_prompt_identity"),)),
    "swap_guides": Entry(POSITIONAL, promoted_by=(
        Guard("expected_a", identifying=("guide_id",),
              validator="_validate_guide_identity"),
        Guard("expected_b", identifying=("guide_id",),
              validator="_validate_guide_identity"),
    )),
    "swap_prompt_sections": Entry(POSITIONAL, promoted_by=(
        Guard("expected_a", identifying=("prompt_id",),
              validator="_validate_prompt_identity"),
        Guard("expected_b", identifying=("prompt_id",),
              validator="_validate_prompt_identity"),
    )),
    "remove_lane": Entry(POSITIONAL),
    "move_lane": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("from_lane_id", "to_lane_id"),
              validator="_move_media_lane"),)),
    "update_lane_config": Entry(POSITIONAL, promoted_by=(
        Guard("expected", identifying=("lane_id",), validator="_apply_lane_config"),),
        refine="lane_family"),

    # --- positional, and nothing in the request compares the row -----------
    "set_lane_count": Entry(POSITIONAL),
    "consolidate_items": Entry(POSITIONAL),
    "create_clip": Entry(POSITIONAL),
    "create_audio_track": Entry(POSITIONAL),
    "create_reference_item": Entry(POSITIONAL),
    "create_prompt_section": Entry(POSITIONAL),

    # --- a whole collection, with a compared structure ---------------------
    "replace_prompt_sections": Entry(COLLECTION, promoted_by=(
        Guard("expected", required=("sections",),
              validator="_validate_prompt_replacement_identity"),)),

    # --- one decision per member -------------------------------------------
    "bulk_delete_items": Entry(PER_ITEM),
    "create_link_group": Entry(PER_ITEM),
    "unlink_items": Entry(PER_ITEM),
}

# Per-member identity for the `items[]` operations; see the JS mirror.
PER_ITEM_IDENTITY = {
    "clip": (True, ()),
    "audio": (True, ()),
    "reference": (True, ()),
    "guide": (False, ("guide_id",)),
    "prompt": (False, ("prompt_id",)),
}


# Exactly the characters JS `String.prototype.trim` removes (WhiteSpace plus
# LineTerminator). Python's bare `str.strip()` differs in both directions -- it
# keeps U+FEFF and strips U+001C-U+001F and U+0085 -- and the two sides must
# agree on what "names no id" means.
_JS_TRIM_CHARS = ("\t\n\v\f\r         "
                  "         　﻿")


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip(_JS_TRIM_CHARS) == "")


def _read_path(source, path: str):
    value = source
    for part in str(path).split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _decision(op_type: str, addressing: str, retryable: bool, reason: str) -> dict:
    return {"type": op_type, "addressing": addressing,
            "retryable": bool(retryable), "reason": reason}


def _refine(name: str, operation: dict) -> dict | None:
    op_type = str(operation.get("type") or "")
    if name == "lane_destination":
        lane_fields = LANE_DESTINATION_FIELD.get(op_type, ())
        fields = operation.get("fields")
        named = [one for one in lane_fields if isinstance(fields, dict) and one in fields]
        if not named:
            return None
        return _decision(op_type, POSITIONAL, False,
                         f"fields names `{named[0]}`, a lane destination whose evidence "
                         "is refusal-only")
    if name == "lane_family":
        lane_type = str(operation.get("lane_type") or "")
        descriptor = descriptor_for_lane_type(lane_type)
        if descriptor is None:
            return None     # unknown lane type: the branch 400s
        # Mirrors `_apply_lane_config`, which tests `fixed_config_attr` first.
        if descriptor.fixed_config_attr:
            return _decision(op_type, DURABLE, True,
                             f"lane_type {lane_type!r} is a fixed-config lane")
        return None         # a variable family: the declared `promoted_by` decides
    raise KeyError(name)


def _guard_satisfied(operation: dict, guard: Guard) -> bool:
    bag = operation.get(guard.bag)
    if not isinstance(bag, dict):
        return False
    if any(key not in bag for key in guard.required):
        return False
    if not guard.identifying:
        return True
    return all(not _is_blank(bag.get(key)) for key in guard.identifying)


def _per_item_evidence(op_type: str, operation: dict) -> dict:
    items = operation.get("items")
    if not isinstance(items, list) or not items:
        return _decision(op_type, PER_ITEM, False, "no items to decide on")
    for item in items:
        item_type = str((item or {}).get("type") or "") if isinstance(item, dict) else ""
        identity = PER_ITEM_IDENTITY.get(item_type)
        if identity is None:
            return _decision(op_type, PER_ITEM, False,
                             f"member type {item_type!r} is not classified")
        durable, identifying = identity
        if durable:
            if _is_blank(item.get("id")):
                return _decision(op_type, PER_ITEM, False,
                                 f"a {item_type} member carries no durable id")
            continue
        expected = item.get("expected")
        if not (isinstance(expected, dict)
                and any(not _is_blank(expected.get(key)) for key in identifying)):
            return _decision(op_type, PER_ITEM, False,
                             f"a {item_type} member is resolved positionally")
    return _decision(op_type, PER_ITEM, True,
                     "every member is named by a durable id or a compared identity")


def scene_mutation_retry_evidence(operation) -> dict:
    """Whether one operation may be re-applied to a document the caller never read."""
    if not isinstance(operation, dict):
        return _decision("", "", False, "operation is not an object")
    op_type = str(operation.get("type") or "")
    entry = SCENE_MUTATION_ADDRESSING.get(op_type)
    if entry is None:
        return _decision(op_type, "", False, "operation type is not classified")

    if entry.refine:
        refined = _refine(entry.refine, operation)
        if refined is not None:
            return refined

    if entry.addressing == DURABLE:
        missing = [path for path in entry.ids if _is_blank(_read_path(operation, path))]
        if missing:
            return _decision(op_type, POSITIONAL, False, f"names no {', '.join(missing)}")
        return _decision(op_type, DURABLE, True, f"named by durable {', '.join(entry.ids)}")

    if entry.addressing == PER_ITEM:
        return _per_item_evidence(op_type, operation)

    if entry.addressing == UNADDRESSED:
        return _decision(op_type, UNADDRESSED, True,
                         "names no row and no document-derived destination")

    if not entry.promoted_by:
        return _decision(op_type, entry.addressing, False,
                         "positional, and nothing in the request names the row")
    for guard in entry.promoted_by:
        if not _guard_satisfied(operation, guard):
            return _decision(op_type, entry.addressing, False,
                             f"{guard.bag} names no identity `{guard.validator}` compares")
    return _decision(op_type, entry.addressing, True,
                     "positional, with a snapshot the server compares")


def derive_batch_addressing(operations, *, replay_declined: bool = False) -> str:
    """The `addressing=` for one batch: every operation must qualify.

    The batch is re-applied whole or not at all, so one weak operation makes the
    whole batch positional. An empty or malformed batch is positional too, so
    "nothing to decide on" never reads as permission. `replay_declined` is the
    caller's demote-only opt-out (`REPLAY_DECLINED_HEADER`): the Prompt tool's
    whole-array writes decline so a conflict is replanned rather than re-applied,
    because `_validate_prompt_replacement_identity` does not see section content.
    """
    if replay_declined:
        return "positional"
    if not isinstance(operations, list) or not operations:
        return "positional"
    if all(scene_mutation_retry_evidence(operation)["retryable"]
           for operation in operations):
        return "identity"
    return "positional"
