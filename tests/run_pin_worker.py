"""The second process of ``test_project_run_pins.py``; never imported by it.

``python run_pin_worker.py <flags dir> <role> <project dir> [args…]``. Barriers are flag
files; one not raised in time exits non-zero. The result goes to a file: importing
``server`` can log to stdout. A crash role ends with ``os._exit(3)`` at the stage named,
so the OS, not Python, closes its files and drops its locks.
"""
import json
import os
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server import project_run_pins as pins, project_storage as ps  # noqa: E402

FLAGS = sys.argv[1]
BARRIER_SECONDS = 180
CRASHED = 3


def raise_flag(name):
    with open(os.path.join(FLAGS, name), "w"):
        pass


def wait_flag(name):
    deadline = time.monotonic() + BARRIER_SECONDS
    while not os.path.exists(os.path.join(FLAGS, name)):
        if time.monotonic() > deadline:
            raise SystemExit(f"barrier {name} was never met")
        time.sleep(0.005)


def report(value):
    with open(os.environ["RUN_PIN_RESULT"], "w") as handle:
        json.dump(value, handle)


def role_take_release_sweep(project_dir):
    """Pin the current state; once the test has superseded it, let the pin go, reclaim
    and collect with no retention."""
    pin = pins.take(project_dir, "peer")
    name, inode = pin.name, os.stat(pin.path).st_ino
    raise_flag("peer_pinned")
    wait_flag("superseded")
    released = pins.release(project_dir, "peer")
    reclaimed = pins.sweep(project_dir)
    removed = ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    report({"pin": name, "inode": inode, "released": released, "reclaimed": reclaimed,
            "removed": removed})


def role_sweep(project_dir):
    """A restarted server: reclaim and collect with no retention."""
    reclaimed = pins.sweep(project_dir)
    removed = ps.collect_unreferenced_components(project_dir, retention_seconds=0)
    report({"reclaimed": reclaimed, "removed": removed})


def role_hold(project_dir):
    pin = pins.take(project_dir, "holder")
    report({"pin": pin.name, "lock": pins._state(project_dir).lock_name})
    raise_flag("pinned")
    wait_flag("release")
    pins.release(project_dir, "holder")
    raise_flag("released")


def role_crash(project_dir, stage):
    def die(*_args, **_kwargs):
        os._exit(CRASHED)

    if stage == "after_lock":
        pins._create = die
    elif stage == "after_link":
        real = os.link

        def link(source, target, **kwargs):
            real(source, target, **kwargs)
            die()

        os.link = link
    elif stage == "during_copy":
        def refuse(*_args, **_kwargs):
            raise OSError(1142, "too many links")  # ERROR_TOO_MANY_LINKS, as NTFS's limit

        os.link = refuse
        pins._read_bytes = die
    else:
        raise SystemExit(f"unknown stage {stage}")
    pins.take(project_dir, "doomed")
    raise SystemExit("the crash stage was never reached")


if __name__ == "__main__":
    if os.environ.get("RUN_PIN_OLDER_COLLECTOR") == "1":
        # A pack from before run pins: its collector cannot see them.
        pins.pinned_names = lambda _project_dir: set()
    globals()["role_" + sys.argv[2]](*sys.argv[3:])
