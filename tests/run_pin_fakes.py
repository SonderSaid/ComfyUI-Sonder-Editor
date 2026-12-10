"""A fake run pin store and a pin worker loop for read-gate tests (Run cutoff Part 2.3).

`install(monkeypatch)` replaces `project_run_pins.take`/`release` with fakes and runs
`run_cutoff.pin_work_once` on a thread of the test's own, woken as the real worker is
(`sdk_runs.wait_pin_signal`). The fakes record every take and release, and can be told
to fail. Call ``stop()`` in teardown.
"""
import threading

from server import project_commit_journal, project_run_pins, run_cutoff
from server import sdk_runs as runs


class FakePin:
    """Stands in for `project_run_pins.RunPin` (copying a model keeps the same object)."""

    __slots__ = ("path", "owner", "name", "root")

    def __init__(self, path, owner):
        # A root written long ago: the overlap check (Part 2.5) finds nothing to tell.
        self.root = project_commit_journal.Identity(1, 1, 0)
        self.path, self.owner, self.name = path, owner, f"p-fake-{owner}"

    def __deepcopy__(self, memo):
        return self

    def __repr__(self):
        return f"FakePin({self.owner!r})"


class FakePins:
    def __init__(self):
        self.lock = threading.Lock()
        self.taken, self.released = [], []
        self.fail = ""  # a PinError code every take raises while set
        self.held = {}  # (dir, owner) -> FakePin
        self.gate = None  # a threading.Event a take waits on while set
        self._stop = threading.Event()
        self.thread = None

    def take(self, directory, owner):
        if self.gate is not None:
            self.gate.wait(5)
        with self.lock:
            if self.fail:
                raise project_run_pins.PinError(self.fail)
            key = (directory, owner)
            pin = self.held.get(key)
            if pin is None:
                pin = self.held[key] = FakePin(directory, owner)
            self.taken.append(key)
            return pin

    def release(self, directory, owner):
        with self.lock:
            self.released.append((directory, owner))
            return self.held.pop((directory, owner), None) is not None

    def loop(self):
        while not self._stop.is_set():
            runs.wait_pin_signal(0.02)
            if self._stop.is_set():
                break
            run_cutoff.pin_work_once()

    def stop(self):
        self._stop.set()
        if self.thread is not None:
            self.thread.join(2)


def install(monkeypatch, *, thread=True, resolver=None):
    fakes = FakePins()
    monkeypatch.setattr(project_run_pins, "take", fakes.take)
    monkeypatch.setattr(project_run_pins, "release", fakes.release)
    monkeypatch.setattr(run_cutoff, "_RESOLVER", [resolver])
    if thread:
        fakes.thread = threading.Thread(target=fakes.loop, name="test-run-pins", daemon=True)
        fakes.thread.start()
    return fakes
