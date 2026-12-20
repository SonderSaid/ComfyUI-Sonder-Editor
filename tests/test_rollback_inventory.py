"""Rollback inventory (Rollback Phase 1, Enforcement).

Every call of a project-write helper in ``web/js`` (`_web_helper_sites.WRITE_HELPERS`)
says how a failure of that write settles what the editor shows:

* ``chain`` -- acknowledged-value chains: the row goes back to what the server last
  accepted (`_settleRowFieldChains`, `_settleFieldWriteChains`, the Reference recipe
  chain, the gallery's `acked` baseline, the Library's per-mutation overlays);
* ``pre_image_on_refusal`` -- a pre-image taken before the paint, put back only on a
  definite refusal and only while the paint is current (`_settleOptimisticLanePaint`,
  Writing Apply, a Reference delete's hold);
* ``refetch_with_heal_retry`` -- the gated scenes read the queue arms
  (`refreshScenes`), or the site's own read with `_armSceneHealRetry`, which retries
  a read the network refused;
* ``none: <reason>`` -- nothing is painted before the answer, or the site is the
  helper itself, history, or background work.

A site may carry more than one (``"chain, pre_image_on_refusal"``). An unlisted site or
a stale entry fails, so a new paint-first writer has to decide. Two lexical checks
back the classification up:

* **Restore flag.** In a method none of whose sites is ``chain`` or
  ``pre_image_on_refusal``, an assignment from a captured snapshot (a name starting
  ``prev``, ``previous``, ``old``, ``before`` or ``snapshot``) inside a ``catch``, a
  ``.catch(`` callback, an ``else`` block or an ``if (outcome ...)`` /
  ``if (!result ...)`` branch fails, unless the method is in ``RESTORE_FLAG_REVIEWED``
  with its reason: a gesture that restores its own snapshot restores another
  gesture's paint when a second write is queued behind it.
* **Heal.** A ``refetch_with_heal_retry`` site keeps ``refreshScenes`` (the call does
  not pass ``refreshScenes: false``), or its method defers the read
  (`_deferProjectBackedRefresh`) or arms `_armSceneHealRetry`. An awaited ungated
  scenes read in a writer's failure path fails unless listed in
  ``UNGATED_HEAL_READS``: it would replace a queued write's paint.

A lexical scan, not a control-flow analysis: the planted fixtures below pin what each
check catches.
"""

from __future__ import annotations

import functools
import re

import pytest

from _web_helper_sites import JS, WRITE_HELPERS, helper_sites, web_helper_sites
import test_scene_mutation_registration as registration

CHAIN = "chain"
PRE = "pre_image_on_refusal"
HEAL = "refetch_with_heal_retry"
CATEGORIES = {CHAIN, PRE, HEAL}


def _none(reason: str) -> str:
    return f"none: {reason}"


HELPER_ITSELF = _none("the helper or its front end; each caller is classified")
NO_PAINT = _none("nothing is painted before the answer; the reply or a read shows the result")
HISTORY = _none("Undo/Redo and history resolution apply the server's answer, never a paint")
BACKGROUND = _none("background heal or maintenance; nothing painted")
SETTING = _none("a project setting applied from the reply; nothing painted before it")
DORMANT = _none("dormant card: acknowledges from the reply (write pipeline Phase 5)")
RENDER_QUEUE_ROWS = _none("Render Queue: temporary rows, replaced by the reply's list or removed "
                          "by id on failure; no scene paint")

ROLLBACK_SITES = {
    # -- the helpers and their front ends ------------------------------------------
    "asset_refresh_coordinator.js::defaultRequest::postProjectJsonWithReconcile::1": _none(
        "explicit asset sync; the coordinator applies the reply"),
    "editor_widget.js::_runSceneMutation::_queueProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_postSceneMutation::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_runQueueMutation::_queueProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_runQueueMutation::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_queuePromptProjectWrite::_queueProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_queuePromptProjectWrite::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_mutateReferences::_queueProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_mutateReferences::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_runGalleryAssetWrite::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_runVersionedProjectMutation::postProjectJsonWithReconcile::1": HELPER_ITSELF,
    "editor_widget.js::_updateItemPropertyWithinGesture::_runSceneMutation::1": HELPER_ITSELF,
    "editor_widget.js::_applyReferenceHistoryOperations::_mutateReferences::1": HISTORY,

    # -- Rollback Phase 1: rows that settle on what the server holds -------------
    "editor_widget.js::_updateSceneDurationWithinGesture::_runSceneMutation::1": CHAIN,
    "editor_widget.js::_updateSceneResolutionWithinGesture::_runSceneMutation::1": CHAIN,
    "editor_widget.js::_convertClipRoleWithinGesture::_runSceneMutation::1": f"{CHAIN}, {PRE}",
    "editor_widget.js::_updatePromptSectionWithinGesture::_runSceneMutation::1": CHAIN,
    "editor_widget.js::_updateSceneGlobalContextWithinGesture::_runSceneMutation::1": CHAIN,
    "editor_widget.js::_applyPromptSetupWithinGesture::_runSceneMutation::1": f"{PRE}, {CHAIN}",
    "editor_widget.js::_writeGuideFieldFromPanel::_updateItemProperty::1": CHAIN,
    "editor_widget.js::_writeReferenceItemFromPanelWithinGesture::_runSceneMutation::1": CHAIN,
    "editor_widget.js::_saveLaneConfigWithinGesture::_runSceneMutation::1": f"{CHAIN}, {HEAL}",
    "editor_widget.js::_saveLaneConfigWithinGesture::_runSceneMutation::2": f"{CHAIN}, {HEAL}",
    "editor_widget.js::_mutateReferencesPaintFirstWithinGesture::_mutateReferences::1": CHAIN,
    "editor_widget.js::_deleteReferenceItemFromPanelWithinGesture::_runSceneMutation::1": PRE,

    # -- optimistic lane paints (`_settleOptimisticLanePaint`) -------------------
    "editor_widget.js::_handleAssetDropWithinGesture::queueDropMutation::1": f"{PRE}, {HEAL}",
    "editor_widget.js::_handleAssetDropWithinGesture::queueDropMutation::2": f"{PRE}, {HEAL}",
    "editor_widget.js::_handleAssetDropWithinGesture::queueDropMutation::3": f"{PRE}, {HEAL}",
    # `queueDropMutation` itself: its callers above are classified.
    "editor_widget.js::_handleAssetDropWithinGesture::_queueProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_handleAssetDropWithinGesture::_runSceneMutation::1": f"{PRE}, {HEAL}",
    "editor_widget.js::_commitReferenceStageWithinGesture::_runSceneMutation::1": f"{PRE}, {HEAL}",

    # -- paint-first writes healed by the queue's gated read ---------------------
    "editor_widget.js::_toggleSelectedMuteWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_commitItemMove::_runSceneMutation::1": HEAL,
    "editor_widget.js::_commitTrim::_runSceneMutation::1": CHAIN,
    "editor_widget.js::_splitItemsAtFrameWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_deleteSelectedItemsWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_deleteItemsInLaneWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_deletePromptSectionWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_moveGuideToFrameWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_moveItemToFrameWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_moveItemToNewLaneWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_addLaneWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_removeLaneWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_removeLaneWithItemsWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_removeLaneDeletingItemsWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_deleteSelectedLanesAndItemsWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_consolidateSelectedItemsToLaneWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_createLinkGroupFromSelectionWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_unlinkSelectedItemsWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_applyHeaderVisibilityBulkWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_moveReferenceLaneWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_saveNewPromptSectionWithinGesture::_runSceneMutation::1": HEAL,
    "editor_widget.js::_updateLinkedPromptAttachmentWithinGesture::_runSceneMutation::1": HEAL,
    # The shared Add to Guides tail (the clip menu, View pane images and frames).
    "editor_widget.js::_placeGuideFromAsset::_runSceneMutation::1": HEAL,
    "editor_widget.js::_addClipFrameToGuidesWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_addClipFrameToGuidesWithinGesture::_runVersionedProjectMutation::2": NO_PAINT,
    # Add to Gallery from a View pane: only the pane's "Adding…" label, cleared in `finally`.
    "editor_widget.js::_postViewOutputAdds::_runVersionedProjectMutation::1": NO_PAINT,
    # A View pane's Add Frame to Guides: the image commits before any guide is painted.
    "editor_widget.js::_addViewFrameToGuidesWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_replaceClipSource::_runSceneMutation::1": HEAL,
    "editor_widget.js::_replaceAudioSource::_runSceneMutation::1": HEAL,
    "editor_widget.js::_replaceGuideImage::_updateItemProperty::1": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::1": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::2": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::3": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::4": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::5": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::6": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::7": HEAL,
    "editor_widget.js::_showItemEditor::_updateItemProperty::8": HEAL,
    "editor_widget.js::_appendFitModeControls::_updateItemProperty::1": HEAL,
    "editor_widget.js::_appendFitModeControls::_updateItemProperty::2": HEAL,
    # Swap and Delete in the Guides popup paint first, then re-read for the panel.
    "editor_widget.js::_showGuideManagementPopup::_runSceneMutation::1": HEAL,
    "editor_widget.js::_showGuideManagementPopup::_runSceneMutation::2": HEAL,
    "editor_widget.js::_updateSceneFpsWithinGesture::_runSceneMutation::1": _none(
        "the retime is applied only from the reply; a failure re-syncs the control"),
    "editor_widget.js::_renameSceneWithinGesture::_runSceneMutation::1": _none(
        "the name is written to the scene only after the reply"),

    # -- Reference Library and prompt identity (Library overlays settle by mutation) --
    "editor_widget.js::_ensureReferenceLibraryMounted::_mutateReferences::1": CHAIN,
    "editor_widget.js::_ensureReferenceLibraryMounted::_mutateReferencesPaintFirst::1": CHAIN,
    "editor_widget.js::_materializeReferenceMemberHandleWithinGesture::_mutateReferences::1": NO_PAINT,
    "editor_widget.js::_applyPromptIdentityChangeWithinGesture::_queueProjectMutation::1": _none(
        "identity units are applied from the reply; an unknown outcome is reconciled by reads"),
    "editor_widget.js::_applyPromptIdentityChangeWithinGesture::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_createPromptContextProfileWithinGesture::_queuePromptProjectWrite::1": NO_PAINT,
    "editor_widget.js::_createPromptContextProfileWithinGesture::_runVersionedProjectMutation::1": _none(
        "a read-shaped verification POST after a failed create"),
    "editor_widget.js::_deletePromptContextProfileWithinGesture::_mutateReferences::1": NO_PAINT,
    "editor_prompt_panel.js::rollbackPromptPhysicalAttachment::_mutateReferences::1": _none(
        "a compensating write for a refused attachment; reconciles by a Library read"),
    "editor_prompt_panel.js::mountPromptManagementPanel::_runSceneMutation::1": _none(
        "Prompt formats: nothing painted; the scenes read after it adopts the write"),

    # -- history -------------------------------------------------------------------
    "editor_widget.js::_runUndoWithinGesture::_runSceneMutation::1": HISTORY,
    "editor_widget.js::_runRedoWithinGesture::_runSceneMutation::1": HISTORY,
    "editor_widget.js::_runRedoWithinGesture::_runSceneMutation::2": HISTORY,
    "editor_widget.js::_finalizeCommittedHistoryAmbiguityWithinGesture::_runSceneMutation::1": HISTORY,
    "editor_widget.js::_finalizeRefusedHistoryAmbiguityWithinGesture::_runSceneMutation::1": HISTORY,
    # Rollback Phase 4b: one prompt-format step. The delete through the Library route;
    # the re-create PUT and its verify read share one `send` call site.
    "editor_widget.js::_applyPromptProfileHistoryStep::_mutateReferences::1": HISTORY,
    "editor_widget.js::_applyPromptProfileHistoryStep::_runVersionedProjectMutation::1": HISTORY,

    # -- scenes, settings and background ------------------------------------------
    "editor_widget.js::_createSceneWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_deleteSceneWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_duplicateSceneWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_saveCurrentSelectionWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_renameSavedSelectionWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_deleteSavedSelectionWithinGesture::_runVersionedProjectMutation::1": NO_PAINT,
    "editor_widget.js::_setPromptChannelTemplateWithinGesture::_queuePromptProjectWrite::1": _none(
        "the template switch: the control's raw value is put back on any failure "
        "(bug tracker: wrong after a lost reply; RESTORE_FLAG_REVIEWED)"),
    "editor_widget.js::_setPromptFrameThresholdWithinGesture::_queuePromptProjectWrite::1": SETTING,
    "editor_widget.js::_setPromptSectionDelimiterWithinGesture::_queuePromptProjectWrite::1": SETTING,
    "editor_widget.js::_setReferenceFraming::_runVersionedProjectMutation::1": SETTING,
    "editor_widget.js::_setReferenceFraming::_queueProjectMutation::1": SETTING,
    "editor_widget.js::_setReferenceProsePolicy::_queuePromptProjectWrite::1": SETTING,
    "editor_widget.js::_setProxySetting::_runVersionedProjectMutation::1": SETTING,
    "editor_widget.js::_setProxySetting::_queueProjectMutation::1": SETTING,
    # Run cutoff Phase 3: the Reference threshold and the guide collision setting, queued.
    "editor_widget.js::_queueProjectSetting::_queuePromptProjectWrite::1": SETTING,
    "editor_widget.js::_updateProjectTemplateIdWithinGesture::_runVersionedProjectMutation::1": SETTING,
    "editor_widget.js::_maybeHealFrameConstraint::_runVersionedProjectMutation::1": BACKGROUND,
    "editor_widget.js::_maybeHealDimensionConstraint::_runVersionedProjectMutation::1": BACKGROUND,
    "editor_widget.js::_maybeHealAudioConstraint::_runVersionedProjectMutation::1": BACKGROUND,

    # -- Render Queue: the queue list is applied from the reply --------------------
    # One staging path for + Queue, + Batch and prompt sections (Run cutoff Phase 3).
    "editor_widget.js::_stageRenderJobs::_queueProjectMutation::1": RENDER_QUEUE_ROWS,
    "editor_widget.js::_stageRenderJobs::_runVersionedProjectMutation::1": HELPER_ITSELF,
    "editor_widget.js::_deleteWithdrawnJob::_runQueueMutation::1": NO_PAINT,
    "editor_widget.js::_deleteRenderQueueJobWithinGesture::_runQueueMutation::1": NO_PAINT,
    "editor_widget.js::_clearCompletedRenderQueueWithinGesture::_runQueueMutation::1": NO_PAINT,

    # -- the Asset Gallery: its paint settles on the gallery's `acked` baseline ----
    "editor_widget.js::_deleteAssetWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_restoreAssetWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_bulkDeleteAssetsWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_bulkRestoreAssetsWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_bulkMoveAssetsWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_updateAssetMetadataWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_createAssetFolderWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_renameAssetFolderWithinGesture::_runGalleryAssetWrite::1": CHAIN,
    "editor_widget.js::_deleteAssetFolderWithinGesture::_runGalleryAssetWrite::1": NO_PAINT,
    "editor_widget.js::_emptyTrashWithinGesture::_runGalleryAssetWrite::1": NO_PAINT,
    "editor_widget.js::_permanentDeleteAssetWithinGesture::_runGalleryAssetWrite::1": NO_PAINT,
    "editor_widget.js::_bulkPermanentDeleteAssetsWithinGesture::_runGalleryAssetWrite::1": NO_PAINT,

    # -- the dormant card ------------------------------------------------------------
    "editor_node_controller.js::_runDormantAssetWrite::postProjectJsonWithReconcile::1": DORMANT,
    "editor_node_controller.js::sendProjectHeal::postProjectJsonWithReconcile::1": BACKGROUND,
    "editor_node_controller.js::_mountQueueModule::postProjectJsonWithReconcile::1": _none(
        "dormant Clear completed: the queue list is applied after the summary read"),
}

# Methods with no `chain`/`pre_image_on_refusal` site whose snapshot assignment in a
# failure branch is reviewed and is not a gesture restoring its own paint.
RESTORE_FLAG_REVIEWED = {
    ("editor_widget.js", "_setPromptChannelTemplateWithinGesture"): (
        "puts back the template control's raw value on any failure; wrong after a lost "
        "reply, logged in the bug tracker (Rollback Phase 1, refinement 12)"),
}

# Awaited ungated scenes reads in a writer's failure path, each with its reason.
UNGATED_HEAL_READS = {
    ("editor_widget.js", "_saveNewPromptSectionWithinGesture"): (
        "removes the chip whose identity create it dropped; the queue's gated read "
        "heals it offline (Rollback Phase 1, refinement 9)"),
    ("editor_widget.js", "_updateLinkedPromptAttachmentWithinGesture"): (
        "removes the chip whose identity create it dropped; the queue's gated read "
        "heals it offline (Rollback Phase 1, refinement 9)"),
    ("editor_widget.js", "_moveReferenceLaneWithinGesture"): (
        "`refreshScenes: false`: its own read, retried by `_armSceneHealRetry`"),
    ("editor_widget.js", "_applyHeaderVisibilityBulkWithinGesture"): (
        "only when no write is pending, retried by `_armSceneHealRetry`"),
    ("editor_widget.js", "_saveLaneConfigWithinGesture"): (
        "only when no write is pending, retried by `_armSceneHealRetry`"),
    ("editor_widget.js", "_splitItemsAtFrameWithinGesture"): (
        "the read discards the painted halves; the queue's deferred read is held while a "
        "drag is live, and still heals (with retry) when this read declines"),
    ("editor_widget.js", "_moveItemToFrameWithinGesture"): (
        "as the split: the read discards the painted move; the queue's deferred read heals "
        "(with retry) when it declines"),
}

_SNAPSHOT_ASSIGN = re.compile(
    r"(?:(?<![=!<>+\-*/%&|^?:])=(?!=)\s*|Object\.assign\(\s*[\w$.\[\]?]+\s*,\s*)"
    # Not a call, and not an indexed lookup (`old[i]` reads a list, it restores nothing).
    r"(?:structuredClone\(\s*)?(?P<name>(?:prev|previous|old|before|snapshot)(?:[A-Z_]\w*)?)\b(?!\s*[(\[])")
_FAILURE_BRANCHES = (
    re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{"),
    re.compile(r"\.catch\(\s*(?:async\s*)?(?:\([^)]*\)|[\w$]+)\s*=>\s*\{"),
    re.compile(r"\belse\s*\{"),
    re.compile(r"\bif\s*\(\s*(?:!\s*result\b|outcome\b)[^{]*\{"),
)
_UNGATED_READ = re.compile(r"await\s+this\._fetchScenes\(\s*\{[^}]*ignoreMutationGate:\s*true")


@functools.lru_cache(maxsize=16)
def _analysis(source: str):
    """The code mask and each outermost named scope (name -> (start, end)), once per
    source: the scope scan of `editor_widget.js` takes about a second."""
    mask = registration._code_mask(source)
    scopes = registration._scopes(source, mask)
    outermost = sorted(scopes, key=lambda scope: scope[1] - scope[2])
    bodies = {}
    covered: list[tuple[int, int]] = []
    for name, start, end in outermost:
        if any(s <= start and end <= e for s, e in covered):
            continue
        covered.append((start, end))
        bodies.setdefault(name, (start, end))
    return mask, bodies


def _method_bodies(source: str, _mask=None):
    return _analysis(source)[1]


def restore_flags(source: str, methods) -> list[tuple[str, int, str]]:
    """`(method, line, snippet)` for every snapshot assignment in a failure branch
    of the named methods."""
    mask, bodies = _analysis(source)
    found = []
    for name in methods:
        if name not in bodies:
            continue
        start, end = bodies[name]
        body = source[start:end]
        seen = set()
        for pattern in _FAILURE_BRANCHES:
            for match in pattern.finditer(body):
                brace = start + match.end() - 1
                if not mask[brace]:
                    continue
                close = registration._match_delimiter(source, brace, "{", "}", mask)
                if close < 0:
                    continue
                for assign in _SNAPSHOT_ASSIGN.finditer(source, brace, close):
                    if not mask[assign.start()] or assign.start() in seen:
                        continue
                    seen.add(assign.start())
                    found.append((name, source.count("\n", 0, assign.start()) + 1,
                                  source[assign.start():assign.end()]))
    return found


def _failure_branches(source: str, start: int, end: int, mask):
    for pattern in _FAILURE_BRANCHES:
        for match in pattern.finditer(source, start, end):
            brace = match.end() - 1
            if not mask[brace]:
                continue
            close = registration._match_delimiter(source, brace, "{", "}", mask)
            if close >= 0:
                yield brace, close


def ungated_reads(source: str, methods) -> list[str]:
    """The named methods with an awaited ungated scenes read in a failure branch."""
    mask, bodies = _analysis(source)
    found = []
    for name in methods:
        if name not in bodies:
            continue
        if any(mask[m.start()] for brace, close in _failure_branches(source, *bodies[name], mask)
               for m in _UNGATED_READ.finditer(source, brace, close)):
            found.append(name)
    return found


@functools.lru_cache(maxsize=1)
def _all_sites():
    return tuple(web_helper_sites())


def _categories(value: str) -> set[str]:
    if value.startswith("none:"):
        return {"none"}
    return {part.strip() for part in value.split(",")}


def _sources():
    return {path.relative_to(JS).as_posix(): path.read_text(encoding="utf-8").replace("\r\n", "\n")
            for path in sorted(JS.rglob("*.js"))}


# ----------------------------------------------------------------------------------


def test_every_write_site_is_classified_and_no_entry_is_stale():
    keys = {site.key for site in _all_sites()}
    assert not keys - ROLLBACK_SITES.keys(), (
        "Classify each new write site's rollback in ROLLBACK_SITES: "
        f"{sorted(keys - ROLLBACK_SITES.keys())}")
    assert not ROLLBACK_SITES.keys() - keys, (
        f"Stale ROLLBACK_SITES entries: {sorted(ROLLBACK_SITES.keys() - keys)}")


def test_every_classification_is_a_known_category_with_a_reason():
    for key, value in ROLLBACK_SITES.items():
        if value.startswith("none:"):
            assert value[len("none:"):].strip(), key
            continue
        assert _categories(value) <= CATEGORIES, (key, value)


def test_no_unreviewed_writer_restores_a_snapshot_it_captured_itself():
    sources = _sources()
    by_method: dict[tuple[str, str], set[str]] = {}
    for key, value in ROLLBACK_SITES.items():
        file, method, _helper, _ordinal = key.split("::")
        by_method.setdefault((file, method), set()).update(_categories(value))
    unreviewed = []
    for (file, method), categories in sorted(by_method.items()):
        if categories & {CHAIN, PRE}:
            continue
        for name, line, snippet in restore_flags(sources[file], [method]):
            if (file, name) not in RESTORE_FLAG_REVIEWED:
                unreviewed.append(f"{file}:{line} {name}: {snippet}")
    assert not unreviewed, (
        "A failure path restores a snapshot its gesture took itself; settle on the "
        f"acknowledged value (chain) or a checked pre-image instead: {unreviewed}")
    assert all(reason.strip() for reason in RESTORE_FLAG_REVIEWED.values())


def test_reviewed_restore_flags_are_live():
    sources = _sources()
    for (file, method) in RESTORE_FLAG_REVIEWED:
        assert restore_flags(sources[file], [method]), f"stale review: {file} {method}"


def test_heal_sites_keep_a_gated_read_and_ungated_reads_are_listed():
    sources = _sources()
    missing = []
    for site in _all_sites():
        categories = _categories(ROLLBACK_SITES.get(site.key, "none: unlisted"))
        if HEAL not in categories:
            continue
        # `_updateItemProperty` names it `refresh`.
        keeps = not re.search(r"refresh(?:Scenes)?\s*:\s*false", site.text)
        start, end = _method_bodies(sources[site.file])[site.method]
        body = sources[site.file][start:end]
        if not (keeps or "_deferProjectBackedRefresh(" in body or "_armSceneHealRetry(" in body
                or "_settleOptimisticLanePaint(" in body):
            missing.append(site.key)
    assert not missing, f"A heal site arms no gated read: {missing}"
    writers = {}
    for key in ROLLBACK_SITES:
        file, method, _helper, _ordinal = key.split("::")
        writers.setdefault(file, set()).add(method)
    unlisted = [(file, method) for file, methods in writers.items()
                for method in ungated_reads(sources[file], sorted(methods))
                if (file, method) not in UNGATED_HEAL_READS]
    assert not unlisted, (
        "An awaited ungated scenes read in a writer replaces a queued write's paint; "
        f"rely on the queue's gated read or list it with its reason: {unlisted}")
    stale = [entry for entry in UNGATED_HEAL_READS
             if entry[1] not in ungated_reads(sources[entry[0]], [entry[1]])]
    assert not stale, f"Stale UNGATED_HEAL_READS entries: {stale}"


def test_the_gesture_coverage_test_reads_the_shared_helper_list():
    source = (JS.parents[1] / "tests" / "test_mutation_gesture_coverage.py").read_text(encoding="utf-8")
    assert "WRITE_HELPERS" in source


# -- planted fixtures: what each scan must catch --------------------------------------

_PLANTED = """
class Planted {
    async _plain() {
        await this._runSceneMutation([], {});
    }
    async _receiverless() {
        const queueDropMutation = (operations) => operations;
        // this._runSceneMutation(ignored) in a comment
        const text = "this._runSceneMutation(ignored) in a string";
        host?._mutateReferences?.(
            [], "multi-line");
        queueDropMutation([]);
        await this._mutateReferencesPaintFirst([]);
    }
    async _restoresItsOwnSnapshot() {
        const previous = structuredClone(this.row);
        try {
            await this._runSceneMutation([], {});
        } catch (error) {
            Object.assign(this.row, previous);
        }
    }
    async _restoresInPromiseCatch() {
        const prevWidth = this.width;
        this._runSceneMutation([], {}).catch((error) => { this.width = prevWidth; });
    }
    async _restoresOnOutcome() {
        const before = this.value;
        const outcome = await this._updateItemProperty("clip", "c", {});
        if (outcome !== "ok") { this.value = before; }
    }
    async _restoresWhenNull() {
        const oldRole = this.role;
        const result = await this._runSceneMutation([], {});
        if (!result) { this.role = oldRole; }
    }
    async _comparesButDoesNotRestore() {
        const before = this.value;
        try { await this._runSceneMutation([], {}); } catch (e) { if (this.value === before) return; }
    }
    async _healsUngated() {
        try { await this._runSceneMutation([], {}); } catch (e) {
            await this._fetchScenes({ ignoreMutationGate: true, reason: "x" });
        }
    }
}
"""


def test_the_enumerator_finds_calls_with_and_without_receivers_and_skips_text():
    sites = helper_sites(_PLANTED, "planted.js")
    assert [(site.method, site.helper, site.ordinal) for site in sites
            if site.method in ("_plain", "_receiverless")] == [
        ("_plain", "_runSceneMutation", 1),
        ("_receiverless", "_mutateReferences", 1),
        ("_receiverless", "queueDropMutation", 1),
        ("_receiverless", "_mutateReferencesPaintFirst", 1),
    ]
    assert set(WRITE_HELPERS) >= {site.helper for site in sites}


@pytest.mark.parametrize("method", [
    "_restoresItsOwnSnapshot", "_restoresInPromiseCatch", "_restoresOnOutcome", "_restoresWhenNull",
])
def test_the_restore_flag_catches_each_failure_branch_shape(method):
    assert restore_flags(_PLANTED, [method]), method


def test_the_restore_flag_ignores_a_comparison():
    assert not restore_flags(_PLANTED, ["_comparesButDoesNotRestore"])


def test_the_ungated_read_scan_catches_an_awaited_ignore_gate_read():
    assert ungated_reads(_PLANTED, ["_healsUngated", "_plain"]) == ["_healsUngated"]
