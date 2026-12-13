"""Run Marks the Cutoff, Part 2.4: the page holds the edits made after a Run until
that run's pin. Driven under node with the fake WebSocket of `test_run_cutoff_js`.

No test waits for a real limit: the 60 s and 10 s timers are the prelude's fake
timers, fired by hand.
"""
import json

from test_run_cutoff_js import JS, _run

SCENES = json.dumps((JS / "scene_action_queue.js").as_uri())

# A Run with nothing pending still numbers a cutoff (the canvas seals withId).
RIG = """
ready();
const queue = new ProjectMutationQueue({ cutoff: () => check });
check.registerQueue(queue);
const ran = [];
const releases = {};
const write = (name, extra = {}) => queue.enqueue({ key: name, coalesce: false, projectId: "Proj",
    cutoff: { label: name }, ...extra,
    run: () => { ran.push(name); return new Promise((r) => { releases[name] = r; }); } });
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };
const finish = async (name) => { releases[name]?.(); await settle(); };
const run = () => check.seal({ withId: true }).submission;
const fire = (ms) => { for (const t of timers.filter((t) => t.ms === ms && !t.fired)) { t.fired = true; t.fn(); } };
"""


def test_a_write_made_after_a_run_waits_and_never_blocks_one_made_before():
    (result,) = _run(RIG + """
const gesture = { gestureId: "g", gestureKind: "trim" };
const reservation = check.reserveFor(gesture, {});   // pressed before Run, writes after
const submission = run();
const after = write("after");                          // made after Run: held
const before = write("before", { diagnostics: { cutoffReservation: reservation } });
await settle();
const first = [...ran];
await finish("before");
const whileHeld = { ran: [...ran], held: queue.heldCount(), busy: queue.isBusy() };
deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
deliver({ type: "cutoff_pinned", submission, projects: ["Proj"] });
await settle();
const afterPin = [...ran];
await finish("after");
await Promise.all([after, before]);
out.push({ first, whileHeld, afterPin });
""")
    assert result["first"] == ["before"]
    assert result["whileHeld"] == {"ran": ["before"], "held": 1, "busy": True}
    assert result["afterPin"] == ["before", "after"]


def test_a_run_on_another_project_does_not_hold_this_one_once_bound():
    (result,) = _run(RIG + """
const submission = run();
write("unbound");
await settle();
const beforeBound = [...ran];
deliver({ type: "cutoff_bound", submission, projects: ["Other"] });
await settle();
out.push({ beforeBound, afterBound: [...ran] });
""")
    assert result["beforeBound"] == []            # until bound, a hold covers every project
    assert result["afterBound"] == ["unbound"]


def test_work_continuing_earlier_work_inherits_its_cutoff():
    """An inline write under a slot that was running at the click, and every item of a
    gesture whose first item opened before it, are never held."""
    (result,) = _run(RIG + """
let inlineHeld = null;
let gate;
const gateDone = new Promise((r) => { gate = r; });
const outer = queue.enqueue({ key: "outer", projectId: "Proj", cutoff: { label: "outer" },
    run: async (_i, diagnostics, ownerToken) => {
        await gateDone;
        await queue.enqueue({ key: "inner", projectId: "Proj", ownerToken, diagnostics,
            cutoff: { label: "inner" },
            run: (_j, inner) => { inlineHeld = inner.cutoffItem?.held?.() ?? "none"; } });
    } });
await settle();
const gesture = { gestureId: "g2", gestureKind: "drag" };
const firstOfGesture = check.open({ projectId: "Proj", label: "drag", gesture });
run();
const laterOfGesture = check.open({ projectId: "Proj", label: "drag", gesture });
const fresh = check.open({ projectId: "Proj", label: "new" });
gate();
await outer;
out.push({ inlineHeld, gestureHeld: laterOfGesture.held(), freshHeld: fresh.held(),
    firstHeld: firstOfGesture.held() });
""")
    assert result["inlineHeld"] is False
    assert result["gestureHeld"] is False and result["firstHeld"] is False
    assert result["freshHeld"] is True


def test_writes_the_page_did_not_author_and_controls_are_never_held():
    (result,) = _run(RIG + """
run();
const floor = send("POST", `${P}/scenes/S/mutations`, {});
const sync = check.openFor("POST", `${P}/assets/sync`);
const controls = check.open({ projectId: "Proj", label: "controls", scope: "session", category: "controls" });
const authored = check.open({ projectId: "Proj", label: "edit" });
const floorRecord = check.holdFor("POST", `${P}/scenes/S/mutations`, new Headers(floor.headers));
out.push({ floorHeld: !!floorRecord, syncHeld: sync ? sync.held() : null,
    controlsHeld: controls.held(), authoredHeld: authored.held() });
""")
    assert result["floorHeld"] is False
    assert result["syncHeld"] in (False, None)
    assert result["controlsHeld"] is False
    assert result["authoredHeld"] is True


def test_the_fetch_patch_hold_resolves_at_the_pin():
    (result,) = _run(RIG + """
const submission = run();
const handle = check.open({ projectId: "Proj", label: "gallery" });
const headers = new Headers(handle.headers());
const wait = check.holdFor("POST", `${P}/scenes/S/mutations`, headers);
let released = false;
wait?.then(() => { released = true; });
await settle();
const before = released;
deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
deliver({ type: "cutoff_pinned", submission, projects: ["Proj"] });
await settle();
const free = check.holdFor("POST", `${P}/scenes/S/mutations`, headers);
out.push({ hadWait: !!wait, before, after: released, free });
""")
    assert result["hadWait"] is True
    assert result["before"] is False and result["after"] is True
    assert result["free"] is None


ENDINGS = {
    "pinned": 'deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });'
              'deliver({ type: "cutoff_pinned", submission, projects: ["Proj"] });',
    "pin_failed": 'deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });'
                  'deliver({ type: "cutoff_pinned", submission, projects: ["Proj"], failed: "unavailable" });',
    "bound_nothing": 'deliver({ type: "cutoff_bound", submission, projects: [] });',
    "failed": 'deliver({ type: "cutoff_failed", submission, reason: "pin" });',
    "refused": "check.release(submission);",
    "ended": 'deliver({ type: "cutoff_ended", submission });',
    "lost_reply": "check.posted(submission, null); fire(10000);",
    "resume_without_it": 'check.posted(submission, "pr-1");'
                         'ready({ resumed: true, live: [] });',
    "new_identity": 'ready({ resumed: false, page_id: "page-B" });',
    "limit": "fire(60000);",
    "leaving": 'check.releaseHolds("pagehide");',
    "project_switch": 'check.releaseHolds("project_switch", "Proj");',
}


def test_every_way_a_hold_ends():
    body = RIG + """
const results = {};
const endings = %s;
for (const [name, end] of Object.entries(endings)) {
    const submission = run();
    const handle = check.open({ projectId: "Proj", label: name });
    const wait = handle.whenReleased();
    let released = false;
    wait?.then(() => { released = true; });
    await settle();
    const before = released || !wait;
    eval(end);
    await settle();
    results[name] = { before, after: released, held: handle.held() };
    handle.end();
    check.releaseHolds("test");   // the next ending starts clean
}
out.push(results);
""" % ("{" + ",".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in ENDINGS.items()) + "}")
    (result,) = _run(body)
    for name in ENDINGS:
        assert result[name] == {"before": False, "after": True, "held": False}, name


def test_a_hold_does_not_end_too_early():
    """Bound but not pinned, a pin of another project, a post that answered, a resume
    that still lists it, and a lost reply that bound within 10 s all keep holding."""
    (result,) = _run(RIG + """
const submission = run();
const handle = check.open({ projectId: "Proj", label: "edit" });
deliver({ type: "cutoff_bound", submission, projects: ["Proj", "Other"] });
deliver({ type: "cutoff_pinned", submission, projects: ["Other"] });
check.posted(submission, null);
ready({ resumed: true, live: [submission] });
fire(10000);
await settle();
const held = handle.held();
const stats = check.holdStats();
fire(60000);
await settle();
out.push({ held, after: handle.held(), stats, limitReleases: check.holdStats().limitReleases });
""")
    assert result["held"] is True
    assert result["stats"]["cutoffs"] == 1
    assert result["after"] is False
    # The limit let an unsettled held edit go: counted, and logged.
    assert result["limitReleases"] == 1


def test_the_limit_counts_a_released_waiting_write():
    (result,) = _run(RIG + """
run();
write("late");
await settle();
fire(60000);
await settle();
out.push({ ran: [...ran], stats: check.holdStats() });
""")
    assert result["ran"] == ["late"]
    assert result["stats"]["limitReleases"] == 1


def test_run_edit_run_holds_the_edit_for_the_first_run_only():
    (result,) = _run(RIG + """
const first = run();
const edit = check.open({ projectId: "Proj", label: "edit" });
const second = run();
const later = check.open({ projectId: "Proj", label: "later" });
for (const submission of [first, second]) deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
deliver({ type: "cutoff_pinned", submission: first, projects: ["Proj"] });
await settle();
out.push({ edit: edit.held(), later: later.held(),
    editForSecond: check.heldFor(edit, 1), laterForFirstAsker: check.heldFor(later, 1) });
""")
    assert result["edit"] is False         # Run 1 pinned: the edit goes; Run 2 waits for it
    assert result["later"] is True          # Run 2 not pinned yet
    assert result["editForSecond"] is False
    assert result["laterForFirstAsker"] is True


def test_an_asker_made_before_a_run_never_waits_for_a_hold_of_it():
    (result,) = _run(RIG + """
const askerBefore = check.currentCutoff();
run();
const edit = check.open({ projectId: "Proj", label: "edit" });
const askerAfter = check.currentCutoff();
out.push({ forBefore: check.heldFor(edit, askerBefore), forAfter: check.heldFor(edit, askerAfter),
    forItem: check.heldFor(edit, edit), forAction: check.heldFor(edit, { cutoffAfter: askerBefore }) });
""")
    assert result["forBefore"] is True     # the run predates nothing the asker made
    assert result["forAfter"] is False
    assert result["forItem"] is False
    assert result["forAction"] is True


def test_leaving_prompts_while_held_and_pagehide_lets_go_first():
    (result,) = _run(RIG + """
const listeners = {};
const target = { addEventListener: (type, fn) => { listeners[type] = fn; }, removeEventListener() {} };
cut.installHoldLeaving(check, target);
const quiet = { prevented: false, preventDefault() { this.prevented = true; } };
listeners.beforeunload(quiet);
run();
write("late");
await settle();
const asked = { prevented: false, preventDefault() { this.prevented = true; } };
listeners.beforeunload(asked);
listeners.pagehide();
await settle();
out.push({ quiet: quiet.prevented, asked: asked.prevented, ran: [...ran], held: check.heldCount() });
""")
    assert result["quiet"] is False
    assert result["asked"] is True
    assert result["ran"] == ["late"]
    assert result["held"] == 0


def test_a_scene_action_records_the_cutoff_it_was_made_after_and_skips_holds_it_predates():
    (result,) = _run(RIG + f"""
const {{ SceneActionQueue }} = await import({SCENES});
const scenes = new SceneActionQueue({{ cutoffNow: () => check.currentCutoff(),
    setTimer: () => 0, clearTimer() {{}} }});
const before = scenes._item("navigation", {{}});
run();
const after = scenes._item("navigation", {{}});
// A prompt save held for the Run, with a save waiting behind it.
const map = new Map();
const held = check.open({{ projectId: "Proj", label: "prompt edit" }});
map.set("Proj::s", {{ pending: Promise.resolve(), saveAgain: true, saveItem: held }});
const skip = (asker) => (row) => !!(row?.saveItem && check.heldFor(row.saveItem, asker));
out.push({{ before: before.cutoffAfter, after: after.cutoffAfter,
    waitsBefore: drafts.hasWaitingPromptSave(map, {{ skip: skip(before) }}),
    waitsAfter: drafts.hasWaitingPromptSave(map, {{ skip: skip(after) }}),
    waitsPlain: drafts.hasWaitingPromptSave(map) }});
""")
    assert result["before"] == 0 and result["after"] == 1
    assert result["waitsBefore"] is False  # pressed before Run: never waits for its hold
    assert result["waitsAfter"] is True
    assert result["waitsPlain"] is True


# -- audit fixes ---------------------------------------------------------------------------

def test_work_reserved_before_a_run_drains_up_to_what_is_held_for_it():
    """Audit finding 1 (the template change's shape): reserve, Run, an edit after the
    Run (held), drain with the reservation as asker. The drain ends once the pre-click
    work is done, without the limit; the held edit runs at the pin, after the write."""
    (result,) = _run(RIG + """
const gesture = { gestureId: "", gestureKind: "template" };
const reservation = check.reserveFor(gesture, {});
write("pre");
await settle();
const asker = reservation;
const skip = (item) => !!(item && check.heldFor(item, asker));
let drained = false;
const submission = run();
deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
write("after");
const work = queue.drainExcept(skip).then(() => { drained = true; });
await settle();
const beforePre = drained;
await finish("pre");
await settle();
const afterPre = { drained, held: queue.heldCount(), limits: check.holdStats().limitReleases };
write("template", { diagnostics: { cutoffReservation: reservation } });
await settle();
const order1 = [...ran];
await finish("template");
reservation.end();
deliver({ type: "cutoff_pinned", submission, projects: ["Proj"] });
await settle();
await finish("after");
await work;
out.push({ beforePre, afterPre, order1, order: [...ran] });
""")
    assert result["beforePre"] is False
    assert result["afterPre"] == {"drained": True, "held": 1, "limits": 0}
    assert result["order1"] == ["pre", "template"]
    assert result["order"] == ["pre", "template", "after"]


def test_prompt_saves_settled_skips_a_row_held_for_a_later_run():
    (result,) = _run(RIG + """
const map = new Map();
const held = check.open({ projectId: "Proj", label: "prompt edit" });
const asker = check.currentCutoff();
run();
const later = check.open({ projectId: "Proj", label: "prompt edit" });
map.set("Proj::s", { pending: Promise.resolve(), saveAgain: true, saveItem: later });
const skip = (row) => !!(row?.saveItem && check.heldFor(row.saveItem, asker));
let done = false;
drafts.promptSavesSettled(map, { skip }).then(() => { done = true; });
await settle();
let plain = false;
drafts.promptSavesSettled(map).then(() => { plain = true; });
await settle();
out.push({ done, plain, heldItem: held.held() });
""")
    assert result["done"] is True
    assert result["plain"] is False
    assert result["heldItem"] is False


def test_a_view_pane_click_with_nothing_pending_holds_until_the_join_answer():
    """Audit finding 2: a mounted tab's View pane Run with nothing pending marks its
    cutoff at the click; the join answer adopts it, and the pin ends it."""
    (result,) = _run(RIG + """
const sealed = check.seal();
const hold = check.holdUntilJoin();
const edit = check.open({ projectId: "Proj", label: "tab edit" });
const heldBeforeAsk = edit.held();
deliver({ type: "cutoff_join_ask", submission: "s9", page_id: "page-A" });
await settle();
const joined = sentOf("cutoff_join").length;
const heldAfterAsk = edit.held();
hold.settle("queued");
fire(10000);
const heldAfterQueued = edit.held();
deliver({ type: "cutoff_bound", submission: "s9", projects: ["Proj"] });
deliver({ type: "cutoff_pinned", submission: "s9", projects: ["Proj"] });
await settle();
const heldAfterPin = edit.held();
// Not queued: the hold ends at once.
const other = check.holdUntilJoin();
const second = check.open({ projectId: "Proj", label: "tab edit" });
const secondHeld = second.held();
other.settle("refused");
out.push({ pending: sealed.pending, heldBeforeAsk, joined, heldAfterAsk, heldAfterQueued, heldAfterPin,
    secondHeld, secondAfter: second.held(), cutoffs: check.holdStats().cutoffs });
""")
    assert result["pending"] is False
    assert result["heldBeforeAsk"] is True and result["joined"] == 1
    assert result["heldAfterAsk"] is True and result["heldAfterQueued"] is True  # adopted: no 10 s end
    assert result["heldAfterPin"] is False
    assert result["secondHeld"] is True and result["secondAfter"] is False
    assert result["cutoffs"] == 1          # the adopted one lives until its run ends


def test_a_queued_view_pane_run_whose_ask_never_comes_ends_after_ten_seconds():
    (result,) = _run(RIG + """
const hold = check.holdUntilJoin();
const edit = check.open({ projectId: "Proj", label: "tab edit" });
hold.settle("unconfirmed");
const before = edit.held();
fire(10000);
out.push({ before, after: edit.held() });
""")
    assert result == {"before": True, "after": False}


def test_a_gesture_passed_as_its_own_diagnostics_inherits_its_cutoff():
    """Audit finding 6: the editor hands a live gesture on as diagnostics (no
    `cutoffGesture`), and session diagnostics off leave `gestureId` empty."""
    (result,) = _run(RIG + """
const gesture = { gestureId: "", gestureKind: "drag", coalescedCount: 1 };
write("first", { diagnostics: gesture });
await settle();
const submission = run();
write("second", { diagnostics: gesture });
const other = { gestureId: "", gestureKind: "drag", coalescedCount: 1 };
write("stranger", { diagnostics: other });
await finish("first");
await settle();
out.push({ ran: [...ran], held: queue.heldCount() });
""")
    assert result["ran"] == ["first", "second"]
    assert result["held"] == 1          # the other gesture's write waits for the pin


def test_switching_back_to_a_project_holds_its_new_edits_again():
    (result,) = _run(RIG + """
run();
check.releaseHolds("project_switch", "Proj");
const whileAway = check.open({ projectId: "Proj", label: "edit" }).held();
check.resumeHoldsFor("Proj");
const back = check.open({ projectId: "Proj", label: "edit" }).held();
out.push({ whileAway, back });
""")
    assert result == {"whileAway": False, "back": True}


def test_a_frozen_edit_keeps_its_expected_value_when_the_text_is_reverted():
    """Audit finding 4: A in flight, B typed, Run freezes B, revert to A, A's ack:
    B is sent expecting the stored A, not null, and the current text follows."""
    (result,) = _run(RIG + """
drafts.setPromptDraftCutoff(() => check);
const map = new Map();
const key = "Proj::S::p1";
check.registerHost({ rowItems: (after) => drafts.promptDraftCutoffItems(map, after) });
const bodies = [];
const answers = [];
const save = (edit) => { bodies.push(JSON.parse(JSON.stringify(edit))); return new Promise((r) => answers.push(r)); };
drafts.touchPromptDraft(map, key, { documents: { main: { shown: { t: 0 }, value: { t: 1 } } } });
const pending = drafts.savePromptDraft(map, key, save);
drafts.touchPromptDraft(map, key, { documents: { main: { value: { t: 2 } } } });
drafts.savePromptDraft(map, key, save);
check.seal({ withId: true });
drafts.touchPromptDraft(map, key, { documents: { main: { value: { t: 1 } } } });
drafts.savePromptDraft(map, key, save);
answers.shift()({ status: "acknowledged", value: { documents: { main: { t: 1 } }, attachments: {} } });
await settle();
answers.shift()?.({ status: "acknowledged", value: { documents: { main: { t: 2 } }, attachments: {} } });
await settle();
out.push({ bodies: bodies.map((b) => b.documents.main) });
""")
    bodies = result["bodies"]
    assert bodies[0] == {"expected": {"t": 0}, "value": {"t": 1}}
    assert bodies[1] == {"expected": {"t": 1}, "value": {"t": 2}}


# -- Staging (Phase 3): a local cutoff for + Queue --------------------------------------------

STAGE = RIG + """
const project = (projectId, label = "edit", extra = {}) => check.open({ projectId, label, ...extra });
const ok = (handle) => { const { token } = send("POST", `${P}/scenes/S/mutations`, handle.headers()); reply(token, 200); handle.end(); };
const watch = (stage) => { const box = { value: null }; stage.settled().then((r) => { box.value = r; }); return box; };
"""


def test_a_stage_waits_only_for_its_project_s_earlier_edits_and_holds_its_later_ones():
    (result,) = _run(STAGE + """
const other = project("Other", "other edit");
const own = project("Proj", "queue edit", { unit: true });
const scene = project("Proj", "scene create", { unit: true });
const sync = check.openFor("POST", `${P}/assets/sync`);
const replace = project("Proj", "asset replace", { unit: true });
const earlier = project("Proj", "clip move");
const stage = check.stageSeal({ projectId: "Proj", own, exclude: [scene] });
const box = watch(stage);
await settle();
const waiting = box.value;
const later = project("Proj", "later");
const otherLater = project("Other", "other later");
ok(earlier);
await settle();
const settled = box.value;
const heldBeforeEnd = { later: later.held(), otherLater: otherLater.held() };
stage.end();
out.push({ waiting, settled, heldBeforeEnd, laterAfterEnd: later.held(), syncHeld: sync.held(),
    sentItems: sentOf("cutoff_items").length, n: stage.n === check.currentCutoff() });
""")
    assert result["waiting"] is None               # it waits for the clip move only
    assert result["settled"] == {"failed": [], "gone": ""}
    assert result["heldBeforeEnd"] == {"later": True, "otherLater": False}
    assert result["laterAfterEnd"] is False
    assert result["syncHeld"] is False
    assert result["sentItems"] == 0                # the server is never told
    assert result["n"] is True


def test_a_left_edit_a_stage_names_is_told_by_the_stage_alone():
    """Exit wait (audit H1): + Queue staged behind an edit, then Leave anyway, then the
    edit is refused. The stage's refusal ("Not queued: ...") names it and marks it told;
    the teller does not tell it again."""
    (result,) = _run(STAGE + """
const notes = [];
cut.installOutcomeTeller(check, (title) => notes.push(title));
const edit = project("Proj", "scene duration");
const stage = check.stageSeal({ projectId: "Proj" });
check.markLeft([edit.id]);
const a = send("POST", `${P}/scenes/S/mutations`, edit.headers()); reply(a.token, 409); edit.end();
const result = await stage.settled();
await settle();
out.push({ failed: result.failed.map(cut.toldText), notes });
""")
    assert result == {"failed": ["Scene duration was not saved"], "notes": []}


def test_a_stage_reports_refused_and_unconfirmed_edits_and_ignores_later_ones():
    (result,) = _run(STAGE + """
const resolution = project("Proj", "scene resolution");
const reference = project("Proj", "reference edit");
const stage = check.stageSeal({ projectId: "Proj" });
project("Proj", "later");                                  // never settles: not waited for
const a = send("POST", `${P}/scenes/S/mutations`, resolution.headers()); reply(a.token, 409); resolution.end();
const b = send("POST", `${P}/scenes/S/mutations`, reference.headers()); reply(b.token, 0); reference.end();
deliver({ type: "cutoff_outcome", id: reference.id, outcome: "unknown", code: "lost" });
const result = await stage.settled();
out.push({ result, text: result.failed.map(cut.toldText) });
""")
    assert [entry["label"] for entry in result["result"]["failed"]] == ["scene resolution", "reference edit"]
    assert [entry["outcome"] for entry in result["result"]["failed"]] == ["refused", "unknown"]
    assert result["text"] == ["Scene resolution was not saved", "Reference edit could not be confirmed"]


def test_a_relisted_item_whose_request_ended_counts_as_unknown():
    """Audit M5: after a server restart nothing can confirm an item that was sent and
    whose request has ended; the stage does not wait for it forever."""
    (result,) = _run(STAGE + """
const sent = project("Proj", "clip move");
const s = send("POST", `${P}/scenes/S/mutations`, sent.headers()); reply(s.token, 0); sent.end();
const stage = check.stageSeal({ projectId: "Proj" });
const box = watch(stage);
await settle();
const before = box.value;
deliver({ type: "cutoff_ready", page_id: "page-B", resume: "s2", incarnation: "inc-2", ids,
    seq: 0, resumed: false, outcomes: [] });
await settle();
out.push({ before, after: box.value });
""")
    assert result["before"] is None
    assert result["after"]["gone"] == ""
    assert [(f["label"], f["outcome"]) for f in result["after"]["failed"]] == [("clip move", "unknown")]


def test_a_stage_ends_on_cancel_and_on_leaving_but_not_at_the_limit():
    (result,) = _run(STAGE + """
const pending = project("Proj", "clip move");
const first = check.stageSeal({ projectId: "Proj" });
const box = watch(first);
const later = project("Proj", "later");
const heldAtFirst = later.held();
fire(60000);                                              // the hold limit
await settle();
const afterLimit = { settled: box.value, laterHeld: later.held(), stats: check.holdStats() };
first.cancel();
await settle();
const cancelled = box.value;
const second = check.stageSeal({ projectId: "Proj" });
const box2 = watch(second);
check.releaseHolds("pagehide");
await settle();
out.push({ heldAtFirst, afterLimit, cancelled, left: box2.value });
""")
    assert result["heldAtFirst"] is True
    assert result["afterLimit"]["settled"] is None          # no time limit on the earlier edits
    assert result["afterLimit"]["laterHeld"] is False        # the later ones go
    assert result["afterLimit"]["stats"]["stageLimitReleases"] == 1
    assert result["afterLimit"]["stats"]["limitReleases"] == 0   # not the Run's stat (nit N3)
    assert result["cancelled"] == {"failed": [], "gone": "cancelled"}
    assert result["left"] == {"failed": [], "gone": "pagehide"}


def test_a_later_edit_sent_after_the_limit_may_be_in_the_job():
    (result,) = _run(STAGE + """
const pending = project("Proj", "clip move");
const stage = check.stageSeal({ projectId: "Proj" });
const quiet = stage.laterMayBeIn();
const later = project("Proj", "later");
fire(60000);
const unsent = stage.laterMayBeIn();                      // released but not sent yet
send("POST", `${P}/scenes/S/mutations`, later.headers());
out.push({ quiet, unsent, sent: stage.laterMayBeIn() });
""")
    assert result == {"quiet": False, "unsent": False, "sent": True}


def test_a_local_cutoff_survives_a_project_switch_an_identity_change_and_a_join():
    """Audit M3: a project switch's let-go and a new identity end a Run's holds, never a
    stage's; a tab's join answer never adopts it."""
    (result,) = _run(STAGE + """
const pending = project("Proj", "clip move");
const stage = check.stageSeal({ projectId: "Proj" });
const later = project("Proj", "later");
check.releaseHolds("project_switch", "Proj");
const afterSwitch = later.held();
deliver({ type: "cutoff_ready", page_id: "page-B", resume: "s2", incarnation: "inc-2", ids,
    seq: 0, resumed: false, outcomes: [] });
const afterIdentity = later.held();
deliver({ type: "cutoff_join_ask", submission: "s9" });
const afterJoin = later.held();
stage.end();
out.push({ afterSwitch, afterIdentity, afterJoin, afterEnd: later.held(),
    before: later.headers()["X-Sonder-Edit-Before"] ?? null });
""")
    assert result == {"afterSwitch": True, "afterIdentity": True, "afterJoin": True,
                      "afterEnd": False, "before": "s9"}


def test_a_stage_freezes_this_project_s_rows_only_and_names_a_refused_row_s_scene():
    """Audit L3, and miss 1: a running row's newer text is frozen at the click; another
    project's row is untouched; a refused row on screen settles refused, named by scene."""
    (result,) = _run(STAGE + """
drafts.setPromptDraftCutoff(() => check);
check.registerHost({ rowItems: (after, options) => drafts.promptDraftCutoffItems(rows, after,
    options?.stage ? { projectId: options.projectId, labelFor: (scene) => `prompt edit in ${scene}` } : undefined) });
const rows = new Map();
const doc = (text) => ({ text });
const set = (key, text) => drafts.touchPromptDraft(rows, key,
    { documents: { visual: { shown: doc("base"), value: doc(text) } } });
const mine = drafts.promptDraftKey("Proj", "Scene 2", "p1");
const theirs = drafts.promptDraftKey("Other", "S", "p1");
const refused = drafts.promptDraftKey("Proj", "Scene 3", "p2");
let release;
const held = new Promise((r) => { release = r; });
// As the host's save: its slot sends under the row's item.
const save = (_edit, row) => { const item = row.cutoffAdopt;
    return held.then((value) => { if (item) { const t = send("POST", `${P}/scenes/S/mutations`, item.headers());
        reply(t.token, 200); } return value; }); };
set(mine, "AA"); void drafts.savePromptDraft(rows, mine, save);
set(mine, "EE FF"); void drafts.savePromptDraft(rows, mine, save);
set(theirs, "X"); void drafts.savePromptDraft(rows, theirs, save);
set(theirs, "Y"); void drafts.savePromptDraft(rows, theirs, save);
set(refused, "R"); rows.get(refused).error = "refused";
const stage = check.stageSeal({ projectId: "Proj" });
const box = watch(stage);
const mineFrozen = (rows.get(mine).frozen || []).map((f) => JSON.stringify(f.value).includes("EE FF"));
const theirsFrozen = (rows.get(theirs).frozen || []).length;
await settle();
const waiting = box.value;
release(true);
await settle();
out.push({ mineFrozen, theirsFrozen, waiting, failed: box.value?.failed.map(cut.toldText) });
""")
    assert result["mineFrozen"] == [True]
    assert result["theirsFrozen"] == 0
    assert result["waiting"] is None                  # the frozen text is still saving
    assert result["failed"] == ["Prompt edit in Scene 3 was not saved"]


def test_leaving_the_page_asks_while_a_staged_job_waits():
    """Audit L-1: `beforeunload` counts waiting stages as well as held edits."""
    (result,) = _run(STAGE + """
const listeners = {};
const target = { addEventListener: (type, fn) => { listeners[type] = fn; }, removeEventListener() {} };
cut.installHoldLeaving(check, target);
const ask = () => { let asked = false; listeners.beforeunload({ preventDefault() { asked = true; } }); return asked; };
const quiet = ask();
const pending = project("Proj", "clip move");
const stage = check.stageSeal({ projectId: "Proj" });
const waiting = ask();
ok(pending);
await settle();
const settled = ask();
stage.end();
out.push({ quiet, waiting, settled });
""")
    assert result == {"quiet": False, "waiting": True, "settled": False}
