"""The page half of Run Marks the Cutoff (Part 1.2): `run_cutoff.js`, its channel
(`run_cutoff_channel.js`), the queue's items (`project_mutation_queue.js`) and the
draft rows (`prompt_edit_intent.js`), driven under node with a fake WebSocket."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "web" / "js"

PRELUDE = """
const cut = await import(%(cutoff)s);
const chan = await import(%(channel)s);
const { ProjectMutationQueue } = await import(%(queue)s);
const drafts = await import(%(drafts)s);
const sockets = [];
class FakeWS {
    constructor(url) { this.url = url; this.readyState = 1; this.sent = []; sockets.push(this);
        queueMicrotask(() => this.onopen?.()); }
    send(text) { this.sent.push(JSON.parse(text)); }
    close() { this.readyState = 3; }
}
let clock = 1000;
const now = () => clock;
let n = 0;
const mintId = () => `id-${++n}`;
const timers = [];
const make = () => cut.createRunCutoff({ socketFactory: FakeWS, now, mintId, log: () => {},
    setTimer: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimer: () => {} });
const check = make();
check._start();
await Promise.resolve();
const ws = sockets[0];
const deliver = (message) => ws.onmessage({ data: JSON.stringify(message) });
const ids = Array.from({ length: 12 }, (_, i) => `s${i + 1}`);
const ready = (extra = {}) => deliver({ type: "cutoff_ready", page_id: "page-A", resume: "secret",
    incarnation: "inc-1", ids, seq: 0, resumed: false, outcomes: [], ...extra });
const sentOf = (type) => ws.sent.filter((message) => message.type === type);
const P = "/api/sonder-editor/project/Proj";
const send = (method, url, headers) => {
    const h = new Headers(headers || {});
    const token = check.observeSend(method, url, h);
    return { token, headers: Object.fromEntries(h.entries()) };
};
const reply = (token, status, contentType = "application/json") =>
    check.observeReply(token, status ? { status, headers: new Headers({ "Content-Type": contentType }) } : null);
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const out = [];
"""


def _run(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    script = PRELUDE % {
        "cutoff": json.dumps((JS / "run_cutoff.js").as_uri()),
        "channel": json.dumps((JS / "run_cutoff_channel.js").as_uri()),
        "queue": json.dumps((JS / "project_mutation_queue.js").as_uri()),
        "drafts": json.dumps((JS / "prompt_edit_intent.js").as_uri()),
    } + body + '\nconsole.log("RESULT=" + JSON.stringify(out));\n'
    result = subprocess.run([node, "--input-type=module"], input=script, cwd=ROOT, capture_output=True,
                            encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


# -- the seal -----------------------------------------------------------------------------

def test_nothing_pending_seals_nothing_and_an_open_item_is_listed_with_a_pool_id():
    (empty, sealed, items, hello) = _run("""
ready();
out.push(check.seal());
const handle = check.open({ projectId: "Proj", label: "clip move" });
out.push(check.seal());
out.push(sentOf("cutoff_items"));
out.push(ws.sent[0]);
""")
    assert empty == {"submission": None, "pending": False}
    assert sealed == {"submission": "s1", "pending": True}
    assert items == [{"type": "cutoff_items", "submission": "s1", "seq": 1, "items": [
        {"id": "id-2", "kind": "write", "label": "clip move", "project": "Proj", "state": "open"}]}]
    assert hello["type"] == "cutoff_hello" and hello["open_sent"] == []


def test_with_id_a_seal_with_nothing_pending_takes_a_pool_id_and_lists_nothing():
    """Part 2.3: the canvas and the App seal `withId`, so their runs share one
    submission (and its pin) even with nothing pending; a plain seal takes no id."""
    (plain, pooled, items) = _run("""
ready();
out.push(check.seal());
out.push(check.seal({ withId: true }));
out.push(sentOf("cutoff_items").length);
""")
    assert plain == {"submission": None, "pending": False}
    assert pooled == {"submission": "s1", "pending": False}
    assert items == 0


def test_settled_items_are_left_out_and_items_of_every_project_are_listed():
    (listed,) = _run("""
ready();
const a = check.open({ projectId: "A", label: "x" });
const b = check.open({ projectId: "B", label: "y", unit: true });
const done = check.open({ projectId: "A", label: "z" });
const { token } = send("POST", `${P}/scenes/S/mutations`, done.headers());
reply(token, 200);
done.end();
check.seal();
out.push(sentOf("cutoff_items")[0].items.map((item) => [item.project, item.kind]));
""")
    assert listed == [["A", "write"], ["B", "unit"]]


def test_more_than_512_items_throws_and_a_stale_ping_stamps_a_page_id_without_a_list():
    (thrown, stale, lists) = _run("""
ready();
for (let i = 0; i < 513; i += 1) check.open({ label: "x" });
try { check.seal(); out.push(""); } catch (error) { out.push(error.message); }
const fresh = make();
fresh._start();
await Promise.resolve();
const socket = sockets[1];
socket.onmessage({ data: JSON.stringify({ type: "cutoff_ready", page_id: "page-B", resume: "r",
    incarnation: "i", ids, seq: 0, resumed: false, outcomes: [] }) });
fresh.open({ label: "x" });
clock += 30000;
out.push(fresh.seal());
out.push(socket.sent.filter((m) => m.type === "cutoff_items").length);
""")
    assert thrown == "Sonder could not record this run's pending edits (too many)"
    assert stale["pending"] is True and stale["submission"].startswith("page.")
    assert lists == 0


def test_a_host_that_throws_fails_the_seal_closed():
    (message,) = _run("""
ready();
check.open({ label: "x" });
check.registerHost({ commitFocused() { throw new Error("boom"); } });
try { check.seal(); out.push("sealed"); } catch (error) { out.push(error.message); }
""")
    assert message == "boom"


# -- settling and reporting ------------------------------------------------------------------

def test_a_plain_item_settles_on_its_2xx_and_reports_every_change_once_known():
    (states, outcome) = _run("""
ready();
const item = check.open({ projectId: "Proj", label: "x" });
check.seal();
const { token } = send("POST", `${P}/scenes/S/mutations`, item.headers());
reply(token, 200);
item.end();
out.push(sentOf("cutoff_state").map((m) => m.state));
out.push(item.outcome());
""")
    assert states == ["sent", "sent_ended"]
    assert outcome == "committed"


def test_a_lost_reply_reports_sent_never_sent_ended_and_waits_for_the_server():
    (states, settled, after) = _run("""
ready();
const item = check.open({ label: "x" });
const { token } = send("POST", `${P}/queue`, item.headers());
reply(token, 0);
out.push(sentOf("cutoff_state").map((m) => m.state));
item.end();
out.push(item.settled());
deliver({ type: "cutoff_outcome", id: item.id, outcome: "committed", code: "" });
out.push(item.outcome());
""")
    # Unknown to the server before: the lost reply subscribes it with `sent`.
    assert states == ["sent"]
    assert settled is False
    assert after == "committed"


def test_a_unit_settles_only_after_end_with_every_ordinal_answered_and_reports_writes():
    (before, afterEnd, message) = _run("""
ready();
const unit = check.open({ label: "undo", unit: true });
check.seal();
const w1 = cut.writeFor(unit), w2 = cut.writeFor(unit);
const a = send("PUT", `${P}/scenes/S/restore`, unit.headers(w1));
const b = send("POST", `${P}/scenes/S/mutations`, unit.headers(w2));
reply(a.token, 200); reply(b.token, 200);
out.push(unit.settled());
unit.end();
out.push(unit.outcome());
out.push(sentOf("cutoff_state").at(-1));
""")
    assert before is False
    assert afterEnd == "committed"
    assert message["state"] == "sent_ended" and message["writes"] == 2


def test_a_seal_between_two_writes_of_a_unit_lists_the_unit():
    (listed,) = _run("""
ready();
const unit = check.open({ label: "drop", unit: true });
const a = send("POST", `${P}/scenes/S/mutations`, unit.headers(cut.writeFor(unit)));
reply(a.token, 200);
check.seal();
out.push(sentOf("cutoff_items")[0].items.map((item) => [item.id, item.state]));
""")
    assert listed == [["id-2", "sent"]]


# -- ordinals: write slots ------------------------------------------------------------------

def test_a_write_slot_takes_its_ordinal_at_its_first_run_reading_send_and_keeps_it():
    (result,) = _run("""
ready();
const unit = check.open({ label: "undo", unit: true });
check.seal();
const restore = cut.writeFor(unit);
const never = cut.writeFor(unit);
const cleanup = cut.writeFor(unit);
// The restore-token POST is not run-reading: its placeholder is not an ordinal.
const token = send("POST", `${P}/scenes/S/restore-token`, unit.headers(restore));
const put = send("PUT", `${P}/scenes/S/restore`, unit.headers(restore));
const resend = send("PUT", `${P}/scenes/S/restore`, unit.headers(restore));
unit.headers(never);
const clean = send("POST", `${P}/scenes/S/mutations`, unit.headers(cleanup));
reply(put.token, 409); reply(resend.token, 200); reply(clean.token, 200);
unit.end();
out.push({ tokenWrite: token.headers["x-sonder-edit-write"], tokenSeen: token.token,
    put: put.headers["x-sonder-edit-write"], resend: resend.headers["x-sonder-edit-write"],
    clean: clean.headers["x-sonder-edit-write"], writes: sentOf("cutoff_state").at(-1).writes,
    noOrdinal: (() => { try { unit.headers(); return ""; } catch (e) { return e.message; } })() });
""")
    assert result["tokenWrite"].startswith("slot:") and result["tokenSeen"] is None
    assert result["put"] == result["resend"] == "1"
    assert result["clean"] == "2"
    assert result["writes"] == 2
    assert result["noOrdinal"] == "A unit's write needs its ordinal (run cutoff)"


# -- reservations ------------------------------------------------------------------------------

def test_a_reservation_is_idempotent_per_gesture_and_adopted_from_a_copy_until_it_ends():
    (result,) = _run("""
ready();
const gesture = { gestureId: "g1", gestureKind: "deleteScene" };
const copy = { gestureId: "g1" };
const first = check.reserveFor(gesture, { label: "scene delete" });
const again = check.reserveFor(gesture, {});
const adoptedFromCopy = check.adopt(copy);
const headers = check.adopt(copy).headers(check.adopt(copy).writeSlot());
first.end();
out.push({ same: first === again, adopted: adoptedFromCopy === first, unit: first.unit,
    header: headers["X-Sonder-Edit-Id"] === first.id, write: headers["X-Sonder-Edit-Write"],
    afterEnd: check.adopt(copy), outcome: first.outcome() });
""")
    assert result["same"] and result["adopted"] and result["unit"]
    assert result["header"] and result["write"].startswith("slot:")
    assert result["afterEnd"] is None
    # Ended with nothing sent: a reservation that wrote nothing is skipped.
    assert result["outcome"] == "skipped"


# -- R4: a new identity re-lists what was sent ----------------------------------------------

def test_an_identity_change_relists_sent_items_as_sent_ended():
    """R4: an item sent under a lost identity is re-listed; one that has ended as
    `sent_ended` (with a unit's `writes`), one still running as `sent`, so the server
    waits for its end instead of settling a unit on the writes it saw (audit L1)."""
    (listed, hello) = _run("""
ready();
const item = check.open({ label: "x" });
send("POST", `${P}/queue`, item.headers());
const unit = check.open({ label: "u", unit: true });
const write = unit.writeSlot();
send("POST", `${P}/scenes/S/mutations`, unit.headers(write));
const running = check.open({ label: "r", unit: true });
send("POST", `${P}/scenes/S/mutations`, running.headers(running.writeSlot()));
item.end(); unit.end();
deliver({ type: "cutoff_ready", page_id: "page-B", resume: "s2", incarnation: "inc-2", ids,
    seq: 0, resumed: false, outcomes: [] });
check.seal();
out.push(sentOf("cutoff_items").at(-1).items.map((it) => [it.label, it.state, it.writes ?? null]));
out.push(check.pageId());
""")
    assert listed == [["x", "sent_ended", None], ["u", "sent_ended", 1], ["r", "sent", None]]
    assert hello == "page-B"


# -- R5: a verified no-op -----------------------------------------------------------------------

def test_a_verified_noop_ends_noop_ended_and_commits():
    (state, outcome) = _run("""
ready();
const item = check.open({ label: "prompt identity" });
check.seal();
item.noop();
item.end();
out.push(sentOf("cutoff_state").at(-1).state);
out.push(item.outcome());
""")
    assert state == "noop_ended"
    assert outcome == "committed"


# -- the floor (R10) ------------------------------------------------------------------------------

def test_an_untagged_send_outside_the_helper_opens_a_floor_item_and_the_helper_never_doubles():
    (counts, patched, shared) = _run("""
ready();
const raw = send("POST", `${P}/queue`, {});
reply(raw.token, 200);
const helperItem = check.openFloor("POST", `${P}/references/mutations`);
const s1 = send("POST", `${P}/references/mutations`, { ...helperItem.headers(), "X-Sonder-Write-Path": "shared" });
reply(s1.token, 409);
const s2 = send("POST", `${P}/references/mutations`, { ...helperItem.headers(), "X-Sonder-Write-Path": "shared" });
reply(s2.token, 200);
helperItem.end();
const untaggedShared = send("POST", `${P}/queue`, { "X-Sonder-Write-Path": "shared" });
out.push(check.floorCounts());
out.push(!!raw.headers["x-sonder-edit-id"]);
out.push(untaggedShared.token);
""")
    assert counts == {"helper": 1, "patch": 1}
    assert patched is True
    assert shared is None


def test_relay_publishes_and_exports_are_not_run_reading_on_the_canvas():
    (tokens,) = _run("""
ready();
out.push([send("POST", `${P}/control_changes`, {}).token, send("PUT", `${P}/widget_state`, {}).token,
    send("POST", `${P}/render_timeline`, {}).token, send("GET", `${P}/scenes`, {}).token]);
""")
    assert tokens == [None, None, None, None]


# -- the channel -----------------------------------------------------------------------------------

def test_the_channel_pool_refills_below_eight_and_takes_ids_only_while_the_ping_is_fresh():
    (result,) = _run("""
ready({ ids: ["a", "b", "c", "d", "e", "f", "g", "h"] });
const taken = check.channel.takeId();
const refills = sentOf("cutoff_refill").length;
clock += 26000;
const stale = check.channel.takeId();
deliver({ type: "cutoff_ping" });
const fresh = check.channel.takeId();
out.push({ taken, refills, stale, fresh });
""")
    assert result == {"taken": "a", "refills": 1, "stale": None, "fresh": "b"}


def test_acks_drop_resend_and_replace_a_message_after_repeated_errors():
    (result,) = _run("""
const dropped = [];
const channel = chan.createCutoffChannel({ url: "ws://x", WebSocketImpl: FakeWS, now, log: () => {},
    setTimer: () => 0, clearTimer: () => {}, onDropped: (m) => dropped.push(m.type) });
channel.start();
await Promise.resolve();
const socket = sockets.at(-1);
const msg = (m) => socket.onmessage({ data: JSON.stringify(m) });
msg({ type: "cutoff_ready", page_id: "p", resume: "r", incarnation: "i", ids, seq: 0, resumed: false });
channel.send({ type: "cutoff_state", id: "x", state: "sent" });
channel.send({ type: "cutoff_release", submission: "s" });
const before = socket.sent.length;
msg({ type: "cutoff_ack", seq: 1, result: "gap" });
const afterGap = socket.sent.length - before;
for (let i = 0; i < 4; i += 1) msg({ type: "cutoff_ack", seq: 1, result: "error" });
const filler = socket.sent.at(-2);
for (const result of ["unknown_type", "ignored"]) msg({ type: "cutoff_ack", seq: result === "unknown_type" ? 1 : 2, result });
out.push({ afterGap, dropped, filler, outbox: channel.outboxSize() });
""")
    assert result["afterGap"] == 2
    assert result["dropped"] == ["cutoff_state"]
    assert result["filler"] == {"type": "cutoff_skip", "seq": 1}
    assert result["outbox"] == 0


def test_gap_acks_for_copies_sent_before_a_resend_cost_one_resend():
    """Audit L3: every message past the missing number answers `gap`; resending the
    outbox for each made N gaps cost N resends of N messages."""
    (result,) = _run("""
const channel = chan.createCutoffChannel({ url: "ws://x", WebSocketImpl: FakeWS, now, log: () => {},
    setTimer: () => 0, clearTimer: () => {} });
channel.start();
await Promise.resolve();
const socket = sockets.at(-1);
const msg = (m) => socket.onmessage({ data: JSON.stringify(m) });
msg({ type: "cutoff_ready", page_id: "p", resume: "r", incarnation: "i", ids, seq: 0, resumed: false });
for (let i = 0; i < 5; i += 1) channel.send({ type: "cutoff_state", id: `x${i}`, state: "sent" });
const before = socket.sent.length;
for (let seq = 2; seq <= 5; seq += 1) msg({ type: "cutoff_ack", seq, result: "gap" });
const afterGaps = socket.sent.length - before;
channel.send({ type: "cutoff_state", id: "late", state: "sent" });
msg({ type: "cutoff_ack", seq: 6, result: "gap" });
out.push({ afterGaps, afterNew: socket.sent.length - before - afterGaps });
""")
    assert result["afterGaps"] == 5  # one resend of the five
    assert result["afterNew"] == 7  # the new message, then one resend of all six


def test_a_socket_that_never_answers_its_hello_is_dropped_by_the_watchdog():
    """Audit L3: open, hello sent, no `cutoff_ready`: without this every Run stamped a
    `page.` id for as long as the socket stayed open."""
    (result,) = _run("""
let t = 0;
const wd = [];
const channel = chan.createCutoffChannel({ url: "ws://x", WebSocketImpl: FakeWS, now: () => t,
    log: () => {}, setTimer: (fn, ms) => { wd.push({ fn, ms }); return wd.length; },
    clearTimer: () => {} });
channel.start();
await Promise.resolve();
const first = sockets.at(-1);
const hello = first.sent.map((m) => m.type);
t += 31000;
// The watchdog, then what it schedules (the reconnect), a bounded number of steps.
for (let i = 0; i < wd.length && i < 4; i += 1) wd[i].fn();
await Promise.resolve();
out.push({ hello, dropped: first.readyState === 3, reconnected: sockets.length > 1 });
""")
    assert result["hello"] == ["cutoff_hello"]
    assert result["dropped"] is True
    assert result["reconnected"] is True


def test_a_dropped_item_list_fails_its_submission_instead_of_waiting():
    """Audit L3: a `cutoff_items` the server could not apply after repeated errors is
    replaced by a list that is not one, which the server settles failed at once."""
    (result,) = _run("""
ready();
const item = check.open({ label: "x" });
check.seal();
const list = sentOf("cutoff_items")[0];
for (let i = 0; i < 4; i += 1) deliver({ type: "cutoff_ack", seq: list.seq, result: "error" });
const lists = sentOf("cutoff_items");
out.push({ count: lists.length, last: lists.at(-1).items, submission: lists.at(-1).submission === list.submission });
item.end();
""")
    assert result["last"] is None
    assert result["submission"] is True


def test_a_resume_keeps_the_outbox_and_renumbers_after_the_servers_seq():
    (result,) = _run("""
const channel = chan.createCutoffChannel({ url: "ws://x", WebSocketImpl: FakeWS, now, log: () => {},
    setTimer: (fn) => { timers.push(fn); return 1; }, clearTimer: () => {} });
channel.start();
await Promise.resolve();
let socket = sockets.at(-1);
socket.onmessage({ data: JSON.stringify({ type: "cutoff_ready", page_id: "p", resume: "r", incarnation: "i", ids, seq: 0, resumed: false }) });
channel.send({ type: "cutoff_state", id: "a", state: "sent" });
channel.send({ type: "cutoff_state", id: "b", state: "sent" });
socket.onclose();
timers.at(-1)();
await Promise.resolve();
socket = sockets.at(-1);
const hello = socket.sent[0];
socket.onmessage({ data: JSON.stringify({ type: "cutoff_ready", page_id: "p", resume: "r", incarnation: "i", ids, seq: 1, resumed: true }) });
out.push({ hello, resent: socket.sent.slice(1).filter((m) => m.type === "cutoff_state") });
""")
    assert result["hello"]["resume"] == "r"
    assert result["resent"] == [{"type": "cutoff_state", "id": "b", "state": "sent", "seq": 2}]


# -- the queue's items --------------------------------------------------------------------------------

def test_a_queue_slot_opens_its_item_at_enqueue_and_ends_it_when_it_settles():
    (result,) = _run("""
ready();
const queue = new ProjectMutationQueue({ cutoff: () => check });
let release;
const blocker = queue.enqueue({ key: "a", run: () => new Promise((r) => { release = r; }) });
const seen = [];
const slot = queue.enqueue({ key: "b", cutoff: { label: "clip move" }, projectId: "Proj",
    run: (_intent, diagnostics) => { seen.push(diagnostics.cutoffItem.id); return "ok"; } });
const listed = check.seal();
const items = sentOf("cutoff_items")[0].items.map((item) => item.label);
await tick();
release();
await blocker; await slot;
await Promise.resolve();
out.push({ items, listed: listed.pending, ran: seen.length, unsettled: check.unsettledCount(),
    state: check.itemById(seen[0]).state() });
""")
    assert result["items"] == ["clip move"]
    assert result["ran"] == 1
    # Never sent: it ended unsent and settled refused locally (a sealed run fails).
    assert result["unsettled"] == 0


def test_a_merge_keeps_one_item_a_reservation_never_merges_and_a_seal_stops_merges():
    """Plain run-reading writes of one key coalesce into one slot and one item. A
    write that brings its own reservation gets a slot of its own: merged, its item
    would end unsent and fail a sealed Run (audit L5). After a seal nothing merges
    into a slot the Run waits for."""
    (result,) = _run("""
ready();
const queue = new ProjectMutationQueue({ cutoff: () => check });
check.registerQueue(queue);
let release;
const blocker = queue.enqueue({ key: "a", run: () => new Promise((r) => { release = r; }) });
const merge = (a, b) => ({ ...a, ...b });
const ran = [];
const run = (intent) => { ran.push(Object.keys(intent).sort().join("")); return 1; };
const first = queue.enqueue({ key: "k", intent: { x: 1 }, merge, cutoff: { label: "lane" }, run });
const merged = queue.enqueue({ key: "k", intent: { w: 1 }, merge, cutoff: { label: "lane" }, run });
const afterMerge = queue.cutoffItems().length;
const gesture = { gestureId: "g", gestureKind: "x" };
const reserved = check.reserveFor(gesture, {});
const second = queue.enqueue({ key: "k", intent: { y: 1 }, merge, cutoff: { label: "lane" },
    diagnostics: { cutoffReservation: reserved }, run });
const withReservation = queue.cutoffItems().length;
const { submission } = check.seal();
const third = queue.enqueue({ key: "k", intent: { z: 1 }, merge, cutoff: { label: "lane" }, run });
const afterSeal = queue.cutoffItems().length;
reserved.end();
await tick();
release();
await Promise.all([blocker, first, merged, second]);
await tick();
// Part 2.4: the write made after the seal waits for the run's pin.
const beforePin = [...ran];
deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
deliver({ type: "cutoff_pinned", submission, projects: ["Proj"] });
await third;
out.push({ afterMerge, withReservation, afterSeal, ran, beforePin, reservedSlot: queue.cutoffItems().length });
""")
    assert result["afterMerge"] == 1  # two writes, one slot, one item
    assert result["withReservation"] == 2  # the reserved write did not merge
    assert result["afterSeal"] == 3  # a new slot after the seal, not a merge
    assert result["beforePin"] == ["wx", "y"]
    assert result["ran"] == ["wx", "y", "z"]


def test_an_inline_write_takes_its_own_write_slot_and_gives_the_slot_back():
    (result,) = _run("""
ready();
const queue = new ProjectMutationQueue({ cutoff: () => check });
const writes = [];
await queue.enqueue({ key: "undo", cutoff: { label: "undo", unit: true },
    run: async (_intent, diagnostics, ownerToken) => {
        const own = diagnostics.cutoffWrite;
        await queue.enqueue({ key: "refs", ownerToken, diagnostics,
            run: (_i, inner) => { writes.push(inner.cutoffWrite === own ? "shared" : "own"); } });
        writes.push(diagnostics.cutoffWrite === own ? "restored" : "lost");
    } });
out.push(writes);
""")
    assert result == ["own", "restored"]



def test_an_inline_repair_under_a_plain_slot_never_settles_the_slot_item():
    """Audit M1: the refused-history finalize runs its repairs inline in the slot
    that resolves the history. They get items of their own, so the slot's plain item
    stays unsettled until the slot's own write, and a Run sealed between the repair's
    2xx and that write lists it."""
    (result,) = _run("""
ready();
const queue = new ProjectMutationQueue({ cutoff: () => check });
let slotItem, repairItem, listed, between;
let main;
const done = queue.enqueue({ key: "edit", cutoff: { label: "clip move" }, projectId: "Proj",
    run: async (_intent, diagnostics, ownerToken) => {
        slotItem = diagnostics.cutoffItem;
        await queue.enqueue({ key: "repair", ownerToken, diagnostics, projectId: "Proj",
            cutoff: { label: "undo repair" },
            run: (_i, inner) => {
                repairItem = inner.cutoffItem;
                const { token } = send("POST", `${P}/scenes/S/mutations`, cutoffHeaders(inner));
                reply(token, 200);
            } });
        between = { slot: slotItem.state(), back: diagnostics.cutoffItem === slotItem };
        listed = check.seal();
        main = send("POST", `${P}/scenes/S/mutations`, cutoffHeaders(diagnostics));
        reply(main.token, 409);
    } });
const cutoffHeaders = (d) => cut.cutoffHeadersFor(d);
await done;
await tick();
out.push({ distinct: repairItem !== slotItem, repair: repairItem.outcome(), between,
    pending: listed.pending, slot: slotItem.outcome() });
""")
    assert result["distinct"] is True
    assert result["repair"] == "committed"
    assert result["between"] == {"slot": "open", "back": True}
    assert result["pending"] is True  # the Run waits for the slot's own write
    assert result["slot"] == "refused"


def test_a_slot_that_throws_after_a_verified_noop_does_not_end_committed():
    """Audit M5: an Undo unit whose Reference step was already held (`noop()`) and
    whose restore then failed before it was sent must not read committed: the slot's
    run threw, so the unit ends by what it sent (nothing: skipped)."""
    (result,) = _run("""
ready();
const queue = new ProjectMutationQueue({ cutoff: () => check });
let item;
const done = queue.enqueue({ key: "undo", cutoff: { label: "undo", unit: true }, projectId: "Proj",
    run: async (_intent, diagnostics) => {
        item = diagnostics.cutoffItem;
        item.noop();
        throw new Error("restore token refused");
    } });
await done.catch(() => {});
await tick();
let other;
await queue.enqueue({ key: "refs", cutoff: { label: "x" },
    run: (_i, d) => { other = d.cutoffItem; other.noop(); return 1; } });
out.push({ unit: item.outcome(), noop: other.outcome(), unsettled: check.unsettledCount() });
""")
    assert result["unit"] == "skipped"
    assert result["noop"] == "committed"  # a no-op whose slot did not throw still commits
    assert result["unsettled"] == 0

# -- drafts --------------------------------------------------------------------------------------------

DRAFT_RIG = """
ready();
drafts.setPromptDraftCutoff(() => check);
const map = new Map();
const key = "Proj::scene";
const queue = new ProjectMutationQueue({ cutoff: () => check });
check.registerQueue(queue);
check.registerHost({ rowItems: (after) => drafts.promptDraftCutoffItems(map, after) });
const releases = [];
const sent = [];
const save = (edit, row) => queue.enqueue({ key: "save", coalesce: false, cutoffItem: row.cutoffAdopt,
    run: (_i, diagnostics) => {
        sent.push({ t: edit.documents.a.value.t, item: diagnostics.cutoffItem?.id || "" });
        return new Promise((r) => { releases.push(r); });
    } }).then(() => ({ status: "acknowledged" }));
const type = (t) => drafts.touchPromptDraft(map, key, { documents: { a: { shown: null, value: { t } } } });
const saveNow = () => drafts.savePromptDraft(map, key, save);
const settle = async () => { for (let i = 0; i < 6; i += 1) await tick(); };
const releaseNext = async () => { releases.shift()?.(); await settle(); };
"""


def test_text_typed_after_run_waits_for_the_pin_and_the_runs_save_carries_only_what_was_before():
    """Type A (its save in flight), Run, type B: the save the run waits for carries A
    only; B's save waits until the run's pin (Part 2.4), never riding on A's."""
    (result,) = _run(DRAFT_RIG + """
type(1);
const saving = saveNow();
await settle();
const { submission } = check.seal();
const listed = sentOf("cutoff_items")[0]?.items?.length || 0;
type(2);
saveNow();
await releaseNext();           // A acknowledged
const afterA = sent.map((entry) => entry.t);
const heldNow = queue.heldCount();
deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
await settle();
const afterBound = sent.map((entry) => entry.t);
deliver({ type: "cutoff_pinned", submission, projects: ["Proj"] });
await settle();
const afterPin = sent.map((entry) => entry.t);
await releaseNext();
await saving;
out.push({ listed, afterA, heldNow, afterBound, afterPin });
""")
    assert result["listed"] == 1          # A's save item
    assert result["afterA"] == [1]        # B did not go before the pin
    assert result["heldNow"] == 1
    assert result["afterBound"] == [1]    # bound but not pinned: still held
    assert result["afterPin"] == [1, 2]


def test_text_typed_before_run_behind_a_running_save_is_frozen_and_sent_as_it_was():
    """Type A (in flight), type B (waiting), Run, type C: the run waits for A and for
    B exactly as it was at the click; C's save waits for the pin. A second Run before
    the pin freezes C on its own."""
    (result,) = _run(DRAFT_RIG + """
type(1);
const saving = saveNow();
await settle();
type(2);
saveNow();
const first = check.seal();
const listedFirst = sentOf("cutoff_items")[0].items.length;
type(3);
saveNow();
const second = check.seal();
const listedSecond = sentOf("cutoff_items")[1]?.items?.length || 0;
type(4);
saveNow();
await releaseNext();          // A
await releaseNext();          // B (frozen for Run 1)
const beforePins = sent.map((entry) => entry.t);
for (const { submission } of [first, second]) {
    deliver({ type: "cutoff_bound", submission, projects: ["Proj"] });
}
deliver({ type: "cutoff_pinned", submission: first.submission, projects: ["Proj"] });
await settle();
await releaseNext();          // C (frozen for Run 2)
const afterFirstPin = sent.map((entry) => entry.t);
deliver({ type: "cutoff_pinned", submission: second.submission, projects: ["Proj"] });
await settle();
await releaseNext();
await saving;
const items = sent.map((entry) => entry.item);
out.push({ listedFirst, listedSecond, beforePins, afterFirstPin, all: sent.map((entry) => entry.t),
    distinctItems: new Set(items).size, rowFrozen: (map.get(key)?.frozen || []).length });
""")
    assert result["listedFirst"] == 2     # A's save and B frozen
    assert result["listedSecond"] == 3    # A and B still unsettled, and C frozen for Run 2
    # C was typed after Run 1: it waits for Run 1's pin; Run 2 waits for it.
    assert result["beforePins"] == [1, 2]
    assert result["afterFirstPin"] == [1, 2, 3]
    assert result["all"] == [1, 2, 3, 4]  # D waited for Run 2's pin
    assert result["distinctItems"] == 4
    assert result["rowFrozen"] == 0


def test_a_refused_row_on_screen_is_listed_once_per_seal_as_never_sent():
    (result,) = _run("""
ready();
drafts.setPromptDraftCutoff(() => check);
const map = new Map();
drafts.touchPromptDraft(map, "k", { documents: { a: { shown: null, value: { t: 1 } } } });
await drafts.savePromptDraft(map, "k", () => ({ status: "refused", message: "no" }));
check.registerHost({ rowItems: (after) => drafts.promptDraftCutoffItems(map, after) });
check.seal();
const listed = sentOf("cutoff_items")[0].items.map((item) => [item.label, item.state]);
out.push({ listed, unsettled: check.unsettledCount(), last: sentOf("cutoff_state").at(-1).state });
""")
    assert result["listed"] == [["prompt edit", "open"]]
    assert result["unsettled"] == 0
    assert result["last"] == "unsent_ended"


def test_a_draft_item_names_the_project_of_its_row():
    """Audit L2: a draft's item holds only the Editors of its own project; an item
    with no project would hold (or fail) every Editor of the Run."""
    (result,) = _run("""
ready();
drafts.setPromptDraftCutoff(() => check);
const map = new Map();
const key = drafts.promptDraftKey("Proj", "S", "p1");
drafts.touchPromptDraft(map, key, { documents: { a: { shown: null, value: { t: 1 } } } });
await drafts.savePromptDraft(map, key, () => ({ status: "refused", message: "no" }));
check.registerHost({ rowItems: (after) => drafts.promptDraftCutoffItems(map, after) });
check.seal();
out.push(sentOf("cutoff_items")[0].items.map((item) => item.project));
""")
    assert result == ["Proj"]

def test_a_draft_never_sent_and_never_refused_is_not_listed():
    """Audit M2: text recorded but not committed (an IME composition the seal leaves
    alone, a box whose blur did not commit) is not a pre-click edit; listing it would
    fail the Run as "not saved"."""
    (result,) = _run("""
ready();
drafts.setPromptDraftCutoff(() => check);
const map = new Map();
drafts.touchPromptDraft(map, "k", { documents: { a: { shown: null, value: { t: 1 } } } });
check.registerHost({ rowItems: (after) => drafts.promptDraftCutoffItems(map, after) });
const sealed = check.seal();
out.push({ pending: sealed.pending, lists: sentOf("cutoff_items").length });
""")
    assert result == {"pending": False, "lists": 0}


# -- Part 1.4: the Sonder App's session items, Exit's wait and the teller -------------------

def test_an_sdk_seal_lists_session_items_with_their_scope_and_category():
    (listed,) = _run("""
ready();
check.open({ projectId: "Proj", label: "Controls change", category: "controls", scope: "session" });
check.open({ projectId: "Proj", label: "clip move" });
check.seal({ kind: "sdk" });
const message = sentOf("cutoff_items")[0];
out.push({ kind: message.kind, items: message.items.map((item) => [item.label, item.scope || "", item.category || ""]) });
""")
    assert listed == {"kind": "sdk", "items": [["Controls change", "session", "controls"], ["clip move", "", ""]]}


def test_a_session_route_floor_item_is_session_scoped():
    (sdk, canvas, exit_left) = _run("""
ready();
send("PUT", "/api/sonder-editor/sdk/session/abc/controls", {});
send("PUT", "/api/sonder-editor/sdk/session/abc/values", {});
check.seal({ kind: "sdk" });
out.push(sentOf("cutoff_items")[0].items.map((item) => [item.label, item.scope || ""]));
check.seal();
out.push(sentOf("cutoff_items")[1].items.map((item) => item.label));
let left = null;
check.whenSettled({ onProgress: (n) => { left = n; } });
out.push(left);
""")
    assert sdk == [["controls", "session"]]
    # An App Generate never seals its values saves: its body carries every value, so a
    # lost save cannot hold or fail its takes (audit finding 4). Exit still waits for it.
    assert canvas == ["controls", "editor values"]
    assert exit_left == 2


def test_a_controls_write_marked_not_run_reading_opens_no_floor_item():
    (tokens, listed) = _run("""
ready();
const quiet = send("PUT", "/api/sonder-editor/sdk/session/abc/controls", { [cut.HEADER_NOT_RUN_READ]: "1" });
const loud = send("PUT", "/api/sonder-editor/sdk/session/abc/controls", {});
out.push([quiet.token === null, loud.token !== null]);
check.seal({ kind: "sdk" });
out.push(sentOf("cutoff_items")[0].items.length);
""")
    assert tokens == [True, True]
    assert listed == 1


def test_when_settled_counts_down_resolves_with_the_failures_and_marks_them_told():
    (progress, told, again) = _run("""
ready();
const progress = [];
const ok = check.open({ projectId: "Proj", label: "clip move" });
const bad = check.open({ projectId: "Proj", label: "scene delete" });
ok.markSent(); bad.markSent(); ok.end(); bad.end();
const watch = check.whenSettled({ onProgress: (left) => progress.push(left) });
let result = null;
watch.promise.then((list) => { result = list; });
deliver({ type: "cutoff_outcome", id: ok.id, outcome: "committed", code: "" });
await tick();
deliver({ type: "cutoff_outcome", id: bad.id, outcome: "refused", code: "project_busy" });
await tick();
out.push(progress);
out.push(result.map((entry) => [entry.label, entry.outcome, entry.code]));
out.push(check.takeUntold().length);
""")
    assert progress[0] == 2 and progress[-1] == 0
    assert told == [["scene delete", "refused", "project_busy"]]
    assert again == 0  # told once


def test_leave_anyway_abandons_the_wait_with_the_unsettled_labels():
    (pending, resolved) = _run("""
ready();
const slow = check.open({ projectId: "Proj", label: "timeline edit" });
slow.markSent();
const watch = check.whenSettled();
let resolved = null;
watch.promise.then((list) => { resolved = list; });
out.push(watch.pending());
watch.abandon();
await tick();
out.push(resolved);
""")
    assert pending == ["timeline edit"] and resolved == []


def test_abandon_returns_only_the_failures_of_its_own_wait():
    (abandoned, still_untold) = _run("""
ready();
// A refusal from earlier in the session, never told (the editor was open).
const earlier = check.open({ projectId: "Proj", label: "clip move" });
earlier.markSent(); earlier.end();
deliver({ type: "cutoff_outcome", id: earlier.id, outcome: "refused", code: "x" });
await tick();
// The Exit wait: one edit fails during it, one is still saving at Leave anyway.
const during = check.open({ projectId: "Proj", label: "scene delete" });
const slow = check.open({ projectId: "Proj", label: "timeline edit" });
during.markSent(); during.end(); slow.markSent();
const watch = check.whenSettled();
deliver({ type: "cutoff_outcome", id: during.id, outcome: "refused", code: "y" });
await tick();
out.push(watch.abandon().map((entry) => entry.label));
out.push(check.takeUntold().map((entry) => entry.label));
""")
    # Audit finding 2: Leave anyway names this Exit's edits, not the session's old failures.
    assert abandoned == ["scene delete"]
    assert still_untold == ["clip move"]


def test_a_scoped_wait_watches_only_its_project_and_leaves_uploads_out():
    """Exit wait (EW 1.1): canvas and tab Exit wait for their editor's project only,
    and never for an upload (`excludedFromStage`), as today's Exit never did."""
    (pending, left, entries, done_before, done_after) = _run("""
ready();
const edit = check.open({ projectId: "Proj", label: "timeline edit" });
const other = check.open({ projectId: "Other", label: "clip move" });
const upload = check.open({ projectId: "Proj", label: "asset replace" });
const sync = check.open({ projectId: "Proj", label: "media sync" });
[edit, other, upload, sync].forEach((h) => h.markSent());
const counts = [];
const watch = check.whenSettled({ projectId: "Proj", exclude: cut.excludedFromStage,
    onProgress: (n) => counts.push(n) });
out.push(watch.pending());
out.push(counts.slice(-1)[0]);
out.push(watch.pendingEntries().map((entry) => [entry.id === edit.id, entry.label]));
out.push(watch.isDone());
edit.reply(1, "ok"); edit.end();
await tick();
out.push(watch.isDone());
""")
    assert pending == ["timeline edit"]
    assert left == 1
    assert entries == [[True, "timeline edit"]]
    assert done_before is False and done_after is True


def test_until_ended_stops_counting_a_lost_reply_and_the_default_still_waits():
    """Exit wait (EW 1.1): the canvas never waits on a lost reply's outcome (its page
    stays and tells it); the App's page-wide wait still waits for it."""
    (scoped_done, plain_done, plain_after) = _run("""
ready();
const lost = check.open({ projectId: "Proj", label: "timeline edit" });
lost.markSent();
const scoped = check.whenSettled({ projectId: "Proj", untilEnded: true });
const plain = check.whenSettled();
lost.reply(1, "lost"); lost.end();
await tick();
out.push(scoped.isDone());
out.push(plain.isDone());
deliver({ type: "cutoff_outcome", id: lost.id, outcome: "committed", code: "" });
await tick();
out.push(plain.isDone());
""")
    assert scoped_done is True
    assert plain_done is False and plain_after is True


def test_a_scoped_wait_settles_only_its_own_relisted_items():
    """Exit wait (EW 1.1): the re-list step settles an item sent under a lost identity
    as unknown; a scoped wait does that only for items in its scope."""
    (own, other) = _run("""
ready();
const mine = check.open({ projectId: "Proj", label: "timeline edit" });
const theirs = check.open({ projectId: "Other", label: "clip move" });
mine.markSent(); theirs.markSent(); mine.end(); theirs.end();
check.itemById(mine.id);
// A server restart: a new incarnation re-lists both, and neither is in its outcomes.
deliver({ type: "cutoff_ready", page_id: "page-A", resume: "secret2", incarnation: "inc-2", ids,
    seq: 0, resumed: false, outcomes: [] });
await tick();
check.whenSettled({ projectId: "Proj" });
await tick();
out.push(check.itemById(mine.id)?.outcome?.() || "");
out.push(check.itemById(theirs.id)?.outcome?.() || "");
""")
    assert own == "unknown"
    assert other == ""


def test_the_teller_tells_a_refusal_once_only_when_no_editor_shows_its_project():
    (told,) = _run("""
ready();
const notes = [];
let open = true;
check.registerHost({ openOn: (project) => open && (!project || project === "Proj") });
cut.installOutcomeTeller(check, (title, detail) => notes.push(title));
const shown = check.open({ projectId: "Proj", label: "clip move" });
shown.markSent(); shown.end();
deliver({ type: "cutoff_outcome", id: shown.id, outcome: "refused", code: "x" });
await tick();
// Made while the editor was open, settled after it closed (Exit): told once.
const after = check.open({ projectId: "Proj", label: "scene delete" });
const trim = check.open({ projectId: "Proj", label: "clip trim" });
after.markSent(); after.end(); trim.markSent(); trim.end();
open = false;
deliver({ type: "cutoff_outcome", id: after.id, outcome: "unknown", code: "page_gone" });
await tick();
deliver({ type: "cutoff_outcome", id: after.id, outcome: "unknown", code: "page_gone" });
await tick();
deliver({ type: "cutoff_outcome", id: trim.id, outcome: "committed", code: "" });
await tick();
out.push(notes);
""")
    assert told == ["Scene delete could not be confirmed"]


def test_the_teller_tells_what_leave_anyway_left_once_whatever_its_owner_and_the_open_editor():
    """Exit wait (EW1-4/5/6, audit H2, M2): the items Leave anyway left are told when
    they settle other than committed, also with the project open again and for items
    with no owner (prompt saves, gallery, jobs); a gesture dropped unsent is "not saved";
    a committed one says nothing; an item not left keeps today's rule."""
    (told,) = _run("""
ready();
const notes = [];
check.registerHost({ openOn: (project) => !project || project === "Proj" });   // reopened on Proj
cut.installOutcomeTeller(check, (title, detail) => notes.push([title, detail]));
const refused = check.open({ projectId: "Proj", label: "scene duration", owner: {} });
const prompt = check.open({ projectId: "Proj", label: "prompt edit" });
const dropped = check.open({ projectId: "Proj", label: "scene delete", unit: true });
const saved = check.open({ projectId: "Proj", label: "clip move" });
const notLeft = check.open({ projectId: "Proj", label: "clip trim" });
for (const h of [refused, prompt, saved, notLeft]) h.markSent();
check.markLeft([refused.id, prompt.id, dropped.id, saved.id]);
refused.end(); prompt.end(); dropped.end(); saved.end(); notLeft.end();
deliver({ type: "cutoff_outcome", id: refused.id, outcome: "refused", code: "x" });
deliver({ type: "cutoff_outcome", id: prompt.id, outcome: "unknown", code: "lost" });
deliver({ type: "cutoff_outcome", id: saved.id, outcome: "committed", code: "" });
deliver({ type: "cutoff_outcome", id: notLeft.id, outcome: "refused", code: "x" });
await tick();
deliver({ type: "cutoff_outcome", id: refused.id, outcome: "refused", code: "x" });
await tick();
out.push(notes);
""")
    assert sorted(title for title, _ in told) == ["Prompt edit could not be confirmed", "Scene delete was not saved",
                                                  "Scene duration was not saved"]
    assert {detail for _, detail in told} == {"It was still saving when you left the editor."}


def test_the_teller_leaves_a_write_made_with_no_editor_open_to_its_own_surface():
    (told,) = _run("""
ready();
const notes = [];
check.registerHost({ openOn: () => false });
cut.installOutcomeTeller(check, (title) => notes.push(title));
// A node card's gallery write on the canvas: the gallery tells its own refusal.
const card = check.open({ projectId: "Proj", label: "asset delete" });
card.markSent(); card.end();
deliver({ type: "cutoff_outcome", id: card.id, outcome: "refused", code: "x" });
await tick();
out.push(notes);
""")
    # Audit finding 3: never told twice.
    assert told == []


def test_the_page_channel_url_follows_the_page_scheme():
    (urls,) = _run("""
out.push([
    cut.pageChannelUrl((p) => `/api${p}`, { href: "http://127.0.0.1:8188/sonder-editor/tab/x" }),
    cut.pageChannelUrl((p) => p, { href: "https://host.example/app" }),
]);
""")
    assert urls == ["ws://127.0.0.1:8188/api/sonder-editor/ws?role=page", "wss://host.example/sonder-editor/ws?role=page"]


# -- Phase 1b.2: a mounted tab's check -------------------------------------------------------

TAB = """
const tabCheck = cut.createRunCutoff({ socketFactory: FakeWS, now, mintId, log: () => {}, reportAll: true,
    setTimer: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimer: () => {} });
tabCheck._start();
await Promise.resolve();
const tws = sockets[sockets.length - 1];
const tdeliver = (message) => tws.onmessage({ data: JSON.stringify(message) });
const tready = (extra = {}) => tdeliver({ type: "cutoff_ready", page_id: "page-T", resume: "secret",
    incarnation: "inc-1", ids, seq: 0, resumed: false, outcomes: [], ...extra });
const tsent = (type) => tws.sent.filter((message) => message.type === type);
"""


def test_a_tab_reports_every_item_with_its_label_when_it_opens():
    (states,) = _run(TAB + """
tready();
const item = tabCheck.open({ projectId: "Proj", label: "prompt edit" });
item.end();
out.push(tsent("cutoff_state").map((m) => [m.state, m.label || ""]));
""")
    # Known from its open: the end is reported too, the label only once.
    assert states == [["open", "prompt edit"], ["unsent_ended", ""]]


def test_a_canvas_check_still_reports_only_what_it_listed():
    (states,) = _run("""
ready();
const item = check.open({ projectId: "Proj", label: "x" });
item.end();
out.push(sentOf("cutoff_state").length);
""")
    assert states == 0


def test_a_tab_binds_on_every_ready_and_unbinds_when_asked():
    (counts,) = _run(TAB + """
const ackAll = () => { for (const m of [...tws.sent]) if (Number.isInteger(m.seq)) tdeliver({ type: "cutoff_ack", seq: m.seq, result: "ok" }); };
// One message per number: a bind sent during the ready may also go out in its resend.
const binds = () => new Set(tsent("cutoff_bind").map((m) => m.seq)).size;
const counts = [];
tabCheck.bindTab({ projectId: "Proj", hostId: "H", sessionId: "tab-1" });
tready(); ackAll(); counts.push(binds());
let mark = binds();
tready({ resumed: true, seq: 99 }); ackAll(); counts.push(binds() - mark);
tabCheck.unbindTab(); ackAll();
mark = binds();
tready({ resumed: true, seq: 99 }); ackAll(); counts.push(binds() - mark);
counts.push(tsent("cutoff_unbind").map((m) => [m.project_id, m.host_id, m.session_id]));
out.push(counts);
""")
    # Bound before the first ready (queued; the ready clears the old identity's
    # outbox and binds again), once more per ready, none after the unbind.
    assert counts[0] >= 1
    assert counts[1] == 1
    assert counts[2] == 0
    assert counts[3] == [["Proj", "H", "tab-1"]]


def test_an_ask_is_answered_with_the_tabs_unsettled_items():
    (joins,) = _run(TAB + """
tready();
const open = tabCheck.open({ projectId: "Proj", label: "prompt edit" });
const done = tabCheck.open({ projectId: "Proj", label: "clip move" });
done.end();
tdeliver({ type: "cutoff_join_ask", submission: "c1.x.1.y", project_id: "Proj", host_id: "H" });
out.push(tsent("cutoff_join").map((m) => [m.submission, (m.items || []).map((i) => [i.id === open.id, i.state, i.label])]));
""")
    assert joins == [["c1.x.1.y", [[True, "open", "prompt edit"]]]]


def test_an_ask_with_nothing_unsettled_answers_empty_without_touching_the_queues():
    (joins, sealed) = _run(TAB + """
tready();
let sealedCount = 0;
tabCheck.registerQueue({ sealCoalescing: () => { sealedCount += 1; } });
tdeliver({ type: "cutoff_join_ask", submission: "c1.x.1.y" });
out.push(tsent("cutoff_join").map((m) => m.items));
out.push(sealedCount);
""")
    assert joins == [[]]
    assert sealed == 0


def test_an_ask_commits_focused_fields_and_seals_coalescing_when_something_is_pending():
    (joins, sealed) = _run(TAB + """
tready();
let sealedCount = 0;
tabCheck.registerQueue({ sealCoalescing: () => { sealedCount += 1; } });
tabCheck.registerHost({ commitFocused: () => { tabCheck.open({ projectId: "Proj", label: "prompt edit" }); } });
tdeliver({ type: "cutoff_join_ask", submission: "c1.x.1.y" });
out.push(tsent("cutoff_join").map((m) => m.items.map((i) => i.label)));
out.push(sealedCount);
""")
    assert joins == [["prompt edit"]]
    assert sealed == 1


def test_a_draining_tab_unbinds_only_once_everything_settled():
    (before, after) = _run(TAB + """
tready();
tabCheck.bindTab({ projectId: "Proj", hostId: "H", sessionId: "tab-1" });
const item = tabCheck.open({ projectId: "Proj", label: "x" });
const { token } = (() => { const h = new Headers(item.headers()); return { token: tabCheck.observeSend("POST", `${P}/queue`, h) }; })();
tabCheck.unbindTabWhenSettled();
out.push(tsent("cutoff_unbind").length);
tabCheck.observeReply(token, { status: 200, headers: new Headers({ "Content-Type": "application/json" }) });
item.end();
await tick();
out.push(tsent("cutoff_unbind").length);
""")
    assert before == 0
    assert after == 1


def test_a_draining_tab_waits_for_a_save_still_queued_behind_another():
    """1b.2 audit finding 1: a save waiting behind a running one has no item yet; the
    host's `busy()` keeps the page bound until it is sent and settled."""
    (first, second, third, unbound) = _run(TAB + """
tready();
tabCheck.bindTab({ projectId: "Proj", hostId: "H", sessionId: "tab-1" });
let waiting = true;
let unboundCalls = 0;
tabCheck.unbindTabWhenSettled({ busy: () => waiting, onUnbound: () => { unboundCalls += 1; } });
await new Promise(r => setTimeout(r, 300));
out.push(tsent("cutoff_unbind").length);
// The waiting save is sent now: its item opens before the busy flag clears.
const item = tabCheck.open({ projectId: "Proj", label: "prompt edit" });
waiting = false;
await new Promise(r => setTimeout(r, 300));
out.push(tsent("cutoff_unbind").length);
const h = new Headers(item.headers());
const token = tabCheck.observeSend("POST", `${P}/queue`, h);
tabCheck.observeReply(token, { status: 200, headers: new Headers({ "Content-Type": "application/json" }) });
item.end();
await tick();
out.push(tsent("cutoff_unbind").length);
out.push(unboundCalls);
""")
    assert (first, second, third, unbound) == (0, 0, 1, 1)


# -- a mounted tab's run (Phase 1b.3) -----------------------------------------------------

def test_join_run_lists_this_pages_open_items_into_the_tabs_submission():
    (joined, empty, missing) = _run("""
ready();
const handle = check.open({ projectId: "Proj", label: "clip move" });
check.joinRun("c1.tab.1.aa");
out.push(sentOf("cutoff_join"));
handle.end();
check.joinRun("c1.tab.2.bb");
out.push(sentOf("cutoff_join").slice(-1));
try { check.joinRun(""); out.push("no throw"); } catch (error) { out.push(error.message); }
""")
    assert joined == [{"type": "cutoff_join", "submission": "c1.tab.1.aa", "seq": 1, "items": [
        {"id": "id-2", "kind": "write", "label": "clip move", "project": "Proj", "state": "open"}]}]
    assert empty[0]["submission"] == "c1.tab.2.bb" and empty[0]["items"] == []
    assert missing == "Sonder could not record this run's pending edits"
