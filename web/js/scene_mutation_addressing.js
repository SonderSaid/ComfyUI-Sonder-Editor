// @server-mirror server/scene_mutation_addressing.py::SCENE_MUTATION_ADDRESSING
// @server-mirror server/scene_mutation_addressing.py::scene_mutation_retry_evidence
// @server-mirror server/scene_mutation_addressing.py::derive_batch_addressing
// @server-mirror server/scene_mutation_addressing.py::REQUIRED_LANE_EVIDENCE
// @server-mirror server/scene_mutation_addressing.py::REQUIRED_IDENTITY
// @server-mirror server/scene_mutation_addressing.py::missing_required_evidence
// @server-mirror server/routes.py::_set_scene_lane_count
// @server-mirror server/routes.py::_lane_id_at
// Scope and parity disposition: tests/test_mutation_authoring_contract.py::MIRRORED_MODULES
import { descriptorForLaneType } from "./lane_registry.js";

/**
 * How each scene mutation names its target, and therefore whether a
 * compare-and-swap conflict on it may be re-sent.
 *
 * `durable_rules.md`: *a mutation's re-application policy is decided by the
 * evidence in the request, and a weaker request can only get the weaker policy.*
 * Two forms of evidence qualify and one disqualifies:
 *
 *   1. **A durable id.** It means the same row in any version, so replaying the
 *      request against a document the caller never read still writes the row the
 *      caller named.
 *   2. **The value snapshot the caller read**, when the server actually compares
 *      it. A positional address plus a compared identity claim cannot silently
 *      hit the wrong row: the replay either resolves to the row the caller meant
 *      or is refused.
 *   3. **A list position, lane index, or a count read from the caller's own
 *      document**, with nothing compared. That means only what the caller's copy
 *      said, so a conflict is refused rather than replayed.
 *
 * A snapshot that constrains no *identifying* field constrains nothing, so it
 * does not buy clause 2 — `expected: { attachments }` names no row.
 *
 * **The server must be the one comparing it.** Umbrella Phase B's central
 * finding is that 23 of 38 dispatch branches ignore any `expected` a client
 * sends, so "the emission carries a guard" is not evidence of anything. Every
 * `promotedBy` entry below names the validator that reads the key, and
 * `tests/test_scene_mutation_retry_policy.py` checks each name against
 * `routes.py` and against `GUARD_CONTRACTS`, the traced record of what each
 * branch validates.
 *
 * What a lost retry costs, stated because the derivation must have a reason in
 * both directions: without retry, `postProjectJsonWithReconcile` rethrows
 * `project_version_conflict` to the gesture's `catch`, which rolls back and
 * toasts — the user's edit is discarded. The conflict is a CAS miss from *any*
 * concurrent writer, including the render worker's out-of-band job-status
 * commits. So "no retry" is the safe direction only where replaying would be
 * wrong; granting it by omission is what this table exists to stop.
 *
 * Deliberately NOT a mutation registry. The decision in
 * `architecture.md#scene-mutation-authoring` retains each policy's ownership;
 * this module declares one property of one policy. Its server twin,
 * `server/scene_mutation_addressing.py`, decides the `addressing=` the scene
 * mutation route commits under, so the server re-applies a batch after a lost
 * save race exactly when this table would let the browser re-send it.
 * `tests/test_scene_mutation_addressing_parity.py` holds the two to one table of
 * payloads; the traced evidence below stays here, where its citations are
 * checked. Change both sides together.
 */

/**
 * A caller may DECLINE a replay the addressing would grant, for a reason the
 * addressing cannot see (a whole-array payload built to be replanned rather than
 * re-applied). `_runSceneMutation` sends this header with this value whenever it
 * will not re-send the batch itself, so the server does not re-apply it either.
 * It can only demote: the server derives its own policy from the operations and
 * ignores the header for any other value. Mirrored in
 * `server/scene_mutation_addressing.py`.
 */
export const REPLAY_DECLINED_HEADER = "X-Sonder-Mutation-Replay";
export const REPLAY_DECLINED_VALUE = "declined";

/** The row a request names is the same row in any version. */
export const DURABLE = "durable";
/** The row, or the destination, is named by a position in the caller's own copy. */
export const POSITIONAL = "positional";
/** A whole collection is replaced; no row is named at all. */
export const COLLECTION = "collection";
/** The addressing lives inside `items[]`, one decision per member. */
export const PER_ITEM = "per_item";
/** No row and no document-derived destination is named. */
export const UNADDRESSED = "unaddressed";

const freeze = (value) => Object.freeze(value);

/** `a.b` path read, so an id nested in a payload object can be named. */
function readPath(source, path) {
    let value = source;
    for (const part of String(path).split(".")) {
        if (!value || typeof value !== "object") return undefined;
        value = value[part];
    }
    return value;
}

const isBlank = (value) => value === undefined || value === null
    || (typeof value === "string" && value.trim() === "");

/**
 * One `expected*` bag the server compares, and what must be in it.
 *
 * `identifying` — at least one of these, present and non-blank. A blank id is
 * the "constrains no identifying field" case and degrades.
 * `required` — these keys must be present, whatever their value. Used where an
 * empty string is itself the positive claim (`replaces_guide_id: ""` means "the
 * frame held nothing", compared against every occupant).
 */
const guard = (bag, { identifying = [], required = [], validator = "" } = {}) =>
    freeze({ bag, identifying: freeze(identifying), required: freeze(required), validator });

/**
 * A durable row id says WHAT moves. It does not say WHERE it lands.
 *
 * `update_clip`, `update_audio_track` and `update_reference_item` name their row
 * by a durable id and then write a **lane index** into it. Since write pipeline
 * Phase 4 the server compares the lane id the author saw at that index
 * (`_resolve_clip_lane_destination`, `_resolve_audio_lane_destination`,
 * `_require_lane_evidence`), so a stale index is refused rather than landing on
 * the lane that took the number. That evidence is **refusal-only**: a replay
 * against a document the client never read would compare the author's lane id
 * against whatever lane holds the index there, and the honest outcome of a lost
 * save race is still a refusal, not a re-application. A role names a lane too:
 * `update_clip` with `fields.role` moves the clip into the other lane family at
 * the same index.
 *
 * Reachable on the commonest gesture in the editor — the drag commit sends
 * `track_index` on every clip it touches, whether or not the lane changed. A
 * mute toggle or a trim that names no lane keeps its retry.
 * Expiry: never delete this to promote lane moves; the lane evidence is
 * refusal-only (write pipeline Phase 4).
 */
const LANE_DESTINATION_FIELD = freeze({
    update_clip: freeze(["track_index", "role"]),
    update_audio_track: freeze(["lane_index"]),
    update_reference_item: freeze(["lane_index"]),
});

function laneDestinationRefine(operation) {
    const lanes = LANE_DESTINATION_FIELD[String(operation?.type || "")] || [];
    const fields = operation?.fields;
    if (!fields || typeof fields !== "object") return null;
    const named = lanes.filter((field) => Object.hasOwn(fields, field));
    if (!named.length) return null;
    return {
        addressing: POSITIONAL,
        retryable: false,
        reason: `fields names \`${named[0]}\`, a lane destination whose evidence is `
            + "refusal-only; a replay would compare it against a document the caller "
            + "never read",
    };
}

/**
 * Per dispatcher operation type: how it is addressed, what promotes a positional
 * address to a replayable one, and one traced line of evidence naming the code.
 *
 * `refine(operation)` exists only where the class genuinely depends on the
 * payload. Two operations need it and both are recorded below; everything else
 * is data so that it can be read without executing it.
 */
export const SCENE_MUTATION_ADDRESSING = freeze({

    // --- named by a durable id ------------------------------------------------
    update_clip: freeze({ addressing: DURABLE, ids: freeze(["clip_id"]),
        evidence: "`_apply_update_clip` and `_apply_linked_bounds_update` both "
            + "resolve the durable `clip_id`. The id is the whole of the evidence, "
            + "and under the rule it is enough: the row is the same row in any "
            + "version. **Residual, stated rather than implied:** neither path "
            + "reads `expected`, so the client-computed timeline geometry in "
            + "`fields` is re-applied to a document the caller never read, which "
            + "widens the staleness window behind the tracked entry about items "
            + "sitting past the end of their own media. Retry did not create that "
            + "window and removing retry would not close it -- the guard retrofit "
            + "is server-side first, and it is owned by a successor plan.",
        refine: laneDestinationRefine }),
    delete_clip: freeze({ addressing: DURABLE, ids: freeze(["clip_id"]),
        evidence: "`_delete_clip` / `_apply_delete_link_refs` by durable `clip_id`." }),
    replace_clip_source: freeze({ addressing: DURABLE, ids: freeze(["clip_id", "asset_id"]),
        evidence: "`_apply_replace_clip_source` resolves a durable clip and a "
            + "durable asset. Its `expected_type` parameter names an ASSET TYPE "
            + "and is not a row guard — the decoy a widened pattern certified twice." }),
    split_clip: freeze({ addressing: DURABLE, ids: freeze(["clip_id"]),
        evidence: "`_apply_split_linked` takes a durable `clip_id` and a frame. "
            + "The frame is a coordinate, not an address. The dispatch branch "
            + "additionally requires and compares an `expected` through "
            + "`_validate_clip_identity`, which is what makes the replay honest: "
            + "if the concurrent write that caused the conflict moved the clip's "
            + "bounds or lane, the replay refuses instead of cutting a different "
            + "shape at the same frame. `changed` reporting for this branch is "
            + "still owned by umbrella Phase C stage 2." }),
    update_audio_track: freeze({ addressing: DURABLE, ids: freeze(["track_id"]),
        evidence: "`_apply_update_audio_track` / `_apply_linked_bounds_update` by "
            + "durable `track_id`; `fields.lane_index` degrades it, see "
            + "`LANE_DESTINATION_FIELD`.",
        refine: laneDestinationRefine }),
    delete_audio_track: freeze({ addressing: DURABLE, ids: freeze(["track_id"]),
        evidence: "`_delete_audio_track` / `_apply_delete_link_refs` by durable `track_id`." }),
    replace_audio_source: freeze({ addressing: DURABLE, ids: freeze(["track_id", "asset_id"]),
        evidence: "`_apply_replace_audio_source`; the same `expected_type` decoy "
            + "as `replace_clip_source`." }),
    split_audio_track: freeze({ addressing: DURABLE, ids: freeze(["track_id"]),
        evidence: "`_apply_split_linked` by durable `track_id`, with the same "
            + "dispatch-branch `_validate_audio_identity` guard as `split_clip`." }),
    update_reference_item: freeze({ addressing: DURABLE, ids: freeze(["reference_item_id"]),
        evidence: "`_apply_update_reference_item` calls `_find_reference_item` on "
            + "the durable id; `_reference_item_expected` then compares the written "
            + "fields, which narrows the write but is not what addresses it. "
            + "`fields.lane_index` degrades it: that comparison reads the item's "
            + "current lane NUMBER, which is unchanged when it is the lane layout "
            + "that moved.",
        refine: laneDestinationRefine }),
    delete_reference_item: freeze({ addressing: DURABLE, ids: freeze(["reference_item_id"]),
        evidence: "`_apply_delete_reference_item` by durable id, with the whole "
            + "stored record required and compared." }),
    split_reference_item: freeze({ addressing: DURABLE, ids: freeze(["reference_item_id"]),
        evidence: "`_apply_split_reference_item` by durable id." }),
    delete_link_group: freeze({ addressing: DURABLE, ids: freeze(["group_id"]),
        evidence: "The only branch that calls no handler: "
            + "`_apply_scene_mutation_operation` filters `scene.linked_item_groups` "
            + "by the durable `group_id` inline." }),
    delete_prompt_semantic_unit_if_unreferenced: freeze({
        addressing: DURABLE, ids: freeze(["semantic_unit_id"]),
        evidence: "`_apply_delete_prompt_semantic_unit_if_unreferenced` resolves "
            + "the durable project-level id and compares the whole dict." }),
    create_prompt_semantic_unit: freeze({
        addressing: DURABLE, ids: freeze(["unit.semantic_unit_id"]),
        evidence: "A create, but the browser owns a client-stable id and "
            + "`_apply_create_prompt_semantic_unit` refuses it outright when it is "
            + "missing. The locked mutation owns the collision check and the final "
            + "handle, so a replay mints the same identity or is refused." }),
    create_prompt_identity_with_sources: freeze({
        addressing: DURABLE, ids: freeze(["unit.semantic_unit_id"]),
        evidence: "The same client-stable id contract as `create_prompt_semantic_unit`: "
            + "`_apply_create_prompt_identity_with_sources` refuses a missing id, and "
            + "a replay is the same request only when every authored field, sources "
            + "included, matches the stored identity." }),

    // --- names no row and no document-derived destination ---------------------
    update_scene_fields: freeze({
        addressing: UNADDRESSED,
        evidence: "The scene is named by the durable `scene_id` in the route path, "
            + "and `_apply_scene_fields` writes whole values into the keys `fields` "
            + "carries. `_merge_prompt_edit_fields` additionally refuses a "
            + "`prompt_edit` document on a content-hash mismatch, and "
            + "`_validate_global_prompt_expectations` compares the four "
            + "`_DIRECT_GLOBAL_PROMPT_FIELDS`, so the guarded fields re-validate on "
            + "a replay rather than overwriting. A lane count is not a scene field: "
            + "the dispatch branch refuses one (`evidence_required`), and lanes change "
            + "through `set_lane_count` with its prior count." }),
    import_prompt_context_dependencies: freeze({
        addressing: UNADDRESSED,
        evidence: "`_apply_prompt_context_dependencies` extends project-level lists "
            + "keyed by exact `profile_id`/`semantic_unit_id`, refusing a dependency "
            + "with no exact id and refusing an id collision with a different "
            + "definition rather than choosing a side. No scene row is addressed." }),

    // --- positional, promoted by a snapshot the server compares ----------------
    update_guide: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["guide_id"], validator: "_validate_guide_identity" })]),
        evidence: "Addressed by `frame_index`, and a frame can hold a different "
            + "guide in a later version — `_apply_create_guide` replaces at a frame. "
            + "`_validate_guide_identity` compares `guide_id` when the caller sends "
            + "it, on both the `apply_linked` path and `_apply_update_guide`, which "
            + "is what makes the positional address safe to re-resolve." }),
    delete_guide: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["guide_id"], validator: "_validate_guide_identity" })]),
        evidence: "`frame_index`, with `_validate_guide_identity` on both paths." }),
    move_guide: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["guide_id"], required: ["replaces_guide_id"],
            validator: "_validate_guide_destination" })]),
        evidence: "Two frames, two claims. `_validate_guide_identity` checks the "
            + "source guide and `_validate_guide_destination` checks what is about "
            + "to be replaced at the destination, requiring `replaces_guide_id` "
            + "outright. Both re-run on a replay." }),
    create_guide: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            required: ["replaces_guide_id"], validator: "_validate_guide_creation_identity" })]),
        evidence: "The destination frame is not an empty slot: `_apply_create_guide` "
            + "REPLACES every guide already there. `_validate_guide_creation_identity` "
            + "requires `replaces_guide_id` and compares it against every occupant, "
            + "and an empty string is the positive claim that the frame held nothing. "
            + "That is an identity claim about what is destroyed, so the replay is "
            + "verified rather than blind." }),
    update_prompt_section: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["prompt_id"], validator: "_validate_prompt_identity" })]),
        evidence: "Addressed by list `index`, which `_find_prompt_section` resolves "
            + "positionally and which re-sorts after every write. "
            + "`_validate_prompt_identity` compares `prompt_id` when sent — on the "
            + "`apply_linked` path, in `_apply_update_prompt_section`, and in the "
            + "`_apply_scene_mutations_sync` batch pre-pass." }),
    delete_prompt_section: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["prompt_id"], validator: "_validate_prompt_identity" })]),
        evidence: "List `index`, with `_validate_prompt_identity` on both paths." }),
    split_prompt_section: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["prompt_id"], validator: "_validate_prompt_identity" })]),
        evidence: "List `index`, validated in the branch before `_apply_split_linked`." }),
    swap_guides: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([
            guard("expected_a", { identifying: ["guide_id"], validator: "_validate_guide_identity" }),
            guard("expected_b", { identifying: ["guide_id"], validator: "_validate_guide_identity" }),
        ]),
        evidence: "Two frame indices; `_apply_swap_guides` validates BOTH identities. "
            + "Replaying without either claim could exchange the wrong pair." }),
    swap_prompt_sections: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([
            guard("expected_a", { identifying: ["prompt_id"], validator: "_validate_prompt_identity" }),
            guard("expected_b", { identifying: ["prompt_id"], validator: "_validate_prompt_identity" }),
        ]),
        evidence: "Two list indices, and `_apply_swap_prompt_sections` calls "
            + "`_validate_prompt_identity` twice. BOTH claims are required: a swap "
            + "that re-resolved one row and guessed the other would exchange the "
            + "wrong pair." }),
    remove_lane: freeze({ addressing: POSITIONAL,
        evidence: "Guarded, and deliberately NOT promoted by that guard. "
            + "`_validate_lane_removal_identity` requires `expected` and compares "
            + "the lane's normalized `config` plus a `lane_count` FLOOR, plus the "
            + "lane's `lane_id`, mandatory since write pipeline Phase 4. "
            + "`_remove_media_lane` also compares `expected.item_ids` for "
            + "`delete_items` (the set the user confirmed) and `expected_lanes."
            + "target_lane` for `move_items`. With the id a replay would be refused "
            + "rather than wrong, so nothing is gained by one: the index is never "
            + "re-resolved." }),
    move_lane: freeze({ addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["from_lane_id", "to_lane_id"],
            validator: "_move_media_lane" })]),
        evidence: "`from_index`/`to_index` are positional, and `_move_media_lane` "
            + "REQUIRES `expected`, refuses a family with no `recipe_attr` outright, "
            + "and refuses a blank stored id — so the swap is spelled in durable lane "
            + "ids on the only movable family." }),
    update_lane_config: freeze({
        addressing: POSITIONAL,
        promotedBy: freeze([guard("expected", {
            identifying: ["lane_id"], validator: "_apply_lane_config" })]),
        evidence: "`_apply_lane_config` compares `expected.lane_id` with the id of the "
            + "lane AT `lane_index` for every variable family (a Reference lane's is "
            + "its recipe's, a media lane's its config's) and writes nothing on a "
            + "mismatch, so a replay that names its lane lands on it or is refused. A "
            + "fixed-config lane type never reads `lane_index` at all — it is "
            + "addressed by `lane_type`. For a variable family `expected.lane_id` is "
            + "mandatory since write pipeline Phase 4 (`REQUIRED_IDENTITY`); a blank "
            + "one is refused 400 before the branch runs.",
        refine(operation) {
            const laneType = String(operation?.lane_type || "");
            const descriptor = descriptorForLaneType(laneType);
            if (!descriptor) return null;   // unknown lane type: the branch 400s
            // Branch order mirrors `_apply_lane_config`, which tests
            // `fixed_config_attr` FIRST and without consulting `variable`. No
            // descriptor carries both today and `test_lane_registry_parity.py`
            // protects both fields, but mirroring the order rather than the
            // current data means a family that gained both could not read
            // differently on the two sides.
            if (descriptor.fixedConfigField) {
                return { addressing: DURABLE, retryable: true,
                    reason: `lane_type "${laneType}" is a fixed-config lane; `
                        + "`_apply_lane_config` writes "
                        + `\`${descriptor.fixedConfigField}\` and never reads \`lane_index\`` };
            }
            return null;    // a variable family: the declared `promotedBy` decides
        },
    }),

    // --- positional, and nothing in the request compares the row ---------------
    set_lane_count: freeze({ addressing: POSITIONAL,
        evidence: "An ABSOLUTE count the client computed from its own lane count "
            + "(`count: nextCount`, `count: laneIndex + 1`). The dispatch branch "
            + "(`_apply_scene_mutation_operation`) compares `expected.lane_count` with "
            + "`_scene_lane_count` for equality "
            + "and refuses otherwise, so a stale count no longer pops another "
            + "writer's lane — but the comparison is refusal-only: a replay against a "
            + "grown document would be refused, never re-applied. `lane_ids` names "
            + "the lanes being ADDED, never the ones the caller believes exist." }),
    consolidate_items: freeze({ addressing: POSITIONAL,
        evidence: "`item_ids` are durable, but `target_lane` is a lane index, compared "
            + "with `expected_lanes.target_lane` in `_consolidate_media_items` (refusal-"
            + "only), and the branch removes the lanes it vacates. The lane removal it "
            + "performs internally passes `LANE_INDEX_FROM_SERVER_STATE` precisely "
            + "because it is derived from state the server already holds, which a "
            + "re-sent request is not." }),
    create_clip: freeze({ addressing: POSITIONAL,
        evidence: "`fields.track_index` is a lane position. `_apply_create_clip` "
            + "compares `expected_lanes.track_index` (and `audio_lane_index` for a dual "
            + "drop) where it resolves the lane, which refuses a stale index; it can "
            + "invoke media extraction, so it is never re-applied either way." }),
    create_audio_track: freeze({ addressing: POSITIONAL,
        evidence: "`fields.lane_index`, compared with `expected_lanes.lane_index` in "
            + "`_apply_create_audio_track`; it can extract media, so never re-applied." }),
    create_reference_item: freeze({ addressing: POSITIONAL,
        evidence: "`fields.lane_index` is a lane position, compared with "
            + "`expected_lanes.lane_index` in `_apply_create_reference_item` before "
            + "`_validate_reference_creation_identity` compares `next_start_frame` — "
            + "a measurement of the neighbour the caller sized itself against, on the "
            + "lane it named. Both are refusal-only." }),
    create_prompt_section: freeze({ addressing: POSITIONAL,
        evidence: "`fields.start_frame`/`end_frame` name a destination span and "
            + "`_apply_create_prompt_section` compares nothing about a prior row. "
            + "`_require_no_prompt_overlap` is a consistency check against the other "
            + "sections, not an identity claim — the same argument was made for "
            + "`create_reference_item`'s `_require_no_reference_overlap` and an audit "
            + "disproved it with a counterexample, so it is not accepted here either." }),

    // --- a whole collection, with a compared structure --------------------------
    replace_prompt_sections: freeze({ addressing: COLLECTION,
        promotedBy: freeze([guard("expected", {
            required: ["sections"], validator: "_validate_prompt_replacement_identity" })]),
        evidence: "`_apply_replace_prompt_sections` assigns `scene.prompt_sections` "
            + "outright, so nothing is addressed. `_validate_prompt_replacement_identity` "
            + "REQUIRES `expected.sections` and compares the ordered "
            + "`_prompt_section_structure` — prompt ids with their bounds — which "
            + "catches an insert, a delete, a reorder or a retime. Known residual, "
            + "stated in the validator: a concurrent edit to a section's CONTENT that "
            + "leaves its id and bounds alone is not covered, and a replay widens the "
            + "window on that. Its only live emitter opts out of retry explicitly for "
            + "a separate lifecycle reason." }),

    // --- one decision per member ------------------------------------------------
    bulk_delete_items: freeze({ addressing: PER_ITEM,
        evidence: "Each member resolves through `_item_ref_from_selection`, which "
            + "validates that member's own `expected` at the point it resolves the "
            + "row. `clip` and `audio` members carry a durable id; `guide` and "
            + "`prompt` members are resolved positionally by frame or list index, so "
            + "they need their own identity claim." }),
    create_link_group: freeze({ addressing: PER_ITEM,
        evidence: "`_add_link_group` resolves every member through "
            + "`_item_ref_from_selection`." }),
    unlink_items: freeze({ addressing: PER_ITEM,
        evidence: "`_item_ref_from_selection` per member; `_unlink_refs` then acts "
            + "on what it returned." }),
});

/**
 * Per-member identity for the `items[]` operations.
 *
 * `_mutationItemFromSelection` sets a guide member's `id` to its FRAME INDEX and
 * a prompt member's to its LIST INDEX, and `_item_ref_from_selection` resolves
 * both positionally, so neither is treated as durable here whatever the id looks
 * like. Demotion is the safe direction: the worst it costs is a refusal.
 *
 * `reference` is `_apply_bulk_delete_items`' **fifth** member type and the
 * strongest of them: `_find_reference_item` resolves a durable id and
 * `_reference_item_expected(item, expected, set(item.to_dict()))` requires and
 * compares the whole stored record. It satisfies both qualifying clauses of the
 * rule at once. Leaving it out is not a conservative default — because one weak
 * member denies the batch, it stripped retry from every selection that happened
 * to contain a Reference item, including a plain clip-plus-reference delete.
 * `_item_ref_from_selection`'s `LINK_ITEM_TYPES` has no `reference`, so a
 * `create_link_group` or `unlink_items` naming one is refused 400 before any
 * write and never reaches a conflict at all.
 */
const PER_ITEM_IDENTITY = freeze({
    clip: freeze({ durable: true, identifying: freeze([]) }),
    audio: freeze({ durable: true, identifying: freeze([]) }),
    reference: freeze({ durable: true, identifying: freeze([]) }),
    guide: freeze({ durable: false, identifying: freeze(["guide_id"]) }),
    prompt: freeze({ durable: false, identifying: freeze(["prompt_id"]) }),
});

function guardSatisfied(operation, requirement) {
    const bag = operation?.[requirement.bag];
    if (!bag || typeof bag !== "object") return false;
    for (const key of requirement.required) {
        if (!(key in bag)) return false;
    }
    if (!requirement.identifying.length) return true;
    return requirement.identifying.every((key) => !isBlank(bag[key]));
}

function perItemEvidence(operation) {
    const items = Array.isArray(operation?.items) ? operation.items : null;
    // An empty or malformed `items` is not a positive claim about anything.
    if (!items || !items.length) {
        return { addressing: PER_ITEM, retryable: false,
            reason: "no items to decide on" };
    }
    for (const item of items) {
        // Own properties only: `constructor` or `__proto__` would otherwise
        // resolve an inherited Object.prototype member and throw below.
        const memberType = String(item?.type || "");
        const identity = Object.hasOwn(PER_ITEM_IDENTITY, memberType)
            ? PER_ITEM_IDENTITY[memberType] : null;
        if (!identity) {
            return { addressing: PER_ITEM, retryable: false,
                reason: `member type "${String(item?.type || "")}" is not classified` };
        }
        if (identity.durable) {
            if (isBlank(item?.id)) {
                return { addressing: PER_ITEM, retryable: false,
                    reason: `a ${item.type} member carries no durable id` };
            }
            continue;
        }
        const expected = item?.expected;
        const named = expected && typeof expected === "object"
            && identity.identifying.some((key) => !isBlank(expected[key]));
        if (!named) {
            return { addressing: PER_ITEM, retryable: false,
                reason: `a ${item.type} member is resolved positionally and names no `
                    + identity.identifying.join("/") };
        }
    }
    return { addressing: PER_ITEM, retryable: true,
        reason: "every member is named by a durable id or by an identity "
            + "`_item_ref_from_selection` compares where it resolves the row" };
}

/**
 * Whether one operation may be re-sent against a document the caller never read.
 *
 * Returns `{ type, addressing, retryable, reason }`. `reason` is for the retry
 * diagnostic and for the tests that pin these decisions — it is never shown to
 * the user, whose refusal message comes from the server.
 */
export function sceneMutationRetryEvidence(operation) {
    const type = String(operation?.type || "");
    const entry = Object.hasOwn(SCENE_MUTATION_ADDRESSING, type)
        ? SCENE_MUTATION_ADDRESSING[type] : null;
    if (!entry) {
        return { type, addressing: "", retryable: false,
            reason: "operation type is not classified" };
    }

    const refined = typeof entry.refine === "function" ? entry.refine(operation) : null;
    if (refined) return { type, ...refined };

    if (entry.addressing === DURABLE) {
        const missing = entry.ids.filter((path) => isBlank(readPath(operation, path)));
        if (missing.length) {
            return { type, addressing: POSITIONAL, retryable: false,
                reason: `names no ${missing.join(", ")}` };
        }
        return { type, addressing: DURABLE, retryable: true,
            reason: `named by durable ${entry.ids.join(", ")}` };
    }

    if (entry.addressing === PER_ITEM) return { type, ...perItemEvidence(operation) };

    if (entry.addressing === UNADDRESSED) {
        return { type, addressing: UNADDRESSED, retryable: true,
            reason: "names no row and no document-derived destination" };
    }

    const requirements = entry.promotedBy || [];
    if (!requirements.length) {
        return { type, addressing: entry.addressing, retryable: false,
            reason: "positional, and nothing in the request names the row" };
    }
    const unmet = requirements.find((requirement) => !guardSatisfied(operation, requirement));
    if (unmet) {
        return { type, addressing: entry.addressing, retryable: false,
            reason: `${unmet.bag} names no identity \`${unmet.validator}\` can compare` };
    }
    return { type, addressing: entry.addressing, retryable: true,
        reason: "positional, with a snapshot the server compares where it resolves "
            + `the row (${requirements.map((one) => one.validator).join(", ")})` };
}

// --- Evidence an operation must carry (write pipeline Phase 4) ----------------
//
// A lane, guide or prompt section named by POSITION must also name the durable id
// of what its author saw there, read from the same scene as the index. The server
// compares it where it resolves the index (`_require_lane_evidence`, the guide and
// prompt validators): missing -> 400 `evidence_required` (an editor page older than
// the server), different -> 409 `identity_mismatch`. **Refusal-only**: none of it
// promotes an operation to replayable. Mirrors `REQUIRED_LANE_EVIDENCE` and
// `REQUIRED_IDENTITY` in `server/scene_mutation_addressing.py`;
// `tests/test_scene_mutation_addressing_parity.py` holds both to one battery.

/** One lane index an operation names: `expected_lanes[key]` must name that lane.
 *  `when`: "always" (the resolver reads it, defaulting to 0), "named" (only when
 *  `fields` names the key, or `role` for `update_clip`), "dual_drop" or "move_items".
 *  `source`: where the index is read, "fields" or "op". */
const laneRule = (key, when = "always", source = "fields") => freeze({ key, when, source });

export const REQUIRED_LANE_EVIDENCE = freeze({
    create_clip: freeze([laneRule("track_index"), laneRule("audio_lane_index", "dual_drop")]),
    create_audio_track: freeze([laneRule("lane_index")]),
    create_reference_item: freeze([laneRule("lane_index")]),
    update_clip: freeze([laneRule("track_index", "named")]),
    update_audio_track: freeze([laneRule("lane_index", "named")]),
    update_reference_item: freeze([laneRule("lane_index", "named")]),
    consolidate_items: freeze([laneRule("target_lane", "always", "op")]),
    remove_lane: freeze([laneRule("target_lane", "move_items", "op")]),
});

/** One `expected*` key an operation must carry. `kind`: "id" (a non-blank string),
 *  "count" (an integer) or "ids" (a list of strings); `member` names the `items[]`
 *  member type it applies to; `when`: "always", "delete_items" or "variable". */
const identityRule = (bag, key, { kind = "id", member = "", when = "always" } = {}) =>
    freeze({ bag, key, kind, member, when });
const GUIDE_ID = identityRule("expected", "guide_id");
const PROMPT_ID = identityRule("expected", "prompt_id");
const MEMBER_IDS = freeze([
    identityRule("items[].expected", "guide_id", { member: "guide" }),
    identityRule("items[].expected", "prompt_id", { member: "prompt" }),
]);

export const REQUIRED_IDENTITY = freeze({
    update_guide: freeze([GUIDE_ID]),
    delete_guide: freeze([GUIDE_ID]),
    move_guide: freeze([GUIDE_ID]),
    swap_guides: freeze([identityRule("expected_a", "guide_id"), identityRule("expected_b", "guide_id")]),
    update_prompt_section: freeze([PROMPT_ID]),
    delete_prompt_section: freeze([PROMPT_ID]),
    split_prompt_section: freeze([PROMPT_ID]),
    swap_prompt_sections: freeze([identityRule("expected_a", "prompt_id"),
        identityRule("expected_b", "prompt_id")]),
    bulk_delete_items: MEMBER_IDS,
    create_link_group: MEMBER_IDS,
    unlink_items: MEMBER_IDS,
    remove_lane: freeze([identityRule("expected", "lane_id"),
        identityRule("expected", "item_ids", { kind: "ids", when: "delete_items" })]),
    update_lane_config: freeze([identityRule("expected", "lane_id", { when: "variable" })]),
    set_lane_count: freeze([identityRule("expected", "lane_count", { kind: "count" })]),
});

const isPlainObject = (value) => !!value && typeof value === "object" && !Array.isArray(value);

function laneRuleApplies(rule, operation) {
    const fields = isPlainObject(operation?.fields) ? operation.fields : {};
    if (rule.when === "always") return true;
    if (rule.when === "named") {
        const named = [rule.key, ...(operation?.type === "update_clip" ? ["role"] : [])];
        return named.some((key) => Object.hasOwn(fields, key));
    }
    if (rule.when === "dual_drop") return !!fields.dual_drop;
    if (rule.when === "move_items") return String(operation?.item_policy || "require_empty") === "move_items";
    throw new Error(`unknown lane rule ${rule.when}`);
}

/** The `expected_lanes` keys this operation must name, in table order. */
export function requiredLaneEvidence(operation) {
    if (!isPlainObject(operation)) return [];
    const type = String(operation.type || "");
    const rules = Object.hasOwn(REQUIRED_LANE_EVIDENCE, type) ? REQUIRED_LANE_EVIDENCE[type] : [];
    return rules.filter((rule) => laneRuleApplies(rule, operation)).map((rule) => rule.key);
}

function evidencePresent(value, kind) {
    if (kind === "id") return typeof value === "string" && !isBlank(value);
    if (kind === "count") return Number.isInteger(value);
    if (kind === "ids") return Array.isArray(value) && value.every((one) => typeof one === "string");
    throw new Error(`unknown evidence kind ${kind}`);
}

function identityRuleApplies(rule, operation) {
    if (rule.when === "always") return true;
    if (rule.when === "delete_items") return String(operation?.item_policy || "require_empty") === "delete_items";
    if (rule.when === "variable") {
        const descriptor = descriptorForLaneType(String(operation?.lane_type || ""));
        return !!descriptor && !descriptor.fixedConfigField && descriptor.variable === true;
    }
    throw new Error(`unknown identity rule ${rule.when}`);
}

/** What this operation must carry and does not, as `bag.key` paths. Empty means the
 *  operation carries every piece of evidence the server requires. The posters refuse
 *  to send an operation this answers non-empty for. */
export function missingRequiredEvidence(operation) {
    if (!isPlainObject(operation)) return [];
    const missing = [];
    const lanes = operation.expected_lanes;
    for (const key of requiredLaneEvidence(operation)) {
        if (!(isPlainObject(lanes) && evidencePresent(lanes[key], "id"))) missing.push(`expected_lanes.${key}`);
    }
    const type = String(operation.type || "");
    const rules = Object.hasOwn(REQUIRED_IDENTITY, type) ? REQUIRED_IDENTITY[type] : [];
    for (const rule of rules) {
        if (!identityRuleApplies(rule, operation)) continue;
        if (rule.member) {
            const items = Array.isArray(operation.items) ? operation.items : [];
            const bad = items.some((item) => isPlainObject(item) && String(item.type || "") === rule.member
                && !(isPlainObject(item.expected) && evidencePresent(item.expected[rule.key], rule.kind)));
            if (bad) missing.push(`${rule.bag}.${rule.key}`);
            continue;
        }
        const bag = operation[rule.bag];
        if (!(isPlainObject(bag) && evidencePresent(bag[rule.key], rule.kind))) missing.push(`${rule.bag}.${rule.key}`);
    }
    return missing;
}

// --- The builder: lane evidence read from the scene the index came from ---------

const LANE_FAMILIES = freeze(["video", "audio", "motion_driver", "reference"]);
const laneCount = (scene, descriptor) => Math.max(1, parseInt(scene?.[descriptor.countField], 10) || 1);

/** Per family: the lane ids the stored owners hold (configs; recipes for Reference),
 *  and the count. Configs kept past the count stay in the list, as the server keeps
 *  them until a count change reaches them. */
function laneIdModel(scene) {
    const model = {};
    for (const family of LANE_FAMILIES) {
        const descriptor = descriptorForLaneType(family);
        const owners = Array.isArray(scene?.[descriptor.recipeAttr || descriptor.configsField])
            ? scene[descriptor.recipeAttr || descriptor.configsField] : [];
        const count = laneCount(scene, descriptor);
        let ids = owners.map((owner) => String(owner?.lane_id || "").trim());
        if (descriptor.recipeAttr) ids = ids.slice(0, count);
        model[family] = { count, ids };
    }
    return model;
}

function laneIdAt(model, family, index) {
    const lanes = model[family];
    const at = Number.parseInt(index, 10);
    if (!lanes || !Number.isInteger(at) || at < 0 || at >= lanes.count || at >= lanes.ids.length) return "";
    return lanes.ids[at];
}

/** `set_lane_count`, as `_set_scene_lane_count` changes the ids: owners past the new
 *  count go, missing slots take the offered ids in order (blank when none). */
function applyCountToModel(model, family, count, offered) {
    const lanes = model[family];
    if (!lanes) return;
    const next = Math.max(1, parseInt(count, 10) || 1);
    const ids = lanes.ids.slice(0, Math.max(next, 0));
    const queue = Array.isArray(offered) ? offered.slice() : [];
    while (ids.length < next) ids.push(String(queue.shift() || ""));
    lanes.ids = ids;
    lanes.count = next;
}

const clipRole = (scene, clipId) => (scene?.clips || []).find((clip) => clip?.clip_id === clipId) || null;

/**
 * `operations` with the lane evidence each must carry, read from `scene`, the same
 * scene object the indices were read from. The one owner of `expected_lanes` and of
 * `set_lane_count`'s `expected.lane_count`.
 *
 * Walks the batch in order over a lane-id model of `scene` that mirrors
 * `_set_scene_lane_count` (owners past the count reused with their ids, offered ids
 * only for missing slots, popped on a shrink) and `remove_lane` (splice), so an
 * operation behind a lane an earlier one adds names that lane's offered id. Batches
 * never put a lane-shifting operation (a compaction-capable delete, a consolidation
 * that removes vacated lanes, `move_lane`) before an evidence-carrying one
 * (`tests/test_scene_mutation_registration.py`), so the model need not simulate them.
 *
 * Returns `null` when a lane the batch names has no id yet (one this editor painted
 * whose write has not come back): the gesture refuses locally and paints nothing.
 */
export function withLaneEvidence(operations, scene) {
    const list = Array.isArray(operations) ? operations : [];
    const model = laneIdModel(scene);
    const out = [];
    for (const raw of list) {
        const op = structuredClone(raw);
        out.push(op);
        if (!isPlainObject(op)) continue;
        const type = String(op.type || "");
        const fields = isPlainObject(op.fields) ? op.fields : {};
        const lanes = {};
        const name = (key, family, index) => { lanes[key] = laneIdAt(model, family, index); };
        if (type === "set_lane_count") {
            const family = String(op.lane_type || "");
            if (model[family]) {
                op.expected = { ...(isPlainObject(op.expected) ? op.expected : {}), lane_count: model[family].count };
                applyCountToModel(model, family, op.count, op.lane_ids);
            }
            continue;
        }
        if (type === "remove_lane") {
            const family = String(op.lane_type || "");
            if (String(op.item_policy || "") === "move_items") name("target_lane", family, op.target_lane);
            const index = Number.parseInt(op.lane_index, 10);
            if (model[family] && Number.isInteger(index) && index >= 0 && index < model[family].ids.length) {
                model[family].ids.splice(index, 1);
                model[family].count = Math.max(1, model[family].count - 1);
            }
        } else if (type === "move_lane") {
            const family = model[String(op.lane_type || "")];
            const [a, b] = [Number.parseInt(op.from_index, 10), Number.parseInt(op.to_index, 10)];
            if (family && family.ids[a] !== undefined && family.ids[b] !== undefined) {
                [family.ids[a], family.ids[b]] = [family.ids[b], family.ids[a]];
            }
        } else if (type === "create_clip") {
            name("track_index", fields.role === "motion_driver" ? "motion_driver" : "video", fields.track_index ?? 0);
            if (fields.dual_drop) name("audio_lane_index", "audio", fields.audio_lane_index ?? 0);
        } else if (type === "create_audio_track") {
            name("lane_index", "audio", fields.lane_index ?? 0);
        } else if (type === "create_reference_item") {
            name("lane_index", "reference", fields.lane_index ?? 0);
        } else if (type === "update_clip" && (Object.hasOwn(fields, "track_index") || Object.hasOwn(fields, "role"))) {
            const clip = clipRole(scene, op.clip_id);
            const role = Object.hasOwn(fields, "role") ? fields.role : (clip?.role || "render");
            name("track_index", role === "motion_driver" ? "motion_driver" : "video",
                Object.hasOwn(fields, "track_index") ? fields.track_index : (clip?.track_index || 0));
        } else if (type === "update_audio_track" && Object.hasOwn(fields, "lane_index")) {
            name("lane_index", "audio", fields.lane_index);
        } else if (type === "update_reference_item" && Object.hasOwn(fields, "lane_index")) {
            name("lane_index", "reference", fields.lane_index);
        } else if (type === "consolidate_items") {
            name("target_lane", String(op.lane_type || ""), op.target_lane);
        }
        const keys = Object.keys(lanes);
        if (!keys.length) continue;
        if (keys.some((key) => !lanes[key])) return null;
        op.expected_lanes = lanes;
    }
    return out;
}

/**
 * The batch's retry policy: every operation must qualify.
 *
 * One weak operation makes the whole request weak, because the request is
 * re-sent whole — there is no way to replay part of it. An empty batch never
 * reaches the network; it is classified as not retryable so that "nothing to
 * decide on" can never read as permission.
 */
export function deriveRetryOnConflict(operations) {
    const list = Array.isArray(operations) ? operations : [];
    if (!list.length) return false;
    return list.every((operation) => sceneMutationRetryEvidence(operation).retryable);
}

// Deliberately no warn-once for a denied retry, though the shape is available
// (`_warnHistoryOptimisticSkip`). A denial fires on every non-qualifying gesture
// whether or not a conflict ever happens, so the line would usually say "could
// not retry" about a write that had nothing to retry -- noise on one of the
// commonest gestures in the editor, against a manual row that asks whether
// ordinary authoring stays quiet. `sceneMutationRetryEvidence(...).reason` is
// there for a debugging session that wants it.
