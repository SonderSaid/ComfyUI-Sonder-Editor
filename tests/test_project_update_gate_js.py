"""The one `project_updated` decision (web/js/project_update_gate.js) with the write ledger.

Write pipeline Phase 2 (G7-F01): an event converges unless it names a request id one of
the gate's owners sent, committed at the event's version, and adopted. Every undecided
state is bounded from the event's arrival. Fake timers; no DOM.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
GATE = (ROOT / "web/js/project_update_gate.js").as_uri()
LEDGER = (ROOT / "web/js/api_client.js").as_uri()

PRELUDE = f"""
const {{ createProjectUpdateGate }} = await import({json.dumps(GATE)});
const {{ createWriteLedger }} = await import({json.dumps(LEDGER)});
let clock = 0, seq = 0;
const timers = new Map();
const setTimer = (fn, ms) => {{ const id = ++seq; timers.set(id, {{ at: clock + ms, fn }}); return id; }};
const clearTimer = (id) => timers.delete(id);
const advance = (ms) => {{
  const end = clock + ms;
  for (;;) {{
    let next = null;
    for (const [id, t] of timers) if (t.at <= end && (!next || t.at < next[1].at)) next = [id, t];
    if (!next) break;
    timers.delete(next[0]); clock = next[1].at; next[1].fn();
  }}
  clock = end;
}};
const converged = [];
const makeGate = (ledger, owners, extra = {{}}) => createProjectUpdateGate({{
  projectId: () => "P", sameProject: (a, b) => a === b || (a === "P-uuid" && b === "P") || (a === "P" && b === "P-uuid"),
  owners: () => owners(), ledger, setTimer, clearTimer, now: () => clock,
  converge: ({{ modifiedAt, events }}) => converged.push({{ at: clock, modifiedAt, n: events.length }}),
  ...extra,
}});
const ev = (modified_at, request_id = "", project_id = "P") => ({{ type: "project_updated", project_id, modified_at, request_id }});
let n = 0;
const rid = () => `00000000-0000-4000-8000-${{String(++n).padStart(12, "0")}}`;
"""


def _run(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    out = subprocess.run(
        [node, "--input-type=module", "-e", PRELUDE + body],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_remote_event_converges_even_when_a_read_already_saw_its_version():
    # Case A: the version map is irrelevant now; no request id means someone else.
    result = _run("""
const ledger = createWriteLedger();
const gate = makeGate(ledger, () => []);
gate.receive(ev("v2"));
advance(249);
const before = converged.length;
advance(1);
console.log(JSON.stringify({ before, converged }));
""")
    assert result == {"before": 0, "converged": [{"at": 250, "modifiedAt": "v2", "n": 1}]}


def test_late_own_reply_does_not_converge():
    # Case B: the event beats the reply by 800 ms; the reply is applied.
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const id = rid();
ledger.mint(id, owner, "P");
gate.receive(ev("v2", id));
advance(800);
ledger.replied(id, { ok: true, version: "v2" });
ledger.adopt(id);
advance(20000);
console.log(JSON.stringify({ converged, pending: gate.pending() }));
""")
    assert result == {"converged": [], "pending": {"remote": 0, "waiting": 0}}


def test_lost_reply_converges_once():
    # Case D: committed, 502 to the page. Must still heal.
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const id = rid();
ledger.mint(id, owner, "P");
gate.receive(ev("v2", id));
advance(30);
ledger.replied(id, { ok: false });
advance(20000);
console.log(JSON.stringify({ converged }));
""")
    assert result == {"converged": [{"at": 280, "modifiedAt": "v2", "n": 1}]}


def test_hung_headers_converge_at_the_bound_not_before():
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const id = rid();
ledger.mint(id, owner, "P");
advance(5000);
gate.receive(ev("v2", id));
advance(14999);
const before = converged.length;
advance(1000);
console.log(JSON.stringify({ before, converged }));
""")
    # Bounded from the event's arrival (5000), not from the send.
    assert result == {"before": 0, "converged": [{"at": 20250, "modifiedAt": "v2", "n": 1}]}


def test_hung_body_converges_at_the_bound_and_a_broken_body_at_once():
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const hung = rid(), broken = rid();
ledger.mint(hung, owner, "P"); ledger.mint(broken, owner, "P");
ledger.replied(hung, { ok: true, version: "v2" });     // headers, body never ends
ledger.replied(broken, { ok: true, version: "v3" });   // headers, then the body errors
gate.receive(ev("v2", hung));
gate.receive(ev("v3", broken));
advance(1000);
ledger.failed(broken);                                  // the consumer saw the body fail
advance(250);
const afterBroken = converged.slice();
advance(13749);
const beforeBound = converged.length;
advance(251);
console.log(JSON.stringify({ afterBroken, beforeBound, converged }));
""")
    assert result["afterBroken"] == [{"at": 1250, "modifiedAt": "v3", "n": 1}]
    assert result["beforeBound"] == 1
    assert result["converged"][1] == {"at": 15250, "modifiedAt": "v2", "n": 1}


def test_previous_editors_write_after_reentry_is_remote():
    # Case C: the old editor's favorite lands after Exit and re-entry.
    result = _run("""
const ledger = createWriteLedger();
const oldEditor = ledger.createOwner("editor-1");
const id = rid();
ledger.mint(id, oldEditor, "P");
ledger.retireOwner(oldEditor);                          // Exit: destroy() retires it
const newEditor = ledger.createOwner("editor-2");
const gate = makeGate(ledger, () => [newEditor]);
ledger.replied(id, { ok: true, version: "v2" });
gate.receive(ev("v2", id));
advance(300);
console.log(JSON.stringify({ state: ledger.get(id).state, converged }));
""")
    assert result == {"state": "not_adopted", "converged": [{"at": 250, "modifiedAt": "v2", "n": 1}]}


def test_two_editors_on_one_page_each_see_the_others_write():
    # Case E: one canvas, two Editor nodes.
    result = _run("""
const ledger = createWriteLedger();
const a = ledger.createOwner("A"), b = ledger.createOwner("B");
const gateA = makeGate(ledger, () => [a]);
const convergedB = [];
const gateB = createProjectUpdateGate({ projectId: () => "P", owners: () => [b], ledger, setTimer, clearTimer,
  now: () => clock, converge: ({ modifiedAt }) => convergedB.push(modifiedAt) });
const id = rid();
ledger.mint(id, a, "P"); ledger.replied(id, { ok: true, version: "v2" }); ledger.adopt(id);
gateA.receive(ev("v2", id)); gateB.receive(ev("v2", id));
advance(300);
console.log(JSON.stringify({ a: converged, b: convergedB }));
""")
    assert result == {"a": [], "b": ["v2"]}


def test_reused_id_with_another_version_is_remote():
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const id = rid();
ledger.mint(id, owner, "P"); ledger.replied(id, { ok: true, version: "v2" }); ledger.adopt(id);
gate.receive(ev("v2", id));
gate.receive(ev("v9", id));
advance(300);
console.log(JSON.stringify({ converged }));
""")
    assert result == {"converged": [{"at": 250, "modifiedAt": "v9", "n": 1}]}


def test_deferred_adoption_is_settled_by_the_read_that_applies():
    result = _run("""
const ledger = createWriteLedger({ sameProject: (a, b) => a === b || (a + b === "PP-uuid") || (a + b === "P-uuidP") });
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const id = rid();
ledger.mint(id, owner, "P"); ledger.replied(id, { ok: true, version: "v2" });
ledger.defer(id, ["scenes"]);
gate.receive(ev("v2", id));
advance(2000);
ledger.readApplied(owner, "P", "scenes", "v1");        // older read: keeps waiting
const stillWaiting = gate.pending().waiting;
ledger.readApplied(owner, "P-uuid", "scenes", "v3");   // alias, newer: adopts
advance(20000);
console.log(JSON.stringify({ stillWaiting, state: ledger.get(id).state, converged }));
""")
    assert result == {"stillWaiting": 1, "state": "adopted", "converged": []}


def test_deferred_read_that_ends_or_is_never_served_converges():
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const ended = rid(), never = rid();
for (const [id, v] of [[ended, "v2"], [never, "v3"]]) {
  ledger.mint(id, owner, "P"); ledger.replied(id, { ok: true, version: v }); ledger.defer(id, ["scenes", "assets"]);
}
gate.receive(ev("v2", ended)); gate.receive(ev("v3", never));
advance(100);
ledger.readApplied(owner, "P", "scenes", "v3");        // both still wait for assets
ledger.readEnded(owner, "P", "assets");                // ends both: the stale breaker, a 404
const partial = converged.slice();
console.log(JSON.stringify({ partial: partial.length, states: [ledger.get(ended).state, ledger.get(never).state] }));
""")
    assert result == {"partial": 0, "states": ["not_adopted", "not_adopted"]}
    bound = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const id = rid();
ledger.mint(id, owner, "P"); ledger.replied(id, { ok: true, version: "v2" }); ledger.defer(id, ["assets"]);
gate.receive(ev("v2", id));
advance(14999); const before = converged.length; advance(300);
console.log(JSON.stringify({ before, converged }));
""")
    assert bound == {"before": 0, "converged": [{"at": 15250, "modifiedAt": "v2", "n": 1}]}


def test_deferred_adoption_across_exit_settles_at_once():
    result = _run("""
const ledger = createWriteLedger();
const editor = ledger.createOwner("editor");
const controller = ledger.createOwner("controller");
let owners = [controller, editor];
const gate = makeGate(ledger, () => owners);
const id = rid();
ledger.mint(id, editor, "P"); ledger.replied(id, { ok: true, version: "v2" }); ledger.defer(id, ["scenes"]);
gate.receive(ev("v2", id));
advance(500);
owners = [controller];
ledger.retireOwner(editor);
advance(250);
console.log(JSON.stringify({ converged }));
""")
    assert result == {"converged": [{"at": 750, "modifiedAt": "v2", "n": 1}]}


def test_continuous_remote_events_converge_once_per_max_wait():
    result = _run("""
const ledger = createWriteLedger();
const gate = makeGate(ledger, () => []);
for (let i = 0; i < 15; i += 1) { gate.receive(ev(`v${String(i).padStart(2, "0")}`)); advance(200); }
advance(2000);
console.log(JSON.stringify({ at: converged.map((c) => c.at), last: converged.at(-1).modifiedAt }));
""")
    # Events every 200 ms for 3 s: the trailing window never closes, so the cap fires.
    assert result == {"at": [1000, 2000, 3000], "last": "v14"}


def test_a_burst_over_600_ms_converges_once_and_a_remote_never_waits_for_an_own():
    result = _run("""
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
const own = [rid(), rid(), rid(), rid()];
for (const id of own) { ledger.mint(id, owner, "P"); }
for (let i = 0; i < 4; i += 1) {
  gate.receive(ev(`v${2 * i + 1}`, own[i])); advance(100);   // own, undecided
  gate.receive(ev(`v${2 * i + 2}`)); advance(100);            // remote, inside the own burst
}
advance(1000);
for (const [i, id] of own.entries()) { ledger.replied(id, { ok: true, version: `v${2 * i + 1}` }); ledger.adopt(id); }
advance(20000);
console.log(JSON.stringify({ converged }));
""")
    # Remote events at 100, 300, 500, 700 span 600 ms: one convergence, at the cap (100 + 1000)
    # or 250 ms after the last (950), whichever is first; the own ones never delay it.
    assert result == {"converged": [{"at": 950, "modifiedAt": "v8", "n": 4}]}


def test_eviction_and_coalesced_siblings_and_noop_versions():
    result = _run("""
const small = createWriteLedger({ cap: 2 });
const smallOwner = small.createOwner("editor");
const a = rid();
small.mint(a, smallOwner, "P"); small.mint(rid(), smallOwner, "P"); small.mint(rid(), smallOwner, "P");
const evicted = small.get(a);
const ledger = createWriteLedger();
const owner = ledger.createOwner("editor");
const gate = makeGate(ledger, () => [owner]);
ledger.mint(a, smallOwner, "P");                       // this ledger never saw a: unknown owner
const b = rid(), c = rid();
ledger.mint(b, owner, "P"); ledger.mint(c, owner, "P");
// Coalesced siblings settle from one result in any order: adoption wins.
ledger.replied(b, { ok: true, version: "v2" }); ledger.adopt(b); ledger.failed(b);
ledger.replied(c, { ok: false }); ledger.adopt(c);
// A no-op reply carrying the version another write committed adopts only itself.
const w = rid(), noop = rid();
ledger.mint(w, owner, "P"); ledger.replied(w, { ok: true, version: "v5" });
ledger.mint(noop, owner, "P"); ledger.replied(noop, { ok: true, version: "v5" }); ledger.adopt(noop);
gate.receive(ev("v1", a));
gate.receive(ev("v5", w));
advance(300);
const early = converged.length;
advance(15000);
console.log(JSON.stringify({ evicted, b: ledger.get(b).state, c: ledger.get(c).state,
  w: ledger.get(w).state, early, converged: converged.map((x) => x.modifiedAt) }));
""")
    assert result["evicted"] is None
    assert result["b"] == "adopted"
    assert result["c"] == "adopted"
    assert result["w"] == "not_adopted" or result["w"] == "replied"
    assert result["early"] == 1          # the evicted id is unknown: remote at once
    assert result["converged"] == ["v1", "v5"]   # the no-op did not adopt w: bound


def test_other_project_ignored_and_alias_duplicate_counts_once_and_cancel_stops():
    result = _run("""
const ledger = createWriteLedger();
const gate = makeGate(ledger, () => []);
gate.receive(ev("v2", "", "Other"));
gate.receive(ev("v3", "", "P"));
gate.receive(ev("v3", "", "P-uuid"));
advance(300);
const first = converged.slice();
gate.receive(ev("v4"));
gate.cancel();
advance(2000);
console.log(JSON.stringify({ first, total: converged.length }));
""")
    assert result == {"first": [{"at": 250, "modifiedAt": "v3", "n": 1}], "total": 1}
