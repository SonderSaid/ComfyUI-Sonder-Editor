"""SDK sessions, Generate ×N, outcome authority and Cancel (server/sdk_runner.py)."""

import asyncio
import json
import os
import sys
import threading
import types

import pytest

from server import run_control, sdk_runner, sdk_runs, sdk_templates, session_registry
from server.sdk_runner import (
    CANCELED, ENDED, FAILED, FINISHING, LANDED, QUEUED, RUNNING, SdkError, SdkRunner,
)
from job_fakes import FakeComfy, FakePins, line_idle

PROJECT = "Testground"
ALIASES = ["canon-id", "Testground"]


@pytest.fixture(autouse=True)
def user_dir(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "folder_paths", types.SimpleNamespace(get_user_directory=lambda: str(tmp_path)))
    sdk_runs.reset_for_tests()
    yield tmp_path
    sdk_runs.reset_for_tests()


def template_prompt():
    return {
        "1": {"class_type": "SonderEditor", "inputs": {"project": "Other", "project_name": "x", "fps": 24.0,
                                                        "width": 64, "height": 64, "scene_id": "old-scene"}},
        "2": {"class_type": "SonderSaveVideo", "inputs": {"project": ["1", 0], "mark_queue_complete": False}},
        "5": {"class_type": "KSampler", "inputs": {"seed": 10}},
    }


def seed_binding(**changes):
    binding = {"binding_id": "abcd1234", "label": "Seed", "kind": "SEED", "status": "ok", "error": None,
               "targets": [{"path": "5", "input": "seed", "class_type": "KSampler", "status": "ok"}],
               "value": 10, "min": 0, "max": 100, "step": 1}
    binding.update(changes)
    return binding


def stored_seed(value=None, **entry):
    """A sidecar entry saved for the seed binding's current target."""
    if value is not None:
        entry["value"] = value
    return {**entry, "sig": {"class_type": "KSampler", "input": "seed", "kind": "SEED"}}


# ComfyUI's own words for a wrong setting (`execution.validate_prompt`).
NODE_ERRORS = {"5": {"errors": [{"type": "value_bigger_than_max", "message": "Value 99 bigger than max of 50",
                                 "details": "seed", "extra_info": {"input_name": "seed", "input_config": ["INT", {"max": 50}],
                                                                   "received_value": 99}}],
                     "dependent_outputs": ["2"], "class_type": "KSampler"}}


class FakeQueue:
    def __init__(self):
        self.running, self.queued, self.history, self.interrupted = [], [], set(), []

    def get_current_queue_volatile(self):
        return list(self.running), list(self.queued)

    def get_history(self, prompt_id=None, map_function=None):
        assert map_function is not None  # never deep-copy history entries
        return {prompt_id: True} if prompt_id in self.history else {}

    def delete_queue_item(self, matches):
        kept = [item for item in self.queued if not matches(item)]
        found, self.queued = len(kept) < len(self.queued), kept
        return found

    def interrupt_if_running(self, prompt_id):
        self.interrupted.append(prompt_id)
        return any(item[1] == prompt_id for item in self.running)


class World:
    def __init__(self):
        self.comfy = FakeComfy()
        self.pins = FakePins()
        self.settings_errors = {}
        self.queue = FakeQueue()
        self.events = []
        self.owners = {}
        self.now = [1000.0]
        self.bindings = [seed_binding()]
        self.relay = {"status": "ok", "key": "9", "error": None}
        self.runner = SdkRunner(
            resolve_project=self.resolve,
            locate_project=self.locate,
            queue_provider=lambda: self.queue,
            emit=lambda alias, event: self.events.append((alias, event)),
            get_owner=self.get_owner,
            sdk_ready=lambda: True,
            describe=self.describe,
            clock=lambda: self.now[0],
            # Every node of the test workflows counts as installed unless a test
            # names some in ``missing_classes``.
            node_lookup=lambda name: None if name in self.missing_classes else object(),
            jobs_folder=lambda: os.path.join(sys.modules["folder_paths"].get_user_directory(), "jobs"),
            job_pins=self.pins,
            job_submit=self.comfy.post,
            job_capability=lambda: {"ok": True, "reason": ""},
            gate_in_place=lambda queue: True,
            settings_errors=self.check_settings,
        )
        self.line, self.store = self.runner.line, self.runner.line.store
        self.missing_classes = set()
        validation = {"ok": True, "errors": [], "blocking": [], "warnings": []}
        self.template_id = sdk_templates.import_template(
            json.dumps(template_prompt()).encode(), source_name="i2va.json",
            validate=lambda prompt: validation,
        )["template_id"]

    def describe(self, prompt, **_local):
        """Fake bindings whose values read the prompt, as the real describe does."""
        bindings = []
        for binding in self.bindings:
            binding = json.loads(json.dumps(binding))
            target = (binding.get("targets") or [None])[0]
            if binding["status"] == "ok" and target and target["path"] in prompt:
                binding["value"] = prompt[target["path"]]["inputs"].get(target["input"], binding.get("value"))
            bindings.append(binding)
        return {"relay": dict(self.relay), "bindings": bindings, "notes": []}

    async def resolve(self, project):
        return (f"C:/projects/{project}", list(ALIASES)) if project == PROJECT else ("", [])

    async def locate(self, project):
        return (await self.runner._resolve_project(project))[0]  # what a test put there

    async def check_settings(self, prompt, editor_key):
        return self.settings_errors

    async def generate(self, session, count=1, tab="tab-1", **kwargs):
        """Generate, and wait until its first job is sent or waits for another."""
        result = await self.runner.generate(session, tab_session_id=tab, count=count, **kwargs)
        await line_idle(self.line)
        return result

    def finish(self, run, outcome="success", **payload):
        self.runner.apply_run_finished({"run_token": run.token, "prompt_id": run.prompt_id, "outcome": outcome,
                                        "leased_job_ids": [], "returned_job_ids": [], **payload})

    async def run_all(self, outcome="success"):
        """Let every job run to its end, one after the other: their runs."""
        runs = []
        await line_idle(self.line)
        while self.line._current is not None:
            runs.append(self.line._current.run)
            self.finish(runs[-1], outcome)
            await line_idle(self.line)
        return runs

    async def get_owner(self, project, host_id=""):
        owner = self.owners.get(host_id)
        if owner is None:
            return None
        public = {name: value for name, value in owner.items() if name != "session_id"}
        return {**public, "session_tag": session_registry.session_tag(owner.get("session_id"))}

    async def open(self):
        result = await self.runner.open_session(self.template_id, PROJECT)
        session = self.runner.session_for(result["session_id"], result["secret"])
        self.owners[session.session_id] = {"session_id": "tab-1", "status": "active"}
        return session


@pytest.fixture
def world(monkeypatch):
    world = World()
    monkeypatch.setattr(run_control, "_prompt_queue", lambda: world.queue)
    yield world
    world.runner.close()


def editor_values():
    return {"scene_id": "scene-a", "selection_start": 40, "selection_end": 79, "pre_context_frames": 17,
            "render_queue_active": True}


# ── Generate ─────────────────────────────────────────────────────────────────

def test_generate_n_makes_n_jobs_with_tokens_values_and_advancing_seeds(world):
    sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"].update(
        {"abcd1234": stored_seed(seed_mode="increment")}))

    async def go():
        session = await world.open()
        result = await world.generate(session, 3, editor_values=editor_values(), editor_values_seq=1,
                                      render_cache_max_bytes=-1)
        # Only the first is in ComfyUI; every seed is taken, and the next one saved.
        first = (len(world.comfy.submitted), [run.state for run in session.runs],
                 world.runner.status(session)["jobs"]["waiting"],
                 sdk_templates.read_control_values(world.template_id)["bindings"]["abcd1234"]["value"])
        registered = []
        while world.line._current is not None:
            run = world.line._current.run
            registered.append(sdk_runs.token_state(run.token)["project_ids"])
            world.finish(run)
            await line_idle(world.line)
        return session, result, first, registered

    session, result, first, registered = asyncio.run(go())
    assert first == (1, [QUEUED], 2, 13)
    assert len(result["job_ids"]) == 3 and result["run_ids"] == [] and result["error"] is None
    assert result["seeds_used"] == [{"abcd1234": "10"}, {"abcd1234": "11"}, {"abcd1234": "12"}]
    assert registered == [sorted(ALIASES)] * 3
    tokens = set()
    assert len(world.comfy.submitted) == 3
    for graph, seed in zip(world.comfy.submitted, (10, 11, 12)):
        editor = graph["1"]["inputs"]
        assert editor["project"] == PROJECT and editor["render_cache_max_bytes"] == -1
        assert editor["scene_id"] == "scene-a" and editor["selection_start"] == 40
        assert graph["5"]["inputs"]["seed"] == seed
        tokens.add(graph["1"]["_meta"]["sonder_run"])
    assert len(tokens) == 3
    assert len({body["prompt_id"] for body in world.comfy.bodies}) == 3
    assert all("partial_execution_targets" not in body and body["client_id"] for body in world.comfy.bodies)
    stored = sdk_templates.read_control_values(world.template_id)["bindings"]["abcd1234"]
    assert stored["value"] == 13 and stored["sig"] == stored_seed()["sig"]
    assert sdk_templates.read_editor_state(PROJECT)["pre_context_frames"] == 17
    assert [(run.state, run.index, run.count) for run in session.runs] == [(LANDED, n, 3) for n in (1, 2, 3)]
    assert world.store.view()["jobs"] == {}
    assert {alias for alias, _ in world.events} == set(ALIASES)


def test_generate_notes_each_takes_modes_from_its_one_projected_view(world, monkeypatch):
    """Phase 3: the receipt's Modes come from the view Generate built, once per
    Generate, and are noted under each take's token before its prompt binds."""
    views, notes = [], []
    monkeypatch.setattr(sdk_runner.run_feedback, "view_modes", lambda view: views.append(view) or [{"id": "task"}])
    monkeypatch.setattr(sdk_runner.run_feedback, "note_modes",
                        lambda rows, prompt_id="", key="": notes.append((rows, prompt_id, key)))

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        await world.run_all()

    asyncio.run(go())
    tokens = [graph["1"]["_meta"]["sonder_run"] for graph in world.comfy.submitted]
    assert len(views) == 1 and isinstance(views[0], dict)
    assert notes == [([{"id": "task"}], "", token) for token in tokens]


def test_seeds_default_to_randomize_and_fixed_never_changes(world, monkeypatch):
    modes = []
    real = sdk_runner.control_descriptors.next_seed_value
    monkeypatch.setattr(sdk_runner.control_descriptors, "next_seed_value",
                        lambda mode, value, **kw: modes.append(mode) or real(mode, value, **kw))

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"]["abcd1234"].update(seed_mode="fixed"))
        await world.generate(session, 2)
        await world.run_all()

    asyncio.run(go())
    assert modes == ["randomize", "randomize"]
    fixed_seeds = [graph["5"]["inputs"]["seed"] for graph in world.comfy.submitted[2:]]
    assert fixed_seeds[0] == fixed_seeds[1]


def test_generate_refuses_a_relay_that_cannot_be_read(world):
    world.relay = {"status": "error", "key": "9", "error": "The workflow has more than one Sonder Control Relay. Keep one."}

    async def go():
        session = await world.open()
        with pytest.raises(SdkError) as exc:
            await world.runner.generate(session, tab_session_id="tab-1")
        return exc.value

    error = asyncio.run(go())
    assert error.code == "generate_refused" and "more than one" in error.details["problems"][0]
    assert world.comfy.submitted == []


@pytest.mark.parametrize("status", ["missing", "duplicate", "linked", "no_widget", "unsupported", "denied"])
def test_a_binding_that_is_off_skips_its_override_and_never_blocks_generate(world, status):
    # A settled problem never blocks a run: the workflow's own value runs, as
    # a native Run would, and the seed is neither applied nor advanced.
    world.bindings = [seed_binding(status=status, kind=None)]
    sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"].update(
        {"abcd1234": stored_seed(3, seed_mode="increment")}))

    async def go():
        session = await world.open()
        result = await world.generate(session, 2)
        await world.run_all()
        return result

    result = asyncio.run(go())
    assert len(result["job_ids"]) == 2 and result["seeds_used"] == [{}, {}]
    assert [g["5"]["inputs"]["seed"] for g in world.comfy.submitted] == [10, 10]
    assert sdk_templates.read_control_values(world.template_id)["bindings"]["abcd1234"]["value"] == 3


def test_a_job_comfyui_refuses_fails_and_the_next_one_runs(world):
    world.comfy.answers = {1: (400, {"error": {"type": "prompt_outputs_failed_validation"}, "node_errors": NODE_ERRORS})}

    async def go():
        session = await world.open()
        await world.generate(session, 3)
        return session, list(session.runs), world.store.view()

    session, runs, doc = asyncio.run(go())
    refused, running = runs
    assert refused.state == FAILED and refused.note == "ComfyUI didn't accept this job."
    assert refused.detail == "“KSampler · seed”: 99 is above its maximum, 50."
    assert (running.state, running.index) == (QUEUED, 2)
    assert list(sdk_runs._TOKENS) == [running.token]  # only the accepted run's token remains
    states = sorted(job["state"] for job in doc["jobs"].values())
    assert states == ["failed", "sent", "waiting"]


def test_a_wrong_setting_refuses_the_generate_naming_its_control(world):
    """ComfyUI's own check at the click: no seed moves and no job is made."""
    world.settings_errors = NODE_ERRORS

    async def go():
        session = await world.open()
        before = sdk_templates.read_control_values(world.template_id)
        with pytest.raises(SdkError) as raised:
            await world.generate(session, 2)
        return raised.value, before == sdk_templates.read_control_values(world.template_id)

    error, unchanged = asyncio.run(go())
    assert error.code == "submit_invalid" and error.status == 409 and unchanged
    assert error.details["problems"] == ["“Seed”: 99 is above its maximum, 50."]
    assert "node_errors" not in error.payload()
    assert world.comfy.submitted == [] and world.store.view()["jobs"] == {}


def test_a_refusal_the_formatter_cannot_word_stays_the_plain_refusal(world, monkeypatch):
    from server import validation_refusal

    def boom(*args, **kwargs):
        raise RuntimeError("bad shape")

    monkeypatch.setattr(validation_refusal, "describe_node_errors", boom)
    world.settings_errors = NODE_ERRORS

    async def go():
        session = await world.open()
        with pytest.raises(SdkError) as raised:
            await world.generate(session)
        return raised.value

    error = asyncio.run(go())
    assert str(error) == "ComfyUI can't run these settings." and error.details["problems"] == []


# ── Outcome authority ────────────────────────────────────────────────────────

def test_run_finished_inside_submit_is_not_lost(world):
    # ComfyUI can fail a prompt before its answer gets back.
    real = world.comfy.arrive

    def finish_early(body):
        real(body)
        world.runner.apply_run_finished({
            "run_token": body["prompt"]["1"]["_meta"]["sonder_run"], "prompt_id": "",
            "outcome": "error", "note": "The run failed in KSampler before this job completed.",
            "leased_job_ids": [], "returned_job_ids": [],
        })

    world.comfy.arrive = finish_early

    async def go():
        session = await world.open()
        await world.generate(session)
        return session

    session = asyncio.run(go())
    run = session.runs[0]
    assert run.state == FAILED and "KSampler" in run.note and len(session.runs) == 1
    [job] = world.store.view()["jobs"].values()
    assert job["state"] == "failed" and "KSampler" in job["reason"]["text"]
    assert sdk_runs._TOKENS == {}


def test_the_listener_hands_off_from_the_worker_thread(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        payload = {"run_token": run.token, "prompt_id": run.prompt_id, "outcome": "success",
                   "leased_job_ids": ["job-1"], "returned_job_ids": []}
        worker = threading.Thread(target=sdk_runs.notify_run_finished, args=(payload,))
        worker.start()
        worker.join()
        assert run.state == QUEUED  # nothing touched off the loop
        for _ in range(5):
            await asyncio.sleep(0)
        return run

    run = asyncio.run(go())
    assert run.state == LANDED and run.job_id == "job-1"


def test_a_consumed_job_is_reported_from_the_claim_not_the_settled_lease(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        world.runner.apply_run_finished({"run_token": run.token, "prompt_id": run.prompt_id, "outcome": "success",
                                         "leased_job_ids": [], "claimed_job_id": "job-7", "returned_job_ids": []})
        return run

    run = asyncio.run(go())
    assert run.state == LANDED and run.job_id == "job-7"


def test_presence_tracks_queue_running_and_finishing(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        [first] = session.runs
        world.queue.running = [(1, "a canvas run", {}, {}, [])]
        world.queue.queued = [(2, "another", {}, {}, []), (3, first.prompt_id, {}, {}, [])]
        await world.runner.presence_tick()
        assert (first.state, first.position) == (QUEUED, 2)
        world.queue.running, world.queue.queued = [(1, first.prompt_id, {}, {}, [])], []
        await world.runner.presence_tick()
        assert (first.state, first.position) == (RUNNING, None)

        # First leaves the queue for history and its release record is open:
        # finishing, even after ComfyUI's history is wiped.
        world.queue.running = []
        sdk_runs.open_release("k1", first.prompt_id)
        world.now[0] += 30
        await world.runner.presence_tick()
        assert first.state == FINISHING
        world.runner.apply_run_finished({"run_token": first.token, "prompt_id": first.prompt_id,
                                         "outcome": "success", "leased_job_ids": [], "returned_job_ids": []})
        assert first.state == LANDED

    asyncio.run(go())


def test_absent_and_never_taken_means_canceled_after_the_grace(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        await world.runner.presence_tick()
        assert run.state == QUEUED  # just absent: grace period
        world.now[0] += sdk_runner.ABSENT_GRACE_SEC + 1
        await world.runner.presence_tick()
        assert run.state == CANCELED and sdk_runs.token_state(run.token) is None
        # A late run_finished still wins over the inference.
        world.runner.apply_run_finished({"run_token": run.token, "prompt_id": run.prompt_id,
                                         "outcome": "success", "leased_job_ids": [], "returned_job_ids": []})
        assert run.state == LANDED

    asyncio.run(go())


def test_cancel_all_removes_the_waiting_jobs_and_an_interrupt_reads_as_canceled(world):
    async def go():
        session = await world.open()
        await world.generate(session, 2)
        [run] = session.runs
        world.queue.running = [(1, run.prompt_id, {}, {}, [])]
        result = await world.runner.cancel(session)
        assert result["canceling"] == [run.run_id] and len(result["removed"]) == 1 and result["saved"] is True
        assert run.prompt_id in world.queue.interrupted and run.cancel_requested
        assert session.runs[0].public()["canceling"] is True
        world.finish(run, "interrupted", leased_job_ids=["job-9"], returned_job_ids=["job-9"],
                     note="The run was interrupted.")
        assert run.state == CANCELED and run.job_id == "job-9"
        await line_idle(world.line)
        assert world.store.view()["jobs"] == {} and len(world.comfy.submitted) == 1

    asyncio.run(go())


def test_a_queued_job_taken_out_of_the_queue_ends_at_once(world):
    async def go():
        session = await world.open()
        await world.generate(session, 1)
        [run] = session.runs
        world.queue.queued = [(1, run.prompt_id, {}, {}, [])]
        await world.runner.cancel_run(session, run.run_id)
        return run

    run = asyncio.run(go())
    assert (run.state, run.note) == (CANCELED, "Canceled before it started.") and world.queue.interrupted == []


def test_seeds_that_cannot_be_saved_refuse_the_generate(world, monkeypatch):
    """A seed that is used again later would be a repeat nobody sees."""
    def locked(*args, **kwargs):
        raise PermissionError("antivirus holds the file")

    async def go():
        session = await world.open()
        monkeypatch.setattr(sdk_templates, "update_control_values", locked)
        with pytest.raises(SdkError) as raised:
            await world.generate(session, 2)
        return raised.value

    assert asyncio.run(go()).code == "seeds_not_saved"
    assert world.store.view()["jobs"] == {} and world.comfy.submitted == []


def test_cancel_all_while_a_job_is_being_sent_stops_it_and_the_rest(world):
    async def go():
        session = await world.open()

        async def cancel_now(graph):
            if len(world.comfy.submitted) == 1:
                await world.runner.cancel(session)

        world.comfy.on_submit = cancel_now
        await world.generate(session, 4)
        return session

    session = asyncio.run(go())
    # Given up before it reached the queue: ComfyUI never has it.
    assert len(world.comfy.submitted) == 1 and world.comfy.admitted == []
    assert [run.state for run in session.runs] == [CANCELED]
    assert world.store.view()["jobs"] == {} and world.store.view()["order"] == []


def test_run_finished_from_another_prompt_with_the_same_token_is_ignored(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        world.runner.apply_run_finished({"run_token": run.token, "prompt_id": run.prompt_id, "outcome": "success",
                                         "leased_job_ids": [], "returned_job_ids": []})
        world.runner.apply_run_finished({"run_token": run.token, "prompt_id": "a-requeued-copy",
                                         "outcome": "error", "note": "ended", "leased_job_ids": [],
                                         "returned_job_ids": []})
        return run

    assert asyncio.run(go()).state == LANDED


def test_success_that_returned_its_job_is_not_reported_as_a_landed_take(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        world.runner.apply_run_finished({"run_token": run.token, "prompt_id": run.prompt_id, "outcome": "success",
                                         "note": "The run finished without completing this job.",
                                         "leased_job_ids": ["job-1"], "returned_job_ids": ["job-1"]})
        return run

    run = asyncio.run(go())
    assert run.state == ENDED and "without completing" in run.note


def test_a_released_run_whose_run_finished_never_comes_ends_after_a_while(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        sdk_runs.open_release("k9", run.prompt_id)
        sdk_runs.close_release("k9")
        await world.runner.presence_tick()
        assert run.state == FINISHING
        world.now[0] += sdk_runner.CLOSED_WITHOUT_FINISH_SEC + 1
        await world.runner.presence_tick()
        return run

    assert asyncio.run(go()).state == ENDED


def test_generate_starts_from_editor_defaults_not_the_authors_position(world):
    async def go():
        session = await world.open()
        await world.generate(session)  # no editor values, no stored position

    asyncio.run(go())
    editor = world.comfy.submitted[0]["1"]["inputs"]
    assert editor["scene_id"] == "" and editor["selection_start"] == 0


def test_stored_values_are_applied_and_rechecked(world):
    describes = []
    world.bindings.append({"binding_id": "advance1", "label": "Advance", "kind": "BOOLEAN", "status": "ok",
                           "error": None, "value": False,
                           "targets": [{"path": "2", "input": "mark_queue_complete", "class_type": "SonderSaveVideo",
                                        "status": "ok"}]})
    real = world.runner._describe
    world.runner._describe = lambda prompt, **kw: describes.append(json.loads(json.dumps(prompt))) or real(prompt, **kw)
    sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"].update({
        "abcd1234": stored_seed(3, seed_mode="fixed"),
        "advance1": {"value": True, "sig": {"class_type": "SonderSaveVideo", "input": "mark_queue_complete",
                                            "kind": "BOOLEAN"}},
    }))

    async def go():
        session = await world.open()
        await world.generate(session, render_cache_max_bytes=-5)  # out of range: Off

    asyncio.run(go())
    graph = world.comfy.submitted[0]
    assert graph["2"]["inputs"]["mark_queue_complete"] is True
    assert graph["5"]["inputs"]["seed"] == 3
    assert graph["1"]["inputs"]["render_cache_max_bytes"] == 0
    assert len(describes) == 2 and describes[1]["5"]["inputs"]["seed"] == 3


def test_a_value_saved_for_another_target_resets_instead_of_applying(world):
    # A rebind or a re-export can point the same binding id at a different
    # setting with compatible bounds; its old value must not follow it.
    sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"].update({
        "abcd1234": {"value": 3, "seed_mode": "fixed", "sig": {"class_type": "KSampler", "input": "noise_seed",
                                                              "kind": "SEED"}}}))

    async def go():
        session = await world.open()
        view = (await world.runner.controls_view(session))["view"]
        await world.generate(session)
        return view

    view = asyncio.run(go())
    assert view["bindings"][0]["reset"] is True and "Reset" in view["bindings"][0]["reason"]
    assert world.comfy.submitted[0]["5"]["inputs"]["seed"] == 10


def test_an_out_of_range_stored_value_resets_and_is_not_applied(world):
    sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"].update(
        {"abcd1234": stored_seed(500, seed_mode="fixed")}))

    async def go():
        session = await world.open()
        view = (await world.runner.controls_view(session))["view"]
        await world.generate(session)
        return view

    view = asyncio.run(go())
    assert view["bindings"][0]["reset"] is True
    assert world.comfy.submitted[0]["5"]["inputs"]["seed"] == 10


def test_a_promoted_seed_writes_every_consumer_from_one_binding(world):
    prompt = json.loads(json.dumps(sdk_templates.load_template(world.template_id)[0]))
    prompt["7:5"] = {"class_type": "KSampler", "inputs": {"seed": 10}}
    sdk_templates.replace_template(world.template_id, json.dumps(prompt).encode(), validate=lambda p: {"ok": True})
    world.bindings = [seed_binding(targets=[
        {"path": "5", "input": "seed", "class_type": "KSampler", "status": "ok"},
        {"path": "7:5", "input": "seed", "class_type": "KSampler", "status": "ok"}])]
    sdk_templates.update_control_values(world.template_id, lambda d: d["bindings"].update(
        {"abcd1234": stored_seed(20, seed_mode="increment")}))

    async def go():
        session = await world.open()
        result = await world.generate(session, 2)
        await world.run_all()
        return result

    result = asyncio.run(go())
    assert result["seeds_used"] == [{"abcd1234": "20"}, {"abcd1234": "21"}]
    assert [(g["5"]["inputs"]["seed"], g["7:5"]["inputs"]["seed"]) for g in world.comfy.submitted] == [(20, 20), (21, 21)]
    assert sdk_templates.read_control_values(world.template_id)["bindings"]["abcd1234"]["value"] == 22


def test_open_uses_the_folders_own_spelling_and_quotes_the_tab_url(world):
    async def resolve(project):
        return ("C:/projects/My #1 Project", ["canon", "My #1 Project"])

    world.runner._resolve_project = resolve

    async def go():
        return await world.runner.open_session(world.template_id, " my #1 project ")

    result = asyncio.run(go())
    assert result["project"] == "My #1 Project"
    assert result["tab_url"].startswith("/sonder-editor/tab/My%20%231%20Project?mode=sdk&session=")


# ── Sessions ─────────────────────────────────────────────────────────────────

def test_only_the_owner_tab_may_change_a_session(world):
    async def go():
        session = await world.open()
        secret = session.secret
        assert await world.runner.authorized(session.session_id, secret, "tab-1") is session
        with pytest.raises(SdkError) as exc:
            await world.runner.authorized(session.session_id, secret, "tab-2")
        assert exc.value.code == "not_owner"
        with pytest.raises(SdkError) as exc:
            await world.runner.authorized(session.session_id, "wrong", "tab-1")
        assert exc.value.code == "session_ended"
        # Reopening the same workflow and project reattaches.
        again = await world.runner.open_session(world.template_id, PROJECT)
        assert again["session_id"] == session.session_id

    asyncio.run(go())


def test_opening_records_the_launchers_last_workflow_even_on_reattach(world, user_dir, monkeypatch):
    from server import launcher_state

    ticks = iter([100.0, 200.0])
    original = launcher_state.record_open
    monkeypatch.setattr(launcher_state, "record_open",
                        lambda folder, template_id: original(folder, template_id, clock=lambda: next(ticks)))

    async def go():
        await world.open()
        recorded = launcher_state.read_state()["last_workflow"]
        assert recorded["by_project"][PROJECT] == {"template_id": world.template_id, "at": 100.0}
        assert recorded["any"]["template_id"] == world.template_id
        await world.runner.open_session(world.template_id, PROJECT)  # reattach
        assert launcher_state.read_state()["last_workflow"]["by_template"][world.template_id] == 200.0

    asyncio.run(go())


def test_an_open_refused_for_capacity_is_not_recorded(world, monkeypatch):
    from server import launcher_state

    recorded = []
    monkeypatch.setattr(launcher_state, "record_open", lambda *args: recorded.append(args))

    async def refuse():
        raise SdkError("Too many sessions.", "sdk_sessions_busy", 429)

    monkeypatch.setattr(sdk_runner, "MAX_SESSIONS", 0)
    monkeypatch.setattr(world.runner, "_evict_one", refuse)

    async def go():
        with pytest.raises(SdkError):
            await world.runner.open_session(world.template_id, PROJECT)

    asyncio.run(go())
    assert recorded == []


def test_a_failed_launcher_note_never_fails_an_open(world, monkeypatch):
    from server import launcher_state

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(launcher_state, "record_open", broken)

    async def go():
        session = await world.open()
        assert session.project == PROJECT

    asyncio.run(go())


def test_eviction_takes_an_idle_ownerless_session_and_never_a_busy_one(world, monkeypatch):
    monkeypatch.setattr(sdk_runner, "MAX_SESSIONS", 2)

    async def go():
        first = await world.open()
        world.runner._sessions.clear()  # isolate: build two sessions on different templates
        ids = []
        for _ in range(2):
            other = sdk_templates.import_template(json.dumps(template_prompt()).encode(),
                                                  validate=lambda p: {"ok": True, "errors": []})["template_id"]
            result = await world.runner.open_session(other, PROJECT)
            world.owners[result["session_id"]] = {"session_id": "t", "status": "active"}
            ids.append(result["session_id"])
        with pytest.raises(SdkError) as exc:
            await world.runner.open_session(world.template_id, PROJECT)
        assert exc.value.status == 429
        world.owners.pop(ids[0])  # its tab is gone
        result = await world.runner.open_session(world.template_id, PROJECT)
        assert ids[0] not in world.runner._sessions and result["session_id"] in world.runner._sessions

    asyncio.run(go())


def test_housekeeping_keeps_a_backgrounded_tabs_session_and_drops_an_abandoned_one(world):
    async def go():
        session = await world.open()
        world.owners[session.session_id] = {"session_id": "tab-1", "status": "orphaned"}
        world.now[0] += sdk_runner.SESSION_IDLE_SEC + 1
        await world.runner.housekeeping()
        assert session.session_id in world.runner._sessions  # throttled, not gone
        world.owners.pop(session.session_id)
        await world.runner.housekeeping()
        assert session.session_id not in world.runner._sessions

    asyncio.run(go())


def test_a_session_with_a_run_in_flight_is_never_evicted_even_without_a_tab(world, monkeypatch):
    monkeypatch.setattr(sdk_runner, "MAX_SESSIONS", 1)

    async def go():
        session = await world.open()
        await world.generate(session)
        world.owners.pop(session.session_id)  # its tab is gone, its run is not
        other = sdk_templates.import_template(json.dumps(template_prompt()).encode(),
                                              validate=lambda p: {"ok": True, "errors": []})["template_id"]
        with pytest.raises(SdkError) as exc:
            await world.runner.open_session(other, PROJECT)
        return exc.value

    assert asyncio.run(go()).code == "sdk_sessions_busy"


def test_status_events_are_throttled_and_sequenced(world):
    async def go():
        session = await world.open()
        await world.line.ensure_open()  # the Open has it opened, which is told too
        await line_idle(world.line)
        await asyncio.sleep(sdk_runner.STATUS_MIN_INTERVAL_SEC + 0.05)
        world.events.clear()
        before = session.seq
        world.runner._emit(session, force=True)
        world.runner._emit(session)
        world.runner._emit(session)
        immediate = len(world.events)
        await asyncio.sleep(sdk_runner.STATUS_MIN_INTERVAL_SEC + 0.05)
        return immediate, [event["seq"] - before for _, event in world.events]

    immediate, seqs = asyncio.run(go())
    assert immediate == len(ALIASES)  # one snapshot per alias, the rest deferred
    assert seqs == [1, 1, 2, 2]


def test_stale_generate_keeps_newer_position_but_runs_click_snapshot(world):
    async def go():
        session = await world.open()
        sdk_templates.write_editor_state(PROJECT, {"selection_start": 80}, writer={"tab": "tab-1", "seq": 2})
        result = await world.generate(session, editor_values={"selection_start": 40}, editor_values_seq=1)
        assert result["stale"] is True
        assert sdk_templates.read_editor_state(PROJECT)["selection_start"] == 80
        assert world.comfy.submitted[0]["1"]["inputs"]["selection_start"] == 40
    asyncio.run(go())


def test_generate_rechecks_owner_after_template_lock(world):
    async def go():
        session = await world.open()
        async with world.runner.template_lock(session.template_id):
            pending = asyncio.create_task(world.runner.generate(session, tab_session_id="tab-1", editor_values={"selection_start": 40}, editor_values_seq=1))
            await asyncio.sleep(.03)
            world.owners[session.session_id] = {"session_id": "tab-2"}
        with pytest.raises(SdkError) as exc:
            await pending
        assert exc.value.code == "not_owner"
        assert not world.comfy.submitted
        assert not sdk_templates.read_editor_state(PROJECT)
    asyncio.run(go())


def test_run_detail_is_memory_only_and_progress_ignores_late_events(world):
    async def go():
        session = await world.open()
        await world.generate(session)
        run = session.runs[0]
        snapshot = {"run_token": run.token, "prompt_id": run.prompt_id, "node_id": "5", "display_node_id": "5", "count": {"value": 1, "max": 4}}
        before = len(world.events)
        world.runner.apply_progress(snapshot)
        assert run.state == RUNNING and "progress_count" not in run.public()
        world.runner.apply_progress({**snapshot, "count": {"value": 2, "max": 4}})
        # A count alone changes nothing the App's status carries: no new snapshot.
        assert len(world.events) - before <= 1
        world.runner.apply_run_finished({"run_token": run.token, "prompt_id": run.prompt_id, "outcome": "error", "detail": "ValueError: private/path"})
        assert run.detail == "ValueError: private/path"
        assert "private/path" not in json.dumps(world.runner.status(session))
        assert "private/path" not in json.dumps(world.events)
        world.runner.apply_progress(snapshot)
        assert run.state == FAILED
    asyncio.run(go())


def test_cancel_while_generate_waits_saves_position_without_submitting(world):
    async def go():
        session = await world.open()
        async with world.runner.template_lock(session.template_id):
            pending = asyncio.create_task(world.runner.generate(session, tab_session_id="tab-1", editor_values={"selection_start": 40}, editor_values_seq=1))
            await asyncio.sleep(.03)
            await world.runner.cancel(session)
        with pytest.raises(SdkError) as exc:
            await pending
        assert exc.value.code == "canceled_before_submit"
        assert sdk_templates.read_editor_state(PROJECT)["selection_start"] == 40
        assert not world.comfy.submitted
    asyncio.run(go())


@pytest.mark.parametrize("count", [0, 9, -1, True, 1.5, "2", None])
def test_generate_invalid_count(world, count):
    async def go():
        session = await world.open()
        with pytest.raises(SdkError) as exc:
            await world.runner.generate(session, tab_session_id="tab-1", count=count)
        assert exc.value.code == "invalid_count" and not world.comfy.submitted
    asyncio.run(go())


def test_capacity_across_generate_requests(world, monkeypatch):
    monkeypatch.setattr("server.job_store.MAX_WAITING", 16)

    async def go():
        session = await world.open()
        world.pins.hold = True
        for _ in range(2):
            await world.runner.generate(session, tab_session_id="tab-1", count=8)
        before = sdk_templates.read_control_values(world.template_id)
        with pytest.raises(SdkError) as exc:
            await world.runner.generate(session, tab_session_id="tab-1")
        assert exc.value.code == "jobs_full" and exc.value.status == 429
        assert before == sdk_templates.read_control_values(world.template_id)
        assert world.runner.status(session)["jobs"]["waiting"] == 16
        await world.line.remove([world.store.view()["order"][0]])
        await world.runner.generate(session, tab_session_id="tab-1")
        assert world.runner.status(session)["jobs"]["waiting"] == 16
    asyncio.run(go())


@pytest.mark.parametrize("meta", [None, "bad", {"title": "   "}, {"title": 42}])
def test_progress_metadata_cannot_prevent_generate(world, meta):
    graph = template_prompt()
    graph["5"]["_meta"] = meta
    sdk_templates.replace_template(world.template_id, json.dumps(graph).encode(), validate=lambda p: {"ok": True})
    async def go():
        session = await world.open()
        assert (await world.generate(session))["job_ids"]
        assert [run.state for run in session.runs] == [QUEUED]
    asyncio.run(go())


def test_generate_stamps_the_apps_controls_delta_for_provenance(world):
    # An app-only seed with the app's own mode, and an authored binding hidden here.
    world.bindings = [seed_binding(origin="local"),
                      {"binding_id": "steps001", "label": "Steps", "kind": "INT", "status": "ok", "error": None,
                       "value": 1, "targets": [{"path": "5", "input": "steps", "class_type": "KSampler",
                                                "status": "ok"}]}]
    sdk_templates.update_control_values(world.template_id, lambda d: (
        d["bindings"].update({"abcd1234": stored_seed(seed_mode="fixed")}),
        d["hidden"].update({"binding:steps001": True})))

    async def go():
        session = await world.open()
        await world.generate(session, 2)
        await world.run_all()

    asyncio.run(go())
    assert len(world.comfy.submitted) == 2
    for graph in world.comfy.submitted:
        delta = graph["1"]["_meta"]["sonder_controls"]
        assert delta["hidden"] == ["steps001"]
        assert delta["seed_modes"] == {"abcd1234": "fixed"}
        assert delta["local"]["abcd1234"]["targets"] == [{"path": "5", "input": "seed", "class_type": "KSampler"}]


# ── Absorbing a sibling session's unfinished takes ───────────────────────────

def import_other(name="Detailing"):
    return sdk_templates.import_template(json.dumps(template_prompt()).encode(), source_name=f"{name}.json", name=name,
                                         validate=lambda p: {"ok": True, "errors": []})["template_id"]


async def left_mid_batch(world, count=2):
    """A claimed session whose tab Exited while its takes still generate: one runs, the
    others wait."""
    session = await world.open()
    world.runner.note_claim(session.session_id)
    await world.generate(session, count)
    world.owners.pop(session.session_id)
    return session


def work_of(world, session):
    """``(unfinished runs, waiting jobs)`` as the session's page is told."""
    status = world.runner.status(session)
    return len(session.unfinished()), status["jobs"]["waiting"]


async def open_pair(world, template_id, tab="tab-2"):
    result = await world.runner.open_session(template_id, PROJECT)
    session = world.runner.session_for(result["session_id"], result["secret"])
    world.owners[session.session_id] = {"session_id": tab, "status": "active"}
    world.runner.note_claim(session.session_id)
    return session


def test_an_open_takes_over_a_departed_sessions_unfinished_takes(world):
    async def go():
        old = await left_mid_batch(world, count=3)
        landed = old.runs[0]
        world.finish(landed)
        await line_idle(world.line)
        moving = old.unfinished()
        world.events.clear()
        new = await open_pair(world, import_other())
        return old, new, landed, moving

    old, new, landed, moving = asyncio.run(go())
    assert old.session_id not in world.runner._sessions
    assert new.runs == moving and all(run.session_id == new.session_id for run in moving)
    assert len(moving) == 1 and work_of(world, new) == (1, 1)
    assert landed not in new.runs  # already announced where it landed
    # Still tracked: by token, by progress watch, and in the new session's status.
    assert all(world.runner._runs_by_token[run.token] is run for run in moving)
    assert all(run.token in sdk_runner.sdk_progress.watching(run.prompt_id) for run in moving)
    snapshot = world.events[-1][1]
    assert snapshot["session_id"] == new.session_id
    assert [run["run_id"] for run in snapshot["runs"]] == [run.run_id for run in moving]
    assert {run["template_name"] for run in snapshot["runs"]} == {"i2va"}
    assert snapshot["jobs"]["waiting"] == 1


@pytest.mark.parametrize("status", ["active", "orphaned"])
def test_a_session_a_tab_still_holds_is_never_absorbed(world, status):
    async def go():
        old = await left_mid_batch(world)
        world.owners[old.session_id] = {"session_id": "tab-1", "status": status}
        new = await open_pair(world, import_other())
        return old, new

    old, new = asyncio.run(go())
    assert old.session_id in world.runner._sessions and work_of(world, old) == (1, 1)
    assert work_of(world, new) == (0, 0) and not new.runs


def test_a_reopened_pair_keeps_its_takes_until_its_page_claims_or_the_grace_passes(world):
    async def go():
        old = await left_mid_batch(world)
        # The Launcher reopens the same pair; its page has not claimed yet.
        assert (await world.runner.open_session(world.template_id, PROJECT))["session_id"] == old.session_id
        other = import_other()
        first = await open_pair(world, other)
        kept = (work_of(world, old), work_of(world, first))
        world.owners.pop(first.session_id)
        world.now[0] += sdk_runner.SWITCH_PAIR_GRACE_SEC + 1
        second = await open_pair(world, other)
        return old, first, second, kept

    old, first, second, kept = asyncio.run(go())
    assert kept == ((1, 1), (0, 0))
    assert first is second and work_of(world, second) == (1, 1)
    assert old.session_id not in world.runner._sessions


def test_a_claim_since_the_reopen_makes_the_takes_absorbable_at_once(world):
    async def go():
        old = await left_mid_batch(world)
        await world.runner.open_session(world.template_id, PROJECT)
        world.runner.note_claim(old.session_id)  # its page loaded, then Exited again
        return old, await open_pair(world, import_other())

    old, new = asyncio.run(go())
    assert work_of(world, new) == (1, 1) and old.session_id not in world.runner._sessions


def test_a_generate_still_being_added_is_never_absorbed(world):
    async def go():
        old = await world.open()
        world.runner.note_claim(old.session_id)
        await world.generate(old)  # one job already: the session has work to absorb
        gate, reached = asyncio.Event(), asyncio.Event()

        async def hold(prompt, editor_key):
            reached.set()
            await gate.wait()
            return {}

        world.runner._settings_errors = hold
        generating = asyncio.create_task(world.runner.generate(old, tab_session_id="tab-1", count=1))
        await reached.wait()
        world.owners.pop(old.session_id)  # Exit while the Generate is still being built
        world.now[0] += sdk_runner.SWITCH_PAIR_GRACE_SEC + 1
        other = import_other()
        new = await open_pair(world, other)
        during = (old.session_id in world.runner._sessions, len(new.runs))
        gate.set()
        await generating
        world.owners.pop(new.session_id)
        again = await open_pair(world, other)
        return old, again, during

    old, again, during = asyncio.run(go())
    assert during == (True, 0)
    assert work_of(world, again) == (1, 1) and all(run.session_id == again.session_id for run in again.runs)
    assert old.session_id not in world.runner._sessions


def test_absorbed_takes_finish_progress_and_cancel_in_their_new_session(world):
    async def go():
        await left_mid_batch(world)
        new = await open_pair(world, import_other())
        [first] = new.unfinished()
        world.queue.running = [(0, first.prompt_id, {})]
        await asyncio.sleep(sdk_runner.STATUS_MIN_INTERVAL_SEC + 0.05)  # past the open's own snapshot
        world.events.clear()
        await world.runner.presence_tick()
        running = first.state
        assert world.events and world.events[-1][1]["session_id"] == new.session_id
        world.runner.apply_run_finished({"run_token": first.token, "prompt_id": first.prompt_id, "outcome": "success"})
        landed_event = world.events[-1][1]
        await line_idle(world.line)
        [second] = new.unfinished()
        canceled = await world.runner.cancel(new)
        return new, first, second, running, landed_event, canceled

    new, first, second, running, landed_event, canceled = asyncio.run(go())
    assert running == RUNNING and first.state == LANDED
    assert landed_event["session_id"] == new.session_id
    assert next(r for r in landed_event["runs"] if r["run_id"] == first.run_id)["state"] == LANDED
    assert canceled["canceling"] == [second.run_id] and second.cancel_requested


def test_an_open_absorbs_before_the_session_cap(world, monkeypatch):
    monkeypatch.setattr(sdk_runner, "MAX_SESSIONS", 1)

    async def go():
        old = await left_mid_batch(world)
        new = await open_pair(world, import_other())
        return old, new

    old, new = asyncio.run(go())
    assert list(world.runner._sessions) == [new.session_id] and work_of(world, new) == (1, 1)


def test_a_claim_during_the_owner_read_keeps_the_siblings_takes(world):
    async def go():
        old = await left_mid_batch(world)
        real = world.get_owner

        async def owner_then_claim(project, host_id=""):
            owner = await real(project, host_id=host_id)
            if host_id == old.session_id:
                world.runner.note_claim(old.session_id)  # its tab came back meanwhile
            return owner

        world.runner._get_owner = owner_then_claim
        new = await open_pair(world, import_other())
        return old, new

    old, new = asyncio.run(go())
    assert old.session_id in world.runner._sessions and work_of(world, old) == (1, 1) and not new.runs


def test_housekeeping_during_a_reopen_never_hands_out_a_dropped_session(world):
    async def go():
        held = await left_mid_batch(world)
        # Its tab is back: the Open reads its owner (and so awaits) but keeps it.
        world.owners[held.session_id] = {"session_id": "tab-1", "status": "active"}
        other = import_other()
        idle = await open_pair(world, other)
        world.owners.pop(idle.session_id)
        world.now[0] += sdk_runner.SESSION_IDLE_SEC + 1
        real = world.get_owner
        swept = []

        async def owner_with_housekeeping(project, host_id=""):
            if host_id == held.session_id and not swept:
                swept.append(True)
                await world.runner.housekeeping()  # runs while the reopen reads owners
            return await real(project, host_id=host_id)

        world.runner._get_owner = owner_with_housekeeping
        result = await world.runner.open_session(other, PROJECT)  # the Launcher reopens the idle pair
        return idle, result, swept

    idle, result, swept = asyncio.run(go())
    assert swept and result["session_id"] in world.runner._sessions


def test_housekeeping_rechecks_a_session_an_open_reused_and_filled_meanwhile(world):
    async def go():
        old = await left_mid_batch(world)
        idle = await open_pair(world, import_other())  # absorbs old's takes, then sits idle
        moved = list(idle.runs)
        for run in moved:
            run.state = QUEUED
        world.owners.pop(idle.session_id)
        idle_runs = idle.runs
        idle.runs = []  # look idle to the first check only
        world.now[0] += sdk_runner.SESSION_IDLE_SEC + 1
        real = world.get_owner

        async def owner_then_fill(project, host_id=""):
            idle.runs = idle_runs  # an Open absorbed takes into it during the read
            return await real(project, host_id=host_id)

        world.runner._get_owner = owner_then_fill
        await world.runner.housekeeping()
        return idle, moved

    idle, moved = asyncio.run(go())
    assert idle.session_id in world.runner._sessions
    assert all(world.runner._runs_by_token.get(run.token) is run for run in moved)


def test_a_session_whose_generate_is_still_sending_is_never_dropped(world, monkeypatch):
    monkeypatch.setattr(sdk_runner, "MAX_SESSIONS", 1)

    async def go():
        session = await world.open()
        world.owners.pop(session.session_id)
        session.generating = 1
        world.now[0] += sdk_runner.SESSION_IDLE_SEC + 1
        await world.runner.housekeeping()
        kept = session.session_id in world.runner._sessions
        with pytest.raises(SdkError) as exc:
            await world.runner.open_session(import_other(), PROJECT)  # eviction must skip it
        return kept, exc.value.code

    assert asyncio.run(go()) == (True, "sdk_sessions_busy")


def test_generate_names_nodes_missing_since_a_replace(world):
    async def go():
        session = await world.open()
        world.missing_classes = {"KSampler"}
        with pytest.raises(SdkError) as exc:
            await world.runner.generate(session, tab_session_id="tab-1")
        return exc.value

    error = asyncio.run(go())
    assert error.code == "missing_nodes" and error.details["missing_nodes"] == ["KSampler"]
    assert not world.comfy.submitted


# ── Run cutoff Part 1.4: a Generate waits for the session edits made before it ──
# Plan: `Memories/plans/run-cutoff-phase1-part4-2026-12.md`, sections 1-2 and 5.

from server import write_request  # noqa: E402

# What the App's waiting parent carries: per-kind counts and the one sentence
# (validation fixes Phase 2.2).
WAITING_CONTROLS = {"left": 1, "kinds": {"Controls change": 1}, "text": "Waiting for the Controls change to save"}


@pytest.fixture
def quick_poll(monkeypatch):
    monkeypatch.setattr(sdk_runner, "CUTOFF_WAIT_POLL_SEC", 0.02)


def sealed_page(*session_items):
    """A page channel with one sealed Sonder App submission listing ``session_items``
    (ids, each a Controls write still in flight)."""
    answer = sdk_runs.cutoff_hello("", "", ())
    page, sub = answer["page_id"], answer["ids"][0]
    listed = [{"id": item_id, "kind": "write", "label": "Controls change", "state": "sent", "project": "",
               "project_dir": "", "scope": "session", "category": "controls"} for item_id in session_items]
    assert sdk_runs.cutoff_items(page, sub, listed, kind="sdk") == "ok"
    return page, sub


def commit_item(page, item_id):
    edit = write_request.parse_edit(item_id, page, None, None)
    sdk_runs.record_edit_committed(edit)


def refuse_item(page, item_id, code="not_owner"):
    edit = write_request.parse_edit(item_id, page, None, None)
    sdk_runs.cutoff_attempt_end(sdk_runs.cutoff_attempt_begin(edit), 409, code)
    sdk_runs.cutoff_item_state(page, item_id, "sent_ended")


async def until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def import_uuid():
    import uuid
    return str(uuid.uuid4())


def test_a_generate_waits_for_its_session_items_then_adds_jobs_with_its_stamp(world, quick_poll):
    item = import_uuid()
    page, sub = sealed_page(item)

    async def go():
        session = await world.open()
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=2, editor_values=editor_values(), editor_values_seq=1,
            cutoff={"submission": sub, "pending": True}))
        await until(lambda: session.runs and session.runs[0].waiting == WAITING_CONTROLS)
        waiting = session.runs[0]
        public = waiting.public()
        # Room for both in the list is held meanwhile.
        state = (len(session.runs), sum(world.store._rooms.values()), public["state"], public["waiting"],
                 list(world.comfy.submitted), sdk_runs.cutoff_held(sub))
        # The position was written before the wait.
        position = sdk_templates.read_editor_state(PROJECT)["selection_start"]
        world.pins.hold = True
        commit_item(page, item)
        result = await task
        # The jobs stand where the parent stood, in the same message.
        told = [(len(event["runs"]), event["jobs"]["waiting"]) for alias, event in world.events if alias == PROJECT]
        [number] = world.pins.asked
        await asyncio.to_thread(world.pins.keep, number)
        runs = await world.run_all()
        return waiting, state, position, result, told, runs

    parent, state, position, result, told, runs = asyncio.run(go())
    assert state == (1, 2, "submitting", WAITING_CONTROLS, [], 1)
    assert position == 40
    assert len(result["job_ids"]) == 2 and parent.run_id not in [run.run_id for run in runs]
    # The click's stamp goes with the timeline all of them read; the sends need none.
    assert list(world.pins.stamps.values()) == [{"id": sub, "p": 1, "child": 1}]
    assert [graph["1"]["_meta"]["sonder_cutoff"] for graph in world.comfy.submitted] == [{"p": 0}, {"p": 0}]
    assert set(told[told.index((1, 0)):]) == {(1, 0), (0, 2)}
    assert parent.waiting is None and world.store._rooms == {} and sdk_runs.cutoff_held(sub) == 0
    assert [run.state for run in runs] == [LANDED, LANDED]


@pytest.mark.parametrize("category, code", [("controls", "controls_not_saved"), ("workflow switch", "edits_not_saved")])
def test_a_refused_session_item_refuses_the_generate_and_keeps_the_position(world, quick_poll, category, code):
    item = import_uuid()
    answer = sdk_runs.cutoff_hello("", "", ())
    page, sub = answer["page_id"], answer["ids"][0]
    sdk_runs.cutoff_items(page, sub, [{"id": item, "kind": "write", "label": "Mode choice" if category == "controls"
                                       else "workflow switch", "state": "sent", "project": "", "project_dir": "",
                                       "scope": "session", "category": category}], kind="sdk")

    async def go():
        session = await world.open()
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=1, editor_values=editor_values(), editor_values_seq=1,
            cutoff={"submission": sub, "pending": True}))
        await until(lambda: bool(session.runs))
        refuse_item(page, item)
        with pytest.raises(SdkError) as raised:
            await task
        return session, raised.value

    session, error = asyncio.run(go())
    assert error.code == code and error.status == 409
    assert "made before this Generate" in str(error) and "nothing was generated" in str(error)
    assert world.comfy.submitted == [] and session.runs == []
    assert sdk_templates.read_editor_state(PROJECT)["selection_start"] == 40
    # Nothing was bound: the last unhold released the submission.
    assert sdk_runs.cutoff_held(sub) == 0 and sub not in sdk_runs._CUTOFF_SUBMISSIONS


def test_a_waiting_generate_is_canceled_by_its_run_id_after_it_became_jobs(world, quick_poll):
    """Cancel All asked while the Generate waited for edits; they were saved before the
    second click. The run id the page asked about still finds exactly its jobs."""
    item = import_uuid()
    page, submission = sealed_page(item)

    async def go():
        session = await world.open()
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=3, editor_values=editor_values(), editor_values_seq=1,
            cutoff={"submission": submission, "pending": True}))
        await until(lambda: bool(session.runs))
        asked = session.runs[0].run_id
        commit_item(page, item)
        ids = (await task)["job_ids"]
        await line_idle(world.line)
        later = (await world.generate(session, 1))["job_ids"]
        with pytest.raises(SdkError) as other:
            await world.runner.cancel_run(types.SimpleNamespace(session_id="another", runs=[]), asked)
        answer = await world.runner.cancel_run(session, asked)
        await line_idle(world.line)
        left = [row["id"] for row in world.line.listing()["jobs"] if not row["canceling"]]
        await world.line.cancel(later)
        for run in list(session.runs):
            world.finish(run, "interrupted")
        await line_idle(world.line)
        return ids, later, answer, left, other.value.code

    ids, later, answer, left, other = asyncio.run(go())
    assert sorted(answer["removed"] + answer["canceling"]) == sorted(ids) and answer["canceling"] == ids[:1]
    assert left == later and other == "unknown_run"
    assert world.line._became == {}  # it goes with the jobs


def test_a_generate_with_nothing_pending_does_not_wait_or_make_a_parent(world):
    async def go():
        session = await world.open()
        return await world.generate(session, cutoff={"submission": None, "pending": False})

    result = asyncio.run(go())
    assert len(result["job_ids"]) == 1
    # Part 2.3: still stamped, so its timeline is kept; with no id the server makes the
    # submission.
    assert list(world.pins.stamps.values()) == [{"p": 0}]


def test_a_generate_count_with_nothing_pending_keeps_the_pages_id_for_one_timeline(world):
    """Part 2.3: with nothing pending the page's pool id is the Generate's stamp, held
    until it is bound, and the whole count shares one timeline."""
    sub = sdk_runs.cutoff_hello("", "", ())["ids"][0]
    held = []
    real = world.pins.keep_for_job

    def keep(*args):
        held.append(sdk_runs.cutoff_held(sub))
        return real(*args)

    world.pins.keep_for_job = keep

    async def go():
        session = await world.open()
        return await world.generate(session, 3, cutoff={"submission": sub, "pending": False})

    result = asyncio.run(go())
    assert len(result["job_ids"]) == 3
    assert list(world.pins.stamps.values()) == [{"id": sub, "p": 0, "child": 1}]
    assert held == [1] and sdk_runs.cutoff_held(sub) == 0
    # A page-made id the server never issued is not kept: those jobs get `{p: 0}`.
    assert sdk_runner._Cutoff.of({"submission": "page.0f0f", "pending": False}, 0).stamp(1) == {"p": 0}


def test_an_unconfirmed_channel_id_fails_at_once(world, quick_poll):
    async def go():
        session = await world.open()
        with pytest.raises(SdkError) as raised:
            await world.runner.generate(session, tab_session_id="tab-1", count=1,
                                        cutoff={"submission": "page.0f0f", "pending": True})
        return session, raised.value

    session, error = asyncio.run(go())
    assert error.code == "edits_not_saved" and session.runs == [] and world.comfy.submitted == []


@pytest.mark.parametrize("how", ["waiting_only", "cancel_all", "cancel_run"])
def test_cancel_ends_a_waiting_generate_before_it_is_sent(world, quick_poll, how):
    item = import_uuid()
    page, sub = sealed_page(item)

    async def go():
        session = await world.open()
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=3, cutoff={"submission": sub, "pending": True}))
        await until(lambda: bool(session.runs))
        if how == "waiting_only":
            answer = await world.runner.cancel_waiting(session)
        elif how == "cancel_all":
            answer = await world.runner.cancel(session)
        else:
            answer = await world.runner.cancel_run(session, session.runs[0].run_id)
        with pytest.raises(SdkError) as raised:
            await task
        return session, raised.value, answer

    session, error, answer = asyncio.run(go())
    assert error.code == "canceled_before_submit"
    assert len(answer["canceling"]) == 1
    assert world.comfy.submitted == [] and session.runs == []
    assert sdk_runs.cutoff_held(sub) == 0


def test_leave_anyway_after_the_wait_but_before_the_submit_sends_nothing(world, quick_poll):
    """Audit finding 5: the wait has ended (`waiting` is None) but no job is added yet;
    Leave anyway still cancels it."""
    item = import_uuid()
    page, sub = sealed_page(item)
    seen = {}

    async def go():
        session = await world.open()

        async def leave_then_check(prompt, editor_key):
            # Between the wait and the jobs: the parent no longer waits.
            seen["waiting"] = session.runs[0].waiting
            seen["answer"] = await world.runner.cancel_waiting(session)
            return {}

        world.runner._settings_errors = leave_then_check
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=2, cutoff={"submission": sub, "pending": True}))
        await until(lambda: bool(session.runs))
        commit_item(page, item)
        with pytest.raises(SdkError) as raised:
            await task
        return session, raised.value

    session, error = asyncio.run(go())
    assert seen["waiting"] is None and len(seen["answer"]["canceling"]) == 1
    assert error.code == "canceled_before_submit"
    assert world.comfy.submitted == [] and session.runs == []
    assert sdk_runs.cutoff_held(sub) == 0


def test_leave_anyway_leaves_submitted_takes_alone(world, quick_poll):
    async def go():
        session = await world.open()
        await world.generate(session, 2)
        answer = await world.runner.cancel_waiting(session)
        return session, answer

    session, answer = asyncio.run(go())
    assert (answer["canceling"], answer["removed"]) == ([], []) and not session.runs[0].cancel_requested
    assert work_of(world, session) == (1, 1)


def test_leave_anyway_removes_jobs_whose_edits_are_not_saved_yet(world):
    async def go():
        session = await world.open()
        await world.generate(session, 2)
        world.pins.hold = True
        saving = (await world.generate(session, 2))["job_ids"]
        answer = await world.runner.cancel_waiting(session)
        return session, saving, answer

    session, saving, answer = asyncio.run(go())
    assert answer["removed"] == saving and world.pins.canceled == ["2"]
    assert work_of(world, session) == (1, 1)


def test_another_tabs_claim_ends_the_wait_but_this_tabs_released_claim_does_not(world, quick_poll):
    first, second = import_uuid(), import_uuid()
    page, sub = sealed_page(first)
    _page2, sub2 = sealed_page(second)

    async def go():
        session = await world.open()
        # This tab's claim lapsed (Exit, pagehide): the wait goes on and submits.
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=1, cutoff={"submission": sub, "pending": True}))
        await until(lambda: bool(session.runs))
        world.owners[session.session_id] = {"session_id": "tab-1", "status": "orphaned"}
        await asyncio.sleep(0.06)
        world.owners.pop(session.session_id)
        await asyncio.sleep(0.06)
        commit_item(page, first)
        survived = await task
        # Another tab takes the session over while a Generate waits.
        world.owners[session.session_id] = {"session_id": "tab-1", "status": "active"}
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=1, cutoff={"submission": sub2, "pending": True}))
        await until(lambda: any(run.waiting for run in session.runs))
        world.owners[session.session_id] = {"session_id": "tab-2", "status": "active"}
        with pytest.raises(SdkError) as raised:
            await task
        return session, survived, raised.value

    session, survived, error = asyncio.run(go())
    assert len(survived["job_ids"]) == 1
    assert error.code == "not_owner"
    assert len(session.runs) == 1 and len(world.comfy.submitted) == 1


def test_waiting_generates_hold_their_room_in_the_list(world, quick_poll, monkeypatch):
    monkeypatch.setattr("server.job_store.MAX_WAITING", 16)
    first, second = import_uuid(), import_uuid()
    _page1, sub1 = sealed_page(first)
    _page2, sub2 = sealed_page(second)

    async def go():
        session = await world.open()
        tasks = [asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=8, cutoff={"submission": sub, "pending": True}))
            for sub in (sub1, sub2)]
        await until(lambda: len(session.runs) == 2)
        with pytest.raises(SdkError) as raised:
            await world.runner.generate(session, tab_session_id="tab-1", count=1)
        await world.runner.cancel_waiting(session)
        for task in tasks:
            with pytest.raises(SdkError):
                await task
        return session, raised.value

    session, error = asyncio.run(go())
    assert error.code == "jobs_full"
    assert world.store._rooms == {} and session.runs == []


def test_a_workflow_switch_during_the_wait_refuses_the_generate(world, quick_poll):
    item = import_uuid()
    page, sub = sealed_page(item)

    async def go():
        session = await world.open()
        task = asyncio.create_task(world.runner.generate(
            session, tab_session_id="tab-1", count=1, expected_template_id=world.template_id,
            cutoff={"submission": sub, "pending": True}))
        await until(lambda: bool(session.runs))
        session.template_id = "another-workflow"
        with pytest.raises(SdkError) as raised:
            await task
        return session, raised.value

    session, error = asyncio.run(go())
    assert error.code == "workflow_changed" and session.runs == [] and world.comfy.submitted == []


def test_comfyui_does_not_cancel_a_handler_whose_client_left():
    """The wait outlives the page (Exit, pagehide): ComfyUI's AppRunner must keep
    aiohttp's handler_cancellation off (its default) so the Generate is not cancelled."""
    import pathlib
    server_py = pathlib.Path(r"D:\Stability Matrix\Stability Data\Packages\ComfyUI Sonder Test\server.py")
    if not server_py.exists():
        pytest.skip("the ComfyUI test install is not on this machine")
    text = server_py.read_text(encoding="utf-8", errors="replace")
    assert "AppRunner(" in text
    assert "handler_cancellation=True" not in text
