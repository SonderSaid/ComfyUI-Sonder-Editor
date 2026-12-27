"""The Sonder App's line (server/job_line.py): one job at a time, sent once, and whose
page it belongs to. Plan: `Memories/plans/feature-break-d-2026-12.md`, Phase 2."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from server import job_line, job_store, run_control, sdk_runner, sdk_runs, sdk_templates
from server.sdk_runner import CANCELED, FAILED, LANDED, QUEUED, RUNNING, SdkError
from job_fakes import FakeComfy, line_idle
from test_sdk_runner import (  # noqa: F401 - fixtures
    NODE_ERRORS, PROJECT, World, editor_values, import_other, open_pair, template_prompt, until, user_dir, work_of,
    world,
)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """The waits of the line, short enough to sit out."""
    monkeypatch.setattr(job_line, "TRY_DELAYS_SEC", (0.005,))
    monkeypatch.setattr(job_line, "TRY_FOR_SEC", 0.05)
    monkeypatch.setattr(job_line, "SAVING_LOOK_SEC", 0.01)
    monkeypatch.setattr(job_line, "UNSAVED_AGAIN_SEC", 0.01)
    monkeypatch.setattr(job_line, "AFTER_ERROR_SEC", 0.01)


@pytest.fixture
def steady(monkeypatch):
    """The line's clock moves a step with each look at it, however busy the machine is:
    the number of tries before it gives up does not depend on that."""
    now = [100.0]

    def look():
        now[0] += 0.006
        return now[0]
    monkeypatch.setattr(job_line, "time", SimpleNamespace(monotonic=look))


def jobs_of(world):
    """``[(state, index)]``: the order, then the failed ones."""
    doc = world.store.view()
    failed = [job_id for job_id, job in doc["jobs"].items() if job["state"] == "failed"]
    return [(doc["jobs"][job_id]["state"], doc["jobs"][job_id]["index"]) for job_id in [*doc["order"], *failed]]


def paused(world):
    entry = world.store.view()["paused"]
    return entry and (entry["by"], entry["code"])


def refusal(kind, node_errors=None):
    return 400, {"error": {"type": kind, "message": "m", "details": "C:/secret/x.py", "extra_info": {}},
                 "node_errors": node_errors or {}}


# -- what the answers do (the plan's table) ---------------------------------------------------

@pytest.mark.parametrize("answer, code", [
    (refusal("prompt_outputs_failed_validation", NODE_ERRORS), "refused"),
    (refusal("missing_node_type"), "refused"),
    (refusal("prompt_no_outputs"), "refused"),
    ((413, {}), "too_large"),
])
def test_a_job_comfyui_says_no_to_fails_and_the_next_one_goes(world, answer, code):
    world.comfy.answers = {1: answer}

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        return session

    session = asyncio.run(go())
    assert jobs_of(world) == [("sent", 2), ("failed", 1)] and paused(world) is None
    [reason] = [job["reason"] for job in world.store.view()["jobs"].values() if job["reason"]]
    assert reason["code"] == code and "detail" not in reason
    assert [run.state for run in session.runs] == [FAILED, QUEUED]
    # Neither the list nor the page is told ComfyUI's own details.
    assert "secret" not in json.dumps(world.line.listing()) + json.dumps(world.runner.status(session))


@pytest.mark.parametrize("answer, code", [
    (ConnectionRefusedError("down"), "unreachable"),
    (asyncio.TimeoutError(), "unreachable"),
    ((401, {}), "comfyui_error"),
    ((403, {}), "comfyui_error"),
    ((302, {}), "comfyui_error"),
    ((500, {"error": "boom"}), "comfyui_error"),
    ((400, None), "comfyui_error"),
    (refusal("invalid_prompt_id"), "comfyui_error"),
    (refusal("no_prompt"), "comfyui_error"),
])
def test_anything_else_keeps_the_job_first_and_pauses_after_a_while(world, steady, answer, code):
    world.comfy.answers = {n: answer for n in range(1, 200)}

    async def go():
        session = await world.open()
        await world.runner.generate(session, tab_session_id="tab-1", count=2)
        await until(lambda: paused(world), 5)
        await line_idle(world.line)
        tries = len(world.comfy.bodies)
        world.comfy.answers = {}
        await world.line.resume()
        await line_idle(world.line)
        return session, tries

    session, tries = asyncio.run(go())
    assert tries > 2 and len(world.comfy.admitted) == 1
    assert jobs_of(world) == [("sent", 1), ("waiting", 2)] and paused(world) is None
    # Every try its own prompt and token; those that did not arrive leave nothing behind.
    assert len({body["prompt_id"] for body in world.comfy.bodies}) == tries + 1
    assert list(sdk_runs._TOKENS) == [session.runs[0].token] and len(session.runs) == 1


def test_the_pause_says_why(world):
    world.comfy.answers = {n: ConnectionRefusedError("down") for n in range(1, 200)}

    async def go():
        session = await world.open()
        await world.runner.generate(session, tab_session_id="tab-1", count=1)
        await until(lambda: paused(world), 5)
        return world.runner.status(session)["jobs"]

    jobs = asyncio.run(go())
    assert jobs["paused"] == {"by": "sonder", "code": "unreachable", "text": job_store.sentence("unreachable")}
    assert jobs["waiting"] == 1 and jobs["running"] is None


def test_a_try_waits_its_time_and_resume_does_not(world, monkeypatch):
    monkeypatch.setattr(job_line, "TRY_DELAYS_SEC", (30.0,))
    monkeypatch.setattr(job_line, "TRY_FOR_SEC", 60.0)
    world.comfy.answers = {1: (500, {})}

    async def go():
        session = await world.open()
        await world.runner.generate(session, tab_session_id="tab-1", count=1)
        await until(lambda: world.line._not_before > 0)
        world.line.kick()  # something else changed
        await asyncio.sleep(0.05)
        tries = len(world.comfy.bodies)
        await world.line.resume()
        await line_idle(world.line)
        return tries

    assert asyncio.run(go()) == 1 and len(world.comfy.bodies) == 2


def test_an_answer_of_200_that_the_gate_never_saw_pauses_and_sends_nothing_twice(world):
    """Another pack took the queue over between the check and the send."""
    world.comfy.answers = {1: (200, {"prompt_id": "x"})}

    async def go():
        session = await world.open()
        await world.generate(session, 1)
        return session

    session = asyncio.run(go())
    assert paused(world) == ("sonder", "no_gate") and jobs_of(world) == [("waiting", 1)]
    assert len(world.comfy.bodies) == 1 and session.runs == []


def test_without_the_gate_or_on_an_old_comfyui_a_generate_is_refused(world, monkeypatch):
    async def go(expected):
        session = await world.open()
        before = sdk_templates.read_control_values(world.template_id)
        with pytest.raises(SdkError) as raised:
            await world.generate(session)
        assert before == sdk_templates.read_control_values(world.template_id)
        assert (raised.value.code, raised.value.details["reason"]) == ("jobs_unavailable", expected)
        assert str(raised.value) == job_store.sentence(expected)

    monkeypatch.setattr(world.line, "_gate", lambda queue: False)
    asyncio.run(go("no_gate"))
    monkeypatch.setattr(world.line, "_capability", lambda: {"ok": False, "reason": "comfyui_too_old"})
    asyncio.run(go("comfyui_too_old"))
    monkeypatch.setattr(world.line, "_capability", lambda: {"ok": False, "reason": "something new"})
    asyncio.run(go("unsupported"))


# -- lost answers -----------------------------------------------------------------------------

def test_a_lost_answer_with_a_slow_landing_is_one_send(world):
    world.comfy.answers = {1: FakeComfy.LOST}

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        [run] = session.runs
        assert (run.state, len(world.comfy.bodies)) == (QUEUED, 1)
        await asyncio.sleep(0.1)  # longer than a job is tried for
        assert len(world.comfy.bodies) == 1
        return await world.run_all()

    runs = asyncio.run(go())
    assert [run.state for run in runs] == [LANDED, LANDED] and len(world.comfy.admitted) == 2
    assert world.store.view()["jobs"] == {}


def test_a_lost_answer_with_a_landing_before_it_is_one_send(world):
    """The run ended, and its token is gone, before the lost answer is noticed."""
    world.comfy.answers = {1: FakeComfy.LOST}
    real = world.comfy.arrive

    def arrive(body):
        real(body)
        world.runner.apply_run_finished({
            "run_token": body["prompt"]["1"]["_meta"]["sonder_run"], "prompt_id": body["prompt_id"],
            "outcome": "success", "leased_job_ids": [], "returned_job_ids": []})

    world.comfy.arrive = arrive

    async def go():
        session = await world.open()
        await world.generate(session, 1)
        return session

    session = asyncio.run(go())
    assert [run.state for run in session.runs] == [LANDED]
    assert len(world.comfy.bodies) == 1 and world.store.view()["jobs"] == {}


def test_a_prompt_that_arrives_after_it_was_given_up_is_not_queued(world):
    world.comfy.answers = {1: ConnectionResetError("lost on the way")}

    async def go():
        session = await world.open()
        await world.runner.generate(session, tab_session_id="tab-1", count=1)
        await until(lambda: len(world.comfy.admitted) == 1)
        late = world.comfy.arrive(world.comfy.bodies[0])
        await line_idle(world.line)
        return session, late

    session, late = asyncio.run(go())
    assert late is False and len(world.comfy.admitted) == 1
    assert session.runs[0].prompt_id == world.comfy.bodies[1]["prompt_id"]


# -- failures while running -----------------------------------------------------------------------

@pytest.mark.parametrize("outcome", ["error", "interrupted"])
def test_a_run_that_fails_or_is_interrupted_leaves_its_job_as_failed(world, outcome):
    async def go():
        session = await world.open()
        await world.generate(session, 2)
        [run] = session.runs
        world.finish(run, outcome, note="The run failed in KSampler.", detail="OutOfMemoryError: CUDA out of memory\n" + "x" * 900)
        await line_idle(world.line)
        return session, run

    session, run = asyncio.run(go())
    assert run.state == FAILED and len(world.comfy.bodies) == 2  # the next one runs
    assert jobs_of(world) == [("sent", 2), ("failed", 1)]
    row = next(row for row in world.line.listing()["jobs"] if row["state"] == "failed")
    assert row["reason"]["text"] == "The run failed in KSampler." and row["can_retry"] is True
    # ComfyUI's own line stays with the job, for a page that never had the run.
    assert row["reason"]["detail"].startswith("OutOfMemoryError: CUDA out of memory\nx") and len(row["reason"]["detail"]) == 500


def test_a_full_list_of_failures_runs_again_in_order(world, monkeypatch):
    """Every job of a full list fails, then Run All Again. A smaller list than the real
    one, whose 512 sends would take most of a minute."""
    monkeypatch.setattr(job_store, "MAX_WAITING", 64)

    async def go():
        session = await world.open()
        for _ in range(8):
            await world.runner.generate(session, tab_session_id="tab-1", count=8)
        await world.run_all("error")
        rows = world.line.listing()["jobs"]
        assert len(rows) == 64 and {row["state"] for row in rows} == {"failed"}
        assert len(session.runs) <= sdk_runner.FINISHED_RUNS_KEPT
        first = [body["prompt"]["5"]["inputs"]["seed"] for body in world.comfy.bodies]
        await world.line.retry([row["id"] for row in reversed(rows)])  # as the panel does
        await world.run_all()
        again = [body["prompt"]["5"]["inputs"]["seed"] for body in world.comfy.bodies[64:]]
        return first, again

    first, again = asyncio.run(go())
    assert len(first) == 64 and first == again and world.store.view()["jobs"] == {}


def test_a_failed_edit_from_before_the_click_shows_as_failed_runs(world):
    async def go():
        session = await world.open()
        world.pins.hold = True
        await world.runner.generate(session, tab_session_id="tab-1", count=2)
        [number] = world.pins.asked
        await asyncio.to_thread(world.pins.refuse, number, "The clip move made before this Run was not saved.")
        await line_idle(world.line)
        return session

    session = asyncio.run(go())
    assert [(run.state, run.note) for run in session.runs] == [
        (FAILED, "The clip move made before this Run was not saved.")] * 2
    assert jobs_of(world) == [("failed", 1), ("failed", 2)] and world.comfy.bodies == []
    assert not any(row["can_retry"] for row in world.line.listing()["jobs"])  # no timeline was kept


def test_a_job_whose_graph_is_damaged_fails_with_its_batch(world):
    async def go():
        session = await world.open()
        world.pins.hold = True
        await world.runner.generate(session, tab_session_id="tab-1", count=2)
        other = await world.runner.generate(session, tab_session_id="tab-1", count=1)
        doc = world.store.view()
        number = doc["jobs"][doc["order"][0]]["generate"]
        with open(world.store._graph_path(number), "wb") as handle:
            handle.write(b"{")
        for asked in list(world.pins.asked):
            await asyncio.to_thread(world.pins.keep, asked)
        await line_idle(world.line)
        return other["job_ids"]

    [other] = asyncio.run(go())
    doc = world.store.view()
    assert doc["order"] == [other] and doc["jobs"][other]["state"] == "sent"
    assert sorted(job["state"] for job in doc["jobs"].values()) == ["failed", "failed", "sent"]


# -- pause, order, a restart ------------------------------------------------------------------------

def test_a_paused_line_adds_jobs_and_lets_the_running_one_finish(world):
    async def go():
        session = await world.open()
        await world.generate(session, 1)
        await world.line.pause()
        result = await world.generate(session, 2)
        assert result["paused"] == {"by": "user", "code": "", "text": ""}
        world.finish(session.runs[0])
        await line_idle(world.line)
        assert (session.runs[0].state, len(world.comfy.bodies)) == (LANDED, 1)
        assert jobs_of(world) == [("waiting", 1), ("waiting", 2)]
        # An empty list does not end the user's own pause.
        await world.line.cancel([row["id"] for row in world.line.listing()["jobs"]])
        await world.generate(session, 1)
        assert len(world.comfy.bodies) == 1
        await world.line.resume()
        await line_idle(world.line)
        assert len(world.comfy.bodies) == 2

    asyncio.run(go())


def test_moved_and_retried_jobs_go_in_the_lists_order(world):
    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        ids = (await world.generate(session, 4))["job_ids"]
        await world.line.move(ids[3], ids[0])
        await world.line.move(ids[0], None)
        await world.line.resume()
        runs = await world.run_all()
        return [run.index for run in runs]

    assert asyncio.run(go()) == [4, 2, 3, 1]


def test_a_restart_brings_the_jobs_back_paused_with_the_interrupted_one_first(user_dir, monkeypatch):  # noqa: F811
    first = World()

    async def before():
        session = await first.open()
        await first.generate(session, 3)
        return [body["prompt"]["5"]["inputs"]["seed"] for body in first.comfy.bodies]

    sent = asyncio.run(before())
    seeds = [int(job["seeds"]["abcd1234"]) for job in first.store.view()["jobs"].values()]
    first.runner.close()
    sdk_runs.reset_for_tests()
    second = World()
    monkeypatch.setattr(run_control, "_prompt_queue", lambda: second.queue)

    async def after():
        # The server's start opens the list, with no page there.
        await second.line.start()
        await second.line._starting
        await line_idle(second.line)
        listing = second.line.listing()
        assert second.comfy.bodies == [] and listing["paused"]["by"] == "restart"
        assert [row["state"] for row in listing["jobs"]] == ["waiting"] * 3
        assert listing["jobs"][0]["reason"]["code"] == "interrupted"
        assert [listing["counts"][key] for key in ("waiting", "running", "failed", "restarted")] == [3, 0, 0, 3]
        # Resume without a page: the line holds the run itself.
        await second.line.resume()
        await line_idle(second.line)
        [run] = second.line.own_runs()
        assert run.session_id == "" and second.runner.has_unfinished_runs()
        second.queue.running = [(1, run.prompt_id, {}, {}, [])]
        await second.runner.presence_tick()
        assert run.state == RUNNING
        # The Launcher's counts: of the waiting ones only, and without the jobs themselves.
        summary = second.line.listing(summary=True)
        assert (summary["counts"]["waiting"], summary["counts"]["restarted"]) == (2, 2) and "jobs" not in summary
        # A page opens the project and gets the run and the jobs.
        session = await second.open()
        status = second.runner.status(session)
        assert [entry["run_id"] for entry in status["runs"]] == [run.run_id] and status["jobs"]["waiting"] == 2
        assert second.line.own_runs() == []
        second.finish(run)
        await line_idle(second.line)
        await second.run_all()
        return [body["prompt"]["5"]["inputs"]["seed"] for body in second.comfy.bodies]

    try:
        assert asyncio.run(after()) == seeds and sent == seeds[:1]
        assert second.store.view()["jobs"] == {}
    finally:
        second.runner.close()


def test_a_run_no_page_ever_took_leaves_nothing_behind(user_dir, monkeypatch):  # noqa: F811
    first = World()

    async def before():
        await first.generate(await first.open(), 1)

    asyncio.run(before())
    first.runner.close()
    sdk_runs.reset_for_tests()
    second = World()
    monkeypatch.setattr(run_control, "_prompt_queue", lambda: second.queue)

    async def after():
        await second.line.ensure_open()
        await second.line.resume()
        await second.run_all()

    try:
        asyncio.run(after())
        assert second.runner._runs_by_token == {} and second.line.own_runs() == [] and second.line.owners == {}
        assert not second.runner.has_unfinished_runs() and sdk_runs._TOKENS == sdk_runs._ATTEMPTS == {}
    finally:
        second.runner.close()


def test_a_project_that_cannot_be_read_lets_the_others_go_first(world, monkeypatch):
    here = {PROJECT: True, "Other": True}

    async def resolve(project):
        return (f"C:/projects/{project}", [project]) if here.get(project) else ("", [])

    world.runner._resolve_project = resolve

    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        await world.generate(session, 1)
        result = await world.runner.open_session(world.template_id, "Other")
        other = world.runner.session_for(result["session_id"], result["secret"])
        world.owners[other.session_id] = {"session_id": "tab-2", "status": "active"}
        await world.generate(other, 1, tab="tab-2")
        here[PROJECT] = False
        await world.line.resume()
        await line_idle(world.line)
        rows = {row["project"]: row for row in world.line.listing()["jobs"]}
        assert rows["Other"]["state"] == "sent" and rows[PROJECT]["state"] == "waiting"
        assert rows[PROJECT]["project_missing"] is True and rows["Other"]["project_missing"] is False
        # Only such jobs left: the line says so.
        await world.run_all()
        assert paused(world) == ("sonder", "projects_missing")
        here[PROJECT] = True
        await world.line.resume()
        await line_idle(world.line)
        assert jobs_of(world) == [("sent", 1)]

    asyncio.run(go())


def test_a_job_is_sent_without_reading_its_project(world):
    # The page reads the project at that very moment, because a take has just landed.
    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        await world.generate(session, 1)

        async def read(project):
            raise AssertionError("the project was read")

        world.runner._resolve_project = read
        world.runner._locate_project = lambda project: asyncio.sleep(0, session.project_dir)
        await world.line.resume()
        await line_idle(world.line)
        assert jobs_of(world) == [("sent", 1)]
        # Its events still go to every name of the project.
        assert next(iter(sdk_runs._TOKENS.values()))["project_ids"] == sorted(session.aliases)

    asyncio.run(go())


def test_a_hanging_drive_holds_one_look_and_not_the_line(world, monkeypatch):
    monkeypatch.setattr(job_line, "PROJECT_LOOK_SEC", 0.02)
    monkeypatch.setattr(job_line, "PROJECT_AGAIN_SEC", 0.0)
    looks = []

    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        await world.generate(session, 1)

        async def hang(project):
            looks.append(project)
            await asyncio.Event().wait()

        world.runner._locate_project = hang
        for _ in range(3):
            await world.line.resume()
            await until(lambda: paused(world))
            await line_idle(world.line)
        for look in world.line._looks.values():
            look.cancel()

    asyncio.run(go())
    assert looks == [PROJECT] and paused(world) == ("sonder", "projects_missing")


def test_an_error_in_the_line_pauses_it_and_it_goes_on_after_resume(world, monkeypatch):
    async def go():
        session = await world.open()
        real = world.runner.job_graph
        monkeypatch.setattr(world.runner, "job_graph", lambda *args: 1 / 0)
        await world.generate(session, 1)
        assert paused(world) == ("sonder", "line_error") and jobs_of(world) == [("waiting", 1)]
        assert session.runs == [] and world.line._current is None
        monkeypatch.setattr(world.runner, "job_graph", real)
        await world.line.resume()
        await line_idle(world.line)
        assert jobs_of(world) == [("sent", 1)]

    asyncio.run(go())


def test_an_end_that_cannot_be_saved_pauses_and_sends_nothing_more(world, monkeypatch):
    async def go():
        session = await world.open()
        await world.generate(session, 2)
        blocked, real = [True], job_store.sdk_paths.write_json_atomic

        def write(*args, **kwargs):
            if blocked[0]:
                raise OSError("the disk is full")
            return real(*args, **kwargs)

        monkeypatch.setattr(job_store.sdk_paths, "write_json_atomic", write)
        world.finish(session.runs[0])
        await until(lambda: paused(world))
        await asyncio.sleep(0.05)
        assert paused(world) == ("sonder", "not_saved") and len(world.comfy.bodies) == 1
        assert world.line.listing()["saved"] is False
        blocked[0] = False
        await until(lambda: world.line.listing()["saved"])
        assert len(world.comfy.bodies) == 1  # until Resume
        await world.line.resume()
        await line_idle(world.line)
        assert len(world.comfy.bodies) == 2

    asyncio.run(go())


@pytest.mark.parametrize("error, code", [(OSError("the disk is full"), "not_saved"), (RuntimeError("?"), "line_error")])
def test_a_job_whose_send_cannot_be_saved_is_not_sent_and_the_line_pauses(world, monkeypatch, error, code):
    async def go():
        session = await world.open()
        await world.line.ensure_open()
        real, real_mark = job_store.sdk_paths.write_json_atomic, world.store.mark_sent

        def write(*args, **kwargs):
            raise error

        def mark(job_id):
            if code == "line_error":
                raise error
            monkeypatch.setattr(job_store.sdk_paths, "write_json_atomic", write)
            try:
                return real_mark(job_id)
            finally:
                monkeypatch.setattr(job_store.sdk_paths, "write_json_atomic", real)
        monkeypatch.setattr(world.store, "mark_sent", mark)
        await world.runner.generate(session, tab_session_id="tab-1", count=1)
        await until(lambda: paused(world))
        await line_idle(world.line)
        assert paused(world) == ("sonder", code) and jobs_of(world) == [("waiting", 1)]
        assert world.comfy.bodies == [] and session.runs == [] and world.line._current is None
        monkeypatch.setattr(world.store, "mark_sent", real_mark)
        await world.line.resume()
        await line_idle(world.line)
        assert jobs_of(world) == [("sent", 1)]

    asyncio.run(go())


@pytest.mark.parametrize("what", ["pause", "uninstall"])
def test_a_pause_or_an_uninstall_while_the_send_is_saved_still_stops_it(world, monkeypatch, what):
    uninstalling = [False]
    monkeypatch.setattr(world.runner, "uninstalling", lambda: uninstalling[0])
    monkeypatch.setattr(job_line, "UNINSTALL_AGAIN_SEC", 0.01)

    async def go():
        session = await world.open()
        real = world.store.mark_sent

        marks = []

        def mark(job_id):
            marks.append(job_id)
            real(job_id)
            if what == "pause":
                world.store.pause("user")
            else:
                uninstalling[0] = True
        monkeypatch.setattr(world.store, "mark_sent", mark)
        await world.runner.generate(session, tab_session_id="tab-1", count=1)
        await until(lambda: paused(world) or uninstalling[0])
        await until(lambda: world.line._current is None and jobs_of(world) == [("waiting", 1)])
        await asyncio.sleep(0.05)
        assert world.comfy.bodies == [] and session.runs == [] and len(marks) == 1  # nor does the next look try
        monkeypatch.setattr(world.store, "mark_sent", real)
        uninstalling[0] = False
        await world.line.resume()
        await line_idle(world.line)
        assert jobs_of(world) == [("sent", 1)]

    asyncio.run(go())


def test_an_uninstall_waits_for_a_send(world):
    async def go():
        session = await world.open()
        seen = []
        world.comfy.on_submit = lambda _graph: seen.append(world.runner._generating)
        await world.generate(session, 1)
        return seen, world.runner._generating

    assert asyncio.run(go()) == ([1], 0)


def test_a_job_moved_up_while_the_first_ones_project_is_looked_at_goes_first(world, monkeypatch):
    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        ids = (await world.generate(session, 2))["job_ids"]
        real = world.runner.find_project
        moved = []

        async def find(project):
            if not moved:
                moved.append(True)
                await world.line.move(ids[1], ids[0])
            return await real(project)
        monkeypatch.setattr(world.runner, "find_project", find)
        await world.line.resume()
        await line_idle(world.line)

    asyncio.run(go())
    assert jobs_of(world) == [("sent", 2), ("waiting", 1)]


def test_a_change_during_the_last_step_is_looked_at(world, monkeypatch):
    steps = []

    async def step():
        steps.append(True)
        if len(steps) == 1:
            world.line.kick()

    async def go():
        monkeypatch.setattr(world.line, "step", step)
        world.line.kick()
        await world.line._task

    asyncio.run(go())
    assert len(steps) == 2


# -- cancel ------------------------------------------------------------------------------------------

def test_cancel_takes_exactly_the_ids_it_is_given(world):
    async def go():
        session = await world.open()
        ids = (await world.generate(session, 3))["job_ids"]
        [run] = session.runs
        world.queue.running = [(1, run.prompt_id, {}, {}, [])]
        later = (await world.generate(session, 1))["job_ids"]
        answer = await world.line.cancel([*ids, "gone"])
        assert sorted(answer["removed"]) == sorted(ids[1:]) and answer["canceling"] == [ids[0]]
        world.finish(run, "interrupted")
        await line_idle(world.line)
        return later, world.store.view()["order"]

    later, order = asyncio.run(go())
    assert order == later


def test_remove_never_stops_the_running_job(world):
    async def go():
        session = await world.open()
        ids = (await world.generate(session, 2))["job_ids"]
        answer = await world.line.remove(ids)
        assert (answer["removed"], answer["running"]) == ([ids[1]], [ids[0]])
        assert not session.runs[0].cancel_requested

    asyncio.run(go())


@pytest.mark.parametrize("moment", [
    "saving", "marking", "unsaved", "building", "sending", "sent", "taking back", "taken back", "stopping", "pausing"])
def test_a_cancel_at_any_moment_leaves_no_job_and_no_run(world, monkeypatch, moment):
    async def go():
        session = await world.open()
        loop = asyncio.get_running_loop()

        def cancel():
            asyncio.run_coroutine_threadsafe(world.runner.cancel(session), loop)

        def before(owner, name, after=False):
            real = getattr(owner, name)

            def wrapped(*args, **kwargs):
                result = real(*args, **kwargs) if after else None
                cancel()
                time.sleep(0.05)  # the cancel runs on the loop meanwhile
                return result if after else real(*args, **kwargs)
            monkeypatch.setattr(owner, name, wrapped)

        if moment == "saving":
            world.pins.hold = True
        elif moment == "marking":
            before(world.store, "mark_sent")
        elif moment == "unsaved":  # the send could not be saved, and it was canceled meanwhile
            def mark(job_id):
                raise job_store.JobStoreError("not_saved")
            monkeypatch.setattr(world.store, "mark_sent", mark)
            before(world.store, "mark_unsent")
        elif moment == "building":
            before(world.runner, "job_graph")
        elif moment in ("taking back", "taken back"):  # a try that did not get in
            world.comfy.answers = {1: (500, {})}
            before(world.store, "mark_unsent", after=moment == "taken back")
        elif moment in ("stopping", "pausing"):  # another pack took the queue over
            world.comfy.answers = {1: (200, {})}
            before(world.store, "mark_unsent" if moment == "stopping" else "pause")
        elif moment == "sending":
            async def on_submit(_graph):
                await world.runner.cancel(session)
            world.comfy.on_submit = on_submit
        await world.runner.generate(session, tab_session_id="tab-1", count=2)
        if moment in ("saving", "sent"):
            if moment == "sent":
                await line_idle(world.line)
                world.queue.queued = [(1, session.runs[0].prompt_id, {}, {}, [])]
            await world.runner.cancel(session)
        await until(lambda: not world.store.view()["jobs"] and world.line._current is None)
        await line_idle(world.line)
        return session

    session = asyncio.run(go())
    assert all(run.state == CANCELED for run in session.runs) and paused(world) is None
    assert len(world.comfy.admitted) == (1 if moment == "sent" else 0)
    assert sdk_runs._TOKENS == sdk_runs._ATTEMPTS == {}


@pytest.mark.parametrize("how", ["cancel", "cancel_waiting"])
def test_a_cancel_before_the_jobs_have_their_page_takes_the_running_one_too(world, monkeypatch, how):
    """The first job can be sent before its Generate has named the session."""
    async def go():
        session = await world.open()
        loop, real = asyncio.get_running_loop(), world.store.keep_timeline

        def keep(*args):
            real(*args)
            deadline = time.monotonic() + 5
            while not world.comfy.admitted and time.monotonic() < deadline:
                time.sleep(0.005)
            [entry] = world.comfy.admitted
            world.queue.queued = [(1, entry[1], {}, {}, [])]
            asyncio.run_coroutine_threadsafe(getattr(world.runner, how)(session), loop).result(5)
        monkeypatch.setattr(world.store, "keep_timeline", keep)
        with pytest.raises(SdkError) as raised:
            await world.runner.generate(session, tab_session_id="tab-1", count=3)
        await line_idle(world.line)
        return raised.value.code

    asyncio.run(go())
    assert world.store.view()["jobs"] == {} and world.line._current is None
    assert len(world.comfy.bodies) == 1 and world.queue.queued == []


def test_a_cancel_by_id_finds_a_job_that_was_just_taken_back(world, monkeypatch):
    """The list still said it runs; then its try was given up and it waits again."""
    monkeypatch.setattr(job_line, "TRY_DELAYS_SEC", (30.0,))
    monkeypatch.setattr(job_line, "TRY_FOR_SEC", 60.0)
    world.comfy.answers = {1: (500, {})}

    async def go():
        session = await world.open()
        loop, answer, sending, real = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event(), world.store.remove

        async def submit(_graph):
            sending.set()
            await answer.wait()
        world.comfy.on_submit = submit

        def remove(job_ids, *, failed):
            assert failed is False  # also on the second look: it may have failed by then
            result = real(job_ids, failed=failed)
            if result["running"]:
                loop.call_soon_threadsafe(answer.set)
                deadline = time.monotonic() + 5
                while world.line._current is not None and time.monotonic() < deadline:
                    time.sleep(0.005)
            return result
        monkeypatch.setattr(world.store, "remove", remove)
        [job_id] = (await world.runner.generate(session, tab_session_id="tab-1", count=1))["job_ids"]
        await sending.wait()
        return job_id, await world.line.cancel([job_id])

    job_id, result = asyncio.run(go())
    assert result["removed"] == [job_id] and world.store.view()["jobs"] == {}


def test_cancel_all_sends_no_job_when_the_running_one_ends(world, monkeypatch):
    async def go():
        session = await world.open()
        await world.generate(session, 3)
        real = world.runner._cancel_run

        async def slowly(run):
            await real(run)
            world.finish(run, "interrupted")
            await line_idle(world.line)
        monkeypatch.setattr(world.runner, "_cancel_run", slowly)
        await world.runner.cancel(session)
        await line_idle(world.line)

    asyncio.run(go())
    assert len(world.comfy.bodies) == 1 and world.store.view()["jobs"] == {}


def test_two_generates_at_the_limit_cannot_both_get_in(world, monkeypatch):
    monkeypatch.setattr(job_store, "MAX_WAITING", 8)

    async def go():
        session = await world.open()
        world.pins.hold = True
        results = await asyncio.gather(*(world.runner.generate(session, tab_session_id="tab-1", count=8)
                                         for _ in range(2)), return_exceptions=True)
        return results

    results = asyncio.run(go())
    assert sorted(getattr(result, "code", "ok") for result in results) == ["jobs_full", "ok"] or \
        [isinstance(result, SdkError) for result in results].count(True) == 1
    assert len(world.store.view()["order"]) == 8


# -- whose page shows a job ----------------------------------------------------------------------------

def test_a_job_is_counted_as_waiting_or_as_a_run_never_both(world):
    async def go():
        session = await world.open()
        world.events.clear()
        await world.generate(session, 3)
        await world.run_all()
        await asyncio.sleep(sdk_runner.STATUS_MIN_INTERVAL_SEC + 0.05)
        return [(sum(run["state"] not in sdk_runner.FINAL_STATES for run in event["runs"]),
                 event["jobs"]["waiting"], len({run["run_id"] for run in event["runs"]}))
                for alias, event in world.events if alias == PROJECT]

    told = asyncio.run(go())
    # Whatever moment a page was told of: finished runs, the running one and the waiting
    # ones are the three jobs.
    seen = [entry for entry in told if entry != (0, 0, 0)]
    assert seen and all(runs + waiting == 3 for _unfinished, waiting, runs in seen), told
    assert seen[-1] == (0, 0, 3)


def test_a_page_opened_before_the_list_gets_the_jobs_when_it_opens(user_dir, monkeypatch):  # noqa: F811
    """The list was another server's when the project was opened (`in_use`), or unreadable."""
    monkeypatch.setattr(job_line, "OPEN_AGAIN_SEC", 0.02)
    first = World()

    async def before():
        await first.generate(await first.open(), 3)

    asyncio.run(before())
    first.runner.close()
    sdk_runs.reset_for_tests()
    second = World()
    monkeypatch.setattr(run_control, "_prompt_queue", lambda: second.queue)
    real, in_use = second.store.open, [True]
    monkeypatch.setattr(second.store, "open", lambda wait=0.0: second.store.status() if in_use[0] else real(wait))

    async def after():
        await second.line.start()
        await second.line._starting
        session = await second.open()
        waiting = second.runner.status(session)["jobs"]["waiting"]
        await asyncio.sleep(0.1)  # still in use at the next look too
        in_use[0] = False
        second.events.clear()
        await until(lambda: second.runner.status(session)["jobs"]["waiting"])
        jobs = second.runner.status(session)["jobs"]
        await until(lambda: any(e.get("jobs", {}).get("waiting") == 3 for _alias, e in second.events))
        # Those added now are not from before the restart.
        await second.generate(session, 2)
        return waiting, jobs, second.runner.status(session)["jobs"]

    try:
        waiting, jobs, later = asyncio.run(after())
        assert waiting == 0 and jobs["paused"]["by"] == "restart"
        assert [(entry["waiting"], entry["restarted"], entry["others"]) for entry in (jobs, later)] == [
            (3, 3, 0), (5, 3, 0)]
    finally:
        second.runner.close()


def test_a_page_is_told_what_waits_of_others_and_hears_of_it(world, monkeypatch):
    async def go():
        one = await world.open()
        world.runner.note_claim(one.session_id)
        await world.generate(one, 2)
        two = await open_pair(world, import_other())
        world.events.clear()
        await world.generate(two, 3, tab="tab-2")
        # Page one did nothing, and is told all the same.
        await until(lambda: any(event["session_id"] == one.session_id and event["jobs"]["others"] == 3
                                for _alias, event in world.events))
        return [world.runner.status(session)["jobs"]["others"] for session in (one, two)]

    # The running job is of neither count: it is a run.
    assert asyncio.run(go()) == [3, 1]


def test_a_pages_own_job_is_never_counted_as_someone_elses(world, monkeypatch):
    async def go():
        session = await world.open()
        seen, real = [], world.store.mark_sent

        def mark(job_id):  # it has its run already, and still waits in the list
            jobs = world.runner.status(session)["jobs"]
            seen.append((jobs["waiting"], jobs["others"], jobs["total"]))
            return real(job_id)
        monkeypatch.setattr(world.store, "mark_sent", mark)
        await world.generate(session, 2)
        return seen

    assert asyncio.run(go()) == [(1, 0, 2)]


def test_a_job_whose_end_is_still_being_saved_is_not_said_to_run(world, monkeypatch):
    async def go():
        session = await world.open()
        await world.generate(session, 1)
        seen, real = [world.runner.status(session)["jobs"]["running"]], world.store.end

        def end(job_id):
            seen.append(world.runner.status(session)["jobs"]["running"])
            return real(job_id)
        monkeypatch.setattr(world.store, "end", end)
        await world.run_all()
        return seen

    assert asyncio.run(go()) == [{"project": PROJECT, "workflow": "i2va"}, None]


def test_a_timeline_refused_at_once_is_shown_on_its_page(world, monkeypatch):
    monkeypatch.setattr(world.pins, "keep_for_job",
                        lambda number, key, project, stamp, name, done: done(None, "An edit was refused."))

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        return session

    session = asyncio.run(go())
    assert [(run.state, run.note) for run in session.runs] == [(FAILED, "An edit was refused.")] * 2


def test_an_open_during_a_send_takes_the_run_and_the_jobs(world):
    async def go():
        old = await world.open()
        world.runner.note_claim(old.session_id)
        gate, reached = asyncio.Event(), asyncio.Event()

        async def hold(_graph):
            reached.set()
            await gate.wait()

        world.comfy.on_submit = hold
        await world.runner.generate(old, tab_session_id="tab-1", count=2)
        await reached.wait()
        world.owners.pop(old.session_id)  # Exit while it is being sent
        new = await open_pair(world, import_other())
        during = work_of(world, new)
        gate.set()
        await line_idle(world.line)
        runs = await world.run_all()
        return new, during, runs

    new, during, runs = asyncio.run(go())
    assert during == (1, 1) and new.runs == runs and [run.state for run in runs] == [LANDED, LANDED]
    assert len(world.comfy.bodies) == 2


def test_an_evicted_sessions_jobs_go_on_and_the_next_open_gets_them(world, monkeypatch):
    monkeypatch.setattr(sdk_runner, "MAX_SESSIONS", 1)

    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        await world.generate(session, 2)
        world.owners.pop(session.session_id)
        # Waiting jobs do not keep a session whose tab is gone; another project opens.
        async def resolve(project):
            return f"C:/projects/{project}", [project]
        world.runner._resolve_project = resolve
        other = await world.runner.open_session(world.template_id, "Other")
        assert list(world.runner._sessions) == [other["session_id"]]
        assert world.line.owners == {} and jobs_of(world) == [("waiting", 1), ("waiting", 2)]
        await world.line.resume()
        await line_idle(world.line)
        assert len(world.line.own_runs()) == 1
        again = await world.open()
        return work_of(world, again), world.line.own_runs()

    assert asyncio.run(go()) == ((1, 1), [])


def test_two_open_workflows_of_one_project_keep_their_own_jobs(world):
    async def go():
        one = await world.open()
        world.runner.note_claim(one.session_id)
        await world.generate(one, 2)
        two = await open_pair(world, import_other())
        await world.generate(two, 2, tab="tab-2")
        before = work_of(world, one), work_of(world, two)
        await world.runner.cancel(two)
        return before, work_of(world, one), work_of(world, two)

    assert asyncio.run(go()) == (((1, 1), (0, 2)), (1, 1), (0, 0))


def test_jobs_left_by_a_dropped_session_do_not_go_to_another_projects_page(world):
    async def go():
        session = await world.open()
        await world.line.ensure_open()
        await world.line.pause()
        await world.generate(session, 1)
        world.owners.pop(session.session_id)
        world.now[0] += sdk_runner.SESSION_IDLE_SEC + 1
        await world.runner.housekeeping()
        assert world.runner._sessions == {} and world.line.owners == {}

        async def resolve(project):
            return f"C:/projects/{project}", [project]
        world.runner._resolve_project = resolve
        result = await world.runner.open_session(world.template_id, "Other")
        other = world.runner._sessions[result["session_id"]]
        status = world.runner.status(other)["jobs"]
        return status["waiting"], status["total"]

    assert asyncio.run(go()) == (0, 1)


# -- what a job sends ------------------------------------------------------------------------------------

def test_a_job_sends_the_workflow_of_its_click_after_the_workflow_was_replaced(world):
    async def go():
        session = await world.open()
        await world.generate(session, 2, editor_values=editor_values(), editor_values_seq=1)
        changed = template_prompt()
        # A seed no click can draw: the binding's range ends at 100.
        changed["5"]["inputs"]["seed"], changed["9"] = 777, {"class_type": "Extra", "inputs": {}}
        sdk_templates.replace_template(world.template_id, json.dumps(changed).encode(), validate=lambda p: {"ok": True})
        await world.run_all()

    asyncio.run(go())
    one, two = [json.loads(json.dumps(graph)) for graph in world.comfy.submitted]
    assert "9" not in two and two["5"]["inputs"]["seed"] != 777
    for graph in (one, two):
        graph["1"]["_meta"].pop("sonder_run")
        graph["5"]["inputs"].pop("seed")
    assert one == two and one["1"]["inputs"]["scene_id"] == "scene-a"


# -- the routes ------------------------------------------------------------------------------------------------

def test_the_server_opens_the_list_when_it_starts_and_lets_go_when_it_stops(world, monkeypatch):
    from aiohttp import web
    from server import sdk_routes

    closing = []
    monkeypatch.setattr(sdk_routes, "get_runner", lambda *a, **kw: world.runner)
    monkeypatch.setattr(sdk_routes.atexit, "register", closing.append)
    monkeypatch.setattr(sdk_routes.sdk_install, "refresh_shortcut", lambda *a: None)

    async def go():
        app = web.Application()
        sdk_routes.register_sdk_routes(web.RouteTableDef(), resolve_project=world.resolve, app=app,
                                       remember_event_loop=lambda: None, projects_dir=lambda: "")
        app.freeze()
        await app.startup()
        await world.line._starting
        opened = world.store.status()["ok"]
        await app.cleanup()
        return opened, world.store.status()["ok"]

    assert asyncio.run(go()) == (True, False) and closing == [world.store.close]

def _app(world, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from server import sdk_routes

    monkeypatch.setattr(sdk_routes, "get_runner", lambda *a, **kw: world.runner)
    routes = web.RouteTableDef()
    sdk_routes.register_sdk_routes(routes, resolve_project=world.resolve, remember_event_loop=lambda: None,
                                   projects_dir=lambda: "")
    app = web.Application()
    app.add_routes(routes)
    return TestClient(TestServer(app))


def test_the_job_routes_read_pause_move_remove_and_run_again(world, monkeypatch):
    base = "/sonder-editor/sdk/jobs"

    async def go():
        session = await world.open()
        async with _app(world, monkeypatch) as http:
            async def post(path, body=None, expect=200):
                response = await http.post(f"{base}/{path}", json=body or {})
                assert response.status == expect, (path, await response.text())
                return await response.json()

            async def read(query=""):
                response = await http.get(base + query)
                assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
                return await response.json()

            # The list is opened by whoever asks first.
            assert (await read("?summary=1"))["counts"] == {"waiting": 0, "running": 0, "failed": 0, "restarted": 0}
            ids = (await world.generate(session, 3))["job_ids"]
            await post("pause")
            listing = await read()
            assert [row["id"] for row in listing["jobs"]] == ids and listing["paused"]["by"] == "user"
            assert listing["running"] == {"project": PROJECT, "workflow": "i2va"}
            text = json.dumps(listing)
            assert session.secret not in text and session.session_id not in text and "class_type" not in text
            assert "jobs" not in await read("?summary=1")
            await post(f"{ids[2]}/move", {"before": ids[1]})
            assert [row["index"] for row in (await read())["jobs"]] == [1, 3, 2]
            running = await post("remove", {"ids": [ids[0]]}, 409)
            assert running["code"] == "job_running"
            assert (await post(f"{ids[0]}/move", {"before": None}, 409))["code"] == "job_running"
            assert (await post("remove", {"ids": [ids[2]]}))["removed"] == [ids[2]]
            assert (await post(f"{ids[2]}/move", {"before": None}, 409))["code"] == "jobs_gone"
            for bad in ({}, {"ids": "x"}, {"ids": [1]}):
                assert (await post("cancel", bad, 400))["code"] == "invalid_ids"
            await post("nonsense", {}, 404)
            world.finish(session.runs[0], "error", note="broke", detail="ValueError: size")
            await line_idle(world.line)
            assert [row["reason"] for row in (await read())["jobs"] if row["state"] == "failed"] == [
                {"code": "failed", "text": "broke", "detail": "ValueError: size"}]
            renamed = (await post("retry", {"ids": [ids[0]]}))["renamed"]
            assert list(renamed) == [ids[0]] and renamed[ids[0]] != ids[0]
            assert [(row["index"], row["reason"]) for row in (await read())["jobs"]] == [(2, None), (1, None)]
            await post("resume")
            await line_idle(world.line)
            assert (await read())["counts"] == {"waiting": 1, "running": 1, "failed": 0, "restarted": 0}
            await post("cancel", {"ids": [ids[1], renamed[ids[0]]]})
            foreign = await http.get(base, headers={"Origin": "http://elsewhere.example"})
            return foreign.status, (await foreign.json())["code"]

    assert asyncio.run(go()) == (403, "cross_origin_blocked")


def test_a_row_names_its_scene_only_as_the_page_saw_it(world):
    """The name is a label of the click: for another scene than the one that runs it would
    be a wrong one, and nothing else of the page's words is kept."""
    async def go():
        session = await world.open()
        await world.line.pause()
        for number, scene in enumerate([{"id": "scene-a", "name": "  Intro "}, {"id": "scene-b", "name": "Other"}, None,
                                        "scene-a", {"id": "scene-a", "name": 7}, {"id": "scene-a", "name": "x" * 500}]):
            await world.generate(session, 1, editor_values=editor_values(), editor_values_seq=number + 1, scene=scene)
        return [row["scene_name"] for row in world.line.listing()["jobs"]]

    assert asyncio.run(go()) == ["Intro", "", "", "", "", "x" * 200]


def test_the_generate_route_hands_the_scene_on(world, monkeypatch):
    async def go():
        session = await world.open()
        async with _app(world, monkeypatch) as http:
            response = await http.post(
                f"/sonder-editor/sdk/session/{session.session_id}/generate",
                headers={"X-Sonder-SDK-Session": session.secret, "X-Sonder-Tab-Session": "tab-1"},
                json={"count": 1, "editor_values": editor_values(), "editor_values_seq": 1,
                      "scene": {"id": "scene-a", "name": "Intro"}})
            assert response.status == 202, await response.text()
            await line_idle(world.line)
        return world.line.listing()["jobs"]

    [row] = asyncio.run(go())
    assert row["scene_name"] == "Intro"


def test_a_running_row_says_what_it_renders_and_that_it_is_being_canceled(world, monkeypatch):
    asked = []
    told = {"windows": [{"editor": "9", "generation_start": 4}], "jobs": []}
    monkeypatch.setattr(job_line.run_feedback, "receipt_of", lambda prompt_id: asked.append(prompt_id) or told)

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        run = session.runs[0]
        before = world.line.listing()["jobs"]
        run.cancel_requested = True
        return run, before, world.line.listing()["jobs"]

    run, before, after = asyncio.run(go())
    assert [row["receipt"] for row in before] == [told, None] and asked == [run.prompt_id, run.prompt_id]
    assert [row["canceling"] for row in before] == [False, False]
    assert [row["canceling"] for row in after] == [True, False]


def test_cancel_leaves_a_job_that_failed_meanwhile(world):
    """The user asked to cancel what they saw running: it has ended, and its row holds the
    only copy of its work."""
    async def go():
        session = await world.open()
        ids = (await world.generate(session, 3))["job_ids"]
        world.finish(session.runs[0], "error", note="broke")
        await line_idle(world.line)
        result = await world.line.cancel(ids)
        world.finish(session.runs[-1], "interrupted")
        await line_idle(world.line)
        return ids, result

    ids, result = asyncio.run(go())
    assert jobs_of(world) == [("failed", 1)]
    assert result["removed"] == [ids[2]] and result["canceling"] == [ids[1]]


def test_failures_of_one_moment_run_again_in_their_order(world):
    async def go():
        session = await world.open()
        await world.generate(session, 3)
        await world.run_all("error")
        return [row["index"] for row in world.line.listing()["jobs"]]

    assert asyncio.run(go()) == [3, 2, 1]  # the panel's Run All Again goes from the last row up


def test_the_latest_failure_is_first_and_every_page_hears_how_many_there_are(world):
    async def go():
        session = await world.open()
        revisions = [world.runner.status(session)["jobs"]["revision"]]
        await world.generate(session, 3)
        for _ in range(2):
            world.now[0] += 60
            world.finish(world.line._current.run, "error", note="broke")
            await line_idle(world.line)
            revisions.append(world.runner.status(session)["jobs"]["revision"])
        return world.line.listing(), world.runner.status(session)["jobs"], revisions

    listing, jobs, revisions = asyncio.run(go())
    assert [(row["state"], row["index"], row["ended"]) for row in listing["jobs"]] == [
        ("sent", 3, None), ("failed", 2, 1120.0), ("failed", 1, 1060.0)]
    assert jobs["failed"] == 2 and jobs["revision"] == listing["revision"]
    assert revisions == sorted(set(revisions))  # each change of the list is a new one


def test_a_list_that_cannot_be_used_says_why_and_takes_no_changes(world, monkeypatch):
    monkeypatch.setattr(world.store, "open", lambda wait=0.0: None)

    async def go():
        async with _app(world, monkeypatch) as http:
            read = await (await http.get("/sonder-editor/sdk/jobs")).json()
            resume = await http.post("/sonder-editor/sdk/jobs/resume", json={})
            return read, resume.status, await resume.json()

    read, status, body = asyncio.run(go())
    assert read["ok"] is False and read["text"] and read["jobs"] == [] and read["counts"]["waiting"] == 0
    assert status == 503 and body["code"] == "jobs_unavailable"
