"""The second process of ``test_job_store.py``; never imported by it.

``python job_store_worker.py <folder> <change> <before|after>``: adds two jobs and dies
right before or right after the replace of ``line.json`` that ``change`` makes. ``peek``
opens the list and prints its status code.
"""
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server import atomic_io, job_store as js, project_run_pins as pins, sdk_paths  # noqa: E402

folder, change, when = sys.argv[1:4]
store = js.JobStore(folder)
status = store.open()
if change == "peek":
    print(status["code"] or "ok")
    raise SystemExit(0)


def arm():
    real = atomic_io.atomic_replace

    def replace(src, dst, **options):
        if os.path.basename(dst) != js.LINE_FILE:
            return real(src, dst, **options)
        if when == "after":
            real(src, dst, **options)
        os._exit(3)
    sdk_paths.atomic_replace = replace


prompt = {"1": {"class_type": "SonderEditor", "inputs": {"project": "P"}}}
room = store.reserve_room(2)
if change == "add":
    arm()
number, ids = store.add({"project": "P", "project_dir": "/p"}, js.graph_payload(prompt, "1", []),
                        [{}, {}], room=room)
if change == "ready":
    arm()
store.mark_ready(number, {"name": pins.new_kept_name(store.list_id, int(number)), "size": 1, "mtime_ns": 1})
if change == "move":
    arm()
    store.move(ids[1], ids[0])
if change == "sent":
    arm()
store.mark_sent(ids[0])
arm()
store.end(ids[0])
raise SystemExit("the crash never came")
