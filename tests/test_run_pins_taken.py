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
        run_cutoff.await_read(stamped(sub, p=0), "pr", EDITOR, TARGET, progress=lambda *a: None)
    failed = [e for e in seen if e["type"] == "failed"]
    assert failed and failed[0]["submission"] == sub and failed[0]["verdict"] == "pin"


def test_the_read_returns_the_pin_and_says_it_is_keeping_the_project_state(worker):
    worker.gate = threading.Event()
    page = hello()
    sub = page["ids"][0]
    runs.bind_cutoff("pr", stamped(sub, p=0), "client-1")
    texts = []
    ticks = iter(range(0, 10_000))
    outcome = {}

    def go():
        try:
            outcome["pin"] = run_cutoff.await_read(
                stamped(sub, p=0), "pr", EDITOR, TARGET, progress=lambda t, n, c: texts.append((t, c)),
                clock=lambda: next(ticks) * 0.6)
        except BaseException as exc:  # noqa: BLE001 - inspected below
            outcome["error"] = exc
    thread = threading.Thread(target=go)
    thread.start()
    real_time.sleep(0.4)
    worker.gate.set()
    thread.join(3)
    assert outcome["pin"].owner == sub
    assert texts and texts[0][0].startswith("Keeping this run's project state") and texts[0][1] == "client-1"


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
            run_cutoff.await_read(stamped(sub, p=0), "pr", EDITOR, TARGET, Interrupt(), progress=lambda *a: None)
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
