"""Run pins (Run Marks the Cutoff, Phase 2, Part 2.1): the exact root a queued run reads.

² marks a test with a real second process (``run_pin_worker.py``). Nothing here calls
the store from a run yet: Part 2.3 does.
"""
import copy
import gc
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from server import project_manager as pm, project_repair as repair, project_run_pins as pins
from server import project_storage as ps, project_storage_lifecycle as lifecycle
from server.project_file_lock import CONTENDED
from server.timeline_state import Asset

WORKER = Path(__file__).with_name("run_pin_worker.py")
TIMEOUT = 400


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def fresh_store(monkeypatch):
    """Each test starts with no pins in this process, and lets go of what it took."""
    monkeypatch.setattr(pins, "_PROJECTS", {})
    monkeypatch.setattr(pins, "_NAMES_CACHE", {})
    yield
    pins.release_all()


class Peers:
    def __init__(self, flags):
        self.flags = flags
        self.flags.mkdir()
        self.running = []

    def start(self, role, *args, older=False):
        result = self.flags / f"result-{len(self.running)}"
        process = subprocess.Popen(
            [sys.executable, str(WORKER), str(self.flags), role, *map(str, args)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "RUN_PIN_RESULT": str(result),
                 "RUN_PIN_OLDER_COLLECTOR": "1" if older else "0"})
        process.result_file = result
        self.running.append(process)
        return process

    def finish(self, process, code=0):
        out, err = process.communicate(timeout=TIMEOUT)
        assert process.returncode == code, out + err
        return json.loads(process.result_file.read_text()) if process.result_file.exists() else None

    def raise_flag(self, name):
        (self.flags / name).touch()

    def wait(self, name, seconds=180):
        deadline = time.monotonic() + seconds
        while not (self.flags / name).exists():
            assert time.monotonic() < deadline, f"barrier {name} was never met"
            time.sleep(0.005)


@pytest.fixture
def peers(tmp_path):
    group = Peers(tmp_path / "flags")
    yield group
    for process in group.running:
        if process.poll() is None:
            process.kill()
            process.wait()
        for stream in (process.stdout, process.stderr):
            stream.close()


def make_project(tmp_path, name="Pinned", assets=4):
    project = pm.create_project(name, base_dir=str(tmp_path))
    project.assets = [Asset(asset_id=f"a{i}", name=f"a{i}", path=f"media/a{i}.mp4",
                            generation_params={"prompt": f"a{i}", "workflow": {"n": i}})
                      for i in range(assets)]
    ps.stage_prompt_history(project, [{"hash": "first"}])
    for _ in range(3):
        pm.save_project(project, notify=False)
    project_dir = project.project_dir
    del project
    gc.collect()  # no lease left here, so what the setup superseded can go now
    ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    return project_dir


def root(project_dir):
    return Path(project_dir) / "project.json"


def pins_dir(project_dir):
    return Path(project_dir) / "state" / "pins"


def pin_files(project_dir):
    folder = pins_dir(project_dir)
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


def provenance_file(project_dir, asset_id="a0"):
    """The file holding an asset's provenance in the live root."""
    data = json.loads(root(project_dir).read_text(encoding="utf-8"))
    descriptor = data["storage"]["components"][ps.asset_component_name(asset_id)]
    return Path(project_dir) / descriptor["path"]


def supersede(project_dir, prompt="superseded"):
    """Replace a0's provenance until neither retained set keeps the first one."""
    project = pm.load_project(project_dir)
    project.assets[0].generation_params = {"prompt": prompt}
    for _ in range(3):
        pm.save_project(project, notify=False)
    del project
    gc.collect()


def every_component(project_dir, project):
    """Opens every current and retained component the model's document names."""
    storage = project._raw_data["storage"]
    for group in ("components", "recovery_previous", "authoring_previous"):
        for name, descriptor in storage[group].items():
            if name == "prompt_history":
                ps._read_history_component(project_dir, descriptor)
            else:
                ps.read_component(project_dir, name, descriptor)


def orphan(project_dir, seed):
    descriptor = ps.publish_component(project_dir, "history_entry", {"orphan": seed}, format_version=3)
    return Path(project_dir) / descriptor["path"]


def no_copies(monkeypatch):
    """A volume without links (FAT, exFAT) or past NTFS's 1023 per file."""
    def refuse(*_args, **_kwargs):
        raise OSError(1142, "too many links")
    monkeypatch.setattr(pins.os, "link", refuse)


# ---------------------------------------------------------------------------
# Taking, sharing, releasing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("linked", [True, False])
def test_a_pin_keeps_the_root_it_was_taken_of_across_saves(tmp_path, monkeypatch, linked):
    project_dir = make_project(tmp_path)
    if not linked:
        no_copies(monkeypatch)
    before = root(project_dir).read_bytes()
    expected = pm.load_project(project_dir).to_dict(include_internal=True)
    pin = pins.take(project_dir, "run-1")
    assert pin.linked is linked
    assert Path(pin.path).read_bytes() == before

    supersede(project_dir)
    project = pm.load_project(project_dir)
    project.assets.append(Asset(asset_id="later", name="later", path="media/later.mp4"))
    pm.save_project(project, notify=False)

    assert root(project_dir).read_bytes() != before
    assert Path(pin.path).read_bytes() == before  # both paths: the link and the copy
    pinned = pm.load_pinned_project(project_dir, pin)
    assert pinned.to_dict(include_internal=True) == expected
    assert pinned.assets[0].generation_params["prompt"] == "a0"
    every_component(project_dir, pinned)
    assert not [name for name in pin_files(project_dir) if name.endswith(".part")]


def test_equal_states_share_one_pin_and_it_goes_after_its_last_owner(tmp_path):
    project_dir = make_project(tmp_path)
    first = pins.take(project_dir, "run-1")
    second = pins.take(project_dir, "run-2")
    assert second is first
    assert pins.owners(project_dir) == {first.name: 2}
    lock = pins._state(project_dir).lock_name
    assert pin_files(project_dir) == sorted([first.name, lock])

    assert pins.release(project_dir, "run-1")
    assert pin_files(project_dir) == sorted([first.name, lock])
    assert pins.release(project_dir, "run-2")
    assert pin_files(project_dir) == []  # the lock goes with the last pin
    assert not pins.release(project_dir, "run-2")


def test_a_later_state_gets_its_own_pin(tmp_path):
    project_dir = make_project(tmp_path)
    first = pins.take(project_dir, "run-1")
    supersede(project_dir)
    second = pins.take(project_dir, "run-2")
    assert second is not first
    assert pm.load_pinned_project(project_dir, first).assets[0].generation_params["prompt"] == "a0"
    assert pm.load_pinned_project(project_dir, second).assets[0].generation_params["prompt"] == "superseded"


def test_an_owner_taking_again_gets_its_first_pin(tmp_path):
    project_dir = make_project(tmp_path)
    first = pins.take(project_dir, "run-1")
    supersede(project_dir)
    assert pins.take(project_dir, "run-1") is first
    assert pins.owners(project_dir) == {first.name: 1}


def test_copies_are_not_shared(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    no_copies(monkeypatch)
    first = pins.take(project_dir, "run-1")
    second = pins.take(project_dir, "run-2")
    assert first is not second and not first.linked and not second.linked


def test_two_hundred_fifty_six_distinct_pins_pass_and_the_next_fails(tmp_path):
    project_dir = make_project(tmp_path)
    data = root(project_dir).read_bytes()
    for index in range(pins.MAX_PINS):
        pins.take(project_dir, f"run-{index}")
        # The same bytes as a new file: a save of an unchanged project, without its cost.
        fresh = Path(project_dir) / "fresh.tmp"
        fresh.write_bytes(data)
        os.replace(fresh, root(project_dir))
    with pytest.raises(pins.PinError) as caught:
        pins.take(project_dir, "one-too-many")
    assert caught.value.code == "too_many"
    assert len([name for name in pin_files(project_dir) if name.startswith("p-")]) == pins.MAX_PINS
    pins.release(project_dir, "run-0")
    pins.take(project_dir, "one-too-many")  # a released slot is free again


def test_three_hundred_equal_pins_are_one_file(tmp_path):
    project_dir = make_project(tmp_path)
    taken = {pins.take(project_dir, f"run-{index}").name for index in range(300)}
    assert len(taken) == 1
    assert len([name for name in pin_files(project_dir) if name.startswith("p-")]) == 1


def test_a_pin_name_fits_the_component_budget(tmp_path):
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    relative = os.path.relpath(pin.path, os.path.join(project_dir, "state"))
    assert len(relative) <= 69, relative
    assert len(pins._state(project_dir).lock_name) <= 40


def test_a_pin_is_taken_while_another_thread_holds_the_commit_lock(tmp_path):
    """C1: no project lock, so a run's pin never waits behind a save."""
    project_dir = make_project(tmp_path)
    holding, done = threading.Event(), threading.Event()

    def hold():
        with pm._project_commit_lock(project_dir):
            holding.set()
            done.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert holding.wait(10)
        started = time.monotonic()
        pins.take(project_dir, "run-1")
        assert time.monotonic() - started < 5
    finally:
        done.set()
        holder.join()


def test_a_missing_root_and_an_unusable_folder_fail_by_code(tmp_path):
    project_dir = make_project(tmp_path)
    (pins_dir(project_dir)).write_text("not a folder")
    with pytest.raises(pins.PinError) as caught:
        pins.take(project_dir, "run-1")
    assert caught.value.code == "unavailable"
    assert "\\" not in str(caught.value) and "/" not in str(caught.value)
    kept = orphan(project_dir, "behind-a-file")
    # A file can hold no pins: collection is not stopped by it.
    assert ps.collect_unreferenced_components(project_dir, retention_seconds=0) == [kept.name]

    other = make_project(tmp_path, name="Gone")
    os.remove(root(other))
    with pytest.raises(pins.PinError) as caught:
        pins.take(other, "run-1")
    assert caught.value.code == "no_project"
    assert pin_files(other) == []


def test_a_failed_copy_leaves_nothing(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    no_copies(monkeypatch)

    def fail(*_args, **_kwargs):
        raise OSError(28, "no space")

    monkeypatch.setattr(pins.os, "fsync", fail)
    with pytest.raises(pins.PinError) as caught:
        pins.take(project_dir, "run-1")
    assert caught.value.code == "copy_failed"
    assert pin_files(project_dir) == []


def test_a_pin_file_that_cannot_be_deleted_yet_is_retried(tmp_path, monkeypatch):
    """Another handle (a peer's collector) has it open."""
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    lock = pins._state(project_dir).lock_name
    real = os.remove

    def busy(path, *args, **kwargs):
        if os.path.basename(path) == pin.name:
            raise PermissionError(32, "in use")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(pins.os, "remove", busy)
    assert pins.release(project_dir, "run-1")
    assert pin_files(project_dir) == sorted([pin.name, lock])  # the lock stays with it
    assert pins._state(project_dir).lock_handle is not None
    monkeypatch.setattr(pins.os, "remove", real)
    assert pins.sweep(project_dir) == []
    assert pin_files(project_dir) == []


def test_releasing_asks_for_maintenance(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    asked = []
    monkeypatch.setattr(lifecycle, "request_maintenance", asked.append)
    pins.take(project_dir, "run-1")
    pins.release(project_dir, "run-1")
    assert asked == [project_dir]


# ---------------------------------------------------------------------------
# Reading a pin
# ---------------------------------------------------------------------------

def test_a_pinned_model_cannot_be_saved(tmp_path):
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    pinned = pm.load_pinned_project(project_dir, pin)
    assert pinned._sonder_run_pin is pin
    before = root(project_dir).read_bytes()
    pinned.name = "changed"
    for model in (pinned, copy.deepcopy(pinned)):
        with pytest.raises(pm.PinnedProjectError):
            pm.save_project(model, notify=False)
        with pytest.raises(pm.PinnedProjectError):
            pm.save_project(model, expected_modified_at=model.modified_at, notify=False)
    assert root(project_dir).read_bytes() == before
    assert not isinstance(pm.PinnedProjectError(), (ValueError, OSError, RuntimeError))


@pytest.mark.parametrize("edit", ["longer", "same_size"])
def test_an_in_place_edit_of_the_linked_root_is_caught(tmp_path, edit):
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    assert pin.linked
    info = os.stat(root(project_dir))
    with open(root(project_dir), "r+b") as handle:  # a text editor writing in place
        if edit == "longer":
            handle.seek(0, os.SEEK_END)
            handle.write(b" ")
        else:
            handle.write(handle.read(1))
    if edit == "same_size":
        os.utime(root(project_dir), ns=(info.st_atime_ns, info.st_mtime_ns + 10_000_000))
    with pytest.raises(pins.PinError) as caught:
        pm.load_pinned_project(project_dir, pin)
    assert caught.value.code == "changed"


def test_a_released_or_missing_pin_never_reads_live(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    other = pins.take(project_dir, "run-2")
    assert other is pin
    pins.release(project_dir, "run-1")
    pm.load_pinned_project(project_dir, pin)  # still held by run-2
    pins.release(project_dir, "run-2")
    with pytest.raises(pins.PinError) as caught:
        pm.load_pinned_project(project_dir, pin)
    assert caught.value.code == "released"

    pin = pins.take(project_dir, "run-3")
    os.remove(pin.path)  # reclaimed by mistake
    with pytest.raises(pins.PinError) as caught:
        pm.load_pinned_project(project_dir, pin)
    assert caught.value.code == "missing"

    elsewhere = make_project(tmp_path, name="Elsewhere")
    with pytest.raises(pins.PinError) as caught:
        pm.load_pinned_project(elsewhere, pins.take(project_dir, "run-4"))
    assert caught.value.code == "released"


def test_a_crlf_root_pins_and_loads(tmp_path):
    project_dir = make_project(tmp_path)
    text = root(project_dir).read_bytes()
    assert b"\r\n" not in text
    root(project_dir).write_bytes(text.replace(b"\n", b"\r\n"))
    expected = pm.load_project(project_dir).to_dict(include_internal=True)
    pin = pins.take(project_dir, "run-1")
    assert pm.load_pinned_project(project_dir, pin).to_dict(include_internal=True) == expected


def test_loading_a_pin_creates_no_folder(tmp_path):
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    os.rmdir(Path(project_dir) / "renders")
    pm.load_pinned_project(project_dir, pin)
    assert not (Path(project_dir) / "renders").exists()


# ---------------------------------------------------------------------------
# What the collector keeps
# ---------------------------------------------------------------------------

def test_a_pin_of_a_replaced_root_keeps_its_components(tmp_path):
    project_dir = make_project(tmp_path)
    first = provenance_file(project_dir)
    pin = pins.take(project_dir, "run-1")
    supersede(project_dir)
    assert provenance_file(project_dir) != first
    assert ps.collect_unreferenced_components(project_dir, retention_seconds=0) == []
    assert first.exists()
    every_component(project_dir, pm.load_pinned_project(project_dir, pin))

    pins.release(project_dir, "run-1")
    gc.collect()  # the pinned model's leases go too
    assert first.name in ps.collect_unreferenced_components(project_dir, retention_seconds=0)


@pytest.mark.parametrize("damage", ["unreadable", "part", "not_a_project"])
def test_a_pin_that_cannot_be_read_keeps_everything(tmp_path, damage):
    project_dir = make_project(tmp_path)
    kept = orphan(project_dir, 1)
    folder = pins_dir(project_dir)
    folder.mkdir()
    name = f"p-{'0' * 12}-1-{int(time.time() * 1000)}-1"
    if damage == "part":
        (folder / f"{name}.part").write_bytes(b"")
    elif damage == "unreadable":
        (folder / f"{name}.json").write_bytes(b"{not json")
    else:
        (folder / f"{name}.json").write_text("[]")
    assert ps.collect_unreferenced_components(project_dir, retention_seconds=0) == []
    assert kept.exists()
    for path in folder.iterdir():
        path.unlink()
    assert ps.collect_unreferenced_components(project_dir, retention_seconds=0) == [kept.name]


def test_parsed_pins_are_cached_per_file(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    pins.take(project_dir, "run-1")
    reads = []
    real = pins._read_bytes
    monkeypatch.setattr(pins, "_read_bytes", lambda path: reads.append(path) or real(path))
    first = pins.pinned_names(project_dir)
    assert first and pins.pinned_names(project_dir) == first
    assert len(reads) == 1


def test_an_older_collector_ignores_the_pins_and_the_pin_then_fails_visibly(tmp_path, monkeypatch):
    """A downgraded peer's collector cannot see pins: it may cost a pending run its
    pin's components, never project data, and the pin folder is left alone."""
    project_dir = make_project(tmp_path)
    first = provenance_file(project_dir)
    pin = pins.take(project_dir, "run-1")
    supersede(project_dir)
    monkeypatch.setattr(pins, "pinned_names", lambda _project_dir: set())
    assert first.name in ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    assert pin.name in pin_files(project_dir)
    with pytest.raises(ps.ProjectStorageError):
        pm.load_pinned_project(project_dir, pin)
    every_component(project_dir, pm.load_project(project_dir))


def test_check_and_repair_ignore_the_pins(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    pins.take(project_dir, "run-1")
    folder = pins_dir(project_dir)
    (folder / f"p-{'0' * 12}-1-1-1.part").write_bytes(b"")
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    report = repair.inspect_storage(project_dir)
    assert report["status"] == "healthy", report

    # A damaged project: its repair leaves the pin folder as it was.
    provenance_file(project_dir, "a1").unlink()
    report = repair.inspect_storage(project_dir)
    assert report["status"] == "damaged", report
    repair.repair_storage(project_dir, report["digest"])
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


# ---------------------------------------------------------------------------
# Liveness and reclaiming
# ---------------------------------------------------------------------------

def test_a_lock_name_lost_before_the_lock_is_never_used(tmp_path, monkeypatch):
    """A reclaimer took or removed the new lock file between its create and the lock:
    the owner moves on to a new name, and the abandoned one is cleared later. (Where a
    held name cannot change, Windows, the identity check is skipped; forced on here.)"""
    project_dir = make_project(tmp_path)
    monkeypatch.setattr(pins, "_NAMES_SWAP_UNDER_HANDLES", True)
    real = pins.ProjectFileLock.try_acquire
    outcomes = iter(["contended", "replaced"])

    def interfere(self):
        step = next(outcomes, None)
        outcome = real(self)
        if step == "contended":
            self.release()
            return CONTENDED
        if step == "replaced":
            monkeypatch.setattr(self, "holds_path", lambda: False)
        return outcome

    monkeypatch.setattr(pins.ProjectFileLock, "try_acquire", interfere)
    pin = pins.take(project_dir, "run-1")
    state = pins._state(project_dir)
    abandoned = sorted(name for name in pin_files(project_dir)
                       if name.startswith("l-") and name != state.lock_name)
    assert len(abandoned) == 2
    assert pin.name.startswith(f"p-{pins.INCARNATION}-{state.group}-")
    assert sorted(pins.sweep(project_dir)) == abandoned
    assert pin_files(project_dir) == sorted([pin.name, state.lock_name])


def test_the_maintenance_worker_reclaims_before_it_collects(tmp_path, monkeypatch, peers):
    project_dir = make_project(tmp_path)
    peers.finish(peers.start("crash", project_dir, "after_link"), code=3)
    assert len(pin_files(project_dir)) == 2
    worker = lifecycle.StorageMaintenanceWorker(interval=0)
    monkeypatch.setattr(lifecycle, "_worker", worker)
    worker.start()
    try:
        lifecycle.request_maintenance(project_dir)
        deadline = time.monotonic() + 30
        while pin_files(project_dir):
            assert time.monotonic() < deadline, pin_files(project_dir)
            time.sleep(0.02)
    finally:
        worker.stop()


@pytest.mark.parametrize("stage", ["after_lock", "after_link", "during_copy"])
def test_a_crashed_process_is_reclaimed(tmp_path, peers, stage):
    """²"""
    project_dir = make_project(tmp_path)
    first = provenance_file(project_dir)
    kept = orphan(project_dir, "control")
    peers.finish(peers.start("crash", project_dir, stage), code=3)
    left = pin_files(project_dir)
    expected = {"after_lock": {".lock"}, "after_link": {".lock", ".json"},
                "during_copy": {".lock", ".part"}}[stage]
    assert {os.path.splitext(name)[1] for name in left} == expected, left

    supersede(project_dir)
    removed = ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    if stage == "during_copy":
        assert removed == [] and kept.exists() and first.exists()  # a .part keeps everything
    elif stage == "after_link":
        assert first.exists()  # the dead process's pin still protects until reclaimed

    assert sorted(pins.sweep(project_dir)) == left
    assert pin_files(project_dir) == []
    removed = ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    assert not first.exists() and not kept.exists(), removed


def test_only_the_dead_owner_is_reclaimed(tmp_path, peers):
    """² A live and a dead owner."""
    project_dir = make_project(tmp_path)
    holder = peers.start("hold", project_dir)
    peers.wait("pinned")
    alive = json.loads(holder.result_file.read_text())
    supersede(project_dir)
    peers.finish(peers.start("crash", project_dir, "after_link"), code=3)
    dead = [name for name in pin_files(project_dir) if name not in (alive["pin"], alive["lock"])]
    assert len(dead) == 2

    assert sorted(pins.sweep(project_dir)) == sorted(dead)
    assert pin_files(project_dir) == sorted([alive["pin"], alive["lock"]])
    peers.raise_flag("release")
    peers.wait("released")
    peers.finish(holder)
    assert pin_files(project_dir) == []


@pytest.mark.parametrize("older", [False, True])
def test_a_pin_outlives_another_process_pinning_releasing_sweeping_and_restarting(tmp_path, peers, older):
    """² Process A (this one) pins a state. B pins the same state, releases it, reclaims
    and collects with no retention; a restarted B does it again. A still loads its pin
    and every component.

    ``older``: B's collector cannot see pins (a downgraded peer). It removes what only
    A's pin keeps, which proves the scenario reaches the race, and A's read then fails
    visibly instead of reading live (the accepted cost of a downgrade)."""
    project_dir = make_project(tmp_path)
    first = provenance_file(project_dir)
    pin = pins.take(project_dir, "run-a")
    b_process = peers.start("take_release_sweep", project_dir, older=older)
    peers.wait("peer_pinned")
    supersede(project_dir)
    assert provenance_file(project_dir) != first
    peers.raise_flag("superseded")

    b = peers.finish(b_process)
    assert b["released"] and b["pin"] != pin.name
    assert b["inode"] == os.stat(pin.path).st_ino  # B pinned the same state, as its own link
    if older:
        assert first.name in b["removed"]
        assert pin.name in pin_files(project_dir)  # the older peer leaves the pin folder alone
        with pytest.raises(ps.ProjectStorageError):
            pm.load_pinned_project(project_dir, pin)
        every_component(project_dir, pm.load_project(project_dir))
        return
    assert first.name not in b["removed"]
    restarted = peers.finish(peers.start("sweep", project_dir))
    assert first.name not in restarted["removed"] and pin.name not in restarted["reclaimed"]

    pinned = pm.load_pinned_project(project_dir, pin)
    assert pinned.assets[0].generation_params["prompt"] == "a0"
    every_component(project_dir, pinned)

    # Control: the same collection removes it once A lets go.
    pins.release(project_dir, "run-a")
    del pinned
    gc.collect()
    assert first.name in ps.collect_unreferenced_components(project_dir, retention_seconds=0)


def test_without_locks_pins_go_only_by_age(tmp_path):
    project_dir = make_project(tmp_path)
    folder = pins_dir(project_dir)
    folder.mkdir()
    born = int(time.time() * 1000)
    young = f"p-{'a' * 12}-1-{born}-1.json"
    old = f"p-{'b' * 12}-1-{born - (pins.NO_LOCKS_RECLAIM_SECONDS + 60) * 1000}-1.json"
    for name in (young, old):
        (folder / name).write_bytes(root(project_dir).read_bytes())
    assert pins.sweep(project_dir) == [old]  # no lock file: its owner cannot be proved dead
    assert pin_files(project_dir) == [young]


# ---------------------------------------------------------------------------
# The write registry
# ---------------------------------------------------------------------------

def test_the_pin_store_takes_no_project_lock_and_reaches_no_project_writer():
    """C1. The write registry's scan also fails on an unlisted writer."""
    source = Path(pins.__file__).read_text(encoding="utf-8")
    for sink in ("save_project", "write_project_root", "_project_commit_lock", "_project_write_lock"):
        assert sink not in source.split('"""', 2)[2], sink


# ---------------------------------------------------------------------------
# Audit fixes (2026-12-09)
# ---------------------------------------------------------------------------

def test_a_copy_whose_part_cannot_be_removed_keeps_its_lock_until_it_goes(tmp_path, monkeypatch):
    """Audit 1: antivirus holds the new .part, so neither the rename nor the cleanup
    works. The .part is doomed and the liveness lock stays, so it is retried here and a
    reclaimer could remove it if this process died."""
    project_dir = make_project(tmp_path)
    no_copies(monkeypatch)
    monkeypatch.setattr(pins, "_RENAME_RETRY_DELAYS", (None,))

    def held_rename(*_args, **_kwargs):
        raise PermissionError(32, "in use")

    real_remove = os.remove

    def held_remove(path, *args, **kwargs):
        if str(path).endswith(".part"):
            raise PermissionError(32, "in use")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(pins.os, "rename", held_rename)
    monkeypatch.setattr(pins.os, "remove", held_remove)
    with pytest.raises(pins.PinError) as caught:
        pins.take(project_dir, "run-1")
    assert caught.value.code == "copy_failed"
    state = pins._state(project_dir)
    part = [name for name in pin_files(project_dir) if name.endswith(".part")]
    assert len(part) == 1 and state.doomed == set(part)
    assert pin_files(project_dir) == sorted(part + [state.lock_name])

    monkeypatch.setattr(pins.os, "remove", real_remove)
    pins.sweep(project_dir)
    assert pin_files(project_dir) == [] and state.group is None


def test_a_passing_hold_on_the_copy_is_retried(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    no_copies(monkeypatch)
    real_rename, calls = os.rename, []

    def once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise PermissionError(32, "in use")
        return real_rename(*args, **kwargs)

    monkeypatch.setattr(pins.os, "rename", once)
    pin = pins.take(project_dir, "run-1")
    assert not pin.linked and len(calls) == 2
    pm.load_pinned_project(project_dir, pin)


def test_without_locks_an_owner_still_pins_and_cleans_up(tmp_path, monkeypatch, caplog):
    """Audit 7: the UNSUPPORTED owner path."""
    from server import project_file_lock
    project_dir = make_project(tmp_path)
    monkeypatch.setattr(project_file_lock, "_lock", lambda _fd: project_file_lock.UNSUPPORTED)
    monkeypatch.setattr(pins, "_NO_LOCKS_WARNED", set())
    with caplog.at_level("WARNING", logger="sonder_editor"):
        first = pins.take(project_dir, "run-1")
        supersede(project_dir)
        pins.take(project_dir, "run-2")
    assert sum("has no file locks" in record.getMessage() for record in caplog.records) == 1
    state = pins._state(project_dir)
    assert state.lock_handle is None and state.lock_name in pin_files(project_dir)
    pm.load_pinned_project(project_dir, first)
    pins.release(project_dir, "run-1")
    pins.release(project_dir, "run-2")
    assert pin_files(project_dir) == []


def test_a_peer_without_locks_is_reclaimed_only_by_age(tmp_path, monkeypatch):
    """Audit 7: a reclaimer facing a lock file it cannot lock."""
    from server import project_file_lock
    project_dir = make_project(tmp_path)
    monkeypatch.setattr(project_file_lock, "_lock", lambda _fd: project_file_lock.UNSUPPORTED)
    folder = pins_dir(project_dir)
    folder.mkdir()
    now = time.time()
    lock = folder / f"l-{'c' * 12}-1.lock"
    lock.write_bytes(b"")
    young = folder / f"p-{'c' * 12}-1-{int(now * 1000)}-1.json"
    young.write_bytes(root(project_dir).read_bytes())
    assert pins.sweep(project_dir) == []
    later = now + pins.NO_LOCKS_RECLAIM_SECONDS + 60
    os.utime(lock, (now - 60, now - 60))
    assert pins.sweep(project_dir, now=later) == [young.name, lock.name]
    assert pin_files(project_dir) == []


def test_a_dead_owner_whose_pin_cannot_be_deleted_yet_keeps_its_lock_file(tmp_path, monkeypatch, peers):
    """Audit 7: a reclaim whose deletes partly fail is taken again later."""
    project_dir = make_project(tmp_path)
    peers.finish(peers.start("crash", project_dir, "after_link"), code=3)
    left = pin_files(project_dir)
    real_remove = os.remove

    def busy(path, *args, **kwargs):
        if str(path).endswith(".json"):
            raise PermissionError(32, "in use")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(pins.os, "remove", busy)
    assert pins.sweep(project_dir) == []
    assert pin_files(project_dir) == left
    monkeypatch.setattr(pins.os, "remove", real_remove)
    assert sorted(pins.sweep(project_dir)) == left


def test_the_worker_reclaims_then_collects(tmp_path, monkeypatch):
    """Audit 7: the order, not only the outcome."""
    project_dir = make_project(tmp_path)
    order, done = [], threading.Event()
    monkeypatch.setattr(pins, "sweep", lambda requested: order.append("sweep"))

    def collect(requested, **_kwargs):
        order.append("collect")
        done.set()

    monkeypatch.setattr(ps, "collect_unreferenced_components", collect)
    worker = lifecycle.StorageMaintenanceWorker(interval=0)
    monkeypatch.setattr(lifecycle, "_worker", worker)
    worker.start()
    try:
        lifecycle.request_maintenance(project_dir)
        assert done.wait(20)
    finally:
        worker.stop()
    assert order == ["sweep", "collect"]


def test_a_failing_pin_sweep_does_not_stop_the_collection(tmp_path, monkeypatch):
    project_dir = make_project(tmp_path)
    done = threading.Event()

    def broken(_requested):
        raise OSError("broken")

    monkeypatch.setattr(pins, "sweep", broken)
    monkeypatch.setattr(ps, "collect_unreferenced_components", lambda requested, **_k: done.set())
    worker = lifecycle.StorageMaintenanceWorker(interval=0)
    monkeypatch.setattr(lifecycle, "_worker", worker)
    worker.start()
    try:
        lifecycle.request_maintenance(project_dir)
        assert done.wait(20)
    finally:
        worker.stop()


def _make_folder_link(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def test_a_junction_at_the_pin_folder_is_never_used(tmp_path):
    """Audit 5: pins are never written, read or deleted through a link or junction."""
    project_dir = make_project(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    foreign = elsewhere / f"p-{'d' * 12}-1-1-1.part"
    foreign.write_bytes(b"")
    _make_folder_link(pins_dir(project_dir), elsewhere)
    with pytest.raises(pins.PinError) as caught:
        pins.take(project_dir, "run-1")
    assert caught.value.code == "unavailable"
    with pytest.raises(ps.ProjectStorageError):
        pins.pinned_names(project_dir)
    kept = orphan(project_dir, "behind-a-junction")
    assert ps.collect_unreferenced_components(project_dir, retention_seconds=0) == []
    assert pins.sweep(project_dir, now=time.time() + 2 * pins.NO_LOCKS_RECLAIM_SECONDS) == []
    assert foreign.exists() and kept.exists()
    os.rmdir(pins_dir(project_dir)) if os.name == "nt" else os.unlink(pins_dir(project_dir))


def test_pins_copied_with_the_project_folder_are_cleared_in_the_copy(tmp_path):
    """Audit 8: a copy made while this process held a pin has this process's files."""
    import shutil
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    copied = tmp_path / "copied"
    shutil.copytree(project_dir, copied)
    before = pin_files(copied)
    assert len(before) == 2
    assert sorted(pins.sweep(str(copied))) == before
    assert pin_files(copied) == []
    assert pin_files(project_dir) == sorted([pin.name, pins._state(project_dir).lock_name])
    pm.load_pinned_project(project_dir, pin)


def test_links_of_one_file_are_parsed_once(tmp_path, monkeypatch):
    """Audit 2: a peer's pin of the same root shares the parse."""
    project_dir = make_project(tmp_path)
    pin = pins.take(project_dir, "run-1")
    os.link(pin.path, pins_dir(project_dir) / f"p-{'e' * 12}-1-{int(time.time() * 1000)}-1.json")
    reads = []
    real = pins._read_bytes
    monkeypatch.setattr(pins, "_read_bytes", lambda path: reads.append(path) or real(path))
    assert pins.pinned_names(project_dir)
    assert len(reads) == 1


def test_the_collector_parses_new_pins_before_its_lock(tmp_path, monkeypatch):
    """Audit 2: the first parse runs before the write lock; the locked passes hit the cache."""
    project_dir = make_project(tmp_path)
    pins.take(project_dir, "run-1")
    lock = pm._project_write_lock(project_dir)
    real, held_while_reading = pins._read_bytes, []

    def read(path):
        held_while_reading.append(lock.locked())
        return real(path)

    monkeypatch.setattr(pins, "_read_bytes", read)
    orphan(project_dir, "to-collect")
    ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    assert held_while_reading == [False]


def test_the_store_refuses_the_event_loop(tmp_path):
    """Audit 6: take, release and sweep block on file work."""
    import asyncio
    project_dir = make_project(tmp_path)

    async def on_loop(action):
        action()

    for action in (lambda: pins.take(project_dir, "run-1"), lambda: pins.release(project_dir, "run-1"),
                   lambda: pins.sweep(project_dir)):
        with pytest.raises(RuntimeError):
            asyncio.run(on_loop(action))


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot remove a name another handle holds open")
def test_a_lock_name_removed_under_the_owner_is_never_used_for_real(tmp_path, monkeypatch):
    """Audit 3 and 7: on POSIX a reclaimer can remove the new name between the owner's open
    and its lock. The owner's own check sees it and moves to a new name."""
    project_dir = make_project(tmp_path)
    real_open, opened = pins.ProjectFileLock._open, []

    def open_then_lose_the_name(self):
        fd = real_open(self)
        if not opened:
            opened.append(self._path)
            os.remove(self._path)
        return fd

    monkeypatch.setattr(pins.ProjectFileLock, "_open", open_then_lose_the_name)
    pin = pins.take(project_dir, "run-1")
    state = pins._state(project_dir)
    assert os.path.basename(opened[0]) != state.lock_name
    assert pin_files(project_dir) == sorted([pin.name, state.lock_name])
