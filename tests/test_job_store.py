"""The Sonder App's job list on disk (Jobs, feature break Plan D, Phase 1).

A crash is played by leaving the store as it is and loading the folder in a new one (the
lock is let go first, as the OS does); the last tests crash a real process.
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from server import job_store as js, project_run_pins as pins, sdk_paths
from server.job_store import BY_RESTART, BY_SONDER, BY_USER, FAILED, SAVING, SENT, WAITING, JobStoreError

WORKER = Path(__file__).with_name("job_store_worker.py")
PROMPT = {"1": {"class_type": "SonderEditor", "inputs": {"project": "P"}},
          "2": {"class_type": "KSampler", "inputs": {"seed": 0}}}
TARGETS = [{"binding_id": "seed", "targets": [["2", "seed"]]}]


class Pins:
    """Stands in for `run_cutoff`: records what the list asks for; the test answers."""

    def __init__(self):
        self.kept, self.canceled, self.dropped = {}, [], []

    def keep_for_job(self, number, editor_key, project, stamp, name, done):
        self.kept[number] = (name, done)

    def cancel_keep(self, number):
        self.canceled.append(number)

    def request_drop(self, project_dir, name):
        self.dropped.append((project_dir, name))


@pytest.fixture
def folder(tmp_path):
    return str(tmp_path / "jobs" / "8188")


@pytest.fixture
def make(folder):
    made = []

    def start(path=folder):
        store = js.JobStore(path, pins=Pins())
        made.append(store)
        store.open()
        return store
    yield start
    for store in made:
        crash(store)


def crash(store):
    """The process dies: nothing is saved, the OS lets the lock go."""
    lock, store._lock = store._lock, None
    if lock is not None:
        lock.release()


def payload(prompt=None):
    return js.graph_payload(prompt or PROMPT, "1", TARGETS)


def add(store, count=1, *, ready=True, project_dir="/p/one", **options):
    room = store.reserve_room(count)
    number, ids = store.add({"project": "P", "project_dir": project_dir, "scene": "Scene 1"}, payload(),
                            [{"seed": str(2 ** 63 + n)} for n in range(count)], room=room, **options)
    if ready:
        assert store.mark_ready(number, pin_of(store, number))
    return number, ids


def pin_of(store, number):
    return {"name": pins.new_kept_name(store.list_id, int(number)), "size": 10, "mtime_ns": 20}


def states(store):
    found = store.snapshot()
    return [(job_id, found["jobs"][job_id]["state"]) for job_id in found["order"]]


def on_disk(folder):
    with open(os.path.join(folder, "line.json"), encoding="utf-8") as handle:
        return json.load(handle)


def failing_saves(monkeypatch, *, times=None):
    """Every save of the list fails (or the next ``times``); its workflows still save."""
    real, left = sdk_paths.write_json_atomic, [times]

    def write(path, data, **options):
        if left[0] is None or left[0] > 0:
            if left[0] is not None:
                left[0] -= 1
            raise OSError(28, "no space")
        return real(path, data, **options)
    monkeypatch.setattr(sdk_paths, "write_json_atomic", write)
    return left


# -- adding -------------------------------------------------------------------------------

def test_a_new_list_writes_nothing_and_accepts_jobs(make, folder):
    store = make()
    assert store.status()["ok"] and not os.path.exists(os.path.join(folder, "line.json"))
    number, ids = add(store, 3, ready=False)
    assert states(store) == [(job_id, SAVING) for job_id in ids]
    found = store.snapshot()["jobs"][ids[2]]
    assert (found["index"], found["count"], found["seeds"]) == (3, 3, {"seed": str(2 ** 63 + 2)})
    assert store.graph(number)["prompt"] == PROMPT
    assert on_disk(folder)["order"] == ids


def test_an_accepted_job_survives_a_crash_and_waits_paused(make):
    store = make()
    number, ids = add(store, 2)
    crash(store)
    again = make()
    assert states(again) == [(job_id, WAITING) for job_id in ids]
    assert again.snapshot()["paused"] == {"by": BY_RESTART, "code": ""}
    assert again.graph(number)["editor_key"] == "1" and again.list_id == store.list_id


@pytest.mark.parametrize("what", ["graph", "list"])
def test_a_refused_add_never_appears_later(make, folder, monkeypatch, what):
    store = make()
    _number, first = add(store)
    with monkeypatch.context() as patch:
        if what == "list":
            failing_saves(patch)
        else:
            patch.setattr(sdk_paths, "write_bytes_atomic",
                          lambda *a, **k: (_ for _ in ()).throw(OSError(28, "no space")))
        with pytest.raises(JobStoreError) as refused:
            add(store, 2)
        assert refused.value.code == "not_saved"
    assert states(store) == [(first[0], WAITING)] and store.snapshot()["paused"] is None
    assert [n for n in os.listdir(folder) if n.startswith("g-")] == ["g-1.json"]
    _number, later = add(store)
    crash(store)
    assert states(make()) == [(first[0], WAITING), (later[0], WAITING)]


def test_a_cancel_before_the_save_adds_nothing(make, folder):
    store = make()
    with pytest.raises(JobStoreError) as refused:
        add(store, wanted=lambda: False)
    assert refused.value.code == "canceled"
    assert states(store) == [] and not [n for n in os.listdir(folder) if n.startswith("g-")]


def test_a_cancel_during_an_add_finds_the_jobs(make, monkeypatch):
    """Cancel arrives while the add is being saved: it waits for it, then removes."""
    store, saving, go = make(), threading.Event(), threading.Event()
    real = sdk_paths.write_json_atomic

    def slow(path, data, **options):
        saving.set()
        go.wait(5)
        return real(path, data, **options)
    monkeypatch.setattr(sdk_paths, "write_json_atomic", slow)
    added, removed = [], []
    first = threading.Thread(target=lambda: added.extend(add(store, 2, ready=False)[1]))
    first.start()
    assert saving.wait(5)
    second = threading.Thread(target=lambda: removed.extend(store.remove(
        [job_id for job_id in store.snapshot()["jobs"]] or added)["removed"]))
    go.set()
    first.join(5)
    second.start()
    second.join(5)
    assert sorted(removed) == sorted(added) and states(store) == []


def test_room_is_held_for_a_waiting_generate(make):
    store = make()
    rooms = [store.reserve_room(8) for _ in range(js.MAX_WAITING // 8)]
    with pytest.raises(JobStoreError) as full:
        store.reserve_room(1)
    assert full.value.code == "full"
    store.release_room(rooms[0])
    store.release_room(store.reserve_room(8))
    store.release_room(rooms[1])
    room = store.reserve_room(8)
    with pytest.raises(JobStoreError) as canceled:
        store.add({"project": "P", "project_dir": "/p"}, payload(), [{}] * 8, room=room, wanted=lambda: False)
    assert canceled.value.code == "canceled"
    store.reserve_room(16)  # a refused add let its room go too
    with pytest.raises(JobStoreError):
        store.add({"project": "P", "project_dir": "/p"}, payload(), [{}], room="unknown")


def test_failed_jobs_stay_and_only_their_number_is_limited(make, monkeypatch):
    monkeypatch.setattr(js, "MAX_WAITING", 4)
    monkeypatch.setattr(js, "MAX_JOBS", 10)
    store = make()
    failed = []
    for _ in range(2):
        _number, ids = add(store, 4)
        store.fail(ids, "x", "why")
        failed += ids
    assert states(store) == [] and set(store.snapshot()["jobs"]) == set(failed)
    with pytest.raises(JobStoreError) as refused:
        store.reserve_room(3)
    assert refused.value.code == "clear_failed"
    renamed = store.retry(failed)  # as many as may wait
    assert list(renamed) == failed[:4] and [job for job, _ in states(store)] == list(renamed.values())
    store.remove(failed[4:])
    crash(store)
    assert [job for job, _ in states(make())] == list(renamed.values())


def test_a_graph_is_checked_before_it_is_accepted(monkeypatch):
    with pytest.raises(JobStoreError) as damaged:
        js.graph_payload({"1": {"class_type": "Other", "inputs": {}}}, "1", [])
    with pytest.raises(JobStoreError) as target:
        js.graph_payload(PROMPT, "1", [{"binding_id": "s", "targets": [["9", "seed"]]}])
    monkeypatch.setattr(js, "MAX_GRAPH_BYTES", 50)
    with pytest.raises(JobStoreError) as large:
        payload()
    assert (damaged.value.code, target.value.code, large.value.code) == (
        "graph_damaged", "graph_damaged", "too_large")


# -- running ------------------------------------------------------------------------------

def test_sent_is_saved_before_anything_goes_out(make, folder, monkeypatch):
    store = make()
    _number, ids = add(store, 2)
    job = store.mark_sent(ids[0])
    assert job["seeds"] and job["generate_info"]["pin"]["name"].startswith(f"p-{store.list_id}-1-")
    assert on_disk(folder)["jobs"][ids[0]]["state"] == SENT
    with pytest.raises(JobStoreError) as busy:
        store.mark_sent(ids[1])
    assert busy.value.code == "busy"
    store.end(ids[0])
    failing_saves(monkeypatch)
    with pytest.raises(JobStoreError) as unsaved:
        store.mark_sent(ids[1])
    assert unsaved.value.code == "not_saved" and states(store) == [(ids[1], WAITING)]


def test_a_restart_puts_the_interrupted_job_first(make):
    store = make()
    _number, ids = add(store, 3)
    store.mark_sent(ids[1])
    crash(store)
    again = make()
    assert states(again) == [(ids[1], WAITING), (ids[0], WAITING), (ids[2], WAITING)]
    assert again.snapshot()["jobs"][ids[1]]["reason"]["code"] == js.REASON_INTERRUPTED
    crash(again)
    assert states(make())[0] == (ids[1], WAITING)


@pytest.mark.parametrize("saved", [True, False])
def test_an_ended_job_comes_back_only_if_its_end_was_never_saved(make, monkeypatch, saved):
    store = make()
    _number, ids = add(store, 3)
    store.mark_sent(ids[0])
    with monkeypatch.context() as patch:
        if not saved:
            failing_saves(patch)
        assert store.end(ids[0]) is saved
        # Gone at once here; and with the end unsaved nothing more may be sent.
        assert states(store) == [(ids[1], WAITING), (ids[2], WAITING)]
        if not saved:
            assert store.snapshot()["paused"] == {"by": BY_SONDER, "code": "not_saved"}
            with pytest.raises(JobStoreError):
                store.mark_sent(ids[1])
    crash(store)
    again = states(make())
    assert again == ([] if saved else [(ids[0], WAITING)]) + [(ids[1], WAITING), (ids[2], WAITING)]


def test_an_unsaved_end_is_saved_later(make, monkeypatch):
    store = make()
    _number, ids = add(store, 2)
    store.mark_sent(ids[0])
    failing_saves(monkeypatch, times=2)
    assert store.end(ids[0]) is False and store.flush() is False
    assert store.flush() is True and store.status()["saved"]
    crash(store)
    assert states(make()) == [(ids[1], WAITING)]


def test_a_job_that_did_not_arrive_waits_in_its_place(make):
    store = make()
    _number, ids = add(store, 2)
    store.mark_sent(ids[0])
    assert store.mark_unsent(ids[0]) and not store.mark_unsent(ids[0])
    assert states(store) == [(ids[0], WAITING), (ids[1], WAITING)]


def test_a_restart_while_saving_fails_the_jobs_and_they_cannot_run_again(make):
    store = make()
    _number, ids = add(store, 2, ready=False)
    crash(store)
    again = make()
    found = again.snapshot()
    assert found["order"] == [] and found["paused"] is None
    assert {found["jobs"][job_id]["reason"]["code"] for job_id in ids} == {js.REASON_RESTART_SAVING}
    assert again.retry(ids) == {}
    assert again.remove(ids)["removed"] == ids


# -- order, pause, bulk actions --------------------------------------------------------------

def test_moves_keep_the_running_job_first(make):
    store = make()
    _number, (a, b, c, d) = add(store, 4)
    store.mark_sent(a)
    store.move(d, a)
    assert [j for j, _ in states(store)] == [a, d, b, c]
    store.move(d, None)
    store.move(c, b)
    assert [j for j, _ in states(store)] == [a, c, b, d]
    for job_id, before, code in ((a, b, "running"), (b, "j-000000000000", "gone"), ("j-000000000000", b, "gone")):
        with pytest.raises(JobStoreError) as refused:
            store.move(job_id, before)
        assert refused.value.code == code
    store.end(a)
    crash(store)
    assert [j for j, _ in states(make())] == [c, b, d]


def test_a_failed_move_leaves_the_order(make, monkeypatch):
    store = make()
    _number, (a, b) = add(store, 2)
    failing_saves(monkeypatch, times=1)
    with pytest.raises(JobStoreError):
        store.move(b, a)
    assert [j for j, _ in states(store)] == [a, b]
    assert store.snapshot()["paused"] is None


def test_the_users_pause_lasts_and_sonders_ends_with_the_list(make):
    store = make()
    _number, ids = add(store)
    store.pause(BY_SONDER, "unreachable")
    assert store.snapshot()["paused"]["code"] == "unreachable"
    store.remove(ids)
    assert store.snapshot()["paused"] is None
    store.pause()
    store.pause(BY_SONDER, "unreachable")
    assert store.snapshot()["paused"]["by"] == BY_USER
    crash(store)
    again = make()
    assert again.snapshot()["paused"]["by"] == BY_USER
    again.resume()
    crash(again)
    assert make().snapshot()["paused"] is None


def test_remove_spares_the_running_job_and_what_the_user_did_not_see(make):
    store = make()
    _number, ids = add(store, 2)
    store.mark_sent(ids[0])
    _number, unseen = add(store)
    answer = store.remove([*ids, "j-000000000000"])
    assert answer == {"removed": [ids[1]], "running": [ids[0]], "saved": True}
    assert [j for j, _ in states(store)] == [ids[0], unseen[0]]


def test_run_again_has_a_new_id_so_an_old_list_cannot_reach_it(make):
    store = make()
    _number, ids = add(store)
    store.fail(ids, "node", "Failed in KSampler")
    new = store.retry(ids)[ids[0]]
    assert store.remove(ids)["removed"] == [] and states(store) == [(new, WAITING)]
    assert "ended" not in store.snapshot()["jobs"][new]


def test_a_snapshot_is_a_copy(make):
    store = make()
    _number, ids = add(store)
    store.snapshot()["jobs"][ids[0]]["state"] = SENT
    assert states(store) == [(ids[0], WAITING)]


# -- the lock and the file -----------------------------------------------------------------------

ACTIONS = {
    "room": lambda s: s.reserve_room(1), "sent": lambda s: s.mark_sent("j-000000000000"),
    "move": lambda s: s.move("j-000000000000", None), "retry": lambda s: s.retry([]),
    "ready": lambda s: s.mark_ready("1", {"name": "", "size": 0, "mtime_ns": 0}),
    "unsent": lambda s: s.mark_unsent("x"), "end": lambda s: s.end("x"), "fail": lambda s: s.fail(["x"], "x"),
    "fail saving": lambda s: s.fail_saving("1", "x"), "remove": lambda s: s.remove(["x"]),
    "pause": lambda s: s.pause(), "resume": lambda s: s.resume(), "snapshot": lambda s: s.snapshot(),
    "add": lambda s: s.add({}, b"", [{}], room=""), "keep": lambda s: s.keep_timeline("1", "1", {}),
}


def refuses_everything(store, code):
    assert store.status()["code"] == code and store.status()["text"]
    for name, action in ACTIONS.items():
        with pytest.raises(JobStoreError) as refused:
            action(store)
        assert refused.value.code == code, name
    assert store.list_id == "" and store.where("p-000000000000-1-1-1.json") is None


def test_a_second_server_on_the_port_can_change_nothing(make, folder):
    store = make()
    _number, ids = add(store)
    before = Path(folder, "line.json").read_bytes()
    second = make()
    refuses_everything(second, "in_use")
    second.close()
    assert Path(folder, "line.json").read_bytes() == before
    crash(store)
    assert second.open()["ok"] and states(second) == [(ids[0], WAITING)]


def test_two_ports_have_two_lists(make, tmp_path):
    one, two = make(str(tmp_path / "jobs" / "1")), make(str(tmp_path / "jobs" / "2"))
    add(one)
    assert states(two) == [] and one.list_id != two.list_id


def test_without_file_locks_there_are_no_jobs(make, monkeypatch):
    monkeypatch.setattr(js.ProjectFileLock, "try_acquire", lambda self: js.UNSUPPORTED)
    refuses_everything(make(), "no_locks")


def test_a_list_that_cannot_be_read_now_is_left_alone(make, folder, monkeypatch):
    store = make()
    _number, ids = add(store)
    crash(store)
    before = Path(folder, "line.json").read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(js, "_read", lambda path: (_ for _ in ()).throw(PermissionError(13, "held")))
        again = make()
        refuses_everything(again, "unreadable")
        assert sorted(os.listdir(folder)) == ["g-1.json", "line.json", "line.lock"]
    assert Path(folder, "line.json").read_bytes() == before
    assert again.open()["ok"] and states(again) == [(ids[0], WAITING)]


def test_a_newer_list_is_left_alone(make, folder):
    store = make()
    add(store)
    crash(store)
    doc = {**on_disk(folder), "version": js.VERSION + 1, "jobs": "a new shape"}
    Path(folder, "line.json").write_text(json.dumps(doc))
    refuses_everything(make(), "newer")
    assert on_disk(folder) == doc and "g-1.json" in os.listdir(folder)


def _broken(edit):
    def change(folder):
        doc = on_disk(folder)
        edit(doc)
        Path(folder, "line.json").write_text(json.dumps(doc))
    return change


def _first(doc, kind):
    return next(iter(doc[kind].values()))


DAMAGE = {
    "no JSON": lambda folder: Path(folder, "line.json").write_bytes(b'{"version": 1, "jobs"'),
    "zeros": lambda folder: Path(folder, "line.json").write_bytes(b"\0" * 400),
    "empty": lambda folder: Path(folder, "line.json").write_bytes(b""),
    "a list": lambda folder: Path(folder, "line.json").write_text("[]"),
    "version": _broken(lambda d: d.update(version="1")),
    "id": _broken(lambda d: d.update(id="../..")),
    "next": _broken(lambda d: d.update(next=1)),
    "paused": _broken(lambda d: d.update(paused={"by": "someone"})),
    "order twice": _broken(lambda d: d["order"].append(d["order"][0])),
    "order short": _broken(lambda d: d["order"].pop()),
    "order of lists": _broken(lambda d: d.update(order=[["x"]])),
    "state": _broken(lambda d: _first(d, "jobs").update(state="done")),
    "two sent": _broken(lambda d: [job.update(state="sent") for job in d["jobs"].values()]),
    "seeds": _broken(lambda d: _first(d, "jobs").update(seeds={"seed": 5})),
    "seed words": _broken(lambda d: _first(d, "jobs").update(seeds={"seed": "five"})),
    "job of no Generate": _broken(lambda d: _first(d, "jobs").update(generate="7")),
    "waiting without a pin": _broken(lambda d: _first(d, "generates").update(pin=None)),
    "pin name": _broken(lambda d: _first(d, "generates")["pin"].update(name="../../project.json")),
    "another list's pin": _broken(lambda d: _first(d, "generates")["pin"].update(
        name="p-000000000000-1-1-1.json")),
    "aliases": _broken(lambda d: _first(d, "generates").update(aliases="Project")),
    "no project": _broken(lambda d: _first(d, "generates").pop("project_dir")),
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_list_is_set_aside_whole_and_said(make, folder, damage):
    store = make()
    add(store, 2)
    crash(store)
    DAMAGE[damage](folder)
    damaged = Path(folder, "line.json").read_bytes()
    again = make()
    assert again.status()["ok"] and again.status()["notice"] == js.NOTICE_DAMAGED
    assert states(again) == [] and again.list_id != store.list_id
    aside = [n for n in os.listdir(folder) if n.startswith("damaged-")]
    assert len(aside) == 1 and Path(folder, aside[0], "line.json").read_bytes() == damaged
    assert os.path.exists(os.path.join(folder, aside[0], "g-1.json"))
    number, _ids = add(again)
    assert again.graph(number)["prompt"] == PROMPT and again._pins.dropped == []
    crash(again)
    later = make()
    assert later.status()["notice"] == js.NOTICE_DAMAGED  # until the user has seen it
    later.dismiss_notice()
    crash(later)
    assert make().status()["notice"] == ""


def test_a_damaged_list_that_cannot_be_moved_stops_jobs(make, folder, monkeypatch):
    store = make()
    add(store)
    crash(store)
    Path(folder, "line.json").write_bytes(b"{")
    monkeypatch.setattr(js.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError(13, "held")))
    refuses_everything(make(), "unreadable")
    assert Path(folder, "line.json").read_bytes() == b"{"
    assert not [n for n in os.listdir(folder) if n.startswith("damaged-")]


def test_a_copied_user_folder_takes_nothing_from_the_original(make, folder, tmp_path):
    import shutil
    store = make()
    _number, ids = add(store, 2)
    copied = str(tmp_path / "copy" / "8188")
    shutil.copytree(folder, copied, ignore=shutil.ignore_patterns("line.lock"))
    other = make(copied)
    found = other.snapshot()
    assert other.list_id != store.list_id and found["order"] == []
    assert {job["reason"]["code"] for job in found["jobs"].values()} == {js.REASON_COPIED}
    assert other.retry(ids) == {} and other.status()["notice"] == js.NOTICE_COPIED
    other.remove(ids)
    assert other._pins.dropped == []
    assert [j for j, _ in states(store)] == ids


def test_a_missing_or_damaged_workflow_is_told_from_an_unreadable_one(make, folder, monkeypatch):
    store = make()
    number, _ids = add(store)
    path = Path(folder, "g-1.json")
    whole = path.read_bytes()
    for damage in (whole[:-5], b"{}", whole.replace(b'"SonderEditor"', b'"Other"')):
        path.write_bytes(damage)
        with pytest.raises(JobStoreError) as damaged:
            store.graph(number)
        assert damaged.value.code == "graph_damaged"
    path.unlink()
    with pytest.raises(JobStoreError) as missing:
        store.graph(number)
    monkeypatch.setattr(js, "_read", lambda p: (_ for _ in ()).throw(PermissionError(13, "held")))
    with pytest.raises(JobStoreError) as held:
        store.graph(number)
    assert (missing.value.code, held.value.code) == ("graph_damaged", "graph_unreadable")


def test_the_folder_holds_only_what_the_list_names(make, folder):
    store = make()
    _n, one = add(store, 2)
    _n, two = add(store)
    Path(folder, "g-9.json").write_text("{}")
    Path(folder, "line.json.abc.tmp").write_text("half")
    Path(folder, "notes.txt").write_text("someone's")
    store.remove(one)
    assert sorted(os.listdir(folder)) == ["g-2.json", "line.json", "line.lock", "notes.txt"]


def test_an_unsaved_removal_keeps_the_workflow(make, folder, monkeypatch):
    store = make()
    _n, ids = add(store)
    with monkeypatch.context() as patch:
        failing_saves(patch)
        assert store.remove(ids)["saved"] is False
        assert "g-1.json" in os.listdir(folder)
    crash(store)
    assert [j for j, _ in states(make())] == ids


# -- the kept timeline's name -----------------------------------------------------------------------

def test_a_kept_name_is_protected_until_a_saved_list_lets_it_go(make, monkeypatch):
    store = make()
    number, ids = add(store, ready=False, project_dir="/p/one")
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    assert store.where(name) == "/p/one"  # before its file exists
    assert done({"name": name, "size": 1, "mtime_ns": 2}, "") is True
    assert states(store) == [(ids[0], WAITING)] and store.where(name) == "/p/one"
    with monkeypatch.context() as patch:
        failing_saves(patch)
        store.remove(ids)
        assert store.where(name) == "/p/one" and store._pins.dropped == []  # the file still names it
    assert store.flush() and store.where(name) == ""
    assert store._pins.dropped == [("/p/one", name)]


def test_a_timeline_that_could_not_be_kept_fails_its_jobs(make):
    store = make()
    number, ids = add(store, 2, ready=False)
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    assert done(None, "The prompt edit was refused.") is False
    found = store.snapshot()["jobs"]
    assert {found[i]["reason"]["text"] for i in ids} == {"The prompt edit was refused."}
    assert store.where(name) == "" and store._pins.canceled == []


def test_removing_saving_jobs_ends_the_wait_and_nobody_takes_the_pin(make):
    store = make()
    number, ids = add(store, 2, ready=False)
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    store.remove(ids[:1])
    assert store._pins.canceled == []
    store.remove(ids[1:])
    assert store._pins.canceled == [number] and store.where(name) == ""
    assert done({"name": name, "size": 1, "mtime_ns": 2}, "") is False  # the worker was at it


def test_a_worker_that_cannot_start_fails_the_jobs(make):
    store = make()
    number, ids = add(store, ready=False)
    store._pins.keep_for_job = lambda *a: (_ for _ in ()).throw(RuntimeError("no thread"))
    store.keep_timeline(number, "1", {"p": 0})
    assert store.snapshot()["jobs"][ids[0]]["state"] == FAILED


def test_an_unsaved_end_keeps_its_timeline_while_another_is_being_kept(make, monkeypatch):
    """The end of the first job is not on disk: a crash runs it again, with its timeline."""
    store = make()
    _number, first = add(store)
    pin = store.snapshot()["generates"]["1"]["pin"]["name"]
    number, _ids = add(store, ready=False)
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    store.mark_sent(first[0])
    with monkeypatch.context() as patch:
        failing_saves(patch)
        assert store.end(first[0]) is False
        assert done({"name": name, "size": 1, "mtime_ns": 2}, "") is True
        assert store.where(pin) and store._pins.dropped == []
    assert store.flush() and store._pins.dropped == [("/p/one", pin)]


def test_a_save_while_a_timeline_is_being_kept_does_not_let_it_go(make):
    store = make()
    number, _ids = add(store, ready=False)
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    store.pause()
    assert store.where(name) == "/p/one" and store._pins.dropped == []
    assert done({"name": name, "size": 1, "mtime_ns": 2}, "") and store.where(name) == "/p/one"


def test_jobs_that_failed_while_their_timeline_was_kept_do_not_take_it(make):
    store = make()
    number, ids = add(store, ready=False)
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    store.fail(ids, "x", "why")
    assert store._pins.canceled == [number]
    assert done({"name": name, "size": 1, "mtime_ns": 2}, "") is False
    assert store.snapshot()["generates"][number]["pin"] is None and store.retry(ids) == {}


def test_text_that_utf8_cannot_hold_never_stops_the_list(make):
    """ComfyUI accepts a lone surrogate in a prompt and can return one in an error."""
    store = make()
    prompt = {**PROMPT, "3": {"class_type": "Text", "inputs": {"text": "a \ud800 b"}}}
    number, ids = store.add({"project": "P", "project_dir": "/p", "scene": "bad \udc80 name"}, payload(prompt),
                            [{}, {}], room=store.reserve_room(2))
    assert store.graph(number)["prompt"] == prompt  # sent as it was
    store.mark_ready(number, pin_of(store, number))
    assert store.fail(ids[:1], "node", "No file bad\udc80.mp4", "OSError: bad\udc80.mp4") is True
    crash(store)
    found = make().snapshot()
    assert found["generates"][number]["scene"] == "bad \ufffd name"
    assert found["jobs"][ids[0]]["reason"]["text"] == "No file bad\ufffd.mp4"
    assert found["jobs"][ids[0]]["reason"]["detail"] == "OSError: bad\ufffd.mp4"


def test_comfyuis_own_line_stays_with_a_failed_job_until_it_runs_again(make):
    store = make()
    _number, ids = add(store, 3)
    assert store.fail(ids[:1], "failed", "The run failed.", "ValueError: " + "x" * 900) is True
    assert store.fail(ids[1:2], "failed", "The run failed.") is True
    crash(store)
    store = make()
    first, second = (store.snapshot()["jobs"][job_id]["reason"] for job_id in ids[:2])
    assert first["detail"] == "ValueError: " + "x" * 488
    assert second == {"code": "failed", "text": "The run failed."}  # as a list without it was written
    renamed = store.retry(ids[:1])
    assert store.snapshot()["jobs"][renamed[ids[0]]]["reason"] is None


@pytest.mark.parametrize("detail", [None, 5, ["x"], {}])
def test_a_detail_that_is_no_text_is_a_damaged_list(detail):
    doc = {"id": "0" * 12, "path": "/p", "next": 2, "paused": None, "order": [],
           "generates": {"1": {"project": "P", "project_dir": "/p", "added": 1, "pin": None}},
           "jobs": {"j-" + "0" * 12: {"generate": "1", "state": "failed", "index": 1, "count": 1, "seeds": {},
                                      "reason": {"code": "failed", "text": "t", "detail": "d"}}}}
    assert js._problem(doc) == ""
    doc["jobs"]["j-" + "0" * 12]["reason"]["detail"] = detail
    assert js._problem(doc) == "reason"


def test_the_list_and_its_workflows_are_flushed_to_the_disk(make, monkeypatch):
    store, flushed, real = make(), [], os.fsync
    monkeypatch.setattr(sdk_paths.os, "fsync", lambda fd: flushed.append(1) or real(fd))
    add(store, ready=False)
    assert len(flushed) >= 2
    flushed.clear()
    store.pause()
    assert flushed


def test_closing_ends_every_wait(make):
    store = make()
    number, _ids = add(store, ready=False)
    store.keep_timeline(number, "1", {"p": 0})
    name, done = store._pins.kept[number]
    store.close()
    assert store._pins.canceled == [number] and done({"name": name, "size": 1, "mtime_ns": 2}, "") is False
    refuses_everything(store, "closed")


def test_the_event_loop_never_writes_the_list(make):
    import asyncio
    store = make()

    async def on_the_loop():
        store.pause()
    with pytest.raises(Exception, match="loop"):
        asyncio.run(on_the_loop())
    assert store.snapshot()["paused"] is None


# -- a real process ------------------------------------------------------------------------------------

@pytest.mark.parametrize("stage, expected", [
    ("add before", []), ("add after", ["restart_while_saving"] * 2),
    ("ready before", ["restart_while_saving"] * 2), ("ready after", ["", ""]),
    ("sent before", ["", ""]), ("sent after", ["interrupted", ""]),
    ("end before", ["interrupted", ""]), ("end after", [""]),
    ("move before", ["", ""]), ("move after", ["", ""]),
])
def test_a_process_killed_around_every_save(folder, make, stage, expected):
    """² Killed right before or right after the replace of `line.json`."""
    process = subprocess.run([sys.executable, str(WORKER), folder, *stage.split()],
                             capture_output=True, text=True, timeout=300)
    assert process.returncode == 3, process.stdout + process.stderr
    store = make()
    assert store.status()["ok"] and store.status()["notice"] == ""
    found = store.snapshot()
    ids = found["order"] or list(found["jobs"])
    assert [(found["jobs"][i]["reason"] or {}).get("code", "") for i in ids] == expected
    if found["order"]:
        assert found["paused"]["by"] == BY_RESTART
    if stage.startswith("move"):
        assert [found["jobs"][i]["index"] for i in ids] == ([1, 2] if stage.endswith("before") else [2, 1])
    assert not [n for n in os.listdir(folder) if n.endswith(".tmp")]


def test_a_real_second_process_is_locked_out(make, folder):
    """²"""
    store = make()
    add(store)
    process = subprocess.run([sys.executable, str(WORKER), folder, "peek", "-"],
                             capture_output=True, text=True, timeout=300)
    assert process.returncode == 0 and process.stdout.strip().endswith("in_use"), process.stdout + process.stderr


# -- what the line and the pages use (Phase 2) ----------------------------------------------

def test_every_change_is_told_inside_it_and_a_broken_listener_stops_nothing(folder):
    told = []
    store = js.JobStore(folder, pins=Pins(), on_change=lambda: told.append(store.status()["revision"]))
    store.open()
    try:
        told.clear()
        _, ids = add(store, 2)
        assert told and told[-1] == store.status()["revision"]
        for change in (lambda: store.pause(), lambda: store.resume(), lambda: store.move(ids[1], ids[0]),
                       lambda: store.remove([ids[0]])):
            before = len(told)
            change()
            assert len(told) > before
        store._on_change = lambda: 1 / 0
        store.remove([ids[1]])
        assert store.snapshot()["order"] == []
    finally:
        crash(store)


def test_remove_where_takes_only_what_it_is_asked_for_and_spares_the_running_job(make):
    store = make()
    _, one = add(store, 2, project_dir="/p/one")
    _, two = add(store, 1, project_dir="/p/two")
    store.mark_sent(one[0])
    result = store.remove_where(lambda job, generate: generate["project_dir"] == "/p/one")
    assert result["removed"] == [one[1]] and result["running"] == [one[0]]
    assert [job_id for job_id, _ in states(store)] == [one[0], two[0]]


def test_the_published_list_never_changes_under_its_reader(make, folder):
    assert js.JobStore(folder, pins=Pins()).view() is None
    store = make()
    _, ids = add(store, 2)
    seen = store.view()
    order = list(seen["order"])
    store.remove([ids[0]])
    assert seen["order"] == order and store.view()["order"] == [ids[1]]


def test_saving_an_unsaved_end_again_leaves_the_published_list_alone(make, monkeypatch):
    store = make()
    _number, ids = add(store)
    store.mark_sent(ids[0])
    failing_saves(monkeypatch, times=1)
    store.end(ids[0])
    seen = store.view()
    before = json.dumps(seen)
    assert store.flush() is True and store.view() is not seen and json.dumps(seen) == before


def test_only_what_waited_at_the_load_is_from_before(make):
    store = make()
    _number, old = add(store, 2)
    assert not store.is_from_before(old[0])
    crash(store)
    again = make()
    _number, new = add(again)
    assert [again.is_from_before(job_id) for job_id in [*old, *new]] == [True, True, False]


def test_every_reason_the_line_and_the_routes_use_has_a_sentence():
    for code in ("full", "clear_failed", "canceled", "running", "gone", "unreachable", "comfyui_error", "no_gate",
                 "unsupported", "comfyui_too_old", "tls_unsupported", "projects_missing", "line_error", js.NOTICE_DAMAGED, js.NOTICE_COPIED):
        assert js.has_sentence(code) and js.sentence(code).endswith(".")
