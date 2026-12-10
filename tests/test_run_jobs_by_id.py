"""A run's queue writes go to the live project by id (Run Marks the Cutoff, Phase 2,
Part 2.2): claim, complete and fail touch only the job they name, on live, under the
job rules, whatever model the run read.
"""
import gc

import pytest

from server import project_commit as pc, project_manager as pm, project_run_pins as pins, sdk_runs
from server.timeline_state import GenerationJob, Scene


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(pins, "_PROJECTS", {})
    monkeypatch.setattr(pins, "_NAMES_CACHE", {})
    sdk_runs.reset_for_tests()
    yield
    sdk_runs.reset_for_tests()
    gc.collect()
    pins.release_all()


def _project(tmp_path, *jobs):
    project = pm.create_project("Jobs", base_dir=str(tmp_path))
    project.add_scene(Scene(scene_id="s", duration_frames=48))
    project.generation_queue = [GenerationJob(scene_id="s", selection_start=0, selection_end=24, **job)
                                for job in jobs]
    pm.save_project(project, notify=False)
    return project.project_dir


def _live_jobs(project_dir):
    return {job.job_id: (job.status, job.error) for job in pm.load_project(project_dir).generation_queue}


def _edit_live(project_dir, change):
    live = pm.load_project(project_dir)
    change(live)
    pm.save_project(live, notify=False)


def _job(project, job_id):
    return next(job for job in project.generation_queue if job.job_id == job_id)


# -- claim -------------------------------------------------------------------------------

def test_a_claim_takes_the_first_read_candidate_still_pending_on_live(tmp_path):
    """A job deleted on live is skipped; a job staged after the read is never a
    candidate; the claim's base is the live version it was made against."""
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"}, {"job_id": "j2", "status": "pending"})
    read = pm.load_project(project_dir)
    candidates = [job.job_id for job in read.generation_queue]

    def change(live):
        live.generation_queue = [job for job in live.generation_queue if job.job_id != "j1"]
        live.generation_queue.insert(0, GenerationJob(job_id="j0", scene_id="s", status="pending"))

    _edit_live(project_dir, change)
    live_version = pm.load_project(project_dir).modified_at
    sdk_runs.open_release("r1", "p1")

    job_id, base = pc.claim_queue_job(project_dir, candidates, run_key="r1")

    assert (job_id, base) == ("j2", live_version)
    assert _live_jobs(project_dir) == {"j0": ("pending", ""), "j2": ("running", "")}
    assert sdk_runs.lease_holder(project_dir, "j2") == "r1"
    assert _job(pm.load_project(project_dir), "j2").base_modified_at == live_version


def test_a_claim_keeps_every_other_live_edit(tmp_path):
    """Only the claimed job's status fields change: the user's edits since the read,
    including to other jobs, stay."""
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"}, {"job_id": "j2", "status": "pending",
                                                                            "prompt": "before"})
    read = pm.load_project(project_dir)

    def change(live):
        _job(live, "j2").prompt = "edited after the read"
        live.metadata["note"] = "kept"

    _edit_live(project_dir, change)
    pc.claim_queue_job(project_dir, [job.job_id for job in read.generation_queue])

    live = pm.load_project(project_dir)
    assert live.metadata["note"] == "kept"
    assert (_job(live, "j1").status, _job(live, "j2").status, _job(live, "j2").prompt) == (
        "running", "pending", "edited after the read")


def test_a_running_job_is_reset_only_when_no_open_run_leases_it(tmp_path):
    """An interrupted run's job (running, no lease) goes back to pending and is claimed;
    a job another open run leases is left running."""
    project_dir = _project(tmp_path, {"job_id": "stale", "status": "running"},
                           {"job_id": "busy", "status": "running"}, {"job_id": "j3", "status": "pending"})
    sdk_runs.open_release("other", "p-other")
    sdk_runs.take_lease("other", project_dir, "busy")
    sdk_runs.open_release("r1", "p1")

    job_id, _base = pc.claim_queue_job(project_dir, ["stale", "busy", "j3"], run_key="r1")

    assert job_id == "stale"
    assert _live_jobs(project_dir) == {"stale": ("running", ""), "busy": ("running", ""), "j3": ("pending", "")}
    assert sdk_runs.lease_holder(project_dir, "busy") == "other"
    assert sdk_runs.lease_holder(project_dir, "stale") == "r1"


def test_two_runs_claiming_the_same_read_candidates_get_different_jobs(tmp_path):
    """Two Editors (one prompt or two) that read the same queue: the second claim
    finds the first job running on live and takes the next."""
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"}, {"job_id": "j2", "status": "pending"})
    candidates = ["j1", "j2"]
    sdk_runs.open_release("r1", "p1")
    sdk_runs.open_release("r2", "p2")

    first = pc.claim_queue_job(project_dir, candidates, run_key="r1")[0]
    second = pc.claim_queue_job(project_dir, candidates, run_key="r2")[0]
    third = pc.claim_queue_job(project_dir, candidates, run_key="r2")[0]

    assert (first, second, third) == ("j1", "j2", "")
    assert sdk_runs.lease_holder(project_dir, "j1") == "r1"
    assert sdk_runs.lease_holder(project_dir, "j2") == "r2"


def test_a_claim_conflicting_with_a_concurrent_save_gives_up_only_its_own_lease(tmp_path, monkeypatch):
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"}, {"job_id": "j2", "status": "pending"})
    sdk_runs.open_release("other", "p-other")
    sdk_runs.take_lease("other", project_dir, "j2")
    sdk_runs.open_release("r1", "p1")
    real_save = pc.save_project
    calls = []

    def edit_in_between(project, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            _edit_live(project_dir, lambda live: live.metadata.update(raced=True))
        return real_save(project, **kwargs)

    monkeypatch.setattr(pc, "save_project", edit_in_between)
    job_id, _base = pc.claim_queue_job(project_dir, ["j1"], run_key="r1")

    assert job_id == "j1" and len(calls) == 2
    assert pm.load_project(project_dir).metadata["raced"] is True
    assert sdk_runs.lease_holder(project_dir, "j1") == "r1"
    assert sdk_runs.lease_holder(project_dir, "j2") == "other"


def test_a_pinned_model_is_never_the_claims_first_read(tmp_path):
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"})
    pinned = pm.load_pinned_project(project_dir, pins.take(project_dir, "run"))
    with pytest.raises(ValueError):
        pc.claim_queue_job(project_dir, ["j1"], first=pinned)


# -- outcomes ----------------------------------------------------------------------------

def _outcome(job_id, run_key, status, **extra):
    return {"job_id": job_id, "run_key": run_key, "status": status, **extra}


def test_an_outcome_applies_only_to_a_running_job_this_run_or_no_run_leases(tmp_path):
    project_dir = _project(tmp_path, {"job_id": "mine", "status": "running"}, {"job_id": "theirs", "status": "running"},
                           {"job_id": "unleased", "status": "running"}, {"job_id": "reset", "status": "pending"})
    sdk_runs.open_release("r1", "p1")
    sdk_runs.open_release("r2", "p2")
    sdk_runs.take_lease("r1", project_dir, "mine")
    sdk_runs.take_lease("r2", project_dir, "theirs")
    live = pm.load_project(project_dir)

    applied = pc.apply_job_outcomes(live, [
        _outcome("mine", "r1", "completed", result_asset_id="a1"),
        _outcome("theirs", "r1", "completed", result_asset_id="a2"),
        _outcome("unleased", "r1", "completed"),
        _outcome("reset", "r1", "completed"),
        _outcome("gone", "r1", "completed"),
    ])

    assert applied == ["mine", "unleased"]
    assert {job.job_id: job.status for job in live.generation_queue} == {
        "mine": "completed", "theirs": "running", "unleased": "completed", "reset": "pending"}
    assert _job(live, "mine").result_asset_id == "a1"


def test_a_failure_fails_later_pending_batch_siblings_only(tmp_path):
    batch = {"batch_id": "b"}
    project_dir = _project(tmp_path,
                           {"job_id": "j0", "status": "completed", "batch_index": 0, **batch},
                           {"job_id": "j1", "status": "running", "batch_index": 1, **batch},
                           {"job_id": "j2", "status": "pending", "batch_index": 2, **batch},
                           {"job_id": "j3", "status": "running", "batch_index": 3, **batch},
                           {"job_id": "x", "status": "pending", "batch_id": "other", "batch_index": 2})
    sdk_runs.open_release("r1", "p1")
    sdk_runs.take_lease("r1", project_dir, "j1")

    assert pc.fail_queue_job(project_dir, "j1", "boom", run_key="r1") is True

    states = _live_jobs(project_dir)
    assert states["j0"][0] == "completed" and states["j1"] == ("failed", "boom")
    assert states["j2"][0] == "failed" and states["j3"][0] == "running" and states["x"][0] == "pending"
    assert sdk_runs.lease_holder(project_dir, "j1") == ""


def test_failing_a_job_another_run_now_leases_writes_nothing(tmp_path):
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "running"})
    sdk_runs.open_release("r1", "p1")
    sdk_runs.open_release("r2", "p2")
    sdk_runs.take_lease("r1", project_dir, "j1")
    sdk_runs.take_lease("r2", project_dir, "j1")  # reclaimed: one lease per job
    version = pm.load_project(project_dir).modified_at

    assert pc.fail_queue_job(project_dir, "j1", "late", run_key="r1") is False

    assert pm.load_project(project_dir).modified_at == version
    assert sdk_runs.lease_holder(project_dir, "j1") == "r2"


def test_an_outcome_only_commit_with_nothing_to_apply_saves_nothing(tmp_path):
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"})
    read = pm.load_project(project_dir)
    _edit_live(project_dir, lambda live: live.metadata.update(later=True))
    version = pm.load_project(project_dir).modified_at

    committed = pc.save_generated_project(read, read.modified_at,
                                          job_outcomes=[_outcome("j1", "", "completed")])

    assert committed._applied_job_ids == []
    assert committed._generated_commit_noop is True  # never noted as the run's save
    assert pm.load_project(project_dir).modified_at == version


def test_a_pinned_model_commits_its_outputs_and_outcome_to_live(tmp_path):
    """A pinned model cannot be saved: its commit merges onto live, keeping the edits
    made after the pin, and completes the job there by id."""
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "running"})
    pinned = pm.load_pinned_project(project_dir, pins.take(project_dir, "run"))
    _edit_live(project_dir, lambda live: live.metadata.update(after_pin=True))
    pre = pc.snapshot_item_ids(pinned)
    from server.timeline_state import Asset
    pinned.assets.append(Asset(asset_id="out", name="out", asset_type="image", path="media/out.png",
                               generation_params={"prompt": "p"}))

    committed = pc.save_generated_project(pinned, pinned.modified_at,
                                          created_ids=pc.created_ids_since(pre, pinned),
                                          job_outcomes=[_outcome("j1", "", "completed", result_asset_id="out")])

    live = pm.load_project(project_dir)
    assert committed._applied_job_ids == ["j1"]
    assert live.metadata["after_pin"] is True and live.get_asset("out") is not None
    assert (_job(live, "j1").status, _job(live, "j1").result_asset_id) == ("completed", "out")


def test_two_editors_of_one_prompt_keep_both_leases(tmp_path):
    project_dir = _project(tmp_path, {"job_id": "j1", "status": "pending"}, {"job_id": "j2", "status": "pending"})
    sdk_runs.open_release("r1", "p1")

    first = pc.claim_queue_job(project_dir, ["j1", "j2"], run_key="r1")[0]
    second = pc.claim_queue_job(project_dir, ["j1", "j2"], run_key="r1")[0]

    assert (first, second) == ("j1", "j2")
    assert sorted(lease["job_id"] for lease in sdk_runs.close_release("r1")["leases"]) == ["j1", "j2"]
