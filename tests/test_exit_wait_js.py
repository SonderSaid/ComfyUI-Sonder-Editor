"""The one Exit wait (`web/js/exit_wait.js`, Exit wait and opening window, Phase 1),
driven under node with fake watches and a fake notifier."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

PRELUDE = """
const ew = await import(%(module)s);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// Watches over one shared set of pending items, like `whenSettled` over the page.
const pending = new Map();
const watches = [];
const openWatch = ({ onProgress }) => {
    let done = false, resolve;
    const promise = new Promise((r) => { resolve = r; });
    const watch = { promise, isDone: () => done,
        pendingEntries: () => [...pending].map(([id, label]) => ({ id, label })),
        abandon: () => { if (!done) { done = true; resolve([]); } return []; },
        check() { if (done) return; onProgress(pending.size); if (!pending.size) { done = true; resolve(watch.told || []); } } };
    watches.push(watch);
    watch.check();
    return watch;
};
const add = (id, label) => { pending.set(id, label); watches.forEach((w) => w.check()); };
const settle = (id) => { pending.delete(id); watches.forEach((w) => w.check()); };
// A notifier that records what a user would see.
const shown = [];
let live = null;
const notify = (opts) => {
    const handle = { message: opts.message, actions: opts.actions, dismissed: false,
        alive: () => !handle.dismissed, update: (o) => { handle.message = o.message; shown.push(o.message); },
        dismiss: () => { handle.dismissed = true; } };
    shown.push(opts.message);
    live = handle;
    return handle;
};
const leaveAnyway = () => live.actions.find((a) => a.label === "Leave anyway").fn();
const out = [];
"""


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = PRELUDE % {"module": json.dumps((JS / "exit_wait.js").as_uri())} + body \
        + '\nconsole.log("RESULT=" + JSON.stringify(out));\n'
    result = subprocess.run([node, "--input-type=module"], input=script, cwd=ROOT, capture_output=True,
                            encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


def test_the_notice_shows_after_the_delay_counts_the_edit_and_ends_with_the_wait():
    (early, later, result, dismissed) = _run("""
add("a", "scene duration");
let result = null;
const run = ew.runExitWait({ openWatch, drain: async () => false, notify, delayMs: 40, repaintMs: 10 })
    .then((value) => { result = value; });
await sleep(15);
out.push(shown.slice());
await sleep(60);
out.push(shown.slice(-1)[0]);
settle("a");
await run;
out.push(result);
out.push(live.dismissed);
""")
    assert early == []
    assert later == "Saving 1 edit before closing…"
    assert result == {"leftAnyway": False, "unconfirmed": [], "told": []}
    assert dismissed is True


def test_a_fast_exit_shows_nothing():
    (seen,) = _run("""
await ew.runExitWait({ openWatch, drain: async () => false, notify, delayMs: 40 });
await sleep(60);
out.push(shown);
""")
    assert seen == []


def test_a_specific_wait_keeps_its_words_and_the_count_follows_the_items():
    (busy, counted, uncounted) = _run("""
let busy = "Saving prompt text before closing…";
add("a", "timeline edit"); add("b", "clip move");
let release;
const drained = new Promise((r) => { release = r; });
let passes = 0;
const run = ew.runExitWait({ openWatch, notify, delayMs: 10, repaintMs: 10, busyText: () => busy,
    drain: async () => { passes += 1; if (passes === 1) await drained; return false; } });
await sleep(40);
out.push(live.message);
busy = "";
await sleep(30);
out.push(live.message);
settle("a"); settle("b");
await sleep(30);
out.push(live.message);
release();
await run;
""")
    assert busy == "Saving prompt text before closing…"
    assert counted == "Saving 2 edits before closing…"
    # The drain is still busy with nothing counted.
    assert uncounted == "Saving edits before closing…"


def test_an_item_the_drain_pass_creates_is_watched():
    """Audit M2: a watch opened before the pass finds nothing and finishes; the item the
    pass creates (an item editor flushed on Exit) must still hold the wait."""
    (before, after) = _run("""
let done = false;
const run = ew.runExitWait({ openWatch, notify, delayMs: 1000,
    drain: async () => { if (!pending.has("x")) add("x", "clip start"); return false; } })
    .then(() => { done = true; });
await sleep(30);
out.push(done);
settle("x");
await run;
out.push(done);
""")
    assert before is False and after is True


def test_after_edits_runs_with_its_own_text_and_the_final_drain_runs_last():
    (order, phase) = _run("""
const order = [];
let phase = "";
await ew.runExitWait({ openWatch, notify, delayMs: 0, repaintMs: 5,
    drain: async () => { order.push("drain"); return false; },
    afterEdits: async ({ setText }) => { order.push("after"); setText("Waiting for Generate to start…");
        await sleep(30); phase = live.message; },
    finalDrain: async () => { order.push("final"); } });
out.push(order);
out.push(phase);
""")
    assert order == ["drain", "after", "final"]
    assert phase == "Waiting for Generate to start…"


def test_leave_anyway_ends_at_once_with_the_edits_still_saving():
    (result, dismissed, abandoned) = _run("""
add("a", "scene duration");
const run = ew.runExitWait({ openWatch, notify, delayMs: 5, repaintMs: 5,
    drain: () => new Promise(() => {}) });   // a save that never answers
await sleep(30);
leaveAnyway();
const result = await run;
out.push(result);
out.push(live.dismissed);
out.push(watches.every((w) => w.isDone()));
""")
    assert result == {"leftAnyway": True, "unconfirmed": [{"id": "a", "label": "scene duration"}], "told": []}
    assert dismissed is True
    assert abandoned is True


def test_leave_anyway_during_the_host_phase_skips_the_final_drain():
    (result, final_ran) = _run("""
let finalRan = false;
const run = ew.runExitWait({ openWatch, notify, delayMs: 0, repaintMs: 5,
    drain: async () => false,
    afterEdits: () => new Promise(() => {}),
    finalDrain: async () => { finalRan = true; } });
await sleep(30);
leaveAnyway();
out.push(await run);
out.push(finalRan);
""")
    assert result == {"leftAnyway": True, "unconfirmed": [], "told": []}
    assert final_ran is False


def test_a_failing_drain_pass_never_keeps_the_editor_open():
    (result,) = _run("""
out.push(await ew.runExitWait({ openWatch, notify, delayMs: 1000, log: () => {},
    drain: async () => { throw new Error("boom"); } }));
""")
    assert result == {"leftAnyway": False, "unconfirmed": [], "told": []}


def test_the_count_text():
    (texts,) = _run("""
out.push([0, 1, 2, 7].map(ew.exitWaitCountText));
""")
    assert texts == ["Saving edits before closing…", "Saving 1 edit before closing…",
                     "Saving 2 edits before closing…", "Saving 7 edits before closing…"]


def test_leave_anyway_during_a_later_drain_pass_still_names_what_was_saving():
    """Audit M1: the first watch finished, the second pass is busy with an edit made
    meanwhile (a panel box typed in), and Leave anyway comes then."""
    (result,) = _run("""
let passes = 0;
const run = ew.runExitWait({ openWatch, notify, delayMs: 0, repaintMs: 5,
    drain: async () => { passes += 1; if (passes === 1) return true; add("late", "prompt edit"); return new Promise(() => {}); } });
await sleep(40);
leaveAnyway();
out.push(await run);
""")
    assert result["leftAnyway"] is True
    assert result["unconfirmed"] == [{"id": "late", "label": "prompt edit"}]


def test_a_notice_the_author_closed_stays_closed_until_exit_is_pressed_again():
    """Audit L5: `alive()` false means the author closed it; a second Exit brings it back."""
    (counts,) = _run("""
add("a", "scene duration");
let control = null;
const run = ew.runExitWait({ openWatch, notify, delayMs: 0, repaintMs: 5, drain: async () => false,
    onControl: (c) => { control = c; } });
await sleep(30);
const first = shown.length;
live.dismiss();                       // the author closes it
await sleep(40);
const afterClose = shown.length;
control.reshow();                     // Exit pressed again
await sleep(10);
const afterReshow = shown.length;
settle("a"); await run;
out.push([first, afterClose, afterReshow]);
""")
    assert counts[0] == counts[1] and counts[2] == counts[1] + 1


def test_a_failing_host_phase_or_watch_never_traps_exit():
    """Audit L3: an exception in `afterEdits` or `openWatch` ends the wait; Exit goes on."""
    (result,) = _run("""
out.push(await ew.runExitWait({ notify, delayMs: 1000, log: () => {}, drain: async () => false,
    openWatch: () => { throw new Error("no watch"); },
    afterEdits: async () => { throw new Error("boom"); } }));
""")
    assert result == {"leftAnyway": False, "unconfirmed": [], "told": []}
