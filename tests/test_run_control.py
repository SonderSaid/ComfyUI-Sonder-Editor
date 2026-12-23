"""Cancel an owned prompt (2B), the mounted run lane, and Sonder's helpers scoped to what runs."""

import asyncio
import types

import pytest

from server import prompt_graph, run_control, run_outputs, run_scope, sdk_runs, session_registry as sr
from test_run_output_routes import CANVAS, HID, OWNER, PID, RECEIPT, TAB, client, prompt, registry, run, setup_hosts  # noqa: F401


class Queue:
    """ComfyUI's PromptQueue cancel surface: atomic delete and interrupt-if-running."""

    def __init__(self, queued=(), running=()):
        self.queue = [(0, pid, {}, {}, [], {}) for pid in queued]
        self.running = list(running)
        self.interrupted = []

    def delete_queue_item(self, function):
        for index, item in enumerate(self.queue):
            if function(item):
                self.queue.pop(index)
                return True
        return False

    def interrupt_if_running(self, prompt_id):
        if prompt_id in self.running:
            self.interrupted.append(prompt_id)
            return True
        return False


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(sr, "_run_requests", {})
    monkeypatch.setattr(sr, "_controls_confirmed", {})
    monkeypatch.setattr(sr, "_widget_revs", {})
    sdk_runs.reset_for_tests()
    run_control.reset_for_tests()
    yield
    sdk_runs.reset_for_tests()
    run_control.reset_for_tests()


# --- Cancel ------------------------------------------------------------------------------

def test_cancel_dequeues_interrupts_or_flags():
    queue = Queue(queued=["q"], running=["r"])
    assert run_control.cancel_prompt("q", queue) == run_control.CANCEL_DEQUEUED and queue.queue == []
    assert run_control.cancel_prompt("r", queue) == run_control.CANCEL_INTERRUPTED and queue.interrupted == ["r"]
    # Finished, or not queued yet: only the flag, which nothing acts on for a finished prompt.
    assert run_control.cancel_prompt("done", queue) == run_control.CANCEL_FLAGGED
    assert sdk_runs.cancel_requested("done") and queue.interrupted == ["r"]


def test_a_cancel_during_validation_is_applied_right_after_put():
    queue = Queue()
    run_control.cancel_prompt("early", queue)  # its /prompt is still validating
    queue.queue.append((0, "early", {}, {}, [], {}))  # then ComfyUI puts it
    run_control.after_put(queue.queue[0], queue)
    assert queue.queue == []
    queue.queue.append((0, "other", {}, {}, [], {}))
    run_control.after_put(queue.queue[0], queue)
    assert len(queue.queue) == 1, "an unflagged prompt stays queued"


def test_a_cancel_between_get_and_the_flag_reset_is_reapplied_at_execution_start():
    queue = Queue(running=["p"])
    sdk_runs.request_cancel("p")
    run_control.observe("executing", {"prompt_id": "p"}, queue)
    assert queue.interrupted == []
    run_control.observe("execution_start", {"prompt_id": "p"}, queue)
    run_control.observe("execution_start", {"prompt_id": "unrelated"}, Queue(running=["unrelated"]))
    assert queue.interrupted == ["p"]


def test_the_put_hook_applies_an_early_cancel(tmp_path, monkeypatch):
    from test_editor_node import _import_io_nodes

    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    puts = []

    class PromptQueue:
        def put(self, item):
            puts.append(item)

        def delete_queue_item(self, function):
            for index, item in enumerate(puts):
                if function(item):
                    puts.pop(index)
                    return True
            return False

        def get(self, *args, **kwargs):
            return None

        def task_done(self, *args, **kwargs):
            return None

    queue = PromptQueue()
    server = types.SimpleNamespace(prompt_queue=queue)
    monkeypatch.setattr(io_nodes, "_BRIDGE_HOOKED_PROMPT_QUEUE_ID", None)
    monkeypatch.setitem(__import__("sys").modules, "server", types.SimpleNamespace(PromptServer=types.SimpleNamespace(instance=server)))
    io_nodes._install_bridge_prompt_queue_hooks()
    io_nodes.sdk_runs.request_cancel("early")
    queue.put((0, "early", {}, {}, [], {}))
    queue.put((0, "kept", {}, {}, [], {}))
    assert [item[1] for item in puts] == ["kept"]


def test_cancel_route_needs_the_owner_and_an_owned_prompt(monkeypatch):
    calls = []
    monkeypatch.setattr(run_control, "cancel_prompt", lambda pid, queue=None: calls.append(pid) or "dequeued")

    async def scenario():
        await setup_hosts()
        sdk_runs.register_receipt(RECEIPT, OWNER, ["ed"])
        sdk_runs.bind_queued("p1", prompt(), ["out"])
        async with client() as http:
            path = f"/sonder-editor/project/{PID}/runs/p1/cancel"
            stranger = await http.post(path, json={"host_id": HID, "session_id": "nobody"})
            unknown = await http.post(f"/sonder-editor/project/{PID}/runs/nope/cancel", json={"host_id": HID, "session_id": TAB})
            owned = await http.post(path, json={"host_id": HID, "session_id": TAB})
            return stranger.status, unknown.status, owned.status, await owned.json()

    stranger, unknown, owned, payload = run(scenario())
    assert (stranger, unknown, owned) == (403, 404, 200) and payload == {"ok": True, "cancel": "dequeued"}
    assert calls == ["p1"]


# --- Mounted run lane ----------------------------------------------------------------------

REQUEST = "aaaaaaaa-1111-4111-8111-000000000001"
# The canvas page's cutoff channel page (Phase 1b.3): a claim names it.
CANVAS_PAGE = "cccccccc-1111-4111-8111-000000000001"


async def lane_hosts():
    await setup_hosts()
    sdk_runs.cutoff_hello(CANVAS_PAGE)


def claim(session=CANVAS, **kw):
    return sr.claim_run_requests(PID, HID, session, page_id=CANVAS_PAGE, **kw)


def report(request_id, outcome, session=CANVAS, page=CANVAS_PAGE):
    return sr.report_run_request(PID, HID, session, request_id, outcome, page_id=page)


def test_the_tab_posts_the_canvas_claims_once_and_retries_answer_the_outcome():
    async def scenario():
        await lane_hosts()
        refused = await sr.post_run_request(PID, HID, CANVAS, REQUEST, "4")
        posted = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        again = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        conflict = await sr.post_run_request(PID, HID, TAB, REQUEST, "5")
        tab_claim = await claim(TAB)
        claimed = await claim()
        claimed_again = await claim()
        in_flight = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        # ComfyUI's put binds the run under the request id, registered at claim.
        receipt = sdk_runs.receipt_state(REQUEST)
        sdk_runs.bind_queued("p9", {"ed": {"class_type": "SonderEditor", "inputs": {}, "_meta": {"sonder_receipt": REQUEST}}}, ["ed"])
        bound = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        reported = await report(REQUEST, {"state": "queued", "prompt_id": "p9"})
        final = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        return locals()

    r = run(scenario())
    assert r["refused"]["code"] == "not_owner" and r["tab_claim"]["code"] == "not_canvas_host"
    assert r["posted"]["state"] == "pending" and r["again"]["state"] == "pending"
    assert r["conflict"]["code"] == "request_conflict"
    assert r["claimed"]["requests"] == [{"request_id": REQUEST, "target": "4"}] and r["claimed_again"]["requests"] == []
    assert r["in_flight"]["state"] == "claimed"
    assert r["receipt"]["owner"] == OWNER and r["receipt"]["purpose"] == "branch"
    assert sdk_runs.bound_run("p9")["owners"] == [OWNER] and sdk_runs.bound_run("p9")["purpose"] == "branch"
    assert r["bound"] == {"ok": True, "request_id": REQUEST, "state": "queued", "prompt_id": "p9"}
    assert r["reported"]["ok"] and r["final"]["state"] == "queued"


def test_mounted_refusal_details_are_bounded_and_stay_with_the_requesting_tab():
    async def scenario():
        await lane_hosts()
        other = "aaaaaaaa-1111-4111-8111-000000000002"
        queued = "aaaaaaaa-1111-4111-8111-000000000003"
        for rid in (REQUEST, other, queued):
            assert (await sr.post_run_request(PID, HID, TAB, rid, "4"))["state"] == "pending"
            assert (await claim())["requests"] == [
                {"request_id": rid, "target": "4"}
            ]
        payload = {"state": "refused", "code": "prompt_outputs_failed_validation",
                   "problems": ["Schedule\u202e\n option", {"secret": 1}, "x" * 301, "Sampler"]}
        wrong_role = await report(REQUEST, payload, session=TAB)
        assert (await report(REQUEST, payload))["ok"]
        assert (await report(other, {**payload, "problems": ["x"] * 8}))["ok"]
        assert (await report(queued, {**payload, "state": "queued"}))["ok"]
        original = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        retry = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        invalid = await sr.post_run_request(PID, HID, TAB, other, "4")
        accepted = await sr.post_run_request(PID, HID, TAB, queued, "4")
        assert (await sr.release_session(PID, TAB, host_id=HID))["ok"]
        info = {"host_id": HID, "source_node_id": "editor-1"}
        assert (await sr.claim_session(PID, "other-fs", "fullscreen", info))["ok"]
        handoff = await sr.create_handoff(PID, "other-fs", host_id=HID)
        assert (await sr.claim_session(PID, "other-tab", "tab", info, handoff_token=handoff["token"]))["ok"]
        replacement = await sr.post_run_request(PID, HID, "other-tab", REQUEST, "4")
        assert (await claim())["requests"] == []
        return wrong_role, original, retry, invalid, accepted, replacement

    wrong_role, original, retry, invalid, accepted, replacement = run(scenario())
    # Only the page that claimed a request reports it (audit M6).
    assert wrong_role["code"] == "not_claimer"
    assert original == retry and original["problems"] == ["Schedule option", "Sampler"]
    assert invalid["state"] == "refused" and "problems" not in invalid
    assert accepted["state"] == "queued" and "problems" not in accepted
    assert replacement == {key: value for key, value in original.items() if key != "problems"}


def test_a_claim_lost_with_its_canvas_reads_unknown_only_once_its_page_is_gone(monkeypatch):
    async def scenario():
        await lane_hosts()
        await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        await claim()
        # No grace any more: while the claiming page lives, the request is claimed.
        sr._run_requests[sr._host_key(PID, HID)][REQUEST]["claimed_at"] -= 3600
        alive = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        # The canvas reloads before queueing or reporting; nothing bound the receipt.
        monkeypatch.setattr(sdk_runs, "cutoff_page_alive", lambda page: page != CANVAS_PAGE)
        answer = await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        late = await report(REQUEST, {"state": "queued", "prompt_id": "late"})
        reclaim = await sr.claim_run_requests(PID, HID, CANVAS, page_id="dddddddd-1111-4111-8111-000000000001")
        return alive, answer, late, reclaim

    alive, answer, late, reclaim = run(scenario())
    assert alive["state"] == "claimed"
    assert answer["state"] == "unknown" and late == {"ok": True, "already": True}
    assert reclaim["ok"] and reclaim["requests"] == []


def test_the_lane_is_bounded_and_validates():
    async def scenario():
        await lane_hosts()
        bad_id = await sr.post_run_request(PID, HID, TAB, "not-an-id", "4")
        bad_target = await sr.post_run_request(PID, HID, TAB, REQUEST, "")
        results = [await sr.post_run_request(PID, HID, TAB, f"aaaaaaaa-1111-4111-8111-00000000000{i}", "4")
                   for i in range(sr.RUN_REQUESTS_MAX_PENDING + 1)]
        bad_report = await report(REQUEST, {"state": "landed"})
        return bad_id, bad_target, results, bad_report

    bad_id, bad_target, results, bad_report = run(scenario())
    assert bad_id["code"] == "invalid_request" and bad_target["code"] == "invalid_target"
    assert [r.get("code") or r.get("state") for r in results] == ["pending"] * sr.RUN_REQUESTS_MAX_PENDING + ["queue_full"]
    assert bad_report["code"] == "invalid_outcome"


# --- Helpers scoped to what runs (B1) -----------------------------------------------------------

def two_pass():
    """An Editor feeding a marked Save Video, plus a first-pass preview of the Editor's frames."""
    return {
        "ed": {"class_type": "SonderEditor", "inputs": {}},
        "pass1": {"class_type": "Sampler", "inputs": {"frames": ["ed", 1]}},
        "preview": {"class_type": "PreviewImage", "inputs": {"images": ["pass1", 0]}},
        "pass2": {"class_type": "Sampler", "inputs": {"frames": ["pass1", 0], "audio": ["ed", 10]}},
        "save": {"class_type": "SonderSaveVideo", "inputs": {"project": ["ed", 0], "frames": ["pass2", 0],
                                                            "mark_queue_complete": True}},
        "bridge": {"class_type": "SonderSaveBridge", "inputs": {"project": ["ed", 0], "mark_queue_complete": True}},
        "external": {"class_type": "SaveImage", "inputs": {"filename_prefix": ["bridge", 0], "images": ["pass2", 0]}},
    }


def test_scope_comes_from_the_open_release_with_no_registration():
    run_scope.reset_for_tests({name: False for name in ("SonderEditor", "Sampler", "PreviewImage", "SonderSaveVideo",
                                                         "SonderSaveBridge", "SaveImage")})
    prompt = two_pass()
    assert run_scope.for_prompt(prompt) is None  # not running: unknown
    sdk_runs.open_release("1", "p1", prompt, ["preview"])
    assert run_scope.for_prompt(prompt) == {"ed", "pass1", "preview"}
    assert run_scope.for_prompt(dict(prompt)) is None, "only the queued prompt object is trusted"
    sdk_runs.open_release("2", "p2", two_pass(), None)
    run_scope.reset_for_tests()


def test_a_preview_branch_reaches_no_save_and_demands_only_what_it_uses(tmp_path, monkeypatch):
    from test_editor_node import _import_editor_node

    editor = _import_editor_node(tmp_path, monkeypatch).SonderEditor
    prompt = two_pass()
    branch = {"ed", "pass1", "preview"}
    full = None
    assert editor._execution_reaches_terminal_save(prompt, "ed", full) is True
    assert editor._execution_reaches_terminal_save(prompt, "ed", branch) is False  # peeks
    assert editor._referenced_output_slots(prompt, "ed", full) == {0, 1, 10}
    assert editor._referenced_output_slots(prompt, "ed", branch) == {1}
    assert editor._execution_reaches_color_correcting_save_video(prompt, "ed", full) is True
    assert editor._execution_reaches_color_correcting_save_video(prompt, "ed", branch) is False
    # The Save Bridge is reached only when an output downstream of it runs.
    with_bridge = branch | {"bridge", "external", "pass2"}
    assert prompt_graph.nodes_reaching(prompt, "ed", prompt_graph.SONDER_SAVE_CLASS_TYPES, with_bridge) == ["bridge"]


def test_save_bridge_provenance_names_only_the_saves_that_run(tmp_path, monkeypatch):
    from test_editor_node import _import_io_nodes

    io_nodes = _import_io_nodes(tmp_path, monkeypatch)
    prompt = two_pass()
    prompt["preview2"] = {"class_type": "PreviewImage", "inputs": {"images": ["bridge", 0]}}
    seen = []
    monkeypatch.setattr(io_nodes, "_compact_editor_export",
                        lambda project, context, **kwargs: seen.append(kwargs.get("controls_consumers")) or {})
    monkeypatch.setattr(io_nodes.run_scope, "for_prompt", lambda p: frozenset({"ed", "bridge", "external", "pass1", "pass2"}))
    io_nodes._bridge_generation_params(None, {}, prompt=prompt, consumer_unique_id="bridge")
    monkeypatch.setattr(io_nodes.run_scope, "for_prompt", lambda p: None)
    io_nodes._bridge_generation_params(None, {}, prompt=prompt, consumer_unique_id="bridge")
    assert seen == [["bridge", "external"], ["bridge", "external", "preview2"]]


def test_an_older_comfyui_without_atomic_cancel_is_refused_not_flagged():
    queue = types.SimpleNamespace(delete_queue_item=lambda fn: False)
    assert run_control.cancel_prompt("p", queue) == run_control.CANCEL_UNSUPPORTED
    assert not sdk_runs.cancel_requested("p")


def test_the_canvas_claims_one_request_at_a_time():
    async def scenario():
        await lane_hosts()
        for index in range(3):
            await sr.post_run_request(PID, HID, TAB, f"aaaaaaaa-1111-4111-8111-00000000000{index}", str(index))
        claims = [await claim() for _ in range(4)]
        return [claim["requests"] for claim in claims]

    claims = run(scenario())
    assert [[r["target"] for r in requests] for requests in claims] == [["0"], ["1"], ["2"], []]


def test_a_tabs_run_remembers_the_page_and_moment_it_was_pressed():
    """Part 2.5: with nothing pending the canvas posts the run as its own submission, so
    the tab's click travels on the request, its claim and its receipt."""
    from server import project_commit_journal as journal
    tab_page = "dddddddd-1111-4111-8111-000000000001"
    others = [f"aaaaaaaa-1111-4111-8111-00000000000{n}" for n in (2, 3)]

    async def scenario():
        await lane_hosts()
        sdk_runs.cutoff_hello(tab_page, "", (), "tab")
        # No page of the tab's is bound yet: the canvas's page is told, as before.
        await sr.post_run_request(PID, HID, TAB, others[0], "4")
        await claim()
        assert await sr.bind_tab_page(PID, HID, TAB, tab_page, "") == "ok"
        clicked = journal.baseline()
        await sr.post_run_request(PID, HID, TAB, REQUEST, "4")
        journal._POSITION[0] += 5
        await sr.post_run_request(PID, HID, TAB, REQUEST, "4", follow=True)  # a follow-up is no click
        await claim()
        return clicked

    clicked = run(scenario())
    assert sdk_runs.receipt_state(others[0])["pressed"] is None
    page, since = sdk_runs.receipt_state(REQUEST)["pressed"]
    assert page == tab_page and since.position == clicked.position
    journal.reset_for_tests()


def test_a_tabs_run_with_edits_pending_is_its_own_submission():
    tab_page = "dddddddd-1111-4111-8111-000000000001"

    async def scenario():
        await lane_hosts()
        hello = sdk_runs.cutoff_hello(tab_page, "", (), "tab")
        await sr.bind_tab_page(PID, HID, TAB, hello["page_id"], "")
        await sr.post_run_request(PID, HID, TAB, REQUEST, "4", cutoff={"submission": hello["ids"][0]})
        return await claim()

    assert run(scenario())["requests"][0]["cutoff"]
    assert sdk_runs.receipt_state(REQUEST)["pressed"] is None


# --- The settings check of a Generate (Jobs) ---------------------------------------------

GRAPH = {"1": {"class_type": "SonderEditor", "inputs": {"project": "P"}},
         "2": {"class_type": "KSampler", "inputs": {"steps": 99, "model": ["1", 0]}},
         "3": {"class_type": "SonderSaveVideo", "inputs": {"project": ["1", 0], "frames": ["2", 0]}}}


@pytest.fixture
def comfy(monkeypatch):
    """ComfyUI's validator and server, as far as the check uses them."""
    found = types.SimpleNamespace(answer=(True, None, ["3"], {}), asked=[], handlers=[], replaced=[])

    async def validate_prompt(prompt_id, prompt, partial_execution_list):
        found.asked.append((prompt_id, prompt, partial_execution_list))
        if isinstance(found.answer, Exception):
            raise found.answer
        return found.answer
    found.execution = types.SimpleNamespace(validate_prompt=validate_prompt)

    def apply_replacements(prompt):
        found.replaced.append(prompt)
        prompt["2"]["inputs"]["steps"] = 1
    instance = types.SimpleNamespace(on_prompt_handlers=found.handlers,
                                     node_replace_manager=types.SimpleNamespace(apply_replacements=apply_replacements))
    import sys
    monkeypatch.setitem(sys.modules, "execution", found.execution)
    monkeypatch.setattr(sys.modules["server"], "PromptServer", types.SimpleNamespace(instance=instance), raising=False)
    found.check = lambda: asyncio.run(run_control.settings_errors(GRAPH, "1"))
    return found


def _refused(kind, node="2", more=()):
    reasons = [{"type": name, "message": name, "extra_info": {}} for name in (kind, *more)]
    return (False, {"type": "prompt_outputs_failed_validation"}, [],
            {node: {"errors": reasons, "class_type": "KSampler", "dependent_outputs": ["3"]}})


@pytest.mark.parametrize("kind", sorted(run_control._SETTING_ERRORS - {"missing_node_type"}))
def test_a_wrong_value_is_told_before_a_job_is_made(comfy, kind):
    comfy.answer = _refused(kind, more=["custom_validation_failed"])
    assert [e["type"] for e in comfy.check()["2"]["errors"]] == [kind]  # only what is certain
    prompt_id, checked, partial = comfy.asked[0]
    assert partial is None and prompt_id
    # On a copy, with ComfyUI's own replacements applied: what is kept stays as it was.
    assert checked["2"]["inputs"]["steps"] == 1 and GRAPH["2"]["inputs"]["steps"] == 99


def test_a_missing_node_has_no_node_errors_of_its_own(comfy):
    comfy.answer = (False, {"type": "missing_node_type", "message": "x", "extra_info": {"node_id": "2", "class_type": "Gone"}}, [], [])
    assert comfy.check() == {"2": {"errors": [comfy.answer[1]], "class_type": "Gone"}}


@pytest.mark.parametrize("answer", [
    _refused("custom_validation_failed"), _refused("exception_during_validation"),
    _refused("exception_during_inner_validation"), _refused("dependency_cycle"),
    (False, {"type": "prompt_no_outputs"}, [], []), RuntimeError("a pack broke the validator"),
], ids=["own_check", "crashed", "crashed_inside", "cycle", "no_outputs", "raised"])
def test_what_may_pass_later_refuses_nothing(comfy, answer):
    comfy.answer = answer
    assert comfy.check() == {}


def test_an_error_that_leaves_the_save_alone_refuses_nothing(comfy):
    # ComfyUI runs the outputs that are fine: a broken preview beside a good Save.
    comfy.answer = (True, None, ["3"], _refused("value_bigger_than_max")[3])
    assert comfy.check() == {}
    comfy.answer = (True, None, ["8"], _refused("value_bigger_than_max")[3])  # only the preview is left
    assert list(comfy.check()) == ["2"]


def test_no_check_where_it_would_not_be_comfyuis_own(comfy):
    comfy.answer = _refused("value_bigger_than_max")
    comfy.handlers.append(lambda data: data)  # another pack may still repair the prompt
    assert comfy.check() == {} and comfy.asked == []
    comfy.handlers.clear()

    async def another(prompt_id, prompt):
        raise AssertionError("called")
    comfy.execution.validate_prompt = another
    assert comfy.check() == {}
