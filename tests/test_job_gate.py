"""The gate at ComfyUI's queue (Jobs, feature break Plan D, Phase 1): whether a try got
in is a record, never a guess from an HTTP answer."""
import functools
import threading
import types

import pytest

from server import job_gate, sdk_runs as runs
from test_run_pins_taken import _ComfyQueue

KEPT = {"name": "p-0123456789ab-1-1-1.json", "size": 1, "mtime_ns": 2}


@pytest.fixture(autouse=True)
def _clean():
    runs.reset_for_tests()
    yield
    runs.reset_for_tests()


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """The real hooks around a stand-in for ComfyUI's queue."""
    from test_editor_node import _import_io_nodes
    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    found = _ComfyQueue()
    monkeypatch.setattr(io_nodes, "_load_prompt_server_instance", lambda: types.SimpleNamespace(prompt_queue=found))
    monkeypatch.setattr(io_nodes, "_BRIDGE_HOOKED_PROMPT_QUEUE_ID", None)
    assert io_nodes._install_bridge_prompt_queue_hooks()
    found.runs, found.gate = io_nodes.sdk_runs, io_nodes.job_gate
    found.runs.reset_for_tests()
    yield found
    found.runs.reset_for_tests()


def prompt(token="t1", **changes):
    found = {"5": {"class_type": "SonderEditor", "inputs": {"project": "P"},
                   "_meta": {"sonder_run": token, "sonder_cutoff": {"p": 0}}},
             "7": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 1]}},
             "8": {"class_type": "PreviewImage", "inputs": {"images": ["7", 0]}},
             "9": {"class_type": "SonderSaveVideo", "inputs": {"project": ["5", 0], "frames": ["7", 0]}}}
    for key, value in changes.items():
        found[key] = value
    return found


def entry(prompt_id="p1", graph=None, outputs=("8", "9")):
    return (0, prompt_id, prompt() if graph is None else graph, {}, list(outputs), {})


def register(registry=runs, prompt_id="p1", token="t1"):
    registry.register_token(token, ["project"], run_id=f"run-{token}")
    registry.register_attempt(prompt_id, token, "5", "P", KEPT)


def state(registry=runs, prompt_id="p1"):
    found = registry.attempt_of(prompt_id)
    return (found["state"], found["reason"]) if found else None


# -- the hook ----------------------------------------------------------------------------------

def test_any_other_prompt_passes_untouched(queue):
    register(queue.runs)
    for item in (entry("canvas", {"1": {"class_type": "KSampler", "inputs": {}}}, []), (0, "short"), (0, 5, None)):
        queue.put(item)
    assert len(queue.queued) == 3 and state(queue.runs) == ("registered", "")


def test_a_try_gets_in_once(queue):
    register(queue.runs)
    queue.put(entry())
    queue.put(entry())  # the same request again, or a replay
    assert [item[1] for item in queue.queued] == ["p1"] and state(queue.runs) == ("admitted", "")
    queue.runs.settle_attempt("p1")
    queue.put(entry())
    assert len(queue.queued) == 1 and queue.runs.attempt_settled("p1")


def test_a_withdrawn_try_that_arrives_late_is_not_queued(queue):
    register(queue.runs)
    assert queue.runs.withdraw_attempt("p1") == "withdrawn"
    queue.put(entry())
    assert queue.queued == [] and queue.runs.cutoff_binding_count() == 0
    # Dealt with before it arrives: still nothing.
    register(queue.runs, "p2", "t2")
    queue.runs.settle_attempt("p2")
    queue.put(entry("p2", prompt("t2")))
    assert queue.queued == []


def test_a_try_whose_token_is_forgotten_is_not_queued(queue):
    """Its Editor would refuse the token; better not to run at all."""
    register(queue.runs)
    queue.runs.forget_token("t1")
    queue.put(entry())
    assert queue.queued == [] and state(queue.runs) == ("refused", "changed")


def test_a_copy_neither_takes_the_runs_place_nor_its_progress(queue, monkeypatch):
    """The page's run is known by the prompt id its token was first seen under."""
    import importlib
    watched = []
    progress = importlib.import_module(queue.runs.__name__.rsplit(".", 1)[0] + ".sdk_progress")
    monkeypatch.setattr(progress, "watch", lambda prompt_id, token: watched.append((prompt_id, token)))
    register(queue.runs)
    queue.put(entry("a-copy"))
    assert queue.runs.token_state("t1")["observed_prompt_id"] == ""
    queue.get()
    queue.currently_running.clear()
    assert ("a-copy", "t1") not in watched
    queue.put(entry())
    assert queue.runs.token_state("t1")["observed_prompt_id"] == "p1"
    queue.get()
    assert ("p1", "t1") in watched


def test_an_end_in_progress_still_reads_as_admitted(queue, monkeypatch):
    """Between the run's release and whoever is told of it: the token is gone, the run
    not yet known as ended. A line that gives up now must not send the job again."""
    register(queue.runs)
    queue.put(entry())
    queue.get()
    answers, real = [], queue.runs.close_release

    def closing(key):
        found = real(key)
        answers.append((queue.runs.token_state("t1"), queue.runs.withdraw_attempt("p1")))
        queue.put(entry())
        return found
    monkeypatch.setattr(queue.runs, "close_release", closing)
    queue.task_done(1, {}, status=types.SimpleNamespace(status_str="success", completed=True, messages=[]))
    assert answers == [(None, "admitted")] and queue.queued == []


def test_withdrawing_an_admitted_try_says_so(queue):
    register(queue.runs)
    queue.put(entry())
    assert queue.runs.withdraw_attempt("p1") == "admitted" and len(queue.queued) == 1


def test_withdraw_and_put_from_two_threads_have_one_winner(queue):
    for n in range(300):
        prompt_id, token = f"race-{n}", f"race-token-{n}"
        register(queue.runs, prompt_id, token)
        barrier, answers = threading.Barrier(2), []
        threads = [threading.Thread(target=lambda: (barrier.wait(), queue.put(entry(prompt_id, prompt(token))))),
                   threading.Thread(target=lambda: (barrier.wait(),
                                                    answers.append(queue.runs.withdraw_attempt(prompt_id))))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        queued = any(item[1] == prompt_id for item in queue.queued)
        assert answers == ["admitted" if queued else "withdrawn"]
        queue.queued.clear()


@pytest.mark.parametrize("stage, expected, queued", [
    ("before", "not_queued", 0),  # nothing was added
    ("after", "admitted", 1),  # added, then e.g. a queue update failed: it runs
])
def test_a_queueing_that_fails(queue, stage, expected, queued):
    register(queue.runs)
    setattr(queue, f"{stage}_add", lambda: (_ for _ in ()).throw(RuntimeError("ComfyUI's own")))
    with pytest.raises(RuntimeError, match="ComfyUI's own"):
        queue.put(entry())
    assert state(queue.runs)[0] == expected and len(queue.queued) == queued
    assert queue.runs.cutoff_binding_count() == queued


def test_a_queueing_that_fails_and_cannot_be_checked_counts_as_arrived(queue, monkeypatch):
    register(queue.runs)
    queue.before_add = lambda: (_ for _ in ()).throw(RuntimeError("ComfyUI's own"))
    monkeypatch.setattr(queue, "get_current_queue_volatile", lambda: 1 / 0)
    with pytest.raises(RuntimeError, match="ComfyUI's own"):
        queue.put(entry())
    assert state(queue.runs)[0] == "admitted"  # never sent again on a guess


def test_a_run_that_ended_before_the_answer_is_still_admitted(queue):
    """A very fast run: put, run, end, and only then the HTTP answer, or none at all."""
    register(queue.runs)
    queue.put(entry())
    queue.get()
    queue.task_done(1, {}, status=types.SimpleNamespace(status_str="success", completed=True, messages=[]))
    assert queue.runs.token_state("t1") is None  # the token goes with the run
    assert queue.runs.withdraw_attempt("p1") == "admitted"


# -- what may get in ---------------------------------------------------------------------------------

REFUSED = {
    "no Editor": (entry(graph={"9": prompt()["9"]}), "changed"),
    "another class": (entry(graph=prompt(**{"5": {**prompt()["5"], "class_type": "Other"}})), "changed"),
    "no meta": (entry(graph=prompt(**{"5": {"class_type": "SonderEditor", "inputs": {"project": "P"}}})), "changed"),
    "another token": (entry(graph=prompt("t2")), "changed"),
    "no stamp": (entry(graph=prompt(**{"5": {**prompt()["5"], "_meta": {"sonder_run": "t1"}}})), "changed"),
    "another project": (entry(graph=prompt(**{"5": {**prompt()["5"], "inputs": {"project": "Q"}}})), "changed"),
    "linked project": (entry(graph=prompt(**{"5": {**prompt()["5"], "inputs": {"project": ["1", 0]}}})), "changed"),
    "only its preview is valid": (entry(outputs=["8"]), "no_save"),
    "no outputs": (entry(outputs=[]), "no_save"),
    "a save of nothing of this Editor": (
        entry(graph=prompt(**{"9": {"class_type": "SonderSaveVideo", "inputs": {}}})), "no_save"),
    "no graph": ((0, "p1", None, {}, ["9"]), "changed"),
    "a short item": ((0, "p1"), "changed"),
}


@pytest.mark.parametrize("what", REFUSED)
def test_a_try_that_is_not_as_it_was_sent_or_saves_nothing_is_not_queued(queue, what):
    item, reason = REFUSED[what]
    register(queue.runs)
    queue.put(item)
    assert queue.queued == [] and state(queue.runs) == ("refused", reason)
    assert queue.runs.withdraw_attempt("p1") == "refused"


def test_a_save_bridge_counts_through_its_output(queue):
    """The bridge is no output node itself: it runs because an accepted output needs it."""
    register(queue.runs)
    graph = prompt(**{"8": {"class_type": "SonderSaveBridge", "inputs": {"project": ["5", 0], "frames": ["7", 0]}},
                      "9": {"class_type": "PreviewImage", "inputs": {"images": ["8", 0]}}})
    queue.put(entry(graph=graph, outputs=["9"]))
    assert state(queue.runs) == ("admitted", "")


def test_an_error_in_the_check_queues_nothing(monkeypatch):
    register()
    monkeypatch.setattr(job_gate.prompt_graph, "nodes_reaching", lambda *a: 1 / 0)
    assert job_gate.admit(entry()) is False and state() == ("refused", "error")


# -- the records ----------------------------------------------------------------------------------------

def test_a_try_has_a_prompt_id_and_a_token_of_its_own():
    register()
    with pytest.raises(ValueError):
        runs.register_attempt("p1", "t1", "5", "P", KEPT)
    with pytest.raises(ValueError):
        runs.register_attempt("p2", "t1", "5", "P", KEPT)
    with pytest.raises(ValueError):
        runs.register_attempt("p2", "unknown", "5", "P", KEPT)
    runs.settle_attempt("p1")
    runs.register_token("t2", ["project"])
    with pytest.raises(ValueError):
        runs.register_attempt("p1", "t2", "5", "P", KEPT)


def test_settled_ids_are_bounded(monkeypatch):
    monkeypatch.setattr(runs, "MAX_SETTLED_ATTEMPTS", 3)
    for n in range(5):
        register(prompt_id=f"p{n}", token=f"t{n}")
        runs.settle_attempt(f"p{n}")
        assert runs.token_state(f"t{n}") is None
    assert [runs.attempt_settled(f"p{n}") for n in range(5)] == [False, False, True, True, True]


# -- is the gate in place ----------------------------------------------------------------------------------

def test_the_gate_is_found_through_other_packs_wrappers(queue):
    assert queue.gate.in_place(queue)
    ours = queue.put

    @functools.wraps(ours)
    def with_wraps(item):
        return ours(item)

    def closure(item):
        return with_wraps(item)
    for put in (with_wraps, closure, functools.partial(ours)):
        queue.put = put
        assert queue.gate.in_place(queue), put
    queue.put = lambda item: None
    assert not queue.gate.in_place(queue)
    assert not queue.gate.in_place(None) and not job_gate.in_place(_ComfyQueue())
