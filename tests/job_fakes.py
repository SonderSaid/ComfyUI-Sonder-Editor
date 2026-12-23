"""Stand-ins for what the Sonder App's jobs run through (`server/job_line.py`): the pin
worker that keeps their timelines, and ComfyUI's ``/prompt`` with its queue's gate."""

import asyncio
import json

from server import job_gate


class FakePins:
    """`run_cutoff` for a `JobStore`: a timeline is kept at once, or with ``hold`` when
    the test says so."""

    def __init__(self):
        self.asked, self.stamps, self.canceled, self.dropped = {}, {}, [], []
        self.hold = False
        self.waiting = {}

    def keep_for_job(self, number, editor_key, project, stamp, name, done):
        self.asked[number], self.stamps[number] = (name, done), dict(stamp)
        if not self.hold:
            self.keep(number)

    def keep(self, number):
        name, done = self.asked.pop(number)
        return done({"name": name, "size": 1, "mtime_ns": 1}, "")

    def refuse(self, number, text):
        return self.asked.pop(number)[1](None, text)

    def keep_waiting(self, number):
        return self.waiting.get(number)

    def cancel_keep(self, number):
        self.asked.pop(number, None)
        self.canceled.append(number)

    def request_drop(self, project_dir, name):
        self.dropped.append((project_dir, name))


class FakeComfy:
    """ComfyUI's ``/prompt`` as `job_line` meets it. ``answers[n]`` replaces the n-th
    answer: an exception, ``(status, payload)`` without the queue being reached, or
    ``LOST``: it got into the queue, and the answer is lost."""

    LOST = "lost"

    def __init__(self):
        self.submitted, self.bodies, self.admitted = [], [], []
        self.answers = {}
        self.on_submit = None
        self.outputs = ["2"]  # what ComfyUI accepted of the prompt

    async def post(self, body):
        # As it would travel.
        body = json.loads(json.dumps(body))
        self.bodies.append(body)
        self.submitted.append(body["prompt"])
        answer = self.answers.get(len(self.bodies))
        if self.on_submit:
            result = self.on_submit(body["prompt"])
            if asyncio.iscoroutine(result):
                await result
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, tuple):
            return answer
        self.arrive(body)
        if answer == self.LOST:
            raise ConnectionResetError("the answer got lost")
        return 200, {"prompt_id": body["prompt_id"], "number": len(self.bodies), "node_errors": {}}

    def arrive(self, body):
        """The prompt reaches the queue's ``put``; whether it was queued."""
        item = (len(self.bodies), body["prompt_id"], body["prompt"], {"client_id": body["client_id"]}, self.outputs)
        if not job_gate.admit(item):
            return False
        self.admitted.append(item)
        return True


async def line_idle(line, timeout=5.0):
    """Until the line has nothing left to do right now: a job runs, or none can."""
    deadline = asyncio.get_running_loop().time() + timeout
    quiet = 0
    while quiet < 4:
        doc = line.store.view()
        # On a loaded machine the word of a change may still be on its way to the loop.
        due = bool(doc and doc["order"] and not doc["paused"] and line._current is None and not line._stopped)
        quiet = quiet + 1 if not due and (line._task is None or line._task.done()) else 0
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the line did not come to rest")
        await asyncio.sleep(0.003)
