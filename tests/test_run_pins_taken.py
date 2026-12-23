"""Run cutoff Phase 2, Part 2.3: pins are taken and read.

Plan: `Memories/plans/run-cutoff-phase2-2026-12.md`, *Part 2.3*. Every stamp binds a
submission; the pin worker (`run_cutoff.pin_work_once`) takes a run's pin once the read
would go ahead (the read's own calculation), publishes it, and lets it go on every
release path; the read gate returns the pin and never reads live for a stamped run.
The last tests run a real Editor over a real pin store.
"""
import asyncio
import importlib
import os
import threading
import time as real_time
import types
import uuid

import pytest

from server import cutoff_channel, run_cutoff, write_request
from server import sdk_runs as runs

import run_pin_fakes

EDITOR = "5"
PROJECT = "P"
TARGET = os.path.abspath(os.path.join(os.sep, "sonder-pin-tests", "P"))
DIR = run_cutoff.canonical_dir(TARGET)
TARGET2 = os.path.abspath(os.path.join(os.sep, "sonder-pin-tests", "Q"))
DIR2 = run_cutoff.canonical_dir(TARGET2)
HOST = "canvas-page:wf-tab:5"


def resolver(project):
    return {"P": TARGET, "Q": TARGET2}.get(project, "")


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    runs.reset_for_tests()
    c = Clock()
    monkeypatch.setattr(runs, "time", types.SimpleNamespace(time=c.time, monotonic=c.time, sleep=real_time.sleep))
    yield c
    runs.reset_for_tests()


@pytest.fixture
def fakes(monkeypatch, clock):
    """A fake pin store; the worker's step is run by the test (`work()`)."""
    store = run_pin_fakes.install(monkeypatch, thread=False, resolver=resolver)
    yield store
    store.stop()


@pytest.fixture
def worker(monkeypatch, clock):
    """A fake pin store with the worker's loop on a thread, as in a server."""
    store = run_pin_fakes.install(monkeypatch, thread=True, resolver=resolver)
    yield store
    store.stop()


def work():
    return run_cutoff.pin_work_once()


def eid():
    return str(uuid.uuid4())


def hello():
    return runs.cutoff_hello("", "", ())


def events():
    seen = []
    runs.add_cutoff_listener(seen.append)
    return seen


def stamped(sub_id="", p=1, project=PROJECT, child=None, editor=EDITOR, host=""):
    meta = {"p": p}
    if sub_id:
        meta["id"] = sub_id
    if child is not None:
        meta["child"] = child
    if host:
        meta["h"] = host
    return {editor: {"class_type": "SonderEditor", "inputs": {"project": project},
                     "_meta": {"sonder_cutoff": meta}}}


def two_editors(sub_id, p=1):
    prompt = stamped(sub_id, p, PROJECT, editor="5")
    prompt.update(stamped(sub_id, p, "Q", editor="6"))
    return prompt


def item(item_id, project_dir=DIR, project=PROJECT, state="sent", label="clip move"):
    return {"id": item_id, "kind": "write", "label": label, "state": state, "project_dir": project_dir,
            "project": project}


def commit(page, item_id):
    parsed = write_request.parse_edit(item_id, page, None, None)
    handle = runs.cutoff_attempt_begin(parsed)
    runs.record_edit_committed(parsed, runs.COMMIT_SAVED)
    runs.cutoff_attempt_end(handle, 200, "")


def sub_of(prompt_id, editor=EDITOR):
    return runs.cutoff_binding(prompt_id, editor)["submission"]


def read_pin(prompt_id, directory=DIR, editor=EDITOR, target=""):
    return runs.cutoff_read_pin(prompt_id, editor, directory, target)


# -- every stamp binds ------------------------------------------------------------------

def test_every_stamp_binds_a_submission_and_only_a_replay_reads_live(clock):
    page = hello()
    ids = page["ids"]
    assert runs.bind_cutoff("pooled", stamped(ids[0], p=0)) == 1
    assert runs.cutoff_binding("pooled", EDITOR)["verdict"] == "ok"
    assert runs._CUTOFF_SUBMISSIONS[ids[0]]["items_known"] is True
    # No id: one server-made submission for the prompt, shared by its Editors.
    assert runs.bind_cutoff("bare", two_editors("", p=0)) == 2
    assert sub_of("bare", "5") == sub_of("bare", "6") and runs.is_cutoff_id(sub_of("bare", "5"))
    # A replay of a released id is the one stamp that reads live.
    runs.release_cutoff_prompts(["pooled"])
    runs.bind_cutoff("replay", stamped(ids[0], p=0))
    assert runs.cutoff_binding("replay", EDITOR)["verdict"] == "legacy"
    assert runs.cutoff_read_state("replay", EDITOR, DIR)["state"] == runs.READ_READY


@pytest.mark.parametrize("which", ["foreign", "never_issued", "abandoned"])
def test_a_pooled_id_this_process_cannot_place_still_gets_a_pin(fakes, clock, which):
    """Audit 2.3 #1: `{id, p: 0}` with an id that is not live, issued or released (an
    App body from before a restart, an evicted or abandoned id) binds a server-made
    submission and reads its pin; only a released id's replay reads live."""
    page = hello()
    sub_id = {"foreign": "c1.0123456789ab.7.deadbeef",
              "never_issued": f"c1.{runs.CUTOFF_INCARNATION}.999999.deadbeef"}.get(which, "")
    if which == "abandoned":
        sub_id = page["ids"][1]
        runs.cutoff_items(page["page_id"], sub_id, [item(eid())])
        runs.cutoff_channel_closed(page["page_id"], 1006, page["conn"])
        clock.advance(runs.CUTOFF_GRACE_SEC + 1)
        hello()
        clock.advance(runs.CUTOFF_ABANDON_AFTER_GONE_SEC + 1)
        hello()
        assert sub_id in runs._CUTOFF_TOMBSTONES
    runs.bind_cutoff("pr", stamped(sub_id, p=0))
    binding = runs.cutoff_binding("pr", EDITOR)
    assert binding["verdict"] == "ok" and binding["submission"] != sub_id
    work()
    assert fakes.taken == [(TARGET, binding["submission"])]
    assert read_pin("pr")["state"] == runs.PIN_READY


# -- the worker takes a pin once the read would go ahead -----------------------------------

def test_the_worker_pins_only_once_the_read_would_go_ahead_and_tells_the_page(fakes):
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    seen = events()
    held = eid()
    runs.cutoff_items(pid, sub, [item(held)])
    runs.bind_cutoff("pr", stamped(sub))
    work()
    assert fakes.taken == []  # an edit made before the click is still saving
    bound = [e for e in seen if e["type"] == "bound"]
    assert bound == [{"type": "bound", "page_id": pid, "submission": sub, "projects": ["P"]}]
    assert read_pin("pr")["state"] == runs.PIN_WAIT
    commit(pid, held)
    work()
    assert fakes.taken == [(TARGET, sub)]
    pin = read_pin("pr")["pin"]
    assert pin.owner == sub
    assert [e for e in seen if e["type"] == "pinned"] == [
        {"type": "pinned", "page_id": pid, "submission": sub, "projects": ["P"]}]
    work()
    assert fakes.taken == [(TARGET, sub)]  # taken once


def test_an_edit_committed_before_its_list_arrived_pins_at_once(fakes):
    """Observe or subscribe: a commit recorded before the list still counts."""
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    early = eid()
    commit(pid, early)
    runs.bind_cutoff("pr", stamped(sub))  # the put comes first: no list yet
    work()
    assert fakes.taken == []
    runs.cutoff_items(pid, sub, [item(early)])
    work()
    assert fakes.taken == [(TARGET, sub)]


def test_two_projects_one_slow_pins_each_when_its_own_edits_saved(fakes):
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    fast, slow = eid(), eid()
    runs.cutoff_items(pid, sub, [item(fast), item(slow, DIR2, "Q")])
    runs.bind_cutoff("pr", two_editors(sub))
    commit(pid, fast)
    work()
    assert fakes.taken == [(TARGET, sub)]
    assert read_pin("pr", DIR, "5")["state"] == runs.PIN_READY
    assert read_pin("pr", DIR2, "6")["state"] == runs.PIN_WAIT
    commit(pid, slow)
    work()
    assert fakes.taken == [(TARGET, sub), (TARGET2, sub)]


def test_a_later_run_pins_first_when_it_is_ready_first(fakes):
    """Queue Front, or any order: a pin is taken when its own edits saved."""
    page = hello()
    pid, (first, second) = page["page_id"], page["ids"][:2]
    waiting = eid()
    runs.cutoff_items(pid, first, [item(waiting)])
    runs.bind_cutoff("pr-1", stamped(first))
    runs.bind_cutoff("pr-2", stamped(second, p=0))
    work()
    assert fakes.taken == [(TARGET, second)]


@pytest.mark.parametrize("project", [["1", 0], "Missing"], ids=["linked", "unresolved"])
def test_a_project_the_worker_cannot_resolve_is_pinned_at_the_read(fakes, project):
    page = hello()
    sub = page["ids"][0]
    runs.bind_cutoff("pr", stamped(sub, p=0, project=project))
    work()
    assert fakes.taken == []
    assert read_pin("pr", DIR, target=TARGET)["state"] == runs.PIN_WAIT  # the read asks
    work()
    assert fakes.taken == [(TARGET, sub)]
    assert read_pin("pr")["state"] == runs.PIN_READY


def test_create_new_is_never_pinned(fakes, monkeypatch):
    monkeypatch.setattr(run_cutoff, "_RESOLVER", [lambda project: "" if project == "+ Create New" else TARGET])
    seen = events()
    runs.bind_cutoff("pr", stamped("", p=0, project="+ Create New"))
    work()
    assert fakes.taken == [] and [e for e in seen if e["type"] == "bound"] == []


def test_a_pin_that_cannot_be_taken_fails_the_read_and_never_reads_live(worker):
    worker.fail = "unavailable"
    page = hello()
    seen = events()
    sub = page["ids"][0]
    runs.bind_cutoff("pr", stamped(sub, p=0))
    with pytest.raises(run_cutoff.CutoffReadError, match=r"could not keep this run's copy of the project \(unavailable\)"):
        run_cutoff.await_read(stamped(sub, p=0), "pr", EDITOR, TARGET)
    failed = [e for e in seen if e["type"] == "failed"]
    assert failed and failed[0]["submission"] == sub and failed[0]["verdict"] == "pin"


def test_the_read_returns_the_pin_and_says_it_is_keeping_the_project_state(worker):
    worker.gate = threading.Event()
    page = hello()
    sub = page["ids"][0]
    runs.bind_cutoff("pr", stamped(sub, p=0), "client-1")
    stages = []
    ticks = iter(range(0, 10_000))
    outcome = {}

    def go():
        try:
            outcome["pin"] = run_cutoff.await_read(
                stamped(sub, p=0), "pr", EDITOR, TARGET, stage=lambda *a: stages.append(a),
                clock=lambda: next(ticks) * 0.6)
        except BaseException as exc:  # noqa: BLE001 - inspected below
            outcome["error"] = exc
    thread = threading.Thread(target=go)
    thread.start()
    real_time.sleep(0.4)
    worker.gate.set()
    thread.join(3)
    assert outcome["pin"].owner == sub
    # Told once, on the run's notification: nothing left to save (left 0).
    assert stages == [(0, {}, "Keeping this run's project state")]


def test_an_interrupt_ends_the_wait_for_a_pin(worker):
    worker.gate = threading.Event()
    sub = hello()["ids"][0]
    runs.bind_cutoff("pr", stamped(sub, p=0))

    class Interrupt:
        calls = 0

        def raise_if_set(self):
            self.calls += 1
            if self.calls > 2:
                raise KeyboardInterrupt("interrupted")
    outcome = {}

    def go():
        try:
            run_cutoff.await_read(stamped(sub, p=0), "pr", EDITOR, TARGET, Interrupt())
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc
    thread = threading.Thread(target=go)
    thread.start()
    thread.join(3)
    worker.gate.set()
    assert isinstance(outcome.get("error"), KeyboardInterrupt)


# -- release ---------------------------------------------------------------------------------

def test_a_pin_that_lands_after_its_run_ended_is_let_go_at_once(worker):
    worker.gate = threading.Event()
    sub = hello()["ids"][0]
    runs.bind_cutoff("pr", stamped(sub, p=0))
    deadline = real_time.monotonic() + 2
    while not runs.cutoff_pin_state().get(sub, {}).get("taking") and real_time.monotonic() < deadline:
        real_time.sleep(0.01)
    runs.release_cutoff_prompts(["pr"])  # deleted from the queue while the take ran
    worker.gate.set()
    deadline = real_time.monotonic() + 2
    while not worker.released and real_time.monotonic() < deadline:
        real_time.sleep(0.01)
    assert worker.released == [(TARGET, sub)] and worker.held == {}


@pytest.mark.parametrize("how", ["task_done", "sweep", "last_unhold"])
def test_every_release_path_lets_the_pins_go(fakes, how):
    sub = hello()["ids"][0]
    if how == "last_unhold":
        runs.cutoff_hold(sub, 1)
    runs.bind_cutoff("pr", stamped(sub, p=0, child=1 if how == "last_unhold" else None))
    work()
    assert fakes.taken == [(TARGET, sub)]
    if how == "task_done":
        runs.release_cutoff_prompts(["pr"])
    elif how == "sweep":  # a prompt gone from the queue unrun
        runs.sweep_cutoff_bindings(set(), grace=-1)
    else:
        runs.release_cutoff_prompts(["pr"])  # the child finished; the Generate still holds it
        work()
        assert fakes.released == []
        runs.cutoff_unhold(sub)
    work()
    assert fakes.released == [(TARGET, sub)] and fakes.held == {}


def test_a_run_cancelled_before_its_pin_takes_none(fakes):
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    held = eid()
    runs.cutoff_items(pid, sub, [item(held)])
    runs.bind_cutoff("pr", stamped(sub))
    work()
    runs.release_cutoff_prompts(["pr"])
    commit(pid, held)
    work()
    assert fakes.taken == [] and fakes.released == []


# -- the Sonder App --------------------------------------------------------------------------

def test_a_generate_count_shares_one_pin_and_a_finished_child_cannot_repeat(fakes):
    sub = hello()["ids"][0]
    runs.cutoff_hold(sub, 3)  # the Generate holds it while its children are put
    runs.bind_cutoff("child-1", stamped(sub, p=0, child=1))
    work()
    assert fakes.taken == [(TARGET, sub)]
    runs.release_cutoff_prompts(["child-1"])  # child 1 ends before child 2's put
    runs.cutoff_unhold(sub)
    runs.bind_cutoff("child-2", stamped(sub, p=0, child=2))
    assert runs.cutoff_binding("child-2", EDITOR)["verdict"] == "ok"
    assert read_pin("child-2")["pin"].owner == sub
    runs.bind_cutoff("child-1-again", stamped(sub, p=0, child=1))
    assert runs.cutoff_binding("child-1-again", EDITOR)["verdict"] == "duplicate"
    runs.bind_cutoff("child-3", stamped(sub, p=0, child=3))
    work()
    assert fakes.taken == [(TARGET, sub)]  # one pin for the whole count
    runs.release_cutoff_prompts(["child-2", "child-1-again", "child-3"])
    runs.cutoff_unhold(sub, 2)
    work()
    assert fakes.released == [(TARGET, sub)]


def test_without_an_id_each_child_gets_its_own_submission(fakes):
    runs.bind_cutoff("child-1", stamped("", p=0))
    runs.bind_cutoff("child-2", stamped("", p=0))
    assert sub_of("child-1") != sub_of("child-2")
    work()
    assert sorted(fakes.taken) == sorted([(TARGET, sub_of("child-1")), (TARGET, sub_of("child-2"))])


# -- put, resume, tabs ------------------------------------------------------------------------

def test_nothing_at_put_waits_for_a_pin_or_takes_one(worker):
    worker.gate = threading.Event()  # the worker is stuck taking the first run's pin
    first = hello()["ids"][0]
    runs.bind_cutoff("pr-1", stamped(first, p=0))
    deadline = real_time.monotonic() + 2
    while not runs.cutoff_pin_state().get(first, {}).get("taking") and real_time.monotonic() < deadline:
        real_time.sleep(0.01)
    started = real_time.perf_counter()
    assert runs.bind_cutoff("pr-2", stamped("", p=0)) == 1
    elapsed = real_time.perf_counter() - started
    taken_during_put = list(worker.taken)
    worker.gate.set()
    assert elapsed < 0.05 and taken_during_put == []


def test_a_resumed_page_hears_its_runs_bound_and_pinned_again(fakes):
    async def go():
        state = {"page_id": "", "conn": None}
        ready = await cutoff_channel._handle({"type": "cutoff_hello"}, state, lambda _p: None)
        pid, resume = ready[0]["page_id"], ready[0]["resume"]
        sub = ready[0]["ids"][0]
        runs.bind_cutoff("pr", stamped(sub, p=0))
        runs._CUTOFF_SUBMISSIONS[sub]["page_id"] = pid  # a p = 0 submission of this page
        work()
        again = await cutoff_channel._handle({"type": "cutoff_hello", "page_id": pid, "resume": resume},
                                             {"page_id": "", "conn": None}, lambda _p: None)
        return sub, again
    sub, again = asyncio.run(go())
    kinds = [(m["type"], m.get("submission"), m.get("projects")) for m in again[1:]]
    assert kinds == [("cutoff_bound", sub, ["P"]), ("cutoff_pinned", sub, ["P"])]


def _bind_tab(page_id, *, owner_unbound=False):
    runs.cutoff_set_tab_host(PROJECT, HOST, {
        "pages": {page_id: {"draining": False, "project_dir": DIR}} if page_id else {},
        "owner_unbound": owner_unbound, "label": "Workflow"})


def test_a_tab_that_binds_between_put_and_the_read_is_waited_for_before_the_pin(fakes):
    _bind_tab("", owner_unbound=True)  # the tab's owner is active, its page not bound yet
    runs.bind_cutoff("pr", stamped("", p=0, host=HOST))
    work()
    assert fakes.taken == []
    tab = hello()["page_id"]
    seen = events()
    _bind_tab(tab)
    asks = [e for e in seen if e["type"] == "join_ask"]
    assert [e["page_id"] for e in asks] == [tab]
    work()
    assert fakes.taken == []
    assert runs.cutoff_join(tab, asks[0]["submission"], []) == "ok"
    work()
    assert fakes.taken == [(TARGET, asks[0]["submission"])]


@pytest.mark.parametrize("saved", [True, False], ids=["landed_late", "never_saved"])
def test_the_worker_never_ends_a_lost_edits_record_the_read_tells(fakes, clock, saved):
    page = hello()
    tab, conn = page["page_id"], page["conn"]
    lost = eid()
    runs.cutoff_item_state(tab, lost, "sent", label="clip move")
    _bind_tab(tab)
    runs.cutoff_channel_closed(tab, 1001, conn)
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
    runs.cutoff_sweep()
    _bind_tab("")
    if saved:
        commit(tab, lost)
    runs.bind_cutoff("pr", stamped("", p=0, host=HOST))
    work()
    assert runs.cutoff_tab_state()["lost"][HOST]  # the worker decided without ending it
    # Pinned either way (audit 2.3 #2): the read, not the pin, tells the record.
    assert fakes.taken == [(TARGET, sub_of("pr"))]
    state = runs.cutoff_read_state("pr", EDITOR, DIR)
    assert state["state"] == (runs.READ_READY if saved else runs.READ_FAIL)
    assert runs.cutoff_tab_state()["lost"] == {}  # the read told it once


def test_a_lost_record_does_not_hold_back_another_runs_pin(fakes, clock):
    """Audit 2.3 #2: two runs on the host of a tab that died with an unsaved edit. The
    record fails whichever read tells it first; both pins are taken at once, so the
    second run never waits for the first to execute."""
    page = hello()
    tab, conn = page["page_id"], page["conn"]
    runs.cutoff_item_state(tab, eid(), "sent", label="clip move")
    _bind_tab(tab)
    runs.cutoff_channel_closed(tab, 1001, conn)
    clock.advance(runs.CUTOFF_GOING_AWAY_WINDOW_SEC + 1)
    runs.cutoff_sweep()
    _bind_tab("")
    runs.bind_cutoff("s1", stamped("", p=0, host=HOST))
    runs.bind_cutoff("s2", stamped("", p=0, host=HOST))
    work()
    assert sorted(fakes.taken) == sorted([(TARGET, sub_of("s1")), (TARGET, sub_of("s2"))])
    assert runs.cutoff_tab_state()["lost"][HOST]  # still for a read to tell
    assert runs.cutoff_read_state("s1", EDITOR, DIR)["state"] == runs.READ_FAIL
    assert read_pin("s2")["state"] == runs.PIN_READY


class _StopLoop(BaseException):
    pass


def test_the_real_worker_loop_survives_a_failed_step_and_wakes_without_a_signal(monkeypatch):
    """Audit 2.3 #8: `_pin_worker_loop` itself: a step that raises is logged and the
    loop goes on; it waits on the signal with the 1 s backstop."""
    waits, steps = [], []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) > 3:
            raise _StopLoop()

    def step():
        steps.append(1)
        if len(steps) == 1:
            raise RuntimeError("disk gone")
    monkeypatch.setattr(runs, "wait_pin_signal", wait)
    monkeypatch.setattr(run_cutoff, "pin_work_once", step)
    with pytest.raises(_StopLoop):
        run_cutoff._pin_worker_loop()
    assert steps == [1, 1, 1] and waits == [run_cutoff.PIN_WORKER_WAKE_SEC] * 4


def test_the_worker_starts_once_and_wakes_on_a_bind(monkeypatch, clock):
    """The real thread: started by `ensure_pin_worker`, woken by a bind, never on put."""
    store = run_pin_fakes.install(monkeypatch, thread=False, resolver=resolver)
    monkeypatch.delenv("SONDER_RUN_PIN_WORKER")
    monkeypatch.setattr(run_cutoff, "_WORKER", {"thread": None})
    stop = threading.Event()
    monkeypatch.setattr(run_cutoff, "_pin_worker_loop", lambda: [
        (runs.wait_pin_signal(0.02), run_cutoff.pin_work_once()) for _ in iter(stop.is_set, True)])
    try:
        run_cutoff.ensure_pin_worker()
        thread = run_cutoff._WORKER["thread"]
        run_cutoff.ensure_pin_worker()
        assert run_cutoff._WORKER["thread"] is thread and thread.name == "sonder-run-pins" and thread.daemon
        runs.bind_cutoff("pr", stamped("", p=0))
        deadline = real_time.monotonic() + 2
        while not store.taken and real_time.monotonic() < deadline:
            real_time.sleep(0.01)
        assert store.taken == [(TARGET, sub_of("pr"))]
    finally:
        stop.set()
        thread.join(2)


# -- a real Editor over a real pin store -------------------------------------------------------

def _editor_world(tmp_path, monkeypatch):
    from test_editor_node import TEST_PACKAGE, _import_editor_node, _patch_render_and_audio
    editor = _import_editor_node(tmp_path, monkeypatch)
    mods = types.SimpleNamespace(
        editor=editor,
        state=importlib.import_module(f"{TEST_PACKAGE}.server.timeline_state"),
        pm=importlib.import_module(f"{TEST_PACKAGE}.server.project_manager"),
        pins=importlib.import_module(f"{TEST_PACKAGE}.server.project_run_pins"),
        runs=importlib.import_module(f"{TEST_PACKAGE}.server.sdk_runs"),
        cutoff=importlib.import_module(f"{TEST_PACKAGE}.server.run_cutoff"),
    )
    monkeypatch.setattr(mods.pins, "_PROJECTS", {})
    monkeypatch.setattr(mods.pins, "_NAMES_CACHE", {})
    mods.runs.reset_for_tests()
    base_dir = tmp_path / "sonder-projects"
    base_dir.mkdir()
    # The cached Editor module keeps the first test's `folder_paths`: name this test's base.
    monkeypatch.setattr(editor, "_get_projects_base_dir", lambda: str(base_dir))
    project = mods.pm.create_project("Pinned_Run", base_dir=str(base_dir))
    project.add_scene(mods.state.Scene(
        scene_id="scene-1", duration_frames=48, video_lane_count=1,
        video_lane_configs=[mods.state.LaneConfig(lane_id="v0")],
        clips=[mods.state.ClipReference(clip_id="user-clip", track_index=0, timeline_start_frame=0,
                                        timeline_end_frame=24)]))
    mods.pm.save_project(project)
    mods.project_dir = project.project_dir
    mods.folder = os.path.basename(project.project_dir)
    _patch_render_and_audio(editor, monkeypatch)
    return mods


def _run_editor(mods, prompt, prompt_id, monkeypatch):
    seen = {}
    real_render = mods.editor.SonderEditor._render_scene_frames

    def render(self, proj, scene, start, end, **kwargs):
        seen.update({c.clip_id: c.timeline_start_frame for c in scene.clips})
        return real_render(self, proj, scene, start, end, **kwargs)
    monkeypatch.setattr(mods.editor.SonderEditor, "_render_scene_frames", render)
    mods.runs.open_release(f"key-{prompt_id}", prompt_id, prompt)
    try:
        result = mods.editor.SonderEditor().execute(
            project=mods.folder, project_name="Ignored", fps=24.0, width=32, height=32, scene_id="scene-1",
            selection_start=0, selection_end=24, prompt=prompt, unique_id=EDITOR)
    finally:
        mods.runs.close_release(f"key-{prompt_id}")
    return result, seen


def test_a_run_renders_the_project_as_it_was_at_its_pin(tmp_path, monkeypatch):
    mods = _editor_world(tmp_path, monkeypatch)
    prompt = {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": mods.folder},
                       "_meta": {"sonder_cutoff": {"p": 0}}}}
    assert mods.runs.bind_cutoff("pr-1", prompt) == 1
    mods.cutoff.pin_work_once()  # the editor's own resolver found the project
    pins_dir = os.path.join(mods.project_dir, "state", "pins")
    assert len([n for n in os.listdir(pins_dir) if n.startswith("p-")]) == 1
    live = mods.pm.load_project(mods.project_dir)
    live.get_scene("scene-1").clips[0].timeline_start_frame = 10  # an edit after the pin
    mods.pm.save_project(live)
    result, seen = _run_editor(mods, prompt, "pr-1", monkeypatch)
    assert result[0]._sonder_run_pin is not None
    assert seen == {"user-clip": 0}
    assert mods.pm.load_project(mods.project_dir).get_scene("scene-1").clips[0].timeline_start_frame == 10
    del result
    mods.runs.release_cutoff_prompts(["pr-1"])
    mods.cutoff.pin_work_once()
    assert [n for n in os.listdir(pins_dir) if n.startswith("p-")] == []
    mods.runs.reset_for_tests()


def test_ten_waiting_runs_share_one_pin_file(tmp_path, monkeypatch):
    mods = _editor_world(tmp_path, monkeypatch)
    prompt = {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": mods.folder},
                       "_meta": {"sonder_cutoff": {"p": 0}}}}
    for n in range(10):
        mods.runs.bind_cutoff(f"pr-{n}", prompt)
    mods.cutoff.pin_work_once()
    pins_dir = os.path.join(mods.project_dir, "state", "pins")
    assert len([n for n in os.listdir(pins_dir) if n.startswith("p-")]) == 1
    assert list(mods.pins.owners(mods.project_dir).values()) == [10]
    mods.runs.release_cutoff_prompts([f"pr-{n}" for n in range(10)])
    mods.cutoff.pin_work_once()
    assert [n for n in os.listdir(pins_dir) if n.startswith("p-")] == []
    mods.runs.reset_for_tests()


def test_a_run_whose_pin_cannot_be_kept_fails_naming_it(tmp_path, monkeypatch):
    """Manual row 21, automated: a file where `state/pins` belongs."""
    mods = _editor_world(tmp_path, monkeypatch)
    with open(os.path.join(mods.project_dir, "state", "pins"), "w") as handle:
        handle.write("not a folder")
    prompt = {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": mods.folder},
                       "_meta": {"sonder_cutoff": {"p": 0}}}}
    mods.runs.bind_cutoff("pr-1", prompt)
    mods.cutoff.pin_work_once()
    with pytest.raises(Exception, match=r"could not keep this run's copy of the project \(unavailable\)"):
        _run_editor(mods, prompt, "pr-1", monkeypatch)
    mods.runs.reset_for_tests()


def test_a_pin_released_under_the_read_fails_it_and_never_reads_live(tmp_path, monkeypatch):
    mods = _editor_world(tmp_path, monkeypatch)
    pin = mods.pins.take(mods.project_dir, "gone")
    mods.pins.release(mods.project_dir, "gone")
    with pytest.raises(mods.cutoff.CutoffReadError, match=r"\(released\)"):
        mods.editor._load_read_model(mods.project_dir, pin)


# -- what the page hears for its holds (Part 2.4) -------------------------------------------

def test_a_run_whose_inputs_name_no_project_still_tells_its_page_it_is_bound(fakes):
    """A linked or unresolvable project input: an empty `bound` lets the page go of
    every hold it took for the run (else they wait for the 60 s limit)."""
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    seen = events()
    runs.bind_cutoff("pr", stamped(sub, p=0, project=["1", 0]))
    work()
    bound = [e for e in seen if e["type"] == "bound"]
    assert bound == [{"type": "bound", "page_id": pid, "submission": sub, "projects": []}]
    work()
    assert len([e for e in seen if e["type"] == "bound"]) == 1  # said once


def test_a_pin_that_failed_is_told_as_pinned_with_failed(worker):
    worker.fail = "unavailable"
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    seen = events()
    runs.bind_cutoff("pr", stamped(sub, p=0))
    deadline = real_time.monotonic() + 2
    while not [e for e in seen if e["type"] == "pinned"] and real_time.monotonic() < deadline:
        real_time.sleep(0.01)
    pinned = [e for e in seen if e["type"] == "pinned"]
    assert pinned and pinned[0]["page_id"] == pid and pinned[0]["submission"] == sub
    assert pinned[0]["failed"] == "unavailable" and "P" in pinned[0]["projects"]


@pytest.mark.parametrize("how", ["finished", "refused", "abandoned"])
def test_a_submission_that_ends_tells_its_page_once(fakes, clock, how):
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    seen = events()
    if how == "refused":
        runs.cutoff_items(pid, sub, [item(eid())])
        assert runs.cutoff_release_submission(pid, sub)
    elif how == "finished":
        runs.bind_cutoff("pr", stamped(sub, p=0))
        runs.release_cutoff_prompts(["pr"])
    else:
        runs.cutoff_items(pid, sub, [item(eid())])
        clock.advance(runs.CUTOFF_UNBOUND_TTL_SEC + 1)
        with runs._LOCK:
            runs._cutoff_sweep_locked(clock.time(), force=True)
    ended = [e for e in seen if e["type"] == "ended"]
    assert ended == [{"type": "ended", "page_id": pid, "submission": sub}]


def test_a_resumed_page_hears_which_of_its_submissions_are_live(fakes):
    page = hello()
    pid, resume, (live, gone) = page["page_id"], page["resume"], page["ids"][:2]
    runs.bind_cutoff("pr-1", stamped(live, p=0))
    runs.bind_cutoff("pr-2", stamped(gone, p=0))
    runs.release_cutoff_prompts(["pr-2"])
    again = runs.cutoff_hello(pid, resume, ())
    assert again["resumed"] is True and again["live"] == [live]
    fresh = runs.cutoff_hello("", "", ())
    assert fresh["live"] == []


def test_the_channel_shapes_the_hold_events():
    assert cutoff_channel._event_message({"type": "ended", "page_id": "p", "submission": "s"}) == {
        "type": "cutoff_ended", "submission": "s"}
    pinned = cutoff_channel._event_message({"type": "pinned", "page_id": "p", "submission": "s",
                                            "projects": ["P"], "failed": "unavailable"})
    assert pinned["type"] == "cutoff_pinned" and pinned["failed"] == "unavailable"
    plain = cutoff_channel._event_message({"type": "pinned", "page_id": "p", "submission": "s", "projects": ["P"]})
    assert "failed" not in plain


def test_a_tab_invited_after_the_run_bound_hears_bound_after_its_ask(fakes):
    """Audit 2.4 finding 3: a tab whose page binds after `put` is told what the run
    bound (and pinned), after its ask, so its holds end at the pin."""
    _bind_tab("", owner_unbound=True)
    runs.bind_cutoff("pr", stamped("", p=0, host=HOST))
    work()
    tab = hello()["page_id"]
    seen = events()
    _bind_tab(tab)
    to_tab = [e["type"] for e in seen if e.get("page_id") == tab]
    assert to_tab[0] == "join_ask" and "bound" in to_tab
    sub = [e for e in seen if e["type"] == "join_ask"][0]["submission"]
    assert runs.cutoff_join(tab, sub, []) == "ok"
    work()
    pinned = [e for e in seen if e.get("page_id") == tab and e["type"] == "pinned"]
    assert pinned and "P" in pinned[0]["projects"]


def test_the_live_list_past_its_cap_keeps_the_newest(fakes, monkeypatch):
    page = hello()
    pid, resume = page["page_id"], page["resume"]
    monkeypatch.setattr(runs, "CUTOFF_MAX_LIVE_RESTATED", 2)
    ids = page["ids"][:3]
    for index, sub in enumerate(ids):
        runs.bind_cutoff(f"pr-{index}", stamped(sub, p=0))
    again = runs.cutoff_hello(pid, resume, ())
    assert again["live"] == ids[1:]


# -- jobs of the Sonder App: a kept pin (feature break Plan D, Phase 1) ------------------------

JOB = "job-prompt-1"
TOKEN = "job-token-1"


class _ComfyQueue:
    """ComfyUI's PromptQueue as far as the hooks and an execution need it."""

    def __init__(self):
        self.queued, self.currently_running, self.before_add, self.after_add = [], {}, None, None

    def put(self, entry):
        if self.before_add:
            self.before_add()
        self.queued.append(entry)
        if self.after_add:
            self.after_add()

    def get(self, timeout=None):
        self.currently_running[1] = self.queued.pop(0)
        return self.currently_running[1], 1

    def task_done(self, item_id, history_result, status=None, process_item=None):
        del self.currently_running[item_id]

    def get_current_queue_volatile(self):
        return list(self.currently_running.values()), list(self.queued)


@pytest.fixture
def jobs_world(tmp_path, monkeypatch):
    """A real Editor, the real queue hooks, and a kept pin of a clip at frame 0; live has
    moved on to frame 10 since."""
    from test_editor_node import TEST_PACKAGE
    mods = _editor_world(tmp_path, monkeypatch)
    io_nodes = importlib.import_module(f"{TEST_PACKAGE}.nodes.io_nodes")
    mods.gate = importlib.import_module(f"{TEST_PACKAGE}.server.job_gate")
    mods.queue = _ComfyQueue()
    monkeypatch.setattr(io_nodes, "_load_prompt_server_instance",
                        lambda: types.SimpleNamespace(prompt_queue=mods.queue))
    monkeypatch.setattr(io_nodes, "_BRIDGE_HOOKED_PROMPT_QUEUE_ID", None)
    monkeypatch.setattr(mods.cutoff, "_KEEPS", {})
    monkeypatch.setattr(mods.cutoff, "_DROPS", [])
    assert io_nodes._install_bridge_prompt_queue_hooks()
    mods.kept = []
    name = mods.pins.new_kept_name("0123456789ab", 1)
    mods.cutoff.keep_for_job("1", EDITOR, mods.folder, {"p": 0}, name,
                             lambda kept, error: mods.kept.append((kept, error)) or True)
    mods.cutoff.pin_work_once()
    assert mods.kept[0][0]["name"] == name and mods.runs.cutoff_binding_count() == 0
    assert _pin_names(mods) == [name]  # its run pin is gone already
    live = mods.pm.load_project(mods.project_dir)
    live.get_scene("scene-1").clips[0].timeline_start_frame = 10
    mods.pm.save_project(live)
    yield mods
    mods.runs.reset_for_tests()


def _pin_names(mods):
    return sorted(n for n in os.listdir(os.path.join(mods.project_dir, "state", "pins")) if n.startswith("p-"))


def _job_prompt(mods, token=TOKEN, **meta):
    return {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": mods.folder},
                     "_meta": {"sonder_run": token, "sonder_cutoff": {"p": 0}, **meta}},
            "9": {"class_type": "SonderSaveVideo", "inputs": {"project": [EDITOR, 0], "frames": [EDITOR, 1]}}}


def _register(mods, prompt_id=JOB, token=TOKEN, kept=None):
    project_id = mods.pm.load_project(mods.project_dir).project_id
    mods.runs.register_token(token, [project_id])
    mods.runs.register_attempt(prompt_id, token, EDITOR, mods.folder, kept or mods.kept[0][0])


def _entry(prompt_id, prompt, outputs=("9",)):
    return (0, prompt_id, prompt, {"client_id": "c"}, list(outputs), {})


def _start(mods, prompt, prompt_id, monkeypatch):
    """What ComfyUI's worker does with the next item: get, run the Editor, finish."""
    entry, item_id = mods.queue.get()
    assert entry[1] == prompt_id
    mods.cutoff.pin_work_once()
    seen = {}
    real_render = mods.editor.SonderEditor._render_scene_frames

    def render(self, proj, scene, start, end, **kwargs):
        seen.update({c.clip_id: c.timeline_start_frame for c in scene.clips})
        return real_render(self, proj, scene, start, end, **kwargs)
    monkeypatch.setattr(mods.editor.SonderEditor, "_render_scene_frames", render)
    try:
        mods.editor.SonderEditor().execute(
            project=mods.folder, project_name="Ignored", fps=24.0, width=32, height=32, scene_id="scene-1",
            selection_start=0, selection_end=24, prompt=prompt, unique_id=EDITOR)
    finally:
        mods.queue.task_done(item_id, {}, status=types.SimpleNamespace(
            status_str="success", completed=True, messages=[]))
    return seen


def test_a_job_reads_the_timeline_it_was_made_with(jobs_world, monkeypatch):
    mods = jobs_world
    _register(mods)
    prompt = _job_prompt(mods)
    mods.queue.put(_entry(JOB, prompt))
    assert mods.runs.attempt_of(JOB)["state"] == mods.runs.ATTEMPT_ADMITTED
    assert _start(mods, prompt, JOB, monkeypatch) == {"user-clip": 0}
    mods.cutoff.pin_work_once()
    assert _pin_names(mods) == [mods.kept[0][0]["name"]]  # the run's own is gone, the job's stays
    assert mods.runs.cutoff_binding_count() == 0 and mods.runs.token_state(TOKEN) is None


@pytest.mark.parametrize("how", ["missing", "changed"])
def test_a_job_without_its_timeline_fails_and_never_reads_live(jobs_world, monkeypatch, how):
    mods = jobs_world
    kept = dict(mods.kept[0][0])
    path = os.path.join(mods.project_dir, "state", "pins", kept["name"])
    if how == "missing":
        os.remove(path)
    else:
        kept["size"] += 1
    _register(mods, kept=kept)
    prompt = _job_prompt(mods)
    mods.queue.put(_entry(JOB, prompt))
    with pytest.raises(Exception, match=rf"\({how}\)"):
        _start(mods, prompt, JOB, monkeypatch)


def test_a_job_whose_stamp_was_removed_after_the_gate_never_reads_live(jobs_world, monkeypatch):
    mods = jobs_world
    _register(mods)
    prompt = _job_prompt(mods)
    mods.queue.put(_entry(JOB, prompt))
    del prompt[EDITOR]["_meta"]["sonder_cutoff"]
    with pytest.raises(Exception, match="did not read the project"):
        _start(mods, prompt, JOB, monkeypatch)


@pytest.mark.parametrize("when", ["before", "while running", "after"])
def test_a_copy_of_a_jobs_graph_gets_nothing_of_it(jobs_world, monkeypatch, when):
    """Queued under another prompt id: neither the pin nor the token, and the end of the
    copy does not end the job's own run."""
    mods = jobs_world
    _register(mods)
    prompt, copied = _job_prompt(mods), _job_prompt(mods)
    if when != "before":
        mods.queue.put(_entry(JOB, prompt))
    if when == "after":
        _start(mods, prompt, JOB, monkeypatch)
        mods.runs.settle_attempt(JOB)
    elif when == "while running":
        mods.queue.queued.append(mods.queue.queued.pop(0))
    mods.queue.put(_entry("a-copy", copied))
    if when == "while running":
        mods.queue.queued.reverse()  # Queue Front
    assert mods.runs.cutoff_kept_pin(mods.runs.cutoff_binding("a-copy", EDITOR)["submission"]) is None
    with pytest.raises(RuntimeError, match="no longer known"):
        _start(mods, copied, "a-copy", monkeypatch)
    if when == "after":
        return
    assert mods.runs.token_state(TOKEN)["state"] == "registered"
    if when == "before":
        mods.queue.put(_entry(JOB, prompt))
    assert _start(mods, prompt, JOB, monkeypatch) == {"user-clip": 0}


def test_a_token_of_a_job_does_not_expire_while_its_attempt_lives(jobs_world, monkeypatch):
    mods = jobs_world
    _register(mods)
    mods.runs.register_token("plain", ["x"])
    for token in (TOKEN, "plain"):
        mods.runs._TOKENS[token]["registered_at"] -= mods.runs.REGISTERED_TOKEN_TTL_SEC + 60
    mods.runs.register_token("another", ["x"])
    assert mods.runs.token_state(TOKEN) and mods.runs.token_state("plain") is None
    prompt = _job_prompt(mods)
    mods.queue.put(_entry(JOB, prompt))
    assert _start(mods, prompt, JOB, monkeypatch) == {"user-clip": 0}


# -- keeping a Generate's timeline ----------------------------------------------------------------

@pytest.fixture
def keeps(fakes, monkeypatch):
    """The fake pin store, with `keep` and `drop`."""
    from server import project_run_pins
    monkeypatch.setattr(run_cutoff, "_KEEPS", {})
    monkeypatch.setattr(run_cutoff, "_DROPS", [])
    fakes.kept, fakes.dropped = [], []

    def keep(directory, pin, name):
        assert fakes.held[(directory, pin.owner)] is pin  # still held while it is kept
        fakes.kept.append((directory, name))
        return {"name": name, "size": 1, "mtime_ns": 2}
    monkeypatch.setattr(project_run_pins, "keep", keep)
    monkeypatch.setattr(project_run_pins, "drop", lambda directory, name: fakes.dropped.append((directory, name)))
    return fakes


def _keep(told, *, stamp=None, project=PROJECT, number="7", answer=True):
    def done(kept, error):
        told.append((kept, error))
        if isinstance(answer, Exception):
            raise answer
        return answer
    run_cutoff.keep_for_job(number, EDITOR, project, stamp or {"p": 0}, f"name-{number}", done)


def _nothing_left(fakes):
    return (run_cutoff._KEEPS, runs._CUTOFF_BINDINGS, fakes.held) == ({}, {}, {})


def test_a_generate_waits_for_its_own_edits_and_tells_the_page(keeps):
    page, told, seen = hello(), [], events()
    pid, sub, held = page["page_id"], page["ids"][0], eid()
    runs.cutoff_items(pid, sub, [item(held)])
    _keep(told, stamp={"id": sub, "p": 1})
    work()
    assert told == [] and keeps.taken == []
    assert [e["type"] for e in seen if e["type"] in ("bound", "pinned")] == ["bound"]
    commit(pid, held)
    work()
    assert told == [({"name": "name-7", "size": 1, "mtime_ns": 2}, "")]
    assert [e["type"] for e in seen if e["type"] in ("bound", "pinned")] == ["bound", "pinned"]
    assert keeps.kept == [(TARGET, "name-7")] and keeps.dropped == [] and _nothing_left(keeps)


def test_a_refused_edit_fails_the_generate_with_the_editors_sentence(keeps):
    page, told = hello(), []
    pid, (sub, other), held = page["page_id"], page["ids"][:2], eid()
    for listed in (sub, other):
        runs.cutoff_items(pid, listed, [item(held)])
    _keep(told, stamp={"id": sub, "p": 1})
    work()
    assert told == []
    assert runs.cutoff_item_state(pid, held, runs.ITEM_UNSENT_ENDED)
    runs.bind_cutoff("a-run", stamped(other))  # an ordinary run waiting for the same edit
    expected = runs.cutoff_read_state("a-run", EDITOR, DIR)["message"]
    runs.release_cutoff_prompts(["a-run"])
    work()
    assert told == [(None, expected)] and expected
    assert keeps.kept == [] and _nothing_left(keeps)


@pytest.mark.parametrize("project, fail, code", [("Missing", "", "no_project"), (PROJECT, "copy_failed", "copy_failed")])
def test_a_timeline_that_cannot_be_kept_is_told(keeps, project, fail, code):
    told = []
    keeps.fail = fail
    _keep(told, project=project)
    work()
    assert told == [(None, run_cutoff.pin_failed_message(code))] and _nothing_left(keeps)


@pytest.mark.parametrize("answer, dropped", [(True, []), (False, [(TARGET, "name-7")]), (RuntimeError("bug"), [])])
def test_an_unwanted_timeline_is_deleted_and_a_failed_answer_deletes_nothing(keeps, answer, dropped):
    _keep([], answer=answer)
    work()
    assert keeps.dropped == dropped and _nothing_left(keeps)


def test_a_canceled_generate_is_not_told_and_leaves_nothing(keeps):
    page, told = hello(), []
    runs.cutoff_items(page["page_id"], page["ids"][0], [item(eid())])
    _keep(told, stamp={"id": page["ids"][0], "p": 1})
    work()
    run_cutoff.cancel_keep("7")
    run_cutoff.cancel_keep("7")
    work()
    assert told == [] and _nothing_left(keeps)


def test_a_cancel_while_the_worker_keeps_it_lets_the_answer_decide(keeps, monkeypatch):
    from server import project_run_pins
    real, told = project_run_pins.keep, []

    def keep(*args):
        run_cutoff.cancel_keep("7")
        return real(*args)
    monkeypatch.setattr(project_run_pins, "keep", keep)
    _keep(told, answer=False)
    work()
    assert len(told) == 1 and keeps.dropped == [(TARGET, "name-7")] and _nothing_left(keeps)


def test_three_hundred_generates_leave_nothing_and_the_binding_sweep_spares_them(keeps, clock):
    page, told = hello(), []
    held = eid()
    runs.cutoff_items(page["page_id"], page["ids"][0], [item(held)])
    _keep(told, stamp={"id": page["ids"][0], "p": 1}, number="1")
    clock.advance(runs.CUTOFF_BINDING_SWEEP_GRACE_SEC + 1)
    runs.bind_cutoff("vanished", stamped("", p=0))
    clock.advance(runs.CUTOFF_BINDING_SWEEP_GRACE_SEC + 1)
    runs.sweep_cutoff_bindings(set())
    assert {key[0] for key in runs._CUTOFF_BINDINGS} == {"job:1"}
    commit(page["page_id"], held)
    for number in range(2, 301):
        _keep(told, number=str(number))
        work()
    work()
    assert len(told) == 300 and all(kept for kept, _error in told) and _nothing_left(keeps)
    assert not runs._PIN_OPEN


def test_a_first_generate_on_a_fresh_server_starts_the_worker(keeps, monkeypatch):
    """Nothing was queued yet, so only `keep_for_job` can have started it."""
    monkeypatch.delenv("SONDER_RUN_PIN_WORKER")
    monkeypatch.setattr(run_cutoff, "_WORKER", {"thread": None})
    stop, real_step = threading.Event(), run_cutoff.pin_work_once

    def step():
        if stop.is_set():
            raise _StopLoop()
        return real_step()
    monkeypatch.setattr(run_cutoff, "pin_work_once", step)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    told = []
    try:
        _keep(told)
        deadline = real_time.monotonic() + 5
        while not told and real_time.monotonic() < deadline:
            real_time.sleep(0.01)
        assert told and told[0][0]["name"] == "name-7"
    finally:
        stop.set()
        runs.signal_pin_worker()
        run_cutoff._WORKER["thread"].join(5)


def test_a_step_of_the_worker_before_the_binding_costs_nothing(keeps, monkeypatch):
    """Audit H1: the worker saw the request first, told it was never recorded, and the
    binding made after that stayed for good."""
    real, told = runs.bind_cutoff, []

    def bind(*args):
        work()
        return real(*args)
    monkeypatch.setattr(runs, "bind_cutoff", bind)
    _keep(told)
    assert told == []
    work()
    assert told[0][0]["name"] == "name-7" and _nothing_left(keeps)


def test_a_cancel_before_the_binding_leaves_nothing(keeps, monkeypatch):
    real, told = runs.bind_cutoff, []

    def bind(*args):
        run_cutoff.cancel_keep("7")
        return real(*args)
    monkeypatch.setattr(runs, "bind_cutoff", bind)
    _keep(told)
    work()
    assert told == [] and _nothing_left(keeps)


def test_the_real_list_and_the_real_worker_agree_under_load(keeps, monkeypatch, tmp_path):
    """The list, `run_cutoff` and its thread together, while other threads hold the lock
    every binding needs. Only the pin files are fakes."""
    from server import job_store as js, project_run_pins
    monkeypatch.setattr(project_run_pins, "keep",
                        lambda directory, pin, name: {"name": name, "size": 1, "mtime_ns": 2})
    stop = threading.Event()

    def loop(step):
        while not stop.is_set():
            step()

    def contend():
        with runs._LOCK:
            runs.signal_pin_worker()
        real_time.sleep(0)

    def worker_step():
        runs.wait_pin_signal(0.02)
        run_cutoff.pin_work_once()
    threads = [threading.Thread(target=loop, args=(step,)) for step in (worker_step, contend, contend, contend)]
    store = js.JobStore(str(tmp_path / "jobs"))
    assert store.open()["ok"]
    payload = js.graph_payload(stamped(project=PROJECT), EDITOR, [])
    for thread in threads:
        thread.start()
    try:
        for n in range(60):
            number, ids = store.add({"project": PROJECT, "project_dir": TARGET}, payload, [{}, {}],
                                    room=store.reserve_room(2))
            store.keep_timeline(number, EDITOR, {"p": 0})
            if n % 3 == 0:
                store.remove(ids)
        deadline = real_time.monotonic() + 30
        while real_time.monotonic() < deadline and (run_cutoff._KEEPS or runs._CUTOFF_BINDINGS or keeps.held):
            real_time.sleep(0.01)
        found = store.snapshot()
        assert {job["state"] for job in found["jobs"].values()} == {js.WAITING} and len(found["jobs"]) == 80
        assert _nothing_left(keeps) and store._keeping == {} and store._reserved == {}
    finally:
        stop.set()
        for thread in threads:
            thread.join(5)
        store.close()


def test_a_jobs_submission_invites_no_tab_and_tells_no_overlap(fakes, monkeypatch):
    """Its edits were waited for, and what others saved was told, at the click."""
    from server import project_run_pins
    noted = []
    monkeypatch.setattr(run_cutoff, "_note_overlap", lambda *args: noted.append(args))
    monkeypatch.setattr(project_run_pins, "take_kept", lambda directory, owner, kept: fakes.take(directory, owner))
    _bind_tab(hello()["page_id"])
    seen = events()
    kept = {"name": "p-0123456789ab-1-1-1.json", "size": 1, "mtime_ns": 2}
    runs.register_token(TOKEN, ["x"])
    runs.register_attempt(JOB, TOKEN, EDITOR, PROJECT, kept)
    assert runs.admit_attempt(JOB)
    runs.bind_cutoff(JOB, stamped("", p=0, host=HOST))
    work()
    assert fakes.taken == [(TARGET, sub_of(JOB))] and noted == []
    assert [e for e in seen if e["type"] == "join_ask"] == []
    runs.bind_cutoff("plain", stamped("", p=0))
    work()
    assert len(noted) == 1


def test_a_take_landed_since_joins_a_job(jobs_world, monkeypatch):
    mods = jobs_world
    live = mods.pm.load_project(mods.project_dir)
    live.assets.append(mods.state.Asset(asset_id="t1", name="t1", asset_type="video", path="media/t1.mp4",
                                        generation_params={"take_placement_policy": "authored_v1"}))
    live.get_scene("scene-1").clips.append(mods.state.ClipReference(
        clip_id="the-take-before", source_path="media/t1.mp4", track_index=0, timeline_start_frame=24,
        timeline_end_frame=48, is_generated=True))
    mods.pm.save_project(live)
    _register(mods)
    prompt = _job_prompt(mods)
    mods.queue.put(_entry(JOB, prompt))
    assert _start(mods, prompt, JOB, monkeypatch) == {"user-clip": 0, "the-take-before": 24}


def test_the_list_hears_what_a_generate_waits_for(keeps):
    page = hello()
    pid, sub = page["page_id"], page["ids"][0]
    runs.cutoff_items(pid, sub, [item(eid()), item(eid())])
    assert run_cutoff.keep_waiting("7") is None
    _keep([], stamp={"id": sub, "p": 1})
    assert run_cutoff.keep_waiting("7") is None  # not looked at yet
    work()
    waits = run_cutoff.keep_waiting("7")
    assert waits["left"] == 2 and "2" in waits["text"]
    run_cutoff.cancel_keep("7")
    work()
    assert run_cutoff.keep_waiting("7") is None


# -- jobs and the Render Queue: decision 7 of Plan D, "as a queued run does today" -----------

@pytest.fixture
def queue_world(jobs_world, monkeypatch):
    """The jobs of one Generate with ``i1``…``i3`` waiting in the Render Queue at its click.
    ``run()`` executes the next one and returns the frames it rendered."""
    mods = jobs_world

    def edit(change):
        live = mods.pm.load_project(mods.project_dir)
        change(live)
        mods.pm.save_project(live)

    def queued(item_id, start, **extra):
        return mods.state.GenerationJob(job_id=item_id, scene_id="scene-1", selection_start=start,
                                        selection_end=start + 8, scene_width=32, scene_height=32, scene_fps=24.0,
                                        **extra)
    edit(lambda live: live.generation_queue.extend([queued("i1", 0), queued("i2", 8), queued("i3", 16)]))
    name = mods.pins.new_kept_name("0123456789ab", 2)
    mods.cutoff.keep_for_job("2", EDITOR, mods.folder, {"p": 0}, name,
                             lambda kept, error: mods.kept.append((kept, error)) or True)
    mods.cutoff.pin_work_once()
    rendered, tries = [], []
    real_render = mods.editor.SonderEditor._render_scene_frames

    def render(self, proj, scene, start, end, **kwargs):
        rendered.append((start, end))
        return real_render(self, proj, scene, start, end, **kwargs)
    monkeypatch.setattr(mods.editor.SonderEditor, "_render_scene_frames", render)

    def run(ends="completed"):
        tries.append(1)
        prompt_id, token = str(uuid.uuid4()), uuid.uuid4().hex
        _register(mods, prompt_id, token, mods.kept[1][0])
        prompt = _job_prompt(mods, token)
        prompt["9"]["inputs"]["mark_queue_complete"] = True
        mods.queue.put(_entry(prompt_id, prompt))
        entry, item_id = mods.queue.get()
        mods.cutoff.pin_work_once()
        rendered.clear()
        mods.editor.SonderEditor().execute(
            project=mods.folder, project_name="Ignored", fps=24.0, width=32, height=32, scene_id="scene-1",
            selection_start=0, selection_end=24, prompt=prompt, unique_id=EDITOR)
        took = [q.job_id for q in statuses("running")]
        if ends == "completed":  # what the Save does with the item its run took
            edit(lambda live: [setattr(q, "status", "completed") for q in live.generation_queue
                               if q.job_id in took])
        if ends != "killed":
            mods.queue.task_done(item_id, {}, status=types.SimpleNamespace(
                status_str="success", completed=True, messages=[]))
        assert len(took) <= 1
        return (took or ["selection"])[0], rendered[-1]

    def statuses(state):
        return [q for q in mods.pm.load_project(mods.project_dir).generation_queue if q.status == state]
    mods.edit, mods.run, mods.queued, mods.statuses = edit, run, queued, statuses
    return mods


def test_jobs_take_the_items_in_order_and_then_the_selection(queue_world):
    assert [queue_world.run()[0] for _ in range(5)] == ["i1", "i2", "i3", "selection", "selection"]
    assert [q.job_id for q in queue_world.statuses("completed")] == ["i1", "i2", "i3"]


def test_with_no_items_a_job_renders_the_selection_of_its_click(jobs_world, monkeypatch):
    # The same job as above, from the list made before anything was queued.
    mods = jobs_world
    live = mods.pm.load_project(mods.project_dir)
    live.generation_queue.append(mods.state.GenerationJob(job_id="later", scene_id="scene-1", selection_end=8))
    mods.pm.save_project(live)
    _register(mods)
    prompt = _job_prompt(mods)
    mods.queue.put(_entry(JOB, prompt))
    assert _start(mods, prompt, JOB, monkeypatch) == {"user-clip": 0}
    assert [q.status for q in mods.pm.load_project(mods.project_dir).generation_queue] == ["pending"]


def test_a_restart_during_a_job_gives_its_item_back(queue_world):
    mods = queue_world
    assert mods.run()[0] == "i1"
    assert mods.run(ends="killed")[0] == "i2"  # the process dies: its claim is saved, its lease is gone
    mods.runs.reset_for_tests()
    mods.queue.currently_running.clear()
    assert [mods.run()[0] for _ in range(3)] == ["i2", "i3", "selection"]


def test_a_restart_after_a_take_landed_takes_the_next_item(queue_world):
    # The one case of a job that runs twice: its take is there, so the item is gone.
    mods = queue_world
    assert mods.run()[0] == "i1"
    mods.runs.reset_for_tests()
    assert mods.run()[0] == "i2"


def test_items_changed_after_the_click(queue_world):
    mods = queue_world

    def change(live):
        one, two, three = live.generation_queue
        two.selection_start, two.selection_end = 40, 48  # edited: runs with what it had
        live.generation_queue[:] = [mods.queued("new", 30), three, two]  # added, reordered, i1 removed
    mods.edit(change)
    assert [mods.run() for _ in range(3)] == [("i2", (8, 16)), ("i3", (16, 24)), ("selection", (0, 24))]
    assert [q.job_id for q in mods.statuses("pending")] == ["new"]


def test_items_a_canvas_run_took_are_passed_over(queue_world):
    mods = queue_world
    mods.edit(lambda live: setattr(live.generation_queue[0], "status", "completed"))
    assert [mods.run()[0] for _ in range(3)] == ["i2", "i3", "selection"]


def test_a_failed_item_stays_failed_and_run_again_takes_the_next(queue_world):
    mods = queue_world
    assert mods.run()[0] == "i1"

    def fail(live):
        live.generation_queue[1].status = "failed"
    mods.edit(fail)  # the second job's item failed with it
    assert mods.run()[0] == "i3"
    assert [q.job_id for q in mods.statuses("failed")] == ["i2"]
