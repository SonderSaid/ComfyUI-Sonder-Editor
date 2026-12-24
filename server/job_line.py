"""The Sonder App's line: sends the jobs of the list to ComfyUI, one at a time.

``job_store`` owns which jobs exist and what is saved; this module decides when one is
sent, follows it, and tells the list how it ended. A sent job's state and outcome are an
ordinary ``SdkRun`` of ``sdk_runner``; `JobLine` belongs to that runner and works on its
event loop only (the list's own changes go to a thread).

**One step at a time.** `step` settles the job whose run ended, or sends the first one
that can go. Its task runs while there is something to do and starts again with `kick`:
after any change of the list, and when a job's run ends. An error in a step pauses the
line; it never ends it for good.

**Sent once.** A job is saved as ``sent`` before it goes out, and every try has a run, a
token and a prompt id of its own. Whether a try got into ComfyUI's queue is asked of the
gate (`sdk_runs`, *Attempts*), never of the HTTP answer: a try that is not in is given up
first, and only then may the job go out again.

**Whose page shows a job.** ``owners`` names the session per Generate. It changes when a
Generate is added, and under the runner's open lock: an Open takes over the jobs of its
project that no session has, a dropped session leaves its own. A job without a session
is sent all the same; the line then holds its run until an Open takes it.
"""

from __future__ import annotations

import asyncio
import functools
import contextlib
import logging
import os
import secrets
import time
import uuid
from typing import Any, Callable, Iterable

from . import job_gate, job_store, run_control, run_feedback, sdk_progress, sdk_runs
from .job_store import BY_SONDER, BY_USER, FAILED, SAVING, SENT, WAITING, JobStoreError

logger = logging.getLogger("sonder_editor")

# A send that does not get in is tried again for this long, then the line pauses.
TRY_FOR_SEC = 30.0
TRY_DELAYS_SEC = (1.0, 2.0, 4.0, 8.0)
SUBMIT_TIMEOUT_SEC = 120.0
# A project folder that cannot be read: how long one look may take, and until the next.
PROJECT_LOOK_SEC = 10.0
PROJECT_AGAIN_SEC = 30.0
UNSAVED_AGAIN_SEC = 5.0
UNINSTALL_AGAIN_SEC = 1.0
AFTER_ERROR_SEC = 5.0
SAVING_LOOK_SEC = 0.5  # how often what a job waits for is read, for the pages
OPEN_WAIT_SEC = 5.0  # for a server that is just closing (a quick restart)
OPEN_AGAIN_SEC = 2.0
OPEN_AGAIN_MAX_SEC = 10.0

# Errors of ComfyUI's /prompt that are not about the workflow.
_NOT_THE_WORKFLOW = frozenset({"", "invalid_prompt_id", "no_prompt"})
_REFUSED_TEXT = "ComfyUI didn't accept this job."
_GATE_TEXTS = {
    job_gate.REFUSED_NO_SAVE: "ComfyUI would have skipped this job's save, so it was not run.",
    job_gate.REFUSED_CHANGED: "Another node pack changed this job on its way into ComfyUI's queue, so it was not run.",
}


class _Sent:
    """The one job the line is sending or following."""

    __slots__ = ("job_id", "generate", "run", "prompt_id", "failure")

    def __init__(self, job_id: str, generate: dict, run: Any, prompt_id: str) -> None:
        self.job_id = job_id
        self.generate = generate
        self.run = run
        self.prompt_id = prompt_id
        self.failure: tuple[str, str] | None = None  # (code, text) when it never ran


class JobLine:
    def __init__(self, runner: Any, store: job_store.JobStore, *, submit: Callable[[dict], Any],
                 gate: Callable[[Any], bool] = job_gate.in_place,
                 capability: Callable[[], dict] | None = None) -> None:
        self.store = store
        self.owners: dict[str, str] = {}  # Generate number -> session id
        # A Generate that waited for edits, by its run id -> its number and its jobs.
        self._became: dict[str, tuple[str, list[str]]] = {}
        self._runner = runner
        self._submit = submit
        self._gate = gate
        self._capability = capability
        self._current: _Sent | None = None
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._adding = asyncio.Lock()
        self._stopped = False
        self._starting: asyncio.Task | None = None
        self._opening: asyncio.Task | None = None
        self._opened_at = float("-inf")
        self._again: asyncio.Task | None = None
        self._handing: asyncio.Task | None = None
        self._trying: tuple[str, float, int] | None = None  # job id, since when, tries
        self._not_before = 0.0
        self._missing: dict[str, float] = {}  # project folder -> when it was last looked at
        self._looks: dict[str, asyncio.Task] = {}
        self._alive: set[str] = set()  # jobs seen not failed, of which a failure is news
        self._waiting_told: Any = None

    # -- the server's life ---------------------------------------------------------

    async def start(self, _app: Any = None) -> None:
        """Open the list when the server starts, with no page there. In the background: a
        server that is just closing may still hold it."""
        self._runner.remember_loop()
        self._starting = asyncio.ensure_future(self.ensure_open(OPEN_WAIT_SEC))

    async def ensure_open(self, wait: float = 0.0) -> dict:
        """The list's status, after another try to open one that is not."""
        status = self.store.status()
        if status["ok"] or self._stopped:
            return status
        if self._opening is None or self._opening.done():
            if time.monotonic() - self._opened_at < OPEN_AGAIN_SEC:
                return status
            self._opening = asyncio.ensure_future(self._open_list(wait))
        try:
            await asyncio.shield(self._opening)
        except Exception:
            logger.exception("Opening the Sonder job list failed")
        self._opened_at = time.monotonic()
        self.kick()
        return self.store.status()

    async def _open_list(self, wait: float) -> None:
        if (await asyncio.to_thread(self.store.open, wait))["ok"]:
            # A page that opened before the list did has none of its jobs yet. Not waited
            # for: an Open may hold the lock this needs.
            self._handing = asyncio.ensure_future(self._runner.hand_out_jobs())

    def open_soon(self) -> None:
        """A page wants the jobs of a list that is not open: keep trying, ever less often."""
        async def again() -> None:
            delay = max(0.0, self._opened_at + OPEN_AGAIN_SEC - time.monotonic())
            wait = OPEN_AGAIN_SEC
            while not self._stopped:
                await asyncio.sleep(delay)
                if (await self.ensure_open())["ok"]:
                    return
                delay = wait = min(wait * 2, OPEN_AGAIN_MAX_SEC)
        if not self._stopped and not self.store.status()["ok"] and (self._again is None or self._again.done()):
            self._again = asyncio.ensure_future(again())

    async def stop(self, _app: Any = None) -> None:
        self._stopped = True
        for task in (self._task, self._again):
            if task is not None:
                task.cancel()
        await asyncio.to_thread(self.store.close)

    # -- waking up -------------------------------------------------------------------

    def changed(self) -> None:
        """The list changed (`JobStore`'s ``on_change``, on any thread)."""
        self._runner.call_on_loop(self._after_change)

    def _after_change(self) -> None:
        self._tell_failures()
        self._runner.emit_all()
        self.kick()

    def kick(self) -> None:
        """Look again. On the event loop."""
        if self._stopped:
            return
        if self._task is not None and not self._task.done():
            if self._wake is not None:
                self._wake.set()
            return
        self._task = asyncio.ensure_future(self._work())

    async def _work(self) -> None:
        self._wake = asyncio.Event()
        while not self._stopped:
            self._wake.clear()
            try:
                delay = await self.step()
            except Exception:
                logger.exception("The Sonder App's line failed")
                await self._pause("line_error")
                delay = AFTER_ERROR_SEC
            if delay is None:
                if self._wake.is_set():
                    continue
                return
            if delay > 0:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), delay)

    # -- one step ----------------------------------------------------------------------

    async def step(self) -> float | None:
        """Do what can be done now. Returns the seconds until the next look, or None to
        wait for a `kick`."""
        current = self._current
        if current is not None:
            if not current.run.final:
                return None
            await self._settle(current)
            return 0.0
        status = self.store.status()
        if not status["ok"]:
            return None
        delay = None
        if not status["saved"] and not await self._io(self.store.flush):
            delay = UNSAVED_AGAIN_SEC
        doc = self.store.view()
        if doc is None or doc["paused"] or not doc["order"]:
            return delay
        if self._runner.uninstalling():
            return UNINSTALL_AGAIN_SEC
        early = self._not_before - time.monotonic()
        if early > 0:
            return early
        for job_id in doc["order"]:
            job = doc["jobs"][job_id]
            generate = doc["generates"][job["generate"]]
            if job["state"] == SAVING:
                self._tell_waiting(job["generate"])
                return SAVING_LOOK_SEC
            if job["state"] != WAITING:
                return delay
            found = await self._project_is_there(generate)
            if self.store.view() is not doc:
                return 0.0  # changed meanwhile: another job may be first now
            if found:
                return await self._send(job_id, job, generate)
        await self._pause("projects_missing")
        return delay

    def _tell_waiting(self, number: str) -> None:
        waiting = self.store.waiting_for(number)
        if (number, waiting) != self._waiting_told:
            self._waiting_told = (number, waiting)
            self._runner.emit_all()

    async def _project_is_there(self, generate: dict) -> bool:
        """Whether the project's folder can be reached. Only a look, not a read: right
        after a take the page is reading that project, and the next job would wait behind
        it. One look at a time per project: a drive that hangs holds one thread, not more
        each time."""
        folder = generate["project_dir"]
        looked = self._missing.get(folder)
        if looked is not None and time.monotonic() - looked < PROJECT_AGAIN_SEC:
            return False
        look = self._looks.get(folder)
        if look is None:
            look = self._looks[folder] = asyncio.ensure_future(self._runner.find_project(generate["project"]))
            look.add_done_callback(lambda _task: self._looks.pop(folder, None))
        await asyncio.wait({look}, timeout=PROJECT_LOOK_SEC)
        found = ""
        if look.done():
            try:
                found = look.result()
            except Exception:
                logger.warning("A Sonder App job's project could not be read", exc_info=True)
        if found and _same_folder(found, folder):
            self._missing.pop(folder, None)
            return True
        if looked is None:
            logger.warning("The project %s of a waiting job cannot be read; its jobs keep their place",
                           generate["project"])
        self._missing[folder] = time.monotonic()
        self._runner.emit_all()
        return False

    # -- sending -------------------------------------------------------------------------

    async def cannot_send(self) -> str:
        """Why no job can be sent on this ComfyUI, as a `job_store.sentence` code, or ""."""
        capability = await asyncio.to_thread(self._capability or run_control.branch_capability)
        if not capability["ok"]:
            return capability["reason"] if job_store.has_sentence(capability["reason"]) else "unsupported"
        try:
            return "" if self._gate(self._runner.prompt_queue()) else "no_gate"
        except Exception:
            logger.warning("ComfyUI's queue could not be looked at", exc_info=True)
            return "no_gate"

    async def _send(self, job_id: str, job: dict, generate: dict) -> float | None:
        problem = await self.cannot_send()
        if problem:
            await self._pause(problem)
            return None
        with self._runner.busy():  # an uninstall waits for a send
            return await self._send_busy(job_id, job, generate)

    async def _send_busy(self, job_id: str, job: dict, generate: dict) -> float | None:
        number = job["generate"]
        try:
            data = await self._io(self.store.graph, number)
        except JobStoreError as exc:
            if exc.code != "graph_damaged":
                return await self._try_later(job_id, exc.code)
            await self._io(self.store.fail, [other for other, entry in self._jobs().items()
                                             if entry["generate"] == number], exc.code)
            return 0.0
        seeds = {binding_id: int(value) for binding_id, value in job["seeds"].items()}
        token, prompt_id = secrets.token_urlsafe(24), str(uuid.uuid4())
        # The run is there before the job is ``sent``, so a page counts it once: as
        # waiting, or as this run. An Open meanwhile takes the run, not the job.
        run = self._runner.new_job_run(job_id, job, generate, seeds, token, prompt_id, self.owners.get(number, ""))
        current = self._current = _Sent(job_id, generate, run, prompt_id)
        try:
            await self._io(self.store.mark_sent, job_id)
        except JobStoreError as exc:
            if run.cancel_requested and exc.code != "not_saved":
                self._runner.end_job_run(run, canceled=True)  # removed by that cancel
                return 0.0
            if exc.code != "not_saved":
                self._drop(current)
                return 0.0  # removed meanwhile
            await self._stop_at(current, exc.code)
            return UNSAVED_AGAIN_SEC
        except Exception:
            logger.exception("Sending a Sonder App job failed before it was sent")
            return await self._stop_at(current, "line_error")
        try:
            return await self._go(current, data, seeds)
        except Exception:
            logger.exception("Sending a Sonder App job failed")
            if sdk_runs.withdraw_attempt(prompt_id) == sdk_runs.ATTEMPT_ADMITTED:
                await self._runner.follow_job_run(run)
            elif not run.final:
                await self._stop_at(current, "line_error")
            return 0.0

    async def _go(self, current: _Sent, data: dict, seeds: dict) -> float | None:
        """Send the job, which is saved as ``sent``."""
        run, generate, prompt_id, token = current.run, current.generate, current.prompt_id, current.run.token
        doc = self.store.view()
        if not run.cancel_requested and (doc is None or doc["paused"] or self._runner.uninstalling()):
            await self._take_back(current)
            return 0.0
        graph = await asyncio.to_thread(self._runner.job_graph, data, seeds)
        if run.cancel_requested:
            self._runner.end_job_run(run, canceled=True)
            return 0.0
        editor_meta = graph[data["editor_key"]].setdefault("_meta", {})
        editor_meta["sonder_run"] = token
        # Its edits were waited for at the click: the read takes the timeline kept then.
        editor_meta["sonder_cutoff"] = {"p": 0}
        run_feedback.note_modes(generate.get("modes"), key=token)
        sdk_runs.register_token(token, generate.get("aliases") or [generate["project"]], session_id=run.session_id,
                                run_id=run.run_id, template_id=run.template_id)
        sdk_runs.register_attempt(prompt_id, token, data["editor_key"], generate["project"], generate["pin"])
        status, payload, problem = 0, {}, "unreachable"
        try:
            status, payload = await self._submit({"prompt": graph, "prompt_id": prompt_id,
                                                  "client_id": str(uuid.uuid4())})
            problem = "comfyui_error"
        except Exception as exc:  # the gate says whether it arrived
            logger.warning("Sending a Sonder App job got no answer: %s", exc)
        return await self._after_answer(current, status, payload if isinstance(payload, dict) else {}, problem, graph)

    async def _after_answer(self, current: _Sent, status: int, payload: dict, problem: str,
                            graph: dict) -> float | None:
        run = current.run
        # Gives up a try that did not arrive; one that did stays as it is.
        state = sdk_runs.withdraw_attempt(current.prompt_id)
        if state == sdk_runs.ATTEMPT_ADMITTED:
            self._trying = None
            await self._runner.follow_job_run(run)
            return 0.0 if run.final else None
        if run.final:
            return 0.0  # canceled meanwhile
        if run.cancel_requested:
            self._runner.end_job_run(run, canceled=True)
            return 0.0
        reason = (sdk_runs.attempt_of(current.prompt_id) or {}).get("reason", "")
        if state == sdk_runs.ATTEMPT_REFUSED:
            if reason in _GATE_TEXTS:
                lines = self._runner.refusal_lines(payload.get("node_errors"), graph)
                return self._refuse(current, reason, _GATE_TEXTS[reason], lines)
            return await self._stop_at(current, "line_error")
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        if status == 400 and str(error.get("type") or "") not in _NOT_THE_WORKFLOW:
            return self._refuse(current, "refused", _REFUSED_TEXT,
                                self._runner.refusal_lines(payload.get("node_errors"), graph))
        if status == 413:
            return self._refuse(current, "too_large", "This job is larger than ComfyUI accepts.", [])
        if 200 <= status < 300 and state == sdk_runs.ATTEMPT_WITHDRAWN:
            # Accepted, and the gate never saw it: another pack took the queue over since.
            # Whatever runs there has no token and no timeline any more, so it saves nothing.
            return await self._stop_at(current, "no_gate")
        logger.warning("A Sonder App job did not get into ComfyUI's queue (%s %s)", status, state)
        if not await self._take_back(current):
            return 0.0
        return await self._try_later(current.job_id, problem)

    def _refuse(self, current: _Sent, code: str, text: str, lines: list) -> float:
        current.failure = (code, " ".join([text, *lines]))
        self._runner.end_job_run(current.run, note=text, detail="\n".join(lines))
        return 0.0

    async def _stop_at(self, current: _Sent, code: str) -> float:
        await self._take_back(current)
        await self._pause(code)
        return 0.0

    async def _try_later(self, job_id: str, code: str) -> float | None:
        now = time.monotonic()
        if self._trying is None or self._trying[0] != job_id:
            self._trying = (job_id, now, 0)
        _job, since, tries = self._trying
        if now - since >= TRY_FOR_SEC:
            self._trying = None
            await self._pause(code)
            return None
        self._trying = (job_id, since, tries + 1)
        delay = TRY_DELAYS_SEC[min(tries, len(TRY_DELAYS_SEC) - 1)]
        self._not_before = now + delay
        return delay

    # -- after the send ---------------------------------------------------------------------

    async def _settle(self, current: _Sent) -> None:
        """The run ended: the job leaves the list, or stays in it as failed."""
        run = current.run
        if self._runner.job_run_is_done(run):
            await self._io(self.store.end, current.job_id)
        else:
            # Its own error text only for a run that failed by itself. A refusal's reason has
            # the worded lines already, and never ComfyUI's details.
            code, text, detail = ((*current.failure, "") if current.failure
                                  else ("failed", run.note or "The run failed.", run.detail))
            await self._io(self.store.fail, [current.job_id], code, text, detail)
        sdk_runs.settle_attempt(current.prompt_id)
        self._current = None
        self._runner.job_run_settled(run)

    async def _take_back(self, current: _Sent) -> bool:
        """The try certainly did not get in: the job waits again, in its place. False when
        it was canceled up to now: then its run ends as canceled and the job goes."""
        await self._io(self.store.mark_unsent, current.job_id)
        if not current.run.cancel_requested:
            self._drop(current)
            return True
        await self._io(self.store.remove, [current.job_id])
        self._runner.end_job_run(current.run, canceled=True)
        return False

    def _drop(self, current: _Sent) -> None:
        sdk_runs.settle_attempt(current.prompt_id)
        if self._current is current:
            self._current = None
        self._runner.drop_job_run(current.run)

    async def _pause(self, code: str) -> None:
        try:
            await self._io(self.store.pause, BY_SONDER, code)
        except JobStoreError:
            pass  # closed: nothing is sent either
        except Exception:  # whoever pauses must not end the line
            logger.exception("The Sonder App's jobs could not be paused")

    @staticmethod
    async def _io(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        from .sdk_runner import await_template_io
        return await await_template_io(function, *args, **kwargs)

    # -- a Generate's jobs ------------------------------------------------------------------

    async def add(self, session_id: str, generate: dict, payload: bytes, seeds: list[dict], *, room: str,
                  editor_key: str, stamp: dict, wanted: Callable[[], bool], waited_as: str = "") -> list[str]:
        """Add a Generate's jobs for a session: their ids. ``wanted`` says whether the
        Generate still is; a cancel finds the jobs, or they are never added. ``waited_as``
        is the run id a page knows the Generate by until then (`jobs_of_run`)."""
        added: dict[str, Any] = {}

        def work() -> None:
            added["number"], added["ids"] = self.store.add(generate, payload, seeds, room=room, wanted=wanted)
            self.store.keep_timeline(added["number"], editor_key, stamp)

        async with self._adding:  # an Open looks for jobs without a session, or this names it
            try:
                await self._io(work)
            finally:
                if "ids" in added:
                    self.owners[added["number"]] = session_id
                    if waited_as:
                        self._became[waited_as] = (added["number"], added["ids"])
                    self._alive.update(added["ids"])
                    self._tell_failures()  # of a timeline refused before the page was known
        if not wanted():
            # Canceled after the save and before the jobs had their session's name.
            await self._cancel(self.store.remove, added["ids"])
            raise JobStoreError("canceled")
        return added["ids"]

    # -- whose they are ------------------------------------------------------------------------

    def _jobs(self) -> dict[str, dict]:
        doc = self.store.view()
        return doc["jobs"] if doc is not None else {}

    def session_jobs(self, session_id: str) -> list[str]:
        """The session's jobs that have not failed, in order."""
        doc = self.store.view()
        return [job_id for job_id in doc["order"]
                if self.owners.get(doc["jobs"][job_id]["generate"]) == session_id] if doc is not None else []

    def jobs_of_run(self, session_id: str, run_id: str) -> list[str]:
        """The jobs a session's Generate became, by the run id it had while it waited for
        edits: a page may still cancel it by that one."""
        number, job_ids = self._became.get(run_id, ("", []))
        return job_ids if number and self.owners.get(number) == session_id else []

    async def take_over(self, session_id: str, project_dir: str, live: Callable[[str], bool]) -> bool:
        """An Open takes the project's jobs that no session has, and the line's own run of
        one. Under the runner's open lock. Returns whether there were any."""
        async with self._adding:
            doc = self.store.view()
            found = [number for number, generate in (doc["generates"] if doc is not None else {}).items()
                     if not live(self.owners.get(number, "")) and _same_folder(generate["project_dir"], project_dir)]
            self.owners.update({number: session_id for number in found})
            current = self._current
            if current is not None and not current.run.session_id and _same_folder(
                    current.generate["project_dir"], project_dir):
                self._runner.give_job_run(current.run, session_id)
                return True
            return bool(found)

    def hand_over(self, old: str, new: str) -> None:
        """Every job of session ``old`` belongs to ``new`` ("" for none) from now on."""
        for number in [number for number, owner in self.owners.items() if owner == old]:
            if new:
                self.owners[number] = new
            else:
                del self.owners[number]

    def own_runs(self) -> list:
        """The run of a job no session has: at most one."""
        return [self._current.run] if self._current is not None and not self._current.run.session_id else []

    def _tell_failures(self) -> None:
        """A job that failed without a run (an edit made before its click was refused) is
        shown on its page as a run that failed, as when each take was sent at once."""
        doc = self.store.view()
        if doc is None:
            return
        for job_id, job in doc["jobs"].items():
            if job["state"] != FAILED:
                self._alive.add(job_id)
                continue
            if job_id not in self._alive:
                continue
            self._alive.discard(job_id)
            if self._current is None or self._current.job_id != job_id:
                self._runner.tell_failed_job(job_id, job, doc["generates"][job["generate"]],
                                             self.owners.get(job["generate"], ""))
        self._alive &= set(doc["jobs"])
        for number in [number for number in self.owners if number not in doc["generates"]]:
            del self.owners[number]
        for run_id in [run_id for run_id, (number, _ids) in self._became.items() if number not in doc["generates"]]:
            del self._became[run_id]

    # -- what a page can do ------------------------------------------------------------------

    async def pause(self) -> None:
        await self._io(self.store.pause, BY_USER)

    async def resume(self) -> None:
        self._missing.clear()
        self._trying, self._not_before = None, 0.0
        await self._io(self.store.resume)
        self.kick()

    async def cancel(self, job_ids: Iterable[str]) -> dict:
        """Remove these jobs, and cancel the one that runs: ``{removed, canceling, saved}``.
        One that failed meanwhile stays: nothing of it runs, and it holds the only copy of
        its work."""
        keep_failed = functools.partial(self.store.remove, failed=False)
        return await self._cancel(keep_failed, _clean_ids(job_ids), by_id=keep_failed)

    async def cancel_session(self, session_id: str, *, saving_only: bool = False) -> dict:
        """`cancel` every job of a session, or only those whose edits are still saved."""
        return await self._cancel(self.store.remove_where, lambda job, _generate: (
            self.owners.get(job["generate"]) == session_id and job["state"] != FAILED
            and (not saving_only or job["state"] == SAVING)))

    async def _cancel(self, function: Callable[[Any], dict], what: Any,
                      by_id: Callable[[Any], dict] | None = None) -> dict:
        removed, canceling, saved = [], [], True
        for _again in range(10):
            result = await self._io(function, what)
            removed += result["removed"]
            saved = result["saved"]
            left = [job_id for job_id in result["running"] if job_id not in canceling]
            current = self._current
            if current is not None and current.job_id in left:
                canceling.append(current.job_id)
                left.remove(current.job_id)
                await self._runner.cancel_job_run(current.run)
            if not left:
                break
            # Its try was taken back since the list was asked: it waits again, or is gone.
            await asyncio.sleep(0)
            function, what = by_id or self.store.remove, left
        return {"removed": removed, "canceling": canceling, "saved": saved}

    async def remove(self, job_ids: Iterable[str]) -> dict:
        """Remove jobs that do not run. ``running`` names those that do; they go on."""
        return await self._io(self.store.remove, _clean_ids(job_ids))

    async def retry(self, job_ids: Iterable[str]) -> dict:
        return await self._io(self.store.retry, _clean_ids(job_ids))

    async def move(self, job_id: str, before: str | None) -> None:
        await self._io(self.store.move, str(job_id), before)

    # -- what a page is told ---------------------------------------------------------------------

    def _paused(self, doc: dict) -> dict | None:
        paused = doc["paused"]
        if paused is None:
            return None
        text = job_store.sentence(paused["code"]) if paused["by"] == BY_SONDER else ""
        return {"by": paused["by"], "code": paused["code"], "text": text}

    def session_status(self, session_id: str, carried: set) -> dict:
        """The ``jobs`` of a session's status. ``carried``: the jobs its runs stand for,
        counted there and not here."""
        status = self.store.status()
        doc = self.store.view()
        if doc is None:
            return {"ok": False, "code": status["code"], "text": status["text"], "waiting": 0, "total": 0,
                    "restarted": 0, "others": 0, "paused": None, "running": None, "saving": None,
                    "workflows": {}, "notice": None, "failed": 0, "revision": status["revision"]}
        own = self.session_jobs(session_id)
        mine = [job_id for job_id in own if job_id not in carried]
        saving = None
        if mine and doc["jobs"][mine[0]]["state"] == SAVING:
            saving = self.store.waiting_for(doc["jobs"][mine[0]]["generate"]) or {"left": None, "kinds": {}, "text": ""}
        theirs = set(doc["order"]).difference(own)
        workflows: dict[str, int] = {}
        for job_id in mine:
            template_id = str(doc["generates"][doc["jobs"][job_id]["generate"]].get("template_id") or "")
            workflows[template_id] = workflows.get(template_id, 0) + 1
        return {"ok": True, "code": "", "text": "", "waiting": len(mine), "total": len(doc["order"]),
                # Of the waiting: from before the restart. And what else waits, of others.
                "restarted": sum(self.store.is_from_before(job_id) for job_id in mine),
                "others": sum(doc["jobs"][job_id]["state"] != SENT for job_id in theirs),
                "paused": self._paused(doc), "running": self._running(), "saving": saving,
                "workflows": workflows, "notice": _notice(status),
                # The whole list's failed ones, and which state of it this is (the panel
                # reads the list again when that changes).
                "failed": sum(job["state"] == FAILED for job in doc["jobs"].values()),
                "revision": status["revision"]}

    def _running(self) -> dict | None:
        """The job in ComfyUI. None from its end on, also while that is still saved."""
        if self._current is None or self._current.run.final:
            return None
        generate = self._current.generate
        return {"project": generate["project"], "workflow": str(generate.get("workflow") or "")}

    def listing(self, *, summary: bool = False) -> dict:
        """What `GET /sdk/jobs` answers: never a graph or a session. The ``reason`` of a job
        that failed while it ran holds ComfyUI's own error text as ``detail``, cut to 500
        characters: the text ComfyUI shows itself, for a page of this server only."""
        status = self.store.status()
        doc = self.store.view()
        states = [job["state"] for job in doc["jobs"].values()] if doc is not None else []
        answer = {
            **{key: status[key] for key in ("ok", "code", "text", "saved", "revision")},
            "notice": _notice(status),
            "paused": self._paused(doc) if doc is not None else None,
            "running": self._running(),
            "counts": {"waiting": sum(state in (SAVING, WAITING) for state in states),
                       "running": states.count(SENT), "failed": states.count(FAILED),
                       # Of the waiting: from before the restart, as in `session_status`.
                       "restarted": sum(job["state"] in (SAVING, WAITING) and self.store.is_from_before(job_id)
                                        for job_id, job in doc["jobs"].items()) if doc is not None else 0},
        }
        if summary or doc is None:
            return answer if summary else {**answer, "jobs": []}
        # The latest failure first; of those that failed at once, the last one.
        failed = sorted((job_id for job_id, job in doc["jobs"].items() if job["state"] == FAILED),
                        key=lambda job_id: doc["jobs"][job_id].get("ended") or 0)
        answer["jobs"] = [self._row(doc, job_id) for job_id in [*doc["order"], *reversed(failed)]]
        return answer

    def _row(self, doc: dict, job_id: str) -> dict:
        job = doc["jobs"][job_id]
        generate = doc["generates"][job["generate"]]
        current = self._current
        return {
            "id": job_id, "state": job["state"], "index": job["index"], "count": job["count"],
            "seeds": dict(job["seeds"]), "reason": dict(job["reason"]) if job["reason"] else None,
            "project": generate["project"], "workflow": str(generate.get("workflow") or ""),
            "scene_name": str(generate.get("scene_name") or ""), "selection": generate.get("selection"),
            "modes": generate.get("modes"), "queue_active": bool(generate.get("queue_active")),
            "added": generate["added"], "ended": job.get("ended"),
            # What the running one renders, once its Editor has said so.
            "receipt": (run_feedback.receipt_of(current.prompt_id)
                        if current is not None and current.job_id == job_id else None),
            "saving": self.store.waiting_for(job["generate"]) if job["state"] == SAVING else None,
            "canceling": bool(current is not None and current.job_id == job_id
                              and current.run.cancel_requested and not current.run.final),
            "project_missing": job["state"] == WAITING and generate["project_dir"] in self._missing,
            "can_retry": job["state"] == FAILED and generate["pin"] is not None,
        }


def _notice(status: dict) -> dict | None:
    code = status["notice"]
    return {"code": code, "text": job_store.sentence(code)} if code else None


def _same_folder(one: str, other: str) -> bool:
    return os.path.normcase(os.path.abspath(one)) == os.path.normcase(os.path.abspath(other))


def _clean_ids(job_ids: Any) -> list[str]:
    return [job_id for job_id in job_ids if isinstance(job_id, str)] if isinstance(job_ids, (list, tuple, set)) else []
