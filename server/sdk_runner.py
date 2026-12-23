"""SDK sessions and runs: Generate as jobs of this ComfyUI, one at a time.

An SDK *session* is one editor tab opened from the Launcher on one workflow
(template) and one project. Its host id is claimable in the session registry
only with its secret. Generate builds the workflow from the stored template, the
tab's editor values and the template's Control values, works out the seeds of its
N takes as ComfyUI's batch count does, and adds N jobs to the server's list
(``job_store``). The line (``job_line``) sends them to ComfyUI's own ``/prompt``,
one at a time, and each send is a run here. A Generate never picks a Render Queue
item: the editor chooses live, peek or consume when it executes, exactly as for a
canvas Run. An Output View's own run (`run_branch`) is posted at once.

**Outcome authority.** An answer to a submit is never trusted alone (it can get
lost, or come after the run ended). A run is final when:

- ``run_finished`` arrives (``sdk_runs`` listener, from ComfyUI's prompt-worker
  thread, marshalled onto the loop) — this overrides anything inferred; or
- the prompt is absent from ComfyUI's queue *and* history *and* no release record
  ever opened for it, for longer than a grace period: it was deleted or cleared
  before it ran.

A prompt whose release record is open or closed without ``run_finished`` yet is
*finishing* (bridges are finalizing), even if ComfyUI's history was wiped.

ComfyUI's in-process send_sync observer supplies node progress for registered
SDK prompts.

**An output run whose submit has no answer** (a timeout, a dropped connection) may
still have reached ComfyUI's queue. Such a run keeps its token and waits
*unconfirmed*: presence looks for its token in ComfyUI's queue and adopts the prompt
it finds; ``run_finished`` matches it by token; only when neither appears does it
fail. A definite rejection (a 4xx) forgets the token at once. A job's run is never
unconfirmed: the gate says whether it arrived.

**Run Marks the Cutoff** (Part 1.4). A Generate sealed with pending edits
(``cutoff: {submission, pending}``) writes its position, creates a run in
``submitting`` with a ``waiting`` field (the *parent*, cancellable like any run),
holds its submission (``sdk_runs.cutoff_hold``) and waits, outside the template
lock, until every session item (Controls, a workflow switch) made before the click
committed. It then builds from the stored Controls (R1). The click's stamp
(`_Cutoff.stamp`) goes with its jobs: they wait for the project edits made before the
click, and then all of them read the one copy of the project kept for this Generate
(``run_cutoff.keep_for_job``). An output run carries the stamp itself. With nothing
pending nobody waits, and the page's pool id is held until the stamp is bound.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hmac
import logging
import os
import secrets
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from . import control_descriptors, control_expectations, controls_snapshot, job_gate, job_line, job_store, launcher_state, project_run_pins, prompt_graph, run_control, run_cutoff, run_feedback, sdk_proxy, sdk_progress, sdk_runs, sdk_templates, session_registry, validation_refusal, write_request
from .control_manifest import RELAY_CLASS_TYPE
from .editor_inputs import clean_editor_value, clean_editor_values, editor_optional_inputs
from .sdk_install import install_state, uninstall_running

logger = logging.getLogger("sonder_editor")

async def await_template_io(func, *args, **kwargs):
    """Finish a disk mutation before its caller releases the template lock.

    to_thread cannot stop a running worker. Shield it and drain even repeated
    cancellation, then propagate cancellation after the file operation ends.
    """
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    canceled = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            canceled = True
            continue
        except Exception:
            if canceled:
                raise asyncio.CancelledError from None
            raise
        if canceled:
            raise asyncio.CancelledError
        return result


MAX_SESSIONS = 8
MAX_COUNT = 8
MAX_OUTPUT_RUNS_PER_SESSION = 16  # an Output View's own runs; jobs have the list's limit
FINISHED_RUNS_KEPT = 24
# Run ids a session's Output Views still read after their runs left `runs`
# (the canvas keeps 256 finished runs too).
OBSERVED_RUNS_KEPT = 256
ABSENT_GRACE_SEC = 5.0
UNCONFIRMED_GRACE_SEC = 60.0
UNCONFIRMED_SUBMIT_GRACE_SEC = 10.0
CLOSED_WITHOUT_FINISH_SEC = 60.0
PRESENCE_INTERVAL_SEC = 1.0
STATUS_MIN_INTERVAL_SEC = 0.2
SESSION_IDLE_SEC = 30 * 60
# A session another tab opened this recently may still be loading its page:
# a switch never takes its (workflow, project) pair away from it.
SWITCH_PAIR_GRACE_SEC = 120.0
HOUSEKEEPING_INTERVAL_SEC = 60.0
SEED_MAX = 2 ** 64 - 1

SUBMITTING, UNCONFIRMED = "submitting", "unconfirmed"
QUEUED, RUNNING, FINISHING = "queued", "running", "finishing"
LANDED, FAILED, CANCELED, ENDED = "landed", "failed", "canceled", "ended"
# A run that succeeded without placing a take: a branch whose output is ready, or
# a run whose saves reached the Asset Gallery only.
COMPLETED = "completed"
FINAL_STATES = frozenset({LANDED, FAILED, CANCELED, ENDED, COMPLETED})
PURPOSE_RUN, PURPOSE_BRANCH = "run", "branch"


class SdkError(Exception):
    def __init__(self, message: str, code: str, status: int = 400, **details: Any):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details

    def payload(self) -> dict:
        return {"ok": False, "code": self.code, "error": str(self), **self.details}


@dataclass
class SdkRun:
    run_id: str
    token: str
    session_id: str
    index: int
    count: int
    state: str = SUBMITTING
    prompt_id: str = ""
    position: int | None = None
    detail: str = ""
    cancel_requested: bool = False
    job_id: str = ""
    outcome: str = ""
    note: str = ""
    seeds: dict = field(default_factory=dict)
    submitted_at: float = 0.0
    accepted_at: float = 0.0
    absent_since: float = 0.0
    history_unconfirmed_since: float = 0.0
    closed_since: float = 0.0
    unconfirmed_since: float = 0.0
    finished_at: float = 0.0
    # The job this run is a send of (`job_line`), "" for an output run. ``job_id`` is
    # the Render Queue item it took.
    app_job_id: str = ""
    # The workflow this run was submitted with: a session can switch workflows
    # while earlier runs are still generating.
    template_id: str = ""
    template_name: str = ""
    # "branch": one output node and what it needs (run_branch), else a Generate.
    purpose: str = PURPOSE_RUN
    # The run's own prompt id, sent with its submit: cancel can reach it before
    # ComfyUI's reply makes it ``prompt_id``.
    pending_prompt_id: str = ""
    # What the run's saves did (run_finished): outputs whose take landed on the
    # timeline, and outputs saved to the Asset Gallery only.
    placed_count: int = 0
    gallery_count: int = 0
    # A parent waiting for the edits made before its click (Run cutoff Part 1.4):
    # ``{"left", "kinds": {label: n}, "text"}`` until its wait ends, else None;
    # ``text`` is `run_cutoff.waiting_text`, the sentence the App shows.
    waiting: dict | None = None
    # The cutoff submission this run's admission still holds (an unconfirmed
    # submit): let go when presence or run_finished resolves the run.
    cutoff_hold: str = ""
    # Set to wake the Generate waiting as this run (Cancel).
    wake: Any = field(default=None, repr=False, compare=False)

    @property
    def final(self) -> bool:
        return self.state in FINAL_STATES

    def public(self) -> dict:
        return {
            "run_id": self.run_id,
            "index": self.index,
            "count": self.count,
            "state": self.state,
            "canceling": self.cancel_requested and not self.final,
            "position": self.position,
            "prompt_id": self.prompt_id,
            "job_id": self.job_id,
            "app_job_id": self.app_job_id,
            "outcome": self.outcome,
            "note": self.note,
            "template_id": self.template_id,
            "template_name": self.template_name,
            "purpose": self.purpose,
            "placed_count": self.placed_count,
            "gallery_count": self.gallery_count,
            **({"waiting": dict(self.waiting)} if self.waiting is not None else {}),
        }


@dataclass
class SdkSession:
    session_id: str
    secret: str
    template_id: str
    project: str
    project_dir: str
    aliases: list
    created: float
    last_activity: float
    runs: list = field(default_factory=list)
    # Ids of finished runs trimmed from `runs`, newest last: their observed
    # outputs stay readable (Output Views) as on the canvas.
    observed: list = field(default_factory=list)
    seq: int = 0
    last_emit: float = 0.0
    emit_scheduled: bool = False
    cancel_epoch: int = 0
    # Absorb bookkeeping. Stamps come from one runner counter, so "claimed since
    # its last Open" never depends on clock resolution; ``opened_at`` dates the
    # last Open for the grace a loading page gets.
    opened_at: float = 0.0
    opened_stamp: int = 0
    claimed_stamp: int = 0
    generating: int = 0  # Generates of this session between arrival and their last submit
    # Advanced by Exit's Leave anyway: the Generates still waiting then do not run.
    wait_cancel_epoch: int = 0

    def unfinished(self) -> list:
        return [run for run in self.runs if not run.final]

    def observed_run_ids(self) -> list:
        """Every run id whose outputs this session reads, kept runs first."""
        return [run.run_id for run in self.runs] + [rid for rid in self.observed if rid not in {r.run_id for r in self.runs}]

    def public(self, template_name: str = "") -> dict:
        return {
            "session_id": self.session_id,
            "template_id": self.template_id,
            "template_name": template_name,
            "project": self.project,
            "seq": self.seq,
            "runs": [run.public() for run in self.runs],
        }


# ── Posting to this ComfyUI ─────────────────────────────────────────────────

class BranchNotSent(Exception):
    """A submit that certainly never reached ComfyUI (no address, no connection)."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


async def post_prompt_locally(body: dict, timeout: float = 30.0) -> tuple[int, dict]:
    """POST ``/prompt`` to this ComfyUI. ``(status, payload)``, the payload {} unless it
    is a JSON object; a redirect is an answer, not followed. Raises ``BranchNotSent``
    when nothing was sent (TLS, connection refused); any other failure after connecting
    leaves the outcome unknown.
    """
    import aiohttp
    try:
        url = sdk_proxy.own_upstream_url() + "/prompt"
    except sdk_proxy.ProxyUnavailable as exc:
        raise BranchNotSent(str(exc), exc.code) from exc
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout), trust_env=False) as http:
        try:
            response = await http.post(url, json=body, allow_redirects=False)
        except aiohttp.ClientConnectorError as exc:
            raise BranchNotSent("Sonder could not reach this ComfyUI to run the output.", "upstream_unreachable") from exc
        async with response as resp:
            try:
                payload = await resp.json(content_type=None)
            except Exception:
                payload = {}
            return resp.status, payload if isinstance(payload, dict) else {}


def _default_queue():
    from server import PromptServer  # ComfyUI's server module

    return PromptServer.instance.prompt_queue


def _item_token(item, tokens: set) -> str:
    prompt = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
    for node in prompt.values():
        meta = node.get("_meta") if isinstance(node, dict) else None
        token = meta.get("sonder_run") if isinstance(meta, dict) else None
        if token in tokens:
            return token
    return ""


def presence_snapshot(queue, prompt_ids: list[str], tokens: list[str] = ()) -> dict:
    """Where each prompt is: ``running``, ``queued`` (with position) or ``history``.

    One mutex hold for the queue; history is checked per id with a map function
    so ComfyUI does not deep-copy each entry. Absent prompts are left out.
    ``tokens`` (runs whose submit outcome is unknown) are looked up in the queue
    items' prompts and reported under ``"tokens"`` as ``{token: prompt_id}``.
    """
    wanted = set(prompt_ids)
    wanted_tokens = set(tokens)
    found: dict = {}
    by_token: dict[str, str] = {}
    if not wanted and not wanted_tokens:
        return found
    running, queued = queue.get_current_queue_volatile()
    ordered = sorted(queued, key=lambda entry: entry[0])
    for item in running:
        if len(item) > 1 and wanted_tokens and (token := _item_token(item, wanted_tokens)):
            by_token[token] = item[1]
            wanted.add(item[1])
        if len(item) > 1 and item[1] in wanted:
            found[item[1]] = ("running", None)
    for position, item in enumerate(ordered, start=1):
        if len(item) > 1 and wanted_tokens and (token := _item_token(item, wanted_tokens)):
            by_token[token] = item[1]
            wanted.add(item[1])
        if len(item) > 1 and item[1] in wanted and item[1] not in found:
            found[item[1]] = ("queued", position)
    for prompt_id in wanted - set(found):
        if queue.get_history(prompt_id=prompt_id, map_function=lambda _entry: True):
            found[prompt_id] = ("history", None)
    if wanted_tokens:
        found["tokens"] = by_token
    return found


# How often a waiting Generate rechecks what its wakes cannot announce: its tab
# still owns the session, the workflow, an uninstall, a page gone by time.
CUTOFF_WAIT_POLL_SEC = 1.0


class _Cutoff:
    """One Generate's cutoff (Run Marks the Cutoff, Part 1.4): what the page sealed at
    the click and what this request holds for it while it waits and submits."""

    __slots__ = ("submission", "pending", "wait_epoch", "position", "parent", "holds")

    def __init__(self, submission: str, pending: bool, wait_epoch: int) -> None:
        self.submission = submission
        self.pending = pending
        self.wait_epoch = wait_epoch
        self.position: tuple[dict, bool] | None = None  # (values, stale), written before the wait
        self.parent: SdkRun | None = None
        self.holds = 0       # submission holds not yet handed to a run or let go

    @classmethod
    def of(cls, raw: Any, wait_epoch: int) -> "_Cutoff":
        """The request body's ``cutoff: {submission, pending}``. Only ``pending: true``
        waits; its submission is checked by the wait (a ``page.`` id fails there).
        With nothing pending the page's pool id is kept (Part 2.3)."""
        submission = raw.get("submission") if isinstance(raw, dict) else None
        submission = submission[:96] if isinstance(submission, str) else ""
        if isinstance(raw, dict) and raw.get("pending") is True:
            return cls(submission, True, wait_epoch)
        return cls(submission if sdk_runs.is_cutoff_id(submission) else "", False, wait_epoch)

    def stamp(self, index: int) -> dict:
        """This Generate's (or output run's) stamp, ``index`` 1: with pending edits
        ``{id, p: 1, child}``; with nothing pending the page's id, ``{id, p: 0, child}``;
        with no id ``{p: 0}``, for which the server makes a submission."""
        if self.pending:
            return {"id": self.submission, "p": 1, "child": index}
        if self.submission:
            return {"id": self.submission, "p": 0, "child": index}
        return {"p": 0}


class SdkRunner:
    def __init__(
        self,
        *,
        resolve_project: Callable[[str], Any] | None = None,
        # The same folder without reading the project, for the line's look at every job.
        locate_project: Callable[[str], Any] | None = None,
        queue_provider: Callable[[], Any] = _default_queue,
        emit: Callable[[str, dict], None] = session_registry.schedule_project_event,
        get_owner: Callable[..., Any] = session_registry.get_owner,
        set_owner_label: Callable[..., Any] = session_registry.set_owner_workflow_label,
        sdk_ready: Callable[[], bool] = lambda: bool(install_state()["sdk"]["supported"]),
        uninstalling: Callable[[], bool] = uninstall_running,
        describe: Callable[..., dict] | None = None,
        clock: Callable[[], float] = time.time,
        class_lookup: Callable[[str], Any] | None = None,
        # Which node classes are installed, for the missing-node refusals of Open,
        # switch and Generate; ComfyUI's registry by default.
        node_lookup: Callable[[str], Any] | None = None,
        branch_submit: Callable[[dict], Any] = post_prompt_locally,
        # The jobs: where their list lies, who works on their timelines (`run_cutoff` by
        # default), how one is sent, and whether the queue's gate is in place.
        jobs_folder: Callable[[], str] = job_store.jobs_folder,
        job_pins: Any = None,
        job_submit: Callable[[dict], Any] = lambda body: post_prompt_locally(body, job_line.SUBMIT_TIMEOUT_SEC),
        job_capability: Callable[[], dict] | None = None,
        gate_in_place: Callable[[Any], bool] = job_gate.in_place,
        settings_errors: Callable[[dict, str], Any] = run_control.settings_errors,
    ) -> None:
        self._branch_submit = branch_submit
        self._resolve_project = resolve_project
        self._locate_project = locate_project
        self._queue_provider = queue_provider
        self._emit_event = emit
        self._get_owner = get_owner
        self._set_owner_label = set_owner_label
        self._sdk_ready = sdk_ready
        self._uninstalling = uninstalling
        self._generating = 0  # Generates between their gate and their submit
        self._describe = describe or control_descriptors.describe_bindings
        self._class_lookup = class_lookup
        self._node_lookup = node_lookup
        self._clock = clock
        self._sessions: dict[str, SdkSession] = {}
        self._runs_by_token: dict[str, SdkRun] = {}
        self._template_locks: dict[str, asyncio.Lock] = {}
        self._template_names: dict[str, str] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._presence_task: asyncio.Task | None = None
        self._housekeeping_task: asyncio.Task | None = None
        self._open_lock = asyncio.Lock()
        self._stamp = 0
        self._settings_errors = settings_errors
        store = job_store.JobStore(jobs_folder(), pins=job_pins, clock=clock, on_change=self._on_jobs_changed)
        # Before the list is opened: the sweep of run pins asks it from now on.
        project_run_pins.set_job_list(store)
        self.line = job_line.JobLine(self, store, submit=job_submit, gate=gate_in_place,
                                     capability=job_capability)
        self._remove_listener = sdk_runs.add_run_finished_listener(self._on_run_finished_threadsafe)
        self._remove_progress_listener = sdk_progress.add_listener(self._on_progress_threadsafe)
        session_registry.set_sdk_secret_resolver(self.secret_for_host)
        session_registry.set_sdk_claim_listener(self.note_claim)

    def close(self) -> None:
        self._remove_listener()
        self._remove_progress_listener()
        self.line.store.close()
        project_run_pins.set_job_list(None)
        for run in self._runs_by_token.values():
            sdk_progress.unwatch(run.prompt_id, run.token)
        session_registry.set_sdk_secret_resolver(None)
        session_registry.set_sdk_claim_listener(None)

    # ── Registry hooks ───────────────────────────────────────────────────────

    def secret_for_host(self, host_id: str) -> str | None:
        session = self._sessions.get(str(host_id or ""))
        return session.secret if session else None

    def _next_stamp(self) -> int:
        self._stamp += 1
        return self._stamp

    def note_claim(self, host_id: str) -> None:
        """A tab claimed this session (registry lock held): it is no longer just opened."""
        session = self._sessions.get(str(host_id or ""))
        if session is not None:
            session.claimed_stamp = self._next_stamp()

    # ── Sessions ─────────────────────────────────────────────────────────────

    def _remember_loop(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._housekeeping_task is None or self._housekeeping_task.done():
            self._housekeeping_task = asyncio.ensure_future(self._housekeeping_loop())

    async def _housekeeping_loop(self) -> None:
        while True:
            await asyncio.sleep(HOUSEKEEPING_INTERVAL_SEC)
            try:
                await self.housekeeping()
            except Exception:
                logger.exception("SDK housekeeping failed")

    async def housekeeping(self) -> None:
        """Drop sessions idle for SESSION_IDLE_SEC (no run in flight, no tab holding
        them). Waiting jobs do not keep one: they go on without, until an Open."""
        for session in list(self._sessions.values()):
            if not self._idle(session):
                continue
            owner = await self._get_owner(session.project, host_id=session.session_id)
            if owner and owner.get("status") in ("active", "orphaned"):
                continue  # a tab still holds it, perhaps throttled in the background
            # Under the open lock, so it never goes while its jobs are being handed
            # over. Rechecked after the owner read: an Open may have reused it, absorbed
            # takes into it or started a Generate meanwhile.
            async with self._open_lock:
                if self._sessions.get(session.session_id) is session and self._idle(session):
                    self._drop_session(session)

    def _idle(self, session: SdkSession) -> bool:
        return (not session.unfinished() and not session.generating
                and self._clock() - session.last_activity >= SESSION_IDLE_SEC)

    async def open_session(self, template_id: str, project: str) -> dict:
        self._remember_loop()
        # Serialized: eviction awaits, and two opens must not both pass the cap
        # or both create a session for one workflow and project.
        async with self._open_lock:
            return await self._open_session_locked(template_id, project)

    async def _open_session_locked(self, template_id: str, project: str) -> dict:
        template_id = sdk_templates.check_template_id(template_id)
        meta = await self._runnable_meta(template_id)
        if self._resolve_project is None:
            raise SdkError("Projects are unavailable.", "projects_unavailable", 500)
        # An async resolver: it loads the project through the project I/O pool.
        project_dir, aliases = await self._resolve_project(project)
        if not project_dir:
            raise SdkError("Unknown project.", "unknown_project", 404)
        # The folder's own spelling: the editor's project choice must match it exactly.
        project = os.path.basename(os.path.normpath(project_dir))
        self._template_names[template_id] = meta.get("name", "")
        reused = next((s for s in self._sessions.values()
                       if s.template_id == template_id and s.project == project), None)
        if reused is not None:
            # Before any await: an idle reused session must not look abandoned
            # to housekeeping while the owners below are read.
            reused.last_activity = self._clock()
        candidates = await self._absorb_candidates(project, exclude=reused)
        if reused is not None and self._sessions.get(reused.session_id) is not reused:
            reused = None  # dropped meanwhile: open a new one, never a dead one
        now = self._clock()
        if reused is not None:
            session = reused
            session.last_activity = now
            session.project_dir, session.aliases = project_dir, list(aliases)
        else:
            session = SdkSession(
                session_id=f"sdk-{uuid.uuid4().hex}",
                secret=secrets.token_urlsafe(32),
                template_id=template_id,
                project=project,
                project_dir=project_dir,
                aliases=list(aliases),
                created=now,
                last_activity=now,
            )
        session.opened_at, session.opened_stamp = now, self._next_stamp()
        # Before the cap check: an absorbed sibling is dropped, freeing its slot.
        absorbed = self._absorb(session, candidates)
        if reused is None:
            # Absorbing dropped at least one session, so the cap cannot be reached
            # and the moved runs never wait, outside any session, on an eviction.
            if len(self._sessions) >= MAX_SESSIONS:
                await self._evict_one()
            self._sessions[session.session_id] = session
        # Jobs no session has (from before a restart, or of a dropped session). A list that
        # is not open yet hands them out when it is (`hand_out_jobs`).
        self.line.open_soon()
        if await self.line.take_over(session.session_id, project_dir, self._sessions.__contains__) or absorbed:
            self._emit(session, force=True)
        await self._record_open(session)
        return self._open_result(session)

    async def hand_out_jobs(self) -> None:
        """The job list opened after pages did: each project's jobs go to the page that
        opened it last."""
        async with self._open_lock:
            for session in sorted(self._sessions.values(), key=lambda item: item.opened_stamp, reverse=True):
                if await self.line.take_over(session.session_id, session.project_dir, self._sessions.__contains__):
                    self._emit(session, force=True)

    # ── Absorbing a sibling session's unfinished takes ───────────────────────

    def _has_work(self, session: SdkSession) -> bool:
        return bool(session.unfinished() or self.line.session_jobs(session.session_id))

    def _absorbable(self, sibling: SdkSession, claimed_stamp: int) -> bool:
        """Checked with no await before the move. The owner read (done earlier)
        found no tab; a claim since that read, a Generate still sending into
        the sibling, or an Open whose page may still be loading keeps it."""
        if self._sessions.get(sibling.session_id) is not sibling or not self._has_work(sibling):
            return False
        if sibling.claimed_stamp != claimed_stamp or sibling.generating:
            return False
        return (sibling.claimed_stamp > sibling.opened_stamp
                or self._clock() - sibling.opened_at > SWITCH_PAIR_GRACE_SEC)

    async def _absorb_candidates(self, project: str, exclude: SdkSession | None = None) -> list:
        """Sibling sessions on this project with unfinished takes or jobs and no live tab,
        each with the claim stamp seen before its owner read."""
        found = []
        for sibling in list(self._sessions.values()):
            if sibling is exclude or sibling.project != project or not self._has_work(sibling):
                continue
            claimed_stamp = sibling.claimed_stamp
            owner = await self._get_owner(sibling.project, host_id=sibling.session_id)
            if owner and owner.get("status") in ("active", "orphaned"):
                continue
            found.append((sibling, claimed_stamp))
        return found

    def _absorb(self, session: SdkSession, candidates: list) -> int:
        """Move each absorbable sibling's jobs and unfinished runs into ``session`` and
        drop the sibling. Synchronous: nothing can claim, submit into or open the
        sibling between the checks and the move. Finished runs stay behind (their
        outcomes were already announced). The output runs' cap does not apply."""
        moved = 0
        for sibling, claimed_stamp in candidates:
            if sibling is session or not self._absorbable(sibling, claimed_stamp):
                continue
            self._move_unfinished(session, sibling)
            moved += 1
        return moved

    def _move_unfinished(self, session: SdkSession, sibling: SdkSession) -> None:
        runs = sibling.unfinished()
        for run in runs:
            sibling.runs.remove(run)
            run.session_id = session.session_id
            session.runs.append(run)
        self.line.hand_over(sibling.session_id, session.session_id)
        # Only the sibling's finished runs remain for the drop to unwatch.
        self._drop_session(sibling)
        logger.info("Sonder App session %s took %d unfinished takes from %s", session.session_id, len(runs),
                    sibling.session_id)

    async def _record_open(self, session: SdkSession) -> None:
        """The Launcher preselects this workflow for this project next time. Only an open
        that succeeded is recorded, and a failed note never fails the open."""
        try:
            await asyncio.to_thread(launcher_state.record_open, session.project, session.template_id)
        except Exception:
            logger.warning("Recording the Launcher's last workflow failed", exc_info=True)

    def _open_result(self, session: SdkSession) -> dict:
        return {
            "ok": True,
            "session_id": session.session_id,
            "secret": session.secret,
            "project": session.project,
            "template_id": session.template_id,
            "tab_url": (
                f"/sonder-editor/tab/{urllib.parse.quote(session.project, safe='')}"
                f"?mode=sdk&session={session.session_id}"
            ),
        }

    async def switch_workflow(self, session_id: str, secret: str, tab_session_id: str, template_id: Any,
                              expected_template_id: Any) -> dict:
        """Point this session at another imported workflow, keeping its project and runs.

        Takes the old workflow's lock first, so a Generate or Controls write
        already queued on it finishes first and anything queued after is refused
        as ``workflow_changed``; then ``_open_lock``, held only for the check and
        the change, so no open creates the same pair meanwhile and a long Generate
        never stalls other Opens. Only this path takes both locks, always in this
        order. Earlier runs and waiting jobs keep their own workflow. Render Queue
        items record none: each renders with the workflow whose take it becomes.
        """
        self._remember_loop()
        new_id = sdk_templates.check_template_id(template_id)
        session = await self.authorized(session_id, secret, tab_session_id)
        old_id = session.template_id
        self._check_workflow(session, old_id, expected_template_id)
        async with self.template_lock(old_id), self._open_lock:
            await self.authorized(session_id, secret, tab_session_id)
            self._check_workflow(session, old_id, expected_template_id)
            if new_id != old_id:
                # Refuse before taking anything over from the pair's session.
                meta = await self._runnable_meta(new_id)
                await self._release_pair(session, new_id)
                session.template_id = new_id
                self._template_names[new_id] = meta.get("name", "")
                await self._record_open(session)
                label = self.template_name(session)
                try:
                    await self._set_owner_label(session.project, session.session_id, tab_session_id,
                                                f"Sonder App · {label}" if label else "Sonder App")
                except Exception:
                    logger.warning("Updating the Sonder App tab's workflow label failed", exc_info=True)
                self._emit(session, force=True)
            # The switch committed (or named the workflow already in use): a run the
            # App seals waits for it (Run Marks the Cutoff).
            sdk_runs.record_edit_committed(write_request.current_edit())
            return {"ok": True, "template_id": session.template_id, "template_name": self.template_name(session)}

    async def _runnable_meta(self, template_id: str) -> dict:
        """An Open or a switch refuses a workflow that can't drive the editor.
        Missing nodes don't refuse it: Generate judges what will run."""
        try:
            _, meta = await asyncio.to_thread(sdk_templates.runnable_template, template_id, self._node_lookup)
        except sdk_templates.TemplateError as exc:
            if exc.code == "invalid_template":
                raise SdkError(str(exc), exc.code, exc.status) from None
            raise
        return meta

    async def _release_pair(self, session: SdkSession, template_id: str) -> None:
        """Keep one session per (workflow, project): refuse while a tab holds the
        pair; take over the takes still generating in an abandoned one; drop an
        abandoned one, as housekeeping would."""
        for other in list(self._sessions.values()):
            if other is session or other.template_id != template_id or other.project != session.project:
                continue
            claimed_stamp = other.claimed_stamp
            owner = await self._get_owner(other.project, host_id=other.session_id)
            live = owner and owner.get("status") in ("active", "orphaned")
            if live or other.claimed_stamp != claimed_stamp:
                raise SdkError("That workflow is already open on this project in another tab.",
                               "workflow_open_elsewhere", 409)
            if self._sessions.get(other.session_id) is not other:
                continue  # dropped while the owner was read
            just_opened = SdkError("That workflow was just opened on this project in another tab. "
                                   "Try again in a moment.", "workflow_open_elsewhere", 409)
            if other.generating:
                # Its Generate may still add runs: neither take them nor drop it.
                raise SdkError("That workflow is still starting takes. Try again in a moment.",
                               "workflow_open_elsewhere", 409)
            if self._has_work(other):
                if not self._absorbable(other, claimed_stamp):
                    raise just_opened
                self._move_unfinished(session, other)
                continue
            if self._clock() - other.last_activity < SWITCH_PAIR_GRACE_SEC:
                raise just_opened
            self._drop_session(other)

    async def _evict_one(self) -> None:
        candidates = []
        for session in list(self._sessions.values()):
            if session.unfinished() or session.generating:
                continue
            owner = await self._get_owner(session.project, host_id=session.session_id)
            if owner and owner.get("status") in ("active", "orphaned"):
                continue
            candidates.append(session)
        # Rechecked after the owner reads, with no await before the drop.
        candidates = [s for s in candidates if self._sessions.get(s.session_id) is s
                      and not s.unfinished() and not s.generating]
        if not candidates:
            raise SdkError("Too many Sonder App sessions are busy. Close one and try again.", "sdk_sessions_busy", 429)
        oldest = min(candidates, key=lambda s: s.last_activity)
        self._drop_session(oldest)

    def _drop_session(self, session: SdkSession) -> None:
        self._sessions.pop(session.session_id, None)
        self.line.hand_over(session.session_id, "")
        for run in session.runs:
            sdk_progress.unwatch(run.prompt_id, run.token)
            self._runs_by_token.pop(run.token, None)

    def session_for(self, session_id: str, secret: str) -> SdkSession:
        session = self._sessions.get(str(session_id or ""))
        if session is None or not hmac.compare_digest(str(secret or "").encode("utf-8"), session.secret.encode("utf-8")):
            raise SdkError("This Sonder App session has ended.", "session_ended", 404)
        session.last_activity = self._clock()
        return session

    async def authorized(self, session_id: str, secret: str, tab_session_id: str) -> SdkSession:
        """The session, when the caller holds its secret and is its current owner tab."""
        self._remember_loop()
        session = self.session_for(session_id, secret)
        owner = await self._get_owner(session.project, host_id=session.session_id)
        if not owner or not tab_session_id or owner.get("session_tag") != session_registry.session_tag(str(tab_session_id)):
            raise SdkError("This session is open in another tab.", "not_owner", 409)
        return session

    def template_name(self, session: SdkSession) -> str:
        return self._template_names.get(session.template_id, "")

    def status(self, session: SdkSession) -> dict:
        return {"ok": True, **self._public(session)}

    def _public(self, session: SdkSession) -> dict:
        """The session's runs and jobs at one moment: a job is counted in one of the two."""
        carried = {run.app_job_id for run in session.runs if run.app_job_id}
        return {**session.public(self.template_name(session)),
                "jobs": self.line.session_status(session.session_id, carried)}

    def _controls_snapshot(self, session: SdkSession, manage: bool = False, query: str = "",
                           template_id: str | None = None) -> dict:
        template_id = template_id or session.template_id
        with sdk_templates.template_lock(template_id):
            prompt, _ = sdk_templates.load_template(template_id)
            stored = sdk_templates.read_control_values(template_id)
            view = sdk_templates.apply_stored_values(
                prompt, sdk_templates.describe_stored(prompt, stored, self._describe), stored, describe=self._describe)
            # ``prompt`` now carries the stored values: changes are validated
            # against it, so a new choice list and a choice in it agree.
            snapshot = {"view": view, "seq": stored["seq"], "prompt": prompt, "template_id": template_id}
            if manage:
                # Amendment A1: root-level literal inputs only, never greyed out.
                listed, truncated = control_descriptors.manage_candidates(
                    self._inventory(prompt), view, query=query)
                view.update(candidates=listed, candidates_truncated=truncated)
            return snapshot

    def _inventory(self, prompt: dict) -> list:
        return control_descriptors.candidate_inventory(
            prompt, control_descriptors.sdk_candidates(prompt, self._class_lookup), class_lookup=self._class_lookup)

    async def controls_view(self, session: SdkSession, *, manage: bool = False, query: str = "") -> dict:
        template_id = session.template_id
        async with self.template_lock(template_id):
            # The view names its workflow, so a page that has switched since
            # can drop it.
            return await asyncio.to_thread(self._controls_snapshot, session, manage, query, template_id)

    async def mode_availability(self, session: SdkSession, *, fresh: bool = False) -> dict:
        """Which Mode choices can't run on this install. Takes no runner lock: a
        long Generate must not stall guidance, and the read is of a snapshot."""
        return await asyncio.to_thread(
            sdk_templates.check_availability, session.template_id, fresh=fresh, node_lookup=self._node_lookup,
            class_lookup=self._class_lookup, describe=self._describe)

    @staticmethod
    def _check_workflow(session: SdkSession, template_id: str, expected: Any = None) -> None:
        """One workflow per request: the id read when the request arrived, which the
        page must have meant and the session must still have after any wait."""
        if (expected is not None and str(expected) != template_id) or session.template_id != template_id:
            raise SdkError("The workflow changed. Try again.", "workflow_changed", 409,
                           template_id=session.template_id)

    async def change_controls(self, session_id: str, secret: str, tab_session_id: str, changes: Any, *,
                              manage: bool = False, query: str = "", expected_template_id: Any = None,
                              expect: Any = None) -> dict:
        session = await self.authorized(session_id, secret, tab_session_id)
        template_id = session.template_id
        self._check_workflow(session, template_id, expected_template_id)
        async with self.template_lock(template_id):
            # Ownership and the workflow may change while waiting behind a
            # Generate batch or a switch.
            await self.authorized(session_id, secret, tab_session_id)
            self._check_workflow(session, template_id)
            snapshot = await asyncio.to_thread(self._controls_snapshot, session, False, "", template_id)
            # An expose or rebind needs the template's candidate inventory to validate.
            structural = isinstance(changes, dict) and any(
                (parsed := control_descriptors.parse_target(t)) and parsed[0] != "group"
                and parsed[2] in ("expose", "rebind") for t in changes)
            inventory = await asyncio.to_thread(self._inventory, snapshot["prompt"]) if structural else None
            cleaned, rejected = await asyncio.to_thread(
                control_descriptors.validate_binding_changes, snapshot["view"], changes, prompt=snapshot["prompt"],
                structural="sdk", inventory=inventory)
            if not rejected and expect is not None:
                # Checked under the template lock, against the view this batch validated against.
                try:
                    rejected = control_expectations.check(snapshot["view"], changes,
                                                          control_expectations.clean(expect, changes))
                except control_descriptors.ControlValueError as exc:
                    rejected = [{"target": "", "reason": str(exc)}]
            if rejected:
                raise SdkError("Some changes could not be saved.", "invalid_change", 400, rejected=rejected)
            await self.authorized(session_id, secret, tab_session_id)
            await await_template_io(sdk_templates.store_binding_changes, template_id, cleaned,
                                    snapshot["view"], snapshot["prompt"])
            # Stored (changes equal to the stored view store nothing: a no-op). A run
            # the App seals waits for this edit (Run Marks the Cutoff).
            sdk_runs.record_edit_committed(write_request.current_edit())
            return await asyncio.to_thread(self._controls_snapshot, session, manage, query, template_id)

    # ── Generate ─────────────────────────────────────────────────────────────

    def template_lock(self, template_id: str) -> asyncio.Lock:
        """Held by Generate for a whole batch, and by template replace and delete."""
        lock = self._template_locks.get(template_id)
        if lock is None:
            lock = self._template_locks[template_id] = asyncio.Lock()
        return lock

    async def generate(
        self,
        session: SdkSession,
        *,
        tab_session_id: str,
        count: Any = 1,
        editor_values: Any = None,
        editor_values_seq: Any = None,
        render_cache_max_bytes: Any = 0,
        expected_template_id: Any = None,
        cutoff: Any = None,
        scene: Any = None,
    ) -> dict:
        """``scene`` is the page's ``{id, name}`` of the scene on screen: a label for the
        jobs' rows, nothing runs by it."""
        epoch = session.cancel_epoch
        wait_epoch = getattr(session, "wait_cancel_epoch", 0)
        # Read once: every later step of this request uses this workflow.
        template_id = session.template_id
        self._remember_loop()
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_COUNT:
            raise SdkError(f"Generate count must be 1 to {MAX_COUNT}.", "invalid_count")
        # Gate and count with no await between them: an uninstall reserved
        # before this point is seen, and one reserved after waits for it.
        self._check_not_uninstalling()
        cutoff = _Cutoff.of(cutoff, wait_epoch)
        sdk_runs.cutoff_clicked(cutoff.submission)  # before any wait (Part 2.5)
        self._generating += 1
        # Until its last submit, this Generate may still add runs to the session:
        # no other session absorbs it meanwhile.
        session.generating += 1
        try:
            return await self._generate(session, template_id, expected_template_id, count, editor_values,
                                        render_cache_max_bytes, tab_session_id, editor_values_seq, epoch,
                                        cutoff, scene)
        finally:
            session.generating -= 1
            self._generating -= 1

    def _check_not_uninstalling(self) -> None:
        if self._uninstalling():
            raise SdkError("The Sonder App packages are being removed.", "sdk_uninstalling", 409)

    async def wait_idle(self, timeout: float) -> bool:
        """Wait until no Generate is being added or sent; False on timeout."""
        deadline = time.monotonic() + timeout
        while self._generating:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def _generate(self, session: SdkSession, template_id: str, expected_template_id: Any, count: int,
                        editor_values: Any, render_cache_max_bytes: Any, tab_session_id: str, editor_values_seq: Any,
                        epoch: int, cutoff: "_Cutoff | None" = None, scene: Any = None) -> dict:
        cutoff = cutoff or _Cutoff.of(None, getattr(session, "wait_cancel_epoch", 0))
        self._check_workflow(session, template_id, expected_template_id)
        if not await asyncio.to_thread(self._sdk_ready):
            raise SdkError("The comfy-sdk package is not installed.", "sdk_not_installed", 409)
        valid, render_cache_max_bytes = clean_editor_value("render_cache_max_bytes", render_cache_max_bytes)
        if not valid:
            render_cache_max_bytes = 0

        writer = sdk_templates.clean_editor_writer({"tab": tab_session_id, "seq": editor_values_seq}) if editor_values is not None else None
        room = await self._job_room(count)
        try:
            async with self._generate_section(session, template_id, tab_session_id, epoch, count, editor_values, writer,
                                              cutoff, PURPOSE_RUN):
                build = await asyncio.to_thread(self._build_base, session, editor_values, render_cache_max_bytes,
                                               writer, template_id, None, cutoff.position)
                self._check_submit_epoch(session, epoch, build)
                # The one judge (Launcher, Generate, branch run) on what will run:
                # nodes this ComfyUI lacks are named rather than left to ComfyUI.
                readiness = await asyncio.to_thread(
                    sdk_templates.run_readiness, build["prompt"], editor_key=build["editor_key"],
                    node_lookup=self._node_lookup, class_lookup=self._class_lookup)
                if readiness["missing_nodes"] or readiness["missing_models"]:
                    readiness = await asyncio.to_thread(self._name_needed_by, template_id, readiness)
                if readiness["missing_nodes"]:
                    missing_nodes = readiness["missing_nodes"]
                    raise SdkError(self._missing_nodes_text(readiness), "missing_nodes", 409,
                                   missing_nodes=missing_nodes, stale=build["stale"])
                refusals = [*sdk_templates.generate_refusals(build["view"]), *readiness["problems"],
                            *self._missing_model_texts(readiness)]
                if refusals:
                    raise SdkError("This workflow can't generate yet.", "generate_refused", 409, problems=refusals, stale=build["stale"])
                # A job is sent later, so a wrong setting is told now, not then.
                errors = await self._settings_errors(build["prompt"], build["editor_key"])
                if errors:
                    raise SdkError("ComfyUI can't run these settings.", "submit_invalid", 409, stale=build["stale"],
                                   problems=_refusal_lines(errors, build["prompt"], build["view"]))
                return {**await self._add_jobs(session, build, count, epoch, cutoff, room, scene), "stale": build["stale"]}
        finally:
            self.line.store.release_room(room)

    async def _job_room(self, count: int) -> str:
        """Room in the job list for this Generate, held from before its first wait."""
        status = await self.line.ensure_open()
        if not status["ok"]:
            raise SdkError(status["text"], "jobs_unavailable", 503, reason=status["code"])
        problem = await self.line.cannot_send()
        if problem:
            raise SdkError(job_store.sentence(problem), "jobs_unavailable", 409, reason=problem)
        try:
            return self.line.store.reserve_room(count)
        except job_store.JobStoreError as exc:
            raise job_error(exc) from exc

    async def _add_jobs(self, session: SdkSession, build: dict, count: int, epoch: int, cutoff: _Cutoff,
                        room: str, scene: Any = None) -> dict:
        """This Generate's takes, as jobs. All seeds are worked out, and the next one
        saved, before the first job exists: a crash between the two skips seeds and never
        repeats one."""
        bindings = build["seed_bindings"]
        seeds, advanced = [], {}
        for _index in range(count):
            seeds.append({b["binding_id"]: str(b["seed"]) for b in bindings})
            advanced = self._next_seeds(bindings)
        try:
            payload = await asyncio.to_thread(job_store.graph_payload, build["prompt"], build["editor_key"], bindings,
                                              build.get("controls_delta"))
        except job_store.JobStoreError as exc:
            raise job_error(exc) from exc
        self._check_submit_epoch(session, epoch, build)
        self._check_waiting_canceled(session, epoch, cutoff)
        if advanced:
            try:
                await self._save_seeds(build["template_id"], advanced)
            except Exception as exc:
                logger.exception("Could not save the advanced seeds of workflow %s", build["template_id"])
                raise SdkError("Sonder can't save this workflow's next seed.", "seeds_not_saved", 500) from exc

        def wanted() -> bool:
            parent = cutoff.parent
            return (session.cancel_epoch == epoch and session.wait_cancel_epoch == cutoff.wait_epoch
                    and not (parent is not None and parent.cancel_requested))

        editor = build["prompt"][build["editor_key"]]["inputs"]
        generate = {
            "project": session.project, "project_dir": session.project_dir, "aliases": list(session.aliases),
            "scene": str(editor.get("scene_id") or ""), "scene_name": _scene_name(scene, editor.get("scene_id")),
            "selection": [editor.get("selection_start"), editor.get("selection_end")],
            "queue_active": bool(editor.get("render_queue_active")),
            "workflow": build["template_name"], "template_id": build["template_id"],
            "modes": run_feedback.view_modes(build.get("view")),
        }
        try:
            job_ids = await self.line.add(session.session_id, generate, payload, seeds, room=room,
                                          editor_key=build["editor_key"], stamp=cutoff.stamp(1), wanted=wanted,
                                          waited_as=cutoff.parent.run_id if cutoff.parent is not None else "")
        except job_store.JobStoreError as exc:
            if exc.code == "canceled":
                self._check_waiting_canceled(session, epoch, cutoff)
            raise job_error(exc) from exc
        jobs = self._public(session)["jobs"]
        return {"ok": True, "run_ids": [], "job_ids": job_ids, "seeds_used": seeds, "error": None,
                "paused": jobs["paused"]}

    def _name_needed_by(self, template_id: str, readiness: dict) -> dict:
        """``readiness`` with the Mode choice each missing item is needed by.
        Called under this workflow's runner lock, so the values read here are
        the ones the build used; never fails a refusal it only explains."""
        try:
            with sdk_templates.template_lock(template_id):
                authored, _ = sdk_templates.load_template(template_id)
                stored = copy.deepcopy(sdk_templates.read_control_values(template_id))
            attribution = sdk_templates.attribute_requirements(
                authored, stored, readiness, describe=self._describe, node_lookup=self._node_lookup,
                class_lookup=self._class_lookup)
            return sdk_templates.name_needed_by(readiness, attribution)
        except Exception:  # noqa: BLE001 - the refusal stands without its reasons
            logger.warning("Naming the Mode choices behind a refusal failed", exc_info=True)
            return readiness

    @staticmethod
    def _missing_nodes_text(readiness: dict) -> str:
        named = readiness.get("needed_by_nodes") or {}
        return sdk_templates.missing_nodes_message(readiness["missing_nodes"]) + "".join(
            f" {name} is needed by {'; '.join(named[name])}." for name in readiness["missing_nodes"] if named.get(name))

    @staticmethod
    def _missing_model_texts(readiness: dict) -> list[str]:
        from .model_requirements import missing_model_message
        return [missing_model_message(item) + sdk_templates.needed_by_text(item.get("needed_by"))
                for item in readiness["missing_models"]]

    @staticmethod
    def _check_submit_epoch(session, epoch, build):
        if session.cancel_epoch != epoch:
            raise SdkError("Canceled before it was sent.", "canceled_before_submit", 409, stale=build["stale"])

    @staticmethod
    def _check_cap(session: SdkSession, count: int) -> None:
        waiting = sum(run.purpose == PURPOSE_BRANCH for run in session.unfinished())
        if waiting + count > MAX_OUTPUT_RUNS_PER_SESSION:
            raise SdkError("Too many outputs are already waiting to run. Wait or cancel some.", "too_many_runs", 429)

    @contextlib.asynccontextmanager
    async def _generate_section(self, session: SdkSession, template_id: str, tab_session_id: str, epoch: int,
                                count: int, editor_values: Any, writer, cutoff: _Cutoff, purpose: str):
        """The template lock around a Generate's build and its jobs, or an output run's
        build and submit, with the cutoff wait.

        With nothing pending this is the lock and today's checks. Otherwise, under the
        lock: the checks, the position written (so it persists through Cancel and
        refusals), the parent created and the submission held. Then the lock is let go
        for the wait (a Controls write the wait needs takes it), taken again, and
        ownership, workflow and epoch are checked again. On the way out, a parent never
        submitted is removed (a refusal is the reply only; a Generate's jobs stand in
        its place), and a hold not handed on is let go.
        """
        lock = self.template_lock(template_id)
        await lock.acquire()
        locked = True
        try:
            await self.authorized(session.session_id, session.secret, tab_session_id)
            # A switch queued ahead of this Generate moved the session on.
            self._check_workflow(session, template_id)
            branch = purpose == PURPOSE_BRANCH
            if branch:
                self._check_cap(session, count)
            if cutoff.pending:
                cutoff.position = await asyncio.to_thread(self._write_position, session, editor_values, writer)
                parent = SdkRun(
                    run_id=f"run-{uuid.uuid4().hex[:12]}", token="", session_id=session.session_id, index=1,
                    count=count, template_id=template_id, template_name=self._template_names.get(template_id, ""),
                    purpose=purpose, waiting={"left": None, "kinds": {}, "text": ""},
                )
                cutoff.parent = parent
                session.runs.append(parent)
                if sdk_runs.cutoff_hold(cutoff.submission):
                    cutoff.holds = 1
                self._emit(session, force=True)
                lock.release()
                locked = False
                await self._await_session_items(session, template_id, tab_session_id, epoch, cutoff)
                await lock.acquire()
                locked = True
                await self._check_still_this_tab(session, tab_session_id)
                self._check_workflow(session, template_id)
                self._check_waiting_canceled(session, epoch, cutoff)
                parent.waiting = None
            elif cutoff.submission and sdk_runs.cutoff_hold(cutoff.submission):
                # Nothing pending, but the page's id (Part 2.3): held until it is bound.
                cutoff.holds = 1
            yield
        finally:
            if locked:
                lock.release()
            self._end_cutoff(session, cutoff)

    def _end_cutoff(self, session: SdkSession, cutoff: _Cutoff) -> None:
        parent = cutoff.parent
        if parent is not None and not parent.token and parent in session.runs:
            # Refused or canceled before it was submitted: the reply says so, once.
            session.runs.remove(parent)
            self._emit(session, force=True)
        if parent is not None:
            parent.waiting = None
            parent.wake = None
        if cutoff.holds:
            sdk_runs.cutoff_unhold(cutoff.submission, cutoff.holds)
            cutoff.holds = 0

    def _check_waiting_canceled(self, session: SdkSession, epoch: int, cutoff: _Cutoff) -> None:
        parent = cutoff.parent
        if (session.cancel_epoch != epoch or session.wait_cancel_epoch != cutoff.wait_epoch
                or (parent is not None and parent.cancel_requested)):
            raise SdkError("Canceled before it was sent.", "canceled_before_submit", 409,
                           stale=bool(cutoff.position and cutoff.position[1]))

    async def _check_still_this_tab(self, session: SdkSession, tab_session_id: str) -> None:
        """Ownership for a Generate that waited: the session still exists and no other
        tab holds it. A released or orphaned claim of this tab does not end it (App
        Exit and pagehide leave it so while a Generate is in flight)."""
        if self._sessions.get(session.session_id) is not session:
            raise SdkError("This Sonder App session has ended.", "session_ended", 404)
        owner = await self._get_owner(session.project, host_id=session.session_id)
        if (owner and owner.get("status") in ("active", "orphaned")
                and owner.get("session_tag") != session_registry.session_tag(str(tab_session_id))):
            raise SdkError("This session is open in another tab.", "not_owner", 409)

    async def _await_session_items(self, session: SdkSession, template_id: str, tab_session_id: str, epoch: int,
                                   cutoff: _Cutoff) -> None:
        """Wait, with no time limit, until the session edits sealed at the click have
        committed (`sdk_runs.cutoff_session_state`). Ends on Cancel (the parent's own,
        Cancel All, or Exit's Leave anyway), another tab's claim, a workflow switch or
        an uninstall; a refused or unknown edit refuses the Generate naming it."""
        parent = cutoff.parent
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        parent.wake = event

        def waker() -> None:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # the loop closed

        remove = sdk_runs.add_cutoff_waker(waker)
        checked_at = 0.0
        stale = bool(cutoff.position and cutoff.position[1])
        try:
            while True:
                event.clear()
                self._check_waiting_canceled(session, epoch, cutoff)
                if time.monotonic() - checked_at >= CUTOFF_WAIT_POLL_SEC:
                    checked_at = time.monotonic()
                    self._check_not_uninstalling()
                    self._check_workflow(session, template_id)
                    await self._check_still_this_tab(session, tab_session_id)
                    self._check_waiting_canceled(session, epoch, cutoff)
                state = sdk_runs.cutoff_session_state(cutoff.submission)
                if state["state"] == sdk_runs.SESSION_READY:
                    return
                if state["state"] == sdk_runs.SESSION_FAIL:
                    raise SdkError(state["message"], state["code"], 409, label=state.get("label", ""),
                                   reason=state.get("reason", ""), stale=stale)
                kinds = dict(state.get("kinds") or {})
                waiting = {"left": state.get("left"), "kinds": kinds,
                           "text": run_cutoff.waiting_text(state.get("left"), kinds)}
                if parent.waiting != waiting:
                    parent.waiting = waiting
                    self._emit(session)
                try:
                    await asyncio.wait_for(event.wait(), CUTOFF_WAIT_POLL_SEC)
                except asyncio.TimeoutError:
                    pass
        finally:
            remove()

    def _build_base(self, session: SdkSession, editor_values: Any, render_cache_max_bytes: Any, writer,
                    template_id: str | None = None, targets: list | None = None,
                    position: tuple[dict, bool] | None = None) -> dict:
        template_id = template_id or session.template_id
        with sdk_templates.template_lock(template_id):
            return self._build_base_locked(session, editor_values, render_cache_max_bytes, writer, template_id,
                                           targets, position)

    @staticmethod
    def _write_position(session: SdkSession, editor_values: Any, writer) -> tuple[dict, bool]:
        """Store the click's position (the values route's own write) and return the
        values this Generate runs with, and whether a newer save already owns the
        stored position."""
        if editor_values is None:
            return sdk_templates.read_editor_state(session.project), False
        result = sdk_templates.write_editor_state(session.project, editor_values, writer=writer)
        # The click's snapshot still drives its run, even when a newer save
        # already owns the stored position.
        values = {**result["values"], **clean_editor_values(editor_values, sdk_templates.EDITOR_STATE_FIELDS)}
        return values, bool(result["stale"])

    def _build_base_locked(self, session: SdkSession, editor_values: Any, render_cache_max_bytes: int, writer,
                           template_id: str, targets: list | None = None,
                           position: tuple[dict, bool] | None = None) -> dict:
        """The prompt every run of this Generate shares, plus its Controls view.

        The prompt is the execution copy (``run_preparation``): switched-off
        nodes compiled out, then inputs proven inactive cut. ``targets`` makes
        a branch run's copy. ``preparation`` records what was cut.
        """
        # A Generate that waited wrote its position before the wait (``position``).
        values, stale = position if position is not None else self._write_position(session, editor_values, writer)
        prompt, meta = sdk_templates.load_template(template_id)
        self._template_names[template_id] = meta.get("name", "")
        stored = sdk_templates.read_control_values(template_id)
        editors = [key for key, node in prompt.items() if node.get("class_type") == "SonderEditor"]
        if len(editors) != 1:
            raise SdkError("The workflow needs exactly one Sonder Editor.", "invalid_template", 409)
        editor_inputs = prompt[editors[0]]["inputs"]
        # The exported position belongs to the author's project: start from the
        # editor's defaults, then this project's stored SDK position.
        defaults = editor_optional_inputs()
        for name in sdk_templates.EDITOR_STATE_FIELDS:
            editor_inputs[name] = defaults[name][1]["default"]
        editor_inputs.update(values)
        editor_inputs["project"] = session.project
        editor_inputs["render_cache_max_bytes"] = render_cache_max_bytes
        view = sdk_templates.apply_stored_values(
            prompt, sdk_templates.describe_stored(prompt, stored, self._describe), stored, describe=self._describe)
        # The switches' node modes, compiled as ComfyUI's serializer would: a
        # switched-off node is not in what runs.
        compiled = sdk_templates.run_prompt(prompt, view)
        # The session's own Editor inputs stand whatever the switches compiled.
        if editors[0] in compiled:
            compiled[editors[0]]["inputs"].update({name: editor_inputs[name] for name in (
                *sdk_templates.EDITOR_STATE_FIELDS, "project", "render_cache_max_bytes")})
        preparation = sdk_templates.prepare_compiled(compiled, view, node_lookup=self._node_lookup,
                                                     class_lookup=self._class_lookup, targets=targets)
        prompt = preparation["prompt"]
        # Seeds are keyed by binding; each target (one per consumer of a
        # promoted seed) is only the address a run writes. A hidden seed is
        # not exposed: the workflow's own value runs and nothing advances. A
        # seed whose nodes are all switched off does not run, so it neither
        # advances nor is recorded; a partly off one writes the targets that run.
        seed_bindings = []
        for binding in view.get("bindings", []):
            if binding.get("kind") != "SEED" or binding.get("status") != control_descriptors.STATUS_OK:
                continue
            if binding.get("hidden") or binding.get("participation") == "inactive":
                continue
            seed = binding.get("value")
            if isinstance(seed, bool) or not isinstance(seed, int):
                seed = 0
            seed_bindings.append({
                "binding_id": binding["binding_id"],
                "targets": [(t["path"], t["input"]) for t in binding.get("targets", []) if t["path"] in prompt],
                "sig": control_descriptors.binding_signature(binding),
                "seed": seed,
                "mode": binding["seed_mode"],
                "min": binding.get("min", 0),
                "max": binding.get("max", SEED_MAX),
                "step": binding.get("step") or 1,
            })
        return {"prompt": prompt, "editor_key": editors[0], "view": view, "seed_bindings": seed_bindings, "stale": stale,
                "template_id": template_id, "template_name": meta.get("name", ""),
                "preparation": {key: preparation[key] for key in ("removed", "cut", "packed_rows", "fallback")},
                # What this app's curation changes about the workflow's Controls,
                # for the provenance each saved take records (controls_snapshot).
                # Read from the compiled prompt: the cut one would change default
                # labels. Stacks preparation packed keep their authored rows.
                "controls_delta": controls_snapshot.sdk_overlay_delta(
                    view, compiled, rows=controls_snapshot.prepared_rows(view, preparation["packed_rows"]))}

    # ── Branch runs ──────────────────────────────────────────────────────────

    async def run_branch(
        self,
        session: SdkSession,
        *,
        tab_session_id: str,
        target: Any,
        editor_values: Any = None,
        editor_values_seq: Any = None,
        render_cache_max_bytes: Any = 0,
        expected_template_id: Any = None,
        cutoff: Any = None,
    ) -> dict:
        """Run one output node of the session's workflow and what it needs.

        Built exactly as Generate builds (template lock, ownership, epoch, the
        session's position and Controls), seeds advanced per run as native partial
        queueing does. It is no job: posted at once to this ComfyUI's ``/prompt``, with
        its own prompt id and client id (``executed`` needs one).
        """
        epoch = session.cancel_epoch
        wait_epoch = getattr(session, "wait_cancel_epoch", 0)
        template_id = session.template_id
        self._remember_loop()
        target = str(target or "").strip() if isinstance(target, (str, int)) and not isinstance(target, bool) else ""
        if not target:
            raise SdkError("Choose an output to run.", "invalid_target")
        cutoff = _Cutoff.of(cutoff, wait_epoch)
        sdk_runs.cutoff_clicked(cutoff.submission)  # before any wait (Part 2.5)
        capability = await asyncio.to_thread(run_control.branch_capability)
        if not capability["ok"]:
            raise SdkError("This ComfyUI can't run one output on its own.", "unsupported", 409,
                           reason=capability["reason"])
        self._check_not_uninstalling()
        self._generating += 1
        session.generating += 1
        try:
            return await self._run_branch(session, template_id, expected_template_id, target, editor_values,
                                          render_cache_max_bytes, tab_session_id, editor_values_seq, epoch,
                                          cutoff)
        finally:
            session.generating -= 1
            self._generating -= 1

    def _class_of(self, class_type: str) -> Any:
        lookup = self._class_lookup or control_descriptors.comfy_class_lookup
        try:
            return lookup(class_type)
        except (ImportError, AttributeError):
            return None

    async def _run_branch(self, session: SdkSession, template_id: str, expected_template_id: Any, target: str,
                          editor_values: Any, render_cache_max_bytes: Any, tab_session_id: str, editor_values_seq: Any,
                          epoch: int, cutoff: _Cutoff | None = None) -> dict:
        cutoff = cutoff or _Cutoff.of(None, getattr(session, "wait_cancel_epoch", 0))
        self._check_workflow(session, template_id, expected_template_id)
        valid, render_cache_max_bytes = clean_editor_value("render_cache_max_bytes", render_cache_max_bytes)
        if not valid:
            render_cache_max_bytes = 0
        writer = sdk_templates.clean_editor_writer({"tab": tab_session_id, "seq": editor_values_seq}) if editor_values is not None else None
        async with self._generate_section(session, template_id, tab_session_id, epoch, 1, editor_values, writer,
                                          cutoff, PURPOSE_BRANCH):
            build = await asyncio.to_thread(self._build_base, session, editor_values, render_cache_max_bytes, writer,
                                           template_id, [target], cutoff.position)
            self._check_submit_epoch(session, epoch, build)
            prompt = build["prompt"]
            node = prompt.get(target)
            # Exactly an output node in what would run now: a switched-off node is
            # not in the compiled prompt, and the Relay is never a branch.
            node_class = await asyncio.to_thread(self._class_of, str(node.get("class_type") or "")) if isinstance(node, dict) else None
            if (not isinstance(node, dict) or node.get("class_type") == RELAY_CLASS_TYPE
                    or getattr(node_class, "OUTPUT_NODE", False) is not True):
                raise SdkError("Only an output node that is switched on can run on its own.", "branch_not_output", 409,
                               stale=build["stale"])
            # ComfyUI refuses a missing node class anywhere in the prompt, before it
            # narrows to the branch. The prepared prompt is the branch's closure
            # (and the Relay); when preparation fell back, model files still
            # count only inside the branch, which is all that loads them.
            judged = prompt
            if build["preparation"]["fallback"]:
                judged = {key: prompt[key] for key in prompt_graph.upstream_set(prompt, [target])}
            readiness = await asyncio.to_thread(
                sdk_templates.run_readiness, judged, editor_key=build["editor_key"],
                node_lookup=self._node_lookup, class_lookup=self._class_lookup, require_save=False)
            readiness["missing_nodes"] = sdk_templates.missing_node_classes(prompt, self._node_lookup)
            if readiness["missing_nodes"] or readiness["missing_models"]:
                readiness = await asyncio.to_thread(self._name_needed_by, template_id, readiness)
            if readiness["missing_nodes"]:
                missing_nodes = readiness["missing_nodes"]
                raise SdkError(self._missing_nodes_text(readiness), "missing_nodes", 409,
                               missing_nodes=missing_nodes, stale=build["stale"])
            # Controls problems (an unreadable Relay) refuse as for Generate.
            refusals = [*sdk_templates.generate_refusals(build["view"]), *readiness["problems"],
                        *self._missing_model_texts(readiness)]
            if refusals:
                raise SdkError("This output can't run yet.", "generate_refused", 409,
                               problems=refusals, stale=build["stale"])
            self._check_submit_epoch(session, epoch, build)
            return {**await self._submit_branch(session, build, target, epoch, cutoff), "stale": build["stale"]}

    async def _submit_branch(self, session: SdkSession, build: dict, target: str, epoch: int,
                             cutoff: _Cutoff | None = None) -> dict:
        seed_bindings = build["seed_bindings"]
        seeds = {b["binding_id"]: b["seed"] for b in seed_bindings}
        graph = await asyncio.to_thread(self._graph_for_run, build, seeds)
        self._check_submit_epoch(session, epoch, build)
        parent = cutoff.parent if cutoff is not None else None
        if parent is not None:
            # Its own Cancel or Leave anyway arrived after the wait: nothing is sent.
            self._check_waiting_canceled(session, epoch, cutoff)
        token, prompt_id = secrets.token_urlsafe(24), str(uuid.uuid4())
        # The receipt's Modes, from the view this run was built from; attached when it binds.
        run_feedback.note_modes(run_feedback.view_modes(build.get("view")), key=token)
        if parent is not None:
            # A branch run that waited submits its parent (Part 1.4 R4).
            run = parent
            run.token, run.seeds, run.submitted_at = token, seeds, self._clock()
            run.template_id, run.template_name, run.pending_prompt_id = (
                build["template_id"], build["template_name"], prompt_id)
            run.waiting = None
        else:
            run = SdkRun(
                run_id=f"run-{uuid.uuid4().hex[:12]}", token=token, session_id=session.session_id, index=1, count=1,
                seeds=seeds, submitted_at=self._clock(), template_id=build["template_id"],
                template_name=build["template_name"], purpose=PURPOSE_BRANCH, pending_prompt_id=prompt_id,
            )
        editor_meta = graph[build["editor_key"]].setdefault("_meta", {})
        editor_meta["sonder_run"] = token
        editor_meta["sonder_cutoff"] = (cutoff or _Cutoff.of(None, 0)).stamp(1)
        # Registered before the submit, as Generate's: the run can finish (or fail)
        # before ComfyUI's reply, and run_finished must find it.
        sdk_runs.register_token(token, session.aliases, session_id=session.session_id, run_id=run.run_id,
                                template_id=build["template_id"], purpose=PURPOSE_BRANCH)
        if run is not parent:
            session.runs.append(run)
        self._runs_by_token[token] = run
        seeds_used = [{cid: str(value) for cid, value in seeds.items()}]
        body = {"prompt": graph, "prompt_id": prompt_id, "client_id": str(uuid.uuid4()),
                "partial_execution_targets": [target]}
        try:
            try:
                status, payload = await self._branch_submit(body)
            except asyncio.CancelledError:
                self._mark_unconfirmed(run)
                self._hand_hold(cutoff, run)
                raise
            except BranchNotSent as exc:
                # Nothing reached ComfyUI: no run, no seed advance, as a refusal.
                self._let_go_hold(cutoff)
                sdk_runs.forget_token(token)
                if run in session.runs:
                    session.runs.remove(run)
                self._runs_by_token.pop(token, None)
                raise SdkError(str(exc), exc.code, 503) from exc
            except Exception as exc:
                status, payload = 0, {}
                logger.warning("Branch submit outcome unknown: %s", exc)
            if 200 <= status < 300 and payload.get("prompt_id"):
                self._let_go_hold(cutoff)
                skipped = sorted(payload["node_errors"])[:20] if isinstance(payload.get("node_errors"), dict) else []
                if skipped:
                    # ComfyUI queued what validated and skipped the rest; the
                    # target validated, so this names only what it left out.
                    logger.warning("Branch run %s accepted with node errors: %s", target, skipped)
                accepted = str(payload["prompt_id"])
                if accepted != prompt_id:
                    run_control.disable_branch_runs("ComfyUI replaced a preassigned prompt id")
                run.prompt_id = accepted
                run.accepted_at = self._clock()
                if not run.final:
                    sdk_progress.watch(run.prompt_id, run.token)
                    if run.state != RUNNING:
                        run.state = QUEUED
                await self._advance_seeds(build["template_id"], seed_bindings)
                if run.cancel_requested or session.cancel_epoch != epoch:
                    await self._cancel_run(run)
                return {"ok": True, "run_ids": [run.run_id], "seeds_used": seeds_used, "error": None,
                        "prompt_id": run.prompt_id, **({"skipped_nodes": skipped} if skipped else {})}
            if 400 <= status < 500:
                # Refused by validation: it never reached the queue.
                self._let_go_hold(cutoff)
                sdk_runs.forget_token(token)
                if run in session.runs:
                    session.runs.remove(run)
                self._runs_by_token.pop(token, None)
                error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                code = "prompt_no_outputs" if error.get("type") == "prompt_no_outputs" else "branch_refused"
                # Worded lines only: the raw node_errors and ComfyUI's details
                # text can carry tracebacks and server paths (validation_refusal),
                # and no client reads them. The server log keeps ComfyUI's report.
                problems = _refusal_lines(payload.get("node_errors"), graph, build.get("view"))
                raise SdkError(str(error.get("message") or "ComfyUI refused this output."), code, 409,
                               **({"problems": problems} if problems else {}))
            # A 5xx, a timeout or a dropped connection may follow an enqueue:
            # presence adopts the prompt by its token, or fails it after a grace.
            self._mark_unconfirmed(run)
            self._hand_hold(cutoff, run)
            await self._advance_seeds(build["template_id"], seed_bindings)
            return {"ok": True, "run_ids": [run.run_id], "seeds_used": seeds_used,
                    "error": SdkError("ComfyUI did not confirm this run. It will show here if it started.",
                                      "submit_unconfirmed", 502).payload()}
        finally:
            self._trim_finished(session)
            self._ensure_presence_loop()
            self._emit(session, force=True)

    def _mark_unconfirmed(self, run: SdkRun) -> None:
        if not run.final:
            run.state = UNCONFIRMED
            run.unconfirmed_since = self._clock()

    @staticmethod
    def _let_go_hold(cutoff: _Cutoff | None) -> None:
        """The run was put (or definitely refused): its hold on the submission ends."""
        if cutoff is not None and cutoff.holds:
            cutoff.holds -= 1
            sdk_runs.cutoff_unhold(cutoff.submission)

    @staticmethod
    def _hand_hold(cutoff: _Cutoff | None, run: SdkRun) -> None:
        """A run whose admission is unknown keeps its hold until presence or
        run_finished resolves it (R5, audit M16)."""
        if cutoff is not None and cutoff.holds and not run.cutoff_hold:
            cutoff.holds -= 1
            run.cutoff_hold = cutoff.submission

    @staticmethod
    def _release_run_hold(run: SdkRun) -> None:
        if run.cutoff_hold:
            sdk_runs.cutoff_unhold(run.cutoff_hold)
            run.cutoff_hold = ""

    @staticmethod
    def _graph_for_run(build: dict, seeds: dict) -> dict:
        graph = copy.deepcopy(build["prompt"])
        for binding in build["seed_bindings"]:
            for path, name in binding["targets"]:
                graph[path]["inputs"][name] = seeds[binding["binding_id"]]
        # ComfyUI reads only ``_meta.title``, so this never affects caching. A
        # delta already in the template (one built from a take's prompt) is
        # dropped: provenance must describe this app's curation only.
        editor = graph[build["editor_key"]]
        meta = editor.get("_meta")
        if isinstance(meta, dict):
            meta.pop(controls_snapshot.SDK_META_KEY, None)
        delta = build.get("controls_delta")
        if delta:
            if not isinstance(meta, dict):
                meta = editor["_meta"] = {}
            meta[controls_snapshot.SDK_META_KEY] = copy.deepcopy(delta)
        return graph

    @staticmethod
    def _next_seeds(seed_bindings: list) -> dict:
        """Move every seed on by one run: ``{binding id: (seed, sig)}`` of those that
        moved."""
        changed = {}
        for binding in seed_bindings:
            if binding["mode"] == "fixed":
                continue
            binding["seed"] = control_descriptors.next_seed_value(
                binding["mode"], binding["seed"],
                minimum=binding["min"], maximum=binding["max"], step=binding["step"],
            )
            changed[binding["binding_id"]] = (binding["seed"], binding["sig"])
        return changed

    async def _save_seeds(self, template_id: str, changed: dict) -> None:
        def mutate(data: dict) -> None:
            for binding_id, (seed, sig) in changed.items():
                entry = data["bindings"].get(binding_id)
                if not isinstance(entry, dict):
                    entry = data["bindings"][binding_id] = {}
                entry["value"] = seed
                entry["sig"] = sig

        await await_template_io(sdk_templates.update_control_values, template_id, mutate)

    async def _advance_seeds(self, template_id: str, seed_bindings: list) -> None:
        """An output run's own: it is in ComfyUI's queue already."""
        changed = self._next_seeds(seed_bindings)
        if not changed:
            return
        try:
            await self._save_seeds(template_id, changed)
        except sdk_templates.TemplateError:
            logger.info("Workflow %s was deleted during an output run; seeds not saved.", template_id)
        except Exception:
            # Tracking the run matters more than this seed write. The next Generate
            # starts from the old seed.
            logger.exception("Could not save the advanced seeds of workflow %s", template_id)

    def _trim_finished(self, session: SdkSession) -> None:
        finished = [run for run in session.runs if run.final]
        for run in finished[:-FINISHED_RUNS_KEPT] if len(finished) > FINISHED_RUNS_KEPT else []:
            session.runs.remove(run)
            self._runs_by_token.pop(run.token, None)
            session.observed.append(run.run_id)
        del session.observed[:-OBSERVED_RUNS_KEPT]

    # ── Cancel ───────────────────────────────────────────────────────────────

    async def cancel(self, session: SdkSession) -> dict:
        """Cancel every unfinished run and every waiting job of the session, and a
        Generate still being added."""
        session.cancel_epoch += 1
        pending = session.unfinished()
        for run in pending:
            run.cancel_requested = True
            self._wake(run)
        self._emit(session, force=True)
        # The jobs first, so none of them is sent when the running one ends.
        jobs = await self._cancel_session_jobs(session)
        # Queued ones first, so ComfyUI does not start the next while the running
        # one is being interrupted.
        for run in sorted(pending, key=lambda r: r.state == RUNNING):
            await self._cancel_run(run)
        self._ensure_presence_loop()
        return {"ok": True, "canceling": [run.run_id for run in pending], **jobs}

    async def _cancel_session_jobs(self, session: SdkSession, *, saving_only: bool = False) -> dict:
        """``{removed, saved}``. ``saved`` False: they may come back after a restart."""
        try:
            result = await self.line.cancel_session(session.session_id, saving_only=saving_only)
        except job_store.JobStoreError:
            return {"removed": [], "saved": True}  # no list, so no jobs either
        return {"removed": result["removed"], "saved": result["saved"]}

    async def cancel_run(self, session: SdkSession, run_id: Any) -> dict:
        """Cancel one unfinished run of this session, by its run id: an Output View's own,
        or a Generate that waits for edits, also when it has become jobs since the page
        looked. A run of another session is unknown here."""
        job_ids = self.line.jobs_of_run(session.session_id, str(run_id or ""))
        if job_ids:
            return {"ok": True, **await self.line.cancel(job_ids)}
        run = next((r for r in session.runs if r.run_id == str(run_id or "")), None)
        if run is None:
            raise SdkError("This run is not in this session.", "unknown_run", 404)
        if run.final:
            return {"ok": True, "canceling": []}
        run.cancel_requested = True
        self._wake(run)
        self._emit(session, force=True)
        await self._cancel_run(run)
        self._ensure_presence_loop()
        return {"ok": True, "canceling": [run.run_id]}

    async def cancel_waiting(self, session: SdkSession) -> dict:
        """Exit's Leave anyway (Part 1.4 R6): the Generates still waiting for edits do
        not run, nor the jobs whose edits are not saved yet. The others go on."""
        session.wait_cancel_epoch += 1
        # Still waiting, or done waiting and not yet submitted (a parent has no token
        # until child 1 is sent, and child 1 checks this epoch first).
        waiting = [run for run in session.runs if not run.final and (run.waiting is not None or not run.token)]
        for run in waiting:
            run.cancel_requested = True
            self._wake(run)
        self._emit(session, force=True)
        jobs = await self._cancel_session_jobs(session, saving_only=True)
        return {"ok": True, "canceling": [run.run_id for run in waiting], **jobs}

    @staticmethod
    def _wake(run: SdkRun) -> None:
        if run.wake is not None:
            run.wake.set()

    async def cancel_by_secret(self, session_id: str, secret: str) -> dict:
        """Launcher departure cancellation: a secret never displaces a live tab."""
        self._remember_loop()
        session = self.session_for(session_id, secret)
        owner = await self._get_owner(session.project, host_id=session.session_id)
        if owner and owner.get("status") in ("active", "orphaned"):
            raise SdkError("This session is open in another tab.", "not_owner", 409)
        # cancel marks the epoch/runs before its first await. An owner arriving
        # later cannot race the authorization and cancellation decision.
        return await self.cancel(session)

    async def _cancel_run(self, run: SdkRun) -> None:
        """Cancel a run with ComfyUI's own queue operations, by the prompt id it was sent
        with: even before the reply (the put hook deletes it on arrival)."""
        if run.final:
            return
        if run.app_job_id and sdk_runs.withdraw_attempt(run.pending_prompt_id) == sdk_runs.ATTEMPT_WITHDRAWN:
            self.end_job_run(run, canceled=True)  # it never gets into the queue
            return
        prompt_id = run.prompt_id or run.pending_prompt_id
        if not prompt_id or (run.app_job_id and sdk_runs.attempt_of(prompt_id) is None):
            return  # not sent yet: whoever sends it looks at ``cancel_requested``
        try:
            how = await asyncio.to_thread(run_control.cancel_prompt, prompt_id)
        except Exception as exc:  # the run still ends through run_finished or presence
            logger.info("Canceling %s failed: %s", prompt_id, exc)
            return
        if run.app_job_id and how == run_control.CANCEL_DEQUEUED and not run.final:
            self.end_job_run(run, canceled=True)  # taken out unrun: the next job need not wait

    # ── Outcome ──────────────────────────────────────────────────────────────

    def _on_run_finished_threadsafe(self, payload: dict) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self.apply_run_finished, payload)

    def apply_run_finished(self, payload: dict) -> None:
        run = self._runs_by_token.get(str(payload.get("run_token") or ""))
        if run is None:
            prompt_id = str(payload.get("prompt_id") or "")
            run = next((r for r in self._all_runs() if prompt_id and r.prompt_id == prompt_id), None)
        if run is None:
            return
        payload_prompt = str(payload.get("prompt_id") or "")
        if run.prompt_id and payload_prompt and payload_prompt != run.prompt_id:
            return  # another prompt carrying this token (a re-queued copy): not this run
        if payload_prompt and not run.prompt_id:
            run.prompt_id = payload_prompt
        outcome = str(payload.get("outcome") or "")
        leased = list(payload.get("leased_job_ids") or [])
        returned = list(payload.get("returned_job_ids") or [])
        run.job_id = str(payload.get("claimed_job_id") or "") or (leased[0] if leased else run.job_id)
        run.outcome = outcome
        run.placed_count = max(0, int(payload.get("placed_count") or 0))
        run.gallery_count = max(0, int(payload.get("gallery_count") or 0))
        if outcome == "success" and returned:
            # It ran, but its job went back to pending: no take for that job.
            state = ENDED
            run.note = str(payload.get("note") or "The run finished without completing its job.")
        elif outcome == "success" and run.placed_count:
            # A save placed a take; outputs saved beside it are worded by the notice.
            state = LANDED
            run.note = ""
        elif outcome == "success" and (run.gallery_count or payload.get("take_saved")):
            # Saved to the Asset Gallery only, or a save committed no output at all
            # (a PNG sequence without frames): it completed, but no take landed.
            state = COMPLETED
            run.note = ""
        # No save noted anything. Kept as before (a Generate lands, a branch
        # completes): noting needs the run's trusted key, and the Save Bridge
        # watcher fallback can finalize after the release closed, so a missed note
        # must not turn a real landing into "Run completed". Expiry: removable once
        # every save path is shown to note before the release closes.
        elif outcome == "success" and run.purpose == PURPOSE_BRANCH:
            # A branch that ran no save: its output is ready, but no take landed.
            state = COMPLETED
            run.note = "Output ready."
        elif outcome == "success":
            state = LANDED
            run.note = ""
        elif outcome == "interrupted" and run.cancel_requested:
            state = CANCELED
            run.note = "Canceled."
        else:
            state = FAILED
            run.note = str(payload.get("note") or "The run failed.")
        run.detail = str(payload.get("detail") or "")[:2000]
        self._finish(run, state)

    def _finish(self, run: SdkRun, state: str) -> None:
        run.state = state
        run.position = None
        run.finished_at = self._clock()
        self._release_run_hold(run)
        sdk_runs.forget_token(run.token)
        sdk_progress.unwatch(run.prompt_id, run.token)
        session = self._sessions.get(run.session_id)
        if session is not None:
            self._emit(session, force=True)
        if run.app_job_id:
            self.line.kick()

    def _all_runs(self) -> list:
        """Every run: the sessions', and that of a job no session has (`job_line`)."""
        return [*(run for session in self._sessions.values() for run in session.runs), *self.line.own_runs()]

    def _unfinished_runs(self) -> list:
        return [run for run in self._all_runs() if not run.final]

    def _ensure_presence_loop(self) -> None:
        if self._presence_task is None or self._presence_task.done():
            self._presence_task = asyncio.ensure_future(self._presence_loop())

    async def _presence_loop(self) -> None:
        while True:
            if not self._unfinished_runs():
                return
            await asyncio.sleep(PRESENCE_INTERVAL_SEC)
            try:
                await self.presence_tick()
            except Exception:
                logger.exception("SDK presence check failed")

    async def presence_tick(self) -> None:
        pending = self._unfinished_runs()
        accepted = [run for run in pending if run.prompt_id]
        unconfirmed = [run for run in pending if not run.prompt_id and run.state == UNCONFIRMED]
        if not accepted and not unconfirmed:
            return
        queue = self._queue_provider()
        snapshot = await asyncio.to_thread(
            presence_snapshot, queue, [run.prompt_id for run in accepted], [run.token for run in unconfirmed],
        )
        now = self._clock()
        changed = set()
        adopted = snapshot.get("tokens", {})
        for run in unconfirmed:
            if run.final:
                continue
            if run.token in adopted:
                # The submit did reach ComfyUI: track it like any accepted run.
                run.prompt_id, run.accepted_at, run.note = adopted[run.token], now, ""
                self._release_run_hold(run)  # its put bound to the submission
                sdk_progress.watch(run.prompt_id, run.token)
                accepted.append(run)
                if run.cancel_requested:
                    asyncio.ensure_future(self._cancel_run(run))
            elif now - run.unconfirmed_since > UNCONFIRMED_SUBMIT_GRACE_SEC:
                run.note, run.outcome = "ComfyUI did not accept the run.", "error"
                self._finish(run, FAILED)
                changed.add(run.session_id)
        for run in accepted:
            if run.final:
                continue
            before = (run.state, run.position)
            where, position = snapshot.get(run.prompt_id, (None, None))
            release = sdk_runs.release_state_for_prompt(run.prompt_id)
            if where == "running":
                run.state, run.position, run.absent_since = RUNNING, None, 0.0
            elif where == "queued":
                run.state, run.position, run.absent_since = QUEUED, position, 0.0
            elif release == sdk_runs.RELEASE_OPEN:
                # Taken off the queue: wait for run_finished, even if history was wiped.
                run.state, run.position, run.absent_since = FINISHING, None, 0.0
            elif release == sdk_runs.RELEASE_CLOSED:
                # Released: run_finished is on its way (marshalled from the worker
                # thread). If it never comes, end the run rather than wait forever.
                run.state, run.position, run.absent_since = FINISHING, None, 0.0
                run.closed_since = run.closed_since or now
                if now - run.closed_since > CLOSED_WITHOUT_FINISH_SEC:
                    run.note = self._unconfirmed_end_note(run)
                    self._finish(run, ENDED)
            elif where == "history":
                # Ran, but no release record was seen (the queue hook missed it):
                # nothing will announce it, so end it after a while, unconfirmed.
                run.state, run.position = FINISHING, None
                run.history_unconfirmed_since = run.history_unconfirmed_since or now
                if now - run.history_unconfirmed_since > UNCONFIRMED_GRACE_SEC:
                    run.note = self._unconfirmed_end_note(run)
                    self._finish(run, ENDED)
            else:
                run.absent_since = run.absent_since or now
                if now - run.absent_since > ABSENT_GRACE_SEC:
                    run.note = "Canceled before it started." if run.cancel_requested else "Removed from ComfyUI's queue before it started."
                    run.outcome = "canceled"
                    self._finish(run, CANCELED)
            if (run.state, run.position) != before:
                changed.add(run.session_id)
        for session in self._sessions.values():
            if session.session_id in changed:
                self._emit(session)

    @staticmethod
    def _unconfirmed_end_note(run: SdkRun) -> str:
        # A branch never promised a take: say only that its outcome is unknown.
        if run.purpose == PURPOSE_BRANCH:
            return "The run ended, but Sonder could not confirm how."
        return "The run ended, but Sonder could not confirm its take."

    # ── In-process node progress ────────────────────────────────────────────

    def _on_progress_threadsafe(self, snapshot: dict) -> None:
        # Run feedback watches every bound run: wake the loop only for this runner's.
        if not any(token in self._runs_by_token for token in snapshot.get("run_tokens") or (snapshot.get("run_token"),)):
            return
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self.apply_progress, snapshot)

    def apply_progress(self, snapshot: dict) -> None:
        """The run started: RUNNING at once, and the prompt id when a branch's reply
        has not named it yet. What the run is doing (stage, count, receipt) is run
        feedback's (run_feedback.py), joined by prompt id in the page."""
        # A prompt can have several watchers (run feedback watches every bound run).
        run = next((self._runs_by_token[token] for token in snapshot.get("run_tokens") or (snapshot["run_token"],)
                    if token in self._runs_by_token), None)
        if run is None or run.final:
            return
        prompt_id = snapshot["prompt_id"]
        if run.prompt_id and run.prompt_id != prompt_id:
            return
        if run.state == RUNNING and run.prompt_id == prompt_id:
            return  # nothing new for generation status
        run.prompt_id = prompt_id
        run.state, run.position = RUNNING, None
        session = self._sessions.get(run.session_id)
        if session is not None:
            self._emit(session)

    # ── Status events ────────────────────────────────────────────────────────

    def _emit(self, session: SdkSession, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - session.last_emit < STATUS_MIN_INTERVAL_SEC:
            if not session.emit_scheduled and self._loop is not None:
                session.emit_scheduled = True
                delay = STATUS_MIN_INTERVAL_SEC - (now - session.last_emit)
                self._loop.call_later(delay, self._emit_scheduled, session.session_id)
            return
        session.last_emit = now
        session.seq += 1
        snapshot = self._public(session)
        for alias in session.aliases:
            self._emit_event(alias, {"type": "generation_status", "project_id": alias, **snapshot})

    def _emit_scheduled(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        session.emit_scheduled = False
        self._emit(session, force=True)

    def has_unfinished_runs(self) -> bool:
        return bool(self._unfinished_runs())

    # ── What the line needs (`job_line`) ─────────────────────────────────────

    def remember_loop(self) -> None:
        self._remember_loop()

    def call_on_loop(self, function: Callable[[], None]) -> None:
        """From any thread. Nothing when no loop was seen yet, or it is gone."""
        if self._loop is None or self._loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(function)

    def _on_jobs_changed(self) -> None:
        self.line.changed()

    def emit_all(self) -> None:
        """The list concerns every page: its total, its pause, what runs."""
        for session in self._sessions.values():
            self._emit(session)

    def uninstalling(self) -> bool:
        return bool(self._uninstalling())

    @contextlib.contextmanager
    def busy(self):
        """An uninstall waits for what happens inside (`wait_idle`)."""
        self._generating += 1
        try:
            yield
        finally:
            self._generating -= 1

    async def find_project(self, project: str) -> str:
        """The project's folder, or "" when it is not there."""
        return await self._locate_project(project) if self._locate_project is not None else ""

    def prompt_queue(self) -> Any:
        return self._queue_provider()

    @staticmethod
    def job_graph(data: dict, seeds: dict) -> dict:
        """What a job sends, from its saved workflow and its own seeds."""
        return SdkRunner._graph_for_run(
            {"prompt": data["prompt"], "editor_key": data["editor_key"], "seed_bindings": data["seed_targets"],
             "controls_delta": data.get("controls_delta")}, seeds)

    @staticmethod
    def refusal_lines(node_errors: Any, graph: dict) -> list[str]:
        return _refusal_lines(node_errors, graph, None)

    def new_job_run(self, job_id: str, job: dict, generate: dict, seeds: dict, token: str, prompt_id: str,
                    owner: str) -> SdkRun:
        """The run of one send of a job, in its session's list or held by the line."""
        session = self._sessions.get(owner)
        run = SdkRun(
            run_id=f"run-{uuid.uuid4().hex[:12]}", token=token, session_id=session.session_id if session else "",
            index=job["index"], count=job["count"], seeds=seeds, submitted_at=self._clock(),
            template_id=str(generate.get("template_id") or ""), template_name=str(generate.get("workflow") or ""),
            pending_prompt_id=prompt_id, app_job_id=job_id)
        self._runs_by_token[token] = run
        if session is not None:
            session.runs.append(run)
        return run

    def give_job_run(self, run: SdkRun, session_id: str) -> None:
        """An Open takes the run the line held."""
        run.session_id = session_id
        self._sessions[session_id].runs.append(run)

    async def follow_job_run(self, run: SdkRun) -> None:
        """The run is in ComfyUI's queue, or was: `run_finished` and presence end it."""
        if not run.final:
            run.prompt_id, run.accepted_at = run.pending_prompt_id, self._clock()
            sdk_progress.watch(run.prompt_id, run.token)
            if run.state != RUNNING:
                run.state = QUEUED
            self._ensure_presence_loop()
            if run.cancel_requested:
                await self._cancel_run(run)
        self._emit_run(run)

    def end_job_run(self, run: SdkRun, *, canceled: bool = False, note: str = "", detail: str = "") -> None:
        """A send that never ran."""
        if run.final:
            return
        run.outcome = "canceled" if canceled else "error"
        run.note, run.detail = ("Canceled before it started." if canceled else note), detail[:2000]
        self._finish(run, CANCELED if canceled else FAILED)

    @staticmethod
    def job_run_is_done(run: SdkRun) -> bool:
        """Whether its job leaves the list, instead of staying as failed."""
        return run.state in (LANDED, COMPLETED, CANCELED)

    def job_run_settled(self, run: SdkRun) -> None:
        session = self._sessions.get(run.session_id)
        if session is not None:
            self._trim_finished(session)
        else:
            self._runs_by_token.pop(run.token, None)
        self._emit_run(run)

    def drop_job_run(self, run: SdkRun) -> None:
        """A send that did not get in: its job waits again, or is gone."""
        sdk_progress.unwatch(run.prompt_id, run.token)
        self._runs_by_token.pop(run.token, None)
        session = self._sessions.get(run.session_id)
        if session is not None and run in session.runs:
            session.runs.remove(run)
        self._emit_run(run)

    async def cancel_job_run(self, run: SdkRun) -> None:
        run.cancel_requested = True
        self._emit_run(run)
        await self._cancel_run(run)
        self._ensure_presence_loop()

    def tell_failed_job(self, job_id: str, job: dict, generate: dict, owner: str) -> None:
        """A job that failed without having been sent, shown on its page as a failed run."""
        session = self._sessions.get(owner)
        if session is None or any(run.app_job_id == job_id for run in session.runs):
            return
        run = self.new_job_run(job_id, job, generate, {}, secrets.token_urlsafe(24), "", owner)
        run.pending_prompt_id = ""
        self.end_job_run(run, note=str((job["reason"] or {}).get("text") or "The run failed."))
        self._trim_finished(session)

    def _emit_run(self, run: SdkRun) -> None:
        session = self._sessions.get(run.session_id)
        if session is not None:
            self._emit(session, force=True)

    def output_runs(self) -> list[dict]:
        """The Output Views' own unfinished runs, for the Launcher's exit notice."""
        return [{"project": session.project, "workflow": run.template_name}
                for session in self._sessions.values() for run in session.unfinished()
                if run.purpose == PURPOSE_BRANCH]


_JOB_ERROR_STATUS = {"gone": 409, "running": 409, "busy": 409, "canceled": 409, "full": 429, "clear_failed": 429,
                     "too_large": 413, "not_saved": 500, "graph_damaged": 500}


def job_error(exc: job_store.JobStoreError) -> SdkError:
    """What the job list refused, for a page."""
    code = "job_running" if exc.code == "running" else f"jobs_{exc.code}"
    return SdkError(str(exc), code, _JOB_ERROR_STATUS.get(exc.code, 503))


def _scene_name(scene: Any, scene_id: Any) -> str:
    """The page's name for the scene this Generate runs, "" when it named another one."""
    if not isinstance(scene, dict) or not scene_id or scene.get("id") != scene_id:
        return ""
    name = scene.get("name")
    return name.strip()[:200] if isinstance(name, str) else ""


def _refusal_lines(node_errors: Any, graph: dict, view: dict | None) -> list[str]:
    """``validation_refusal.describe_node_errors``, best-effort: a failure to
    word them falls back to the plain refusal."""
    if not node_errors:
        return []
    try:
        return validation_refusal.describe_node_errors(node_errors, graph, view)
    except Exception:
        logger.warning("Wording ComfyUI's validation refusal failed", exc_info=True)
        return []


_runner: SdkRunner | None = None


def get_runner(**kwargs: Any) -> SdkRunner:
    global _runner
    if _runner is None:
        _runner = SdkRunner(**kwargs)
    return _runner


def reset_runner_for_tests() -> None:
    global _runner
    if _runner is not None:
        _runner.close()
    _runner = None
