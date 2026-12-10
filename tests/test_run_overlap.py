"""Run cutoff Phase 2, Part 2.5: the overlap notice.

Plan: `Memories/plans/run-cutoff-phase2-2026-12.md`, *Part 2.5*. The commit journal
records every root write; when a run's pin is taken, what was written between the run's
baseline and the pinned root is judged against its submission, and its origin page is
told what others saved. The page's half is `test_run_overlap_js.py`.
"""
import asyncio
import contextlib
import json
import os
import threading
import time
import uuid

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from server import cutoff_channel, project_commit_journal as journal, project_manager as pm
from server import project_run_pins as pins
from server import project_write_registry as registry
from server import run_cutoff, write_request
from server import sdk_runs as runs
from server.atomic_io import atomic_replace

from test_project_mutation_pipeline_backend import _load_route_module
from test_run_pins_taken import EDITOR, _editor_world, _run_editor

P = "/sonder-editor/project/{project_id}"


@pytest.fixture(autouse=True)
def fresh():
    runs.reset_for_tests()
    journal.reset_for_tests()
    yield
    runs.reset_for_tests()
    journal.reset_for_tests()


@pytest.fixture
def project(tmp_path):
    return pm.create_project("Overlap", base_dir=str(tmp_path))


def eid():
    return str(uuid.uuid4())


@contextlib.contextmanager
def writing_as(page="", edit="", before=(), run_write=True):
    """Save as a request of ``page`` carrying ``edit`` would."""
    token = write_request.bind_run_write() if run_write else None
    parsed = write_request.parse_edit(edit or eid(), page) if page else None
    if parsed is not None and before:
        parsed["before"] = tuple(before)
    edit_token = write_request.bind_edit(parsed)
    try:
        yield
    finally:
        write_request.reset_edit(edit_token)
        write_request.reset_run_write(token)


def save(project, name="", **kwargs):
    live = pm.load_project(project.project_dir)
    live.name = name or eid()
    pm.save_project(live, **kwargs)


def foreign_save(project, mtime=None):
    """Another process replaces the root: this one's journal never hears of it."""
    root = os.path.join(project.project_dir, "project.json")
    data = json.load(open(root, encoding="utf-8"))
    data["name"] = eid()
    temp = root + ".peer"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    if mtime is not None:
        os.utime(temp, (mtime, mtime))
    atomic_replace(temp, root)


@pytest.fixture
def pin_of():
    held = []

    def take(project):
        owner = eid()
        held.append((project.project_dir, owner))
        return pins.take(project.project_dir, owner)

    yield take
    for directory, owner in held:
        pins.release(directory, owner)


def kinds_of(entries):
    return [entry.writer["kind"] for entry in entries]


# -- the journal --------------------------------------------------------------------------

@pytest.mark.parametrize("linked", [True, False])
def test_a_pin_names_the_root_its_save_recorded(project, pin_of, monkeypatch, linked):
    if not linked:
        monkeypatch.setattr(pins.os, "link", lambda *_a: (_ for _ in ()).throw(OSError("no links")))
    since = journal.baseline()
    with writing_as(eid()):
        save(project)
    pin = pin_of(project)
    assert pin.linked is linked
    entries, certain = journal.changes(project.project_dir, since, pin.root)
    assert certain and kinds_of(entries) == ["edit"] and entries[0].after == pin.root


def test_a_copy_whose_root_changed_under_it_names_none(project, pin_of, monkeypatch):
    monkeypatch.setattr(pins.os, "link", lambda *_a: (_ for _ in ()).throw(OSError("no links")))
    real = pins._read_bytes

    def racing(path):
        payload = real(path)
        if path.endswith("project.json"):
            foreign_save(project)
        return payload

    monkeypatch.setattr(pins, "_read_bytes", racing)
    since = journal.baseline()
    pin = pin_of(project)
    assert pin.root is None
    assert journal.changes(project.project_dir, since, pin.root) == ([], False)


def test_only_what_lies_between_the_baseline_and_the_pin_is_listed(project, pin_of):
    with writing_as(eid()):
        save(project, "before")
    since = journal.baseline()
    with writing_as(eid()):
        save(project, "one")
    with writing_as():
        save(project, "two")
    pin = pin_of(project)
    with writing_as(eid()):
        save(project, "after the pin")
    entries, certain = journal.changes(project.project_dir, since, pin.root)
    assert certain and kinds_of(entries) == ["edit", "client"]


def test_nothing_saved_since_is_certain_with_or_without_a_history(project, pin_of):
    for forget in (False, True):  # forgotten: as after a server restart
        if forget:
            journal.reset_for_tests()
        time.sleep(0.05)
        since = journal.baseline()
        assert journal.changes(project.project_dir, since, pin_of(project).root) == ([], True)


def test_another_projects_saves_are_not_listed(project, pin_of, tmp_path):
    other = pm.create_project("Other", base_dir=str(tmp_path))
    time.sleep(0.05)
    since = journal.baseline()
    with writing_as(eid()):
        save(other)
    assert journal.changes(project.project_dir, since, pin_of(project).root) == ([], True)


@pytest.mark.parametrize("where", ["alone", "before an edit", "between edits", "after an edit"])
def test_a_peers_save_makes_the_answer_uncertain(project, pin_of, where):
    save(project)
    time.sleep(0.05)
    since = journal.baseline()
    if where in ("between edits", "after an edit"):
        with writing_as(eid()):
            save(project)
    foreign_save(project)
    if where in ("before an edit", "between edits"):
        with writing_as(eid()):
            save(project)
    _entries, certain = journal.changes(project.project_dir, since, pin_of(project).root)
    assert certain is False


def test_a_peers_save_before_the_baseline_is_not_an_overlap(project, pin_of):
    save(project)
    foreign_save(project, mtime=time.time() - 30)
    since = journal.baseline()
    assert journal.changes(project.project_dir, since, pin_of(project).root) == ([], True)
    with writing_as(eid()):
        save(project)
    entries, certain = journal.changes(project.project_dir, since, pin_of(project).root)
    assert certain and len(entries) == 1


def _identity(number):
    return journal.Identity(number, 1, 0)


def _wrote(position, before, after):
    return journal.Entry(position, 0.0, before, after, True, {"kind": ""})


@pytest.mark.parametrize("entries, evicted, certain", [
    # The chain decides, not the files' times (all are after the baseline here).
    ([_wrote(1, _identity(0), _identity(1)), _wrote(3, _identity(1), _identity(2))], 0, True),
    ([_wrote(1, _identity(0), _identity(9)), _wrote(3, _identity(1), _identity(2))], 0, False),
    ([_wrote(3, _identity(1), _identity(2))], 0, False),                       # no history before it
    ([_wrote(1, _identity(0), _identity(1)), _wrote(3, _identity(1), _identity(2))], 3, False),  # let go
    ([_wrote(1, _identity(0), _identity(1)), _wrote(3, _identity(1), _identity(2))], 2, True),   # before it
    ([_wrote(3, journal.ABSENT, _identity(2))], 0, True),                      # created since
    ([_wrote(3, None, _identity(2))], 0, False),                               # not read
    ([_wrote(3, journal.ABSENT, None), _wrote(4, None, _identity(2))], 0, False),
])
def test_the_chain_of_entries_decides(entries, evicted, certain):
    def at(identity, mtime):
        return identity._replace(mtime_ns=mtime) if isinstance(identity, journal.Identity) else identity

    late = [e._replace(before=at(e.before, 10 ** 9), after=at(e.after, 10 ** 9)) for e in entries]
    since = journal.Baseline(2, 0.5)
    listed, answer = journal._judge(late, since, at(_identity(2), 10 ** 9), evicted)
    assert answer is certain
    assert [e.position for e in listed] == [e.position for e in late if e.position > 2]


def test_a_project_is_one_project_however_its_folder_is_spelled(project, pin_of, tmp_path):
    save(project)
    since = journal.baseline()
    with writing_as(eid()):
        save(project)
    spelled = os.path.join(project.project_dir, "..", os.path.basename(project.project_dir))
    if os.name == "nt":
        spelled = spelled.upper()
    entries, certain = journal.changes(spelled, since, pin_of(project).root)
    assert certain and kinds_of(entries) == ["edit"]


def test_a_log_being_written_is_never_let_go(project, monkeypatch, tmp_path):
    monkeypatch.setattr(journal, "MAX_PROJECTS", 1)
    root = os.path.join(project.project_dir, "project.json")
    ticket = journal.begin(project.project_dir, root)
    for name in ("B", "C"):
        save(pm.create_project(name, base_dir=str(tmp_path)))
    assert journal._key(project.project_dir) in journal._LOGS
    journal.end(ticket)
    save(pm.create_project("D", base_dir=str(tmp_path)))
    assert journal._key(project.project_dir) not in journal._LOGS and len(journal._LOGS) == 1


def test_an_overflowed_journal_is_uncertain(project, pin_of, monkeypatch):
    monkeypatch.setattr(journal, "MAX_ENTRIES", 3)
    save(project)
    since = journal.baseline()
    for _ in range(5):
        with writing_as(eid()):
            save(project)
    assert journal.changes(project.project_dir, since, pin_of(project).root)[1] is False


def test_an_old_entry_and_a_dropped_log_are_gaps(project, pin_of, monkeypatch, tmp_path):
    save(project)
    since = journal.baseline()
    with writing_as(eid()):
        save(project)
    pin = pin_of(project)
    monkeypatch.setattr(journal, "MAX_PROJECTS", 1)
    other = pm.create_project("Other", base_dir=str(tmp_path))
    save(other)
    assert len(journal._LOGS) == 1
    assert journal.changes(project.project_dir, since, pin.root)[1] is False
    monkeypatch.setattr(journal, "MAX_AGE_SEC", -1)
    since = journal.baseline()
    save(other)
    assert journal.changes(other.project_dir, since, pin_of(other).root)[1] is False


def test_a_journal_error_never_fails_a_save_and_leaves_a_gap(project, pin_of, monkeypatch):
    save(project)
    since = journal.baseline()
    monkeypatch.setattr(write_request, "current_writer", lambda: 1 / 0)
    save(project, "kept")
    assert pm.load_project(project.project_dir).name == "kept"
    monkeypatch.undo()
    assert journal._LOGS[journal._key(project.project_dir)].writing == 0
    assert journal.changes(project.project_dir, since, pin_of(project).root)[1] is False


@pytest.mark.parametrize("broken", ["begin", "stat"])
def test_a_save_survives_a_journal_that_cannot_start(project, monkeypatch, broken):
    if broken == "begin":
        monkeypatch.setattr(journal, "_key", lambda _p: 1 / 0)
    else:
        monkeypatch.setattr(journal, "identity_of", lambda _i: 1 / 0)
    save(project, "kept")
    assert pm.load_project(project.project_dir).name == "kept"


def test_a_failed_write_records_nothing_and_holds_no_one(project, pin_of, monkeypatch):
    time.sleep(0.05)
    since = journal.baseline()

    def refuse(_src, _dst):
        raise PermissionError("held")

    monkeypatch.setattr(pm, "atomic_replace", refuse)
    with pytest.raises(PermissionError):
        save(project)
    monkeypatch.undo()
    assert journal._LOGS[journal._key(project.project_dir)].writing == 0
    assert journal.changes(project.project_dir, since, pin_of(project).root) == ([], True)


def test_a_root_seen_before_its_entry_is_waited_for(project, pin_of):
    """The link can be taken between a save's replace and its entry."""
    save(project)
    since = journal.baseline()
    root = os.path.join(project.project_dir, "project.json")
    ticket = journal.begin(project.project_dir, root)
    foreign_save(project)  # the replace, its entry not yet made
    pin = pin_of(project)

    def finish():
        with writing_as(eid()):
            journal.record(ticket, bumped=True)

    timer = threading.Timer(0.15, finish)
    timer.start()
    entries, certain = journal.changes(project.project_dir, since, pin.root)
    timer.join()
    assert certain and kinds_of(entries) == ["edit"]


def test_the_wait_is_bounded_and_only_for_a_write_in_flight(project, pin_of):
    save(project)
    since = journal.baseline()
    foreign_save(project)
    pin = pin_of(project)
    started = time.monotonic()
    assert journal.changes(project.project_dir, since, pin.root, wait=5)[1] is False
    assert time.monotonic() - started < 1  # nothing in flight here: no wait
    ticket = journal.begin(project.project_dir, os.path.join(project.project_dir, "project.json"))
    foreign_save(project)
    pin = pin_of(project)
    started = time.monotonic()
    assert journal.changes(project.project_dir, since, pin.root, wait=0.2)[1] is False
    assert 0.15 < time.monotonic() - started < 2
    journal.end(ticket)


def test_a_silent_save_and_a_repair_are_recorded_as_such(project, pin_of):
    since = journal.baseline()
    save(project, bump_modified_at=False)
    root = os.path.join(project.project_dir, "project.json")
    data = json.load(open(root, encoding="utf-8"))
    with pm._project_commit_lock(project.project_dir):
        pm.write_project_root(project.project_dir, data, bumped=True, repair=True)
    entries, certain = journal.changes(project.project_dir, since, pin_of(project).root)
    assert certain
    assert [(entry.bumped, entry.writer["kind"]) for entry in entries] == [(False, ""), (True, "repair")]


# -- who wrote it -------------------------------------------------------------------------

def test_the_middleware_names_the_writer(monkeypatch):
    seen = []

    async def handler(request):
        seen.append(write_request.current_writer())
        return web.json_response({"ok": True})

    routes = _load_route_module(monkeypatch)
    app = web.Application(middlewares=[routes._project_error_middleware, routes._route_timing_middleware])
    for method, path in (("POST", f"{P}/scenes"), ("POST", f"{P}/assets/sync"), ("PUT", f"{P}/assets/bulk-move"),
                         ("GET", f"{P}/scenes")):
        app.router.add_route(method, path, handler)
    page, edit = eid(), eid()
    headers = {write_request.EDIT_HEADER: edit, write_request.PAGE_HEADER: page,
               write_request.BEFORE_HEADER: "c1.0123456789ab.7.0badcafe"}

    async def go():
        async with TestClient(TestServer(app)) as client:
            base = "/sonder-editor/project/p"
            await client.post(f"{base}/scenes", headers=headers, json={})
            await client.post(f"{base}/scenes", json={})
            await client.post(f"{base}/assets/sync", headers=headers, json={})
            await client.put(f"{base}/assets/bulk-move", headers=headers, json={})
            await client.get(f"{base}/scenes", headers=headers)
            await client.post(f"{base}/scenes", headers={**headers, write_request.BEFORE_HEADER: "a/b"}, json={})

    asyncio.run(go())
    nobody = {"kind": "", "page_id": "", "edit_id": "", "before": ()}
    mine = {"kind": "edit", "page_id": page, "edit_id": edit}
    assert seen == [{**mine, "before": ("c1.0123456789ab.7.0badcafe",)},
                    {"kind": "client", "page_id": "", "edit_id": "", "before": ()},
                    nobody, nobody, nobody, {**mine, "before": ()}]
    assert write_request.current_writer() == nobody


def test_a_real_request_reaches_the_journal_with_its_writer(tmp_path, monkeypatch):
    """The route middleware, the pool thread the save runs on, and the journal."""
    routes = _load_route_module(monkeypatch)
    import sys
    package = routes.__name__.rsplit(".", 1)[0]
    mods = {name: sys.modules[f"{package}.{name}"] for name in ("project_manager", "project_commit_journal")}
    its_journal, its_pm = mods["project_commit_journal"], mods["project_manager"]
    its_journal.reset_for_tests()
    project = its_pm.create_project("Routed", base_dir=str(tmp_path))
    monkeypatch.setattr(routes, "_configured_base_dir", lambda: str(tmp_path), raising=False)
    page, edit = eid(), eid()

    async def handler(request):
        def commit():
            live = its_pm.load_project(project.project_dir)
            live.name = "renamed"
            its_pm.save_project(live)
        await routes.run_project_io(commit)
        return web.json_response({"ok": True})

    app = web.Application(middlewares=[routes._project_error_middleware, routes._route_timing_middleware])
    app.router.add_route("POST", f"{P}/scenes", handler)
    since = its_journal.baseline()

    async def go():
        async with TestClient(TestServer(app)) as client:
            reply = await client.post("/sonder-editor/project/p/scenes", json={}, headers={
                write_request.EDIT_HEADER: edit, write_request.PAGE_HEADER: page})
            assert reply.status == 200

    asyncio.run(go())
    root = its_journal.identity_of(os.stat(os.path.join(project.project_dir, "project.json")))
    entries, certain = its_journal.changes(project.project_dir, since, root)
    assert certain
    assert [(e.writer["kind"], e.writer["page_id"], e.writer["edit_id"], e.bumped) for e in entries] == [
        ("edit", page, edit, True)]


def test_the_before_header_takes_only_submission_ids_and_is_bounded():
    assert write_request.parse_before("c1.a.1.b, c1.a.2.c") == ("c1.a.1.b", "c1.a.2.c")
    assert write_request.parse_before(",".join(["a"] * 9)) == ()
    assert write_request.parse_before("c1.A") == () and write_request.parse_before(None) == ()


def test_which_run_reading_writes_are_nobodys_edit():
    assert registry.UNAUTHORED_RUN_READING == {f"POST {P}/assets/sync", f"POST {P}/queue/mutations"}
    assert registry.UNAUTHORED_RUN_READING <= {k for k, r in registry.ROUTES.items() if r.run_reads}
    assert not registry.authored_run_write(f"POST {P}/assets/sync")
    assert registry.authored_run_write(f"POST {P}/scenes")
    assert not registry.authored_run_write(f"PUT {P}/assets/bulk-move")
    # A job another window stages is its edit (contract 6); removing jobs is not told.
    assert registry.authored_run_write(f"POST {P}/queue")
    assert registry.authored_run_write(f"POST {P}/queue/batch")
    assert not registry.authored_run_write(f"POST {P}/queue/mutations")


# -- what a run is told ---------------------------------------------------------------------

def hello(surface="canvas"):
    return runs.cutoff_hello("", "", (), surface)


def events():
    seen = []
    runs.add_cutoff_listener(seen.append)
    return seen


def told(seen):
    return [(e["page_id"], e["submission"], e["prompt_id"], e["kinds"]) for e in seen if e["type"] == "overlap"]


def stamped(sub_id="", p=1):
    return {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": "P"},
                     "_meta": {"sonder_cutoff": {"p": p, **({"id": sub_id} if sub_id else {})}}}}


def sealed(origin, edits=(), prompt_id="pr"):
    sub = origin["ids"][0]
    items = [{"id": e, "kind": "write", "label": "clip move", "state": "sent", "project_dir": "d", "project": "P"}
             for e in edits]
    assert runs.cutoff_items(origin["page_id"], sub, items) == "ok"
    runs.bind_cutoff(prompt_id, stamped(sub))
    return sub


def entry(page="", edit="", kind="edit", bumped=True, before=(), position=10):
    return journal.Entry(position, 0.0, None, None, bumped,
                         {"kind": kind, "page_id": page, "edit_id": edit or eid(), "before": tuple(before)})


def test_each_kind_of_writer():
    origin, window, app = hello(), hello(), hello("app")
    mine = eid()
    sub = sealed(origin, [mine])
    page = origin["page_id"]

    def kind(*args, **kwargs):
        with runs._LOCK:
            return runs._overlap_kind_locked(runs._CUTOFF_SUBMISSIONS[sub], entry(*args, **kwargs))

    # Not told.
    assert kind(page, mine) == ""
    assert kind(page, mine, kind="repair") == ""                # a repair the run waited for
    assert kind(window["page_id"], bumped=False) == ""          # a silent save
    assert kind(kind="") == ""                                  # a take, a job change, a sync
    assert kind(page, before=[sub]) == ""                       # work continued from before the run
    # Told.
    assert kind(page) == "after_click"
    assert kind(page, before=["c1.other"]) == "after_click"
    assert kind(window["page_id"]) == "window"
    assert kind(window["page_id"], mine) == "window"            # an id is the page's own
    assert kind(window["page_id"], before=[sub]) == "window"    # only a run's own page may say so
    assert kind(eid()) == "window"                              # a page with no channel
    assert kind(app["page_id"]) == "app"
    assert kind(kind="client") == "client"
    assert kind(kind="repair") == kind(window["page_id"], kind="repair") == "repair"


def test_another_app_page_is_another_window_to_an_app():
    origin, other = hello("app"), hello("app")
    sub = sealed(origin)
    with runs._LOCK:
        assert runs._overlap_kind_locked(runs._CUTOFF_SUBMISSIONS[sub], entry(other["page_id"])) == "window"


def test_an_invited_tabs_cutoff_is_its_answer():
    origin, tab = hello(), hello("tab")
    sub = sealed(origin)
    runs._CUTOFF_SUBMISSIONS[sub]["invites"][tab["page_id"]] = runs._new_invite(
        tab["page_id"], "h", "P", {"pages": {}, "label": ""}, 0.0)
    listed = eid()
    before_answer = journal.Baseline(20, 0.0)
    assert runs.cutoff_join(tab["page_id"], sub, [{"id": listed, "state": "sent"}], baseline=before_answer) == "ok"
    record = runs._CUTOFF_SUBMISSIONS[sub]
    with runs._LOCK:
        def kind(*args, **kwargs):
            return runs._overlap_kind_locked(record, entry(tab["page_id"], *args, **kwargs))
        assert kind(listed, position=30) == ""
        assert kind(position=20) == ""            # saved before the tab answered: not later than the run
        assert kind(position=21) == "after_click"


def test_only_the_origin_page_is_told_and_once_per_kind():
    seen = events()
    origin, window = hello(), hello()
    sub = sealed(origin)
    assert runs.cutoff_note_overlap(sub, [], True) == []
    assert runs.cutoff_note_overlap(sub, [entry(window["page_id"])], True) == ["window"]
    runs.cutoff_note_overlap(sub, [entry(window["page_id"])], True)
    assert told(seen) == [(origin["page_id"], sub, "pr", ["window"])]
    runs.cutoff_note_overlap(sub, [], False)
    assert told(seen)[1:] == [(origin["page_id"], sub, "pr", ["unknown", "window"])]


def test_a_run_with_no_page_or_that_ended_is_not_told():
    seen = events()
    runs.bind_cutoff("pr", stamped(p=0))
    sub = runs.cutoff_binding("pr", EDITOR)["submission"]
    assert runs.cutoff_overlap_baseline(sub) == (False, None)
    assert runs.cutoff_note_overlap(sub, [], False) == []
    assert runs.cutoff_note_overlap("c1.gone", [], False) == []
    assert told(seen) == []


def test_the_baseline_is_when_the_run_first_reached_the_server():
    origin = hello()
    listed, put_first, nothing_pending = origin["ids"][:3]
    early = journal.baseline()
    journal._POSITION[0] = 7  # saved while the list's projects resolved
    runs.cutoff_items(origin["page_id"], listed, [], baseline=early)
    runs.bind_cutoff("pr", stamped(listed))
    assert runs.cutoff_overlap_baseline(listed) == (True, early)
    runs.bind_cutoff("pr2", stamped(put_first))
    runs.bind_cutoff("pr3", stamped(nothing_pending, p=0))
    journal._POSITION[0] = 9
    runs.cutoff_items(origin["page_id"], put_first, [])
    assert runs.cutoff_overlap_baseline(put_first)[1].position == 7
    assert runs.cutoff_overlap_baseline(nothing_pending)[1].position == 7


def test_a_generates_baseline_is_its_click_however_late_its_first_put():
    origin = hello("app")
    quiet, listed, dropped = origin["ids"][:3]
    for sub in (quiet, listed, dropped):
        runs.cutoff_clicked(sub)
    journal._POSITION[0] = 5  # saved while another Generate had the turn
    runs.cutoff_clicked(quiet)  # only the first counts
    runs.bind_cutoff("pr", stamped(quiet, p=0))
    runs.cutoff_items(origin["page_id"], listed, [], kind="sdk")
    assert runs.cutoff_overlap_baseline(quiet)[1].position == 0
    assert runs._CUTOFF_SUBMISSIONS[listed]["baseline"].position == 0
    runs.cutoff_hold(dropped)
    runs.cutoff_unhold(dropped)  # refused before it was put
    assert not runs._CUTOFF_CLICKED
    for unknown in ("", None, "c1.gone", origin["ids"][3] + "x"):
        runs.cutoff_clicked(unknown)
    assert not runs._CUTOFF_CLICKED


def test_the_clicked_generates_are_bounded(monkeypatch):
    monkeypatch.setattr(runs, "CUTOFF_MAX_CLICKED", 2)
    ids = hello("app")["ids"][:3]
    for sub in ids:
        runs.cutoff_clicked(sub)
    assert list(runs._CUTOFF_CLICKED) == ids[1:]


@pytest.mark.parametrize("method", ["generate", "run_branch"])
def test_a_generate_and_a_branch_mark_the_click_before_they_wait(monkeypatch, method):
    import types
    from server import sdk_runner
    sub = hello("app")["ids"][0]
    seen = []

    async def waits(*_a, **_k):
        seen.append(list(runs._CUTOFF_CLICKED))
        raise RuntimeError("stop")

    monkeypatch.setattr(sdk_runner.asyncio, "to_thread", waits)
    runner = types.SimpleNamespace(_remember_loop=lambda: None, _check_not_uninstalling=lambda: None,
                                   _generating=0, _generate=waits)
    session = types.SimpleNamespace(cancel_epoch=0, wait_cancel_epoch=0, template_id="t", generating=0)
    args = {"target": "4"} if method == "run_branch" else {}
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(getattr(sdk_runner.SdkRunner, method)(
            runner, session, tab_session_id="tab", cutoff={"submission": sub, "pending": False}, **args))
    assert seen == [[sub]] and session.generating == 0


# A mounted tab's View pane Run with nothing pending: the canvas page posts it.

RECEIPT = "aaaaaaaa-1111-4111-8111-000000000009"


def pressed_in_tab(canvas, tab, clicked, sub_id=None, prompt_id="pr"):
    assert runs.register_receipt(RECEIPT, ("host", "P", "h"), purpose="branch",
                                 pressed=(tab["page_id"], clicked))[0] == runs.REGISTER_OK
    prompt = stamped(canvas["ids"][0] if sub_id is None else sub_id, p=0)
    prompt[EDITOR]["_meta"]["sonder_receipt"] = RECEIPT
    runs.bind_cutoff(prompt_id, prompt)
    return runs.cutoff_binding(prompt_id, EDITOR)["submission"]


@pytest.mark.parametrize("server_made", [False, True])
def test_a_run_pressed_in_a_tab_is_told_there_and_counts_from_its_click(server_made):
    seen = events()
    canvas, tab = hello("canvas"), hello("tab")
    clicked = journal.baseline()
    journal._POSITION[0] = 8  # saved elsewhere while the request waited for the canvas
    sub = pressed_in_tab(canvas, tab, clicked, sub_id="" if server_made else None)
    assert runs.cutoff_overlap_baseline(sub) == (True, clicked)
    runs.cutoff_note_overlap(sub, [entry(eid(), position=4)], True)
    assert told(seen) == [(tab["page_id"], sub, "pr", ["window"])]
    with runs._LOCK:
        assert [e for e in runs._pin_restate_locked(tab["page_id"]) if e["type"] == "overlap"]
        assert not [e for e in runs._pin_restate_locked(canvas["page_id"]) if e["type"] == "overlap"]


def test_the_canvas_pages_saves_up_to_its_put_are_not_later_than_a_tabs_run():
    canvas, tab = hello("canvas"), hello("tab")
    clicked = journal.baseline()
    journal._POSITION[0] = 8
    sub = pressed_in_tab(canvas, tab, clicked)
    page = canvas["page_id"]
    assert runs.cutoff_note_overlap(sub, [entry(page, position=8)], True) == []
    assert runs.cutoff_note_overlap(sub, [entry(page, position=9)], True) == ["after_click"]


def test_an_ordinary_run_and_a_used_receipt_keep_the_posting_page():
    canvas, tab = hello("canvas"), hello("tab")
    clicked = journal.baseline()
    journal._POSITION[0] = 8
    first = pressed_in_tab(canvas, tab, clicked)
    runs.bind_queued("pr", {EDITOR: {"class_type": "SonderEditor", "inputs": {},
                                     "_meta": {"sonder_receipt": RECEIPT}}}, [EDITOR])
    again = stamped(canvas["ids"][1], p=0)
    again[EDITOR]["_meta"]["sonder_receipt"] = RECEIPT  # a replay of that prompt
    runs.bind_cutoff("pr2", again)
    second = runs.cutoff_binding("pr2", EDITOR)["submission"]
    assert first != second
    assert runs.cutoff_overlap_baseline(second)[1].position == 8
    with runs._LOCK:
        assert runs._told_page_locked(runs._CUTOFF_SUBMISSIONS[second]) == canvas["page_id"]


def test_the_channel_takes_the_baseline_before_it_resolves(monkeypatch):
    async def go():
        state = {"page_id": "", "conn": None}
        ready = (await cutoff_channel._handle({"type": "cutoff_hello", "surface": "tab"}, state, None))[0]

        async def resolve(_project):
            journal._POSITION[0] = 9  # another window saved while the list's project resolved
            return None

        await cutoff_channel._handle(
            {"type": "cutoff_items", "seq": 1, "submission": ready["ids"][0],
             "items": [{"id": eid(), "state": "sent", "project": "P"}]}, state, resolve)
        return state["page_id"], ready["ids"][0]

    page, sub = asyncio.run(go())
    assert runs._CUTOFF_PAGES[page]["surface"] == "tab"
    assert runs.cutoff_overlap_baseline(sub)[1].position == 0
    assert journal.baseline().position == 9


@pytest.mark.parametrize("surface", ["window", "", None, ["tab"], 5])
def test_an_unknown_surface_is_ignored(surface):
    page = runs.cutoff_hello("", "", (), surface)["page_id"]
    assert runs._CUTOFF_PAGES[page]["surface"] == ""


def test_the_event_is_shaped_for_the_page_and_restated_to_its_origin_only():
    seen = events()
    origin, tab = hello(), hello("tab")
    sub = sealed(origin)
    runs._CUTOFF_SUBMISSIONS[sub]["invites"][tab["page_id"]] = runs._new_invite(
        tab["page_id"], "h", "P", {"pages": {}, "label": ""}, 0.0)
    runs.cutoff_note_overlap(sub, [entry(eid())], False)
    event = [e for e in seen if e["type"] == "overlap"][0]
    assert cutoff_channel._event_message(event) == {
        "type": "cutoff_overlap", "submission": sub, "prompt_id": "pr", "kinds": ["unknown", "window"]}
    with runs._LOCK:
        assert [e["type"] for e in runs._pin_restate_locked(origin["page_id"]) if e["type"] == "overlap"]
        assert not [e for e in runs._pin_restate_locked(tab["page_id"]) if e["type"] == "overlap"]


# -- end to end, over a real project, pin store and Editor -------------------------------------

def _world(tmp_path, monkeypatch):
    import importlib
    from test_editor_node import TEST_PACKAGE
    mods = _editor_world(tmp_path, monkeypatch)
    for name in ("project_commit_journal", "write_request", "project_commit"):
        setattr(mods, name, importlib.import_module(f"{TEST_PACKAGE}.server.{name}"))
    mods.project_commit_journal.reset_for_tests()
    return mods


def _bind(mods, page, items=None):
    sub = page["ids"][0]
    prompt = {EDITOR: {"class_type": "SonderEditor", "inputs": {"project": mods.folder},
                       "_meta": {"sonder_cutoff": {"id": sub, "p": 0 if items is None else 1}}}}
    if items is not None:
        mods.runs.cutoff_items(page["page_id"], sub, items)
    mods.runs.bind_cutoff("pr-1", prompt)
    return sub, prompt


def _save_as(mods, page_id="", edit_id="", run_write=True, mutate=None, **kwargs):
    wr = mods.write_request
    token = wr.bind_run_write() if run_write else None
    parsed = wr.parse_edit(edit_id or eid(), page_id) if page_id else None
    edit_token = wr.bind_edit(parsed)
    try:
        live = mods.pm.load_project(mods.project_dir)
        (mutate or (lambda p: setattr(p, "name", eid())))(live)
        mods.pm.save_project(live, **kwargs)
        if parsed is not None:
            handle = mods.runs.cutoff_attempt_begin(parsed)
            mods.runs.record_edit_committed(parsed)
            mods.runs.cutoff_attempt_end(handle, 200, "")
    finally:
        wr.reset_edit(edit_token)
        wr.reset_run_write(token)


def _pending(mods, edit_id):
    return [{"id": edit_id, "kind": "write", "label": "clip move", "state": "sent",
             "project_dir": mods.cutoff.canonical_dir(mods.project_dir), "project": mods.folder}]


def test_another_windows_edit_is_in_the_render_and_only_the_run_page_is_told(tmp_path, monkeypatch):
    mods = _world(tmp_path, monkeypatch)
    origin = mods.runs.cutoff_hello("", "", (), "canvas")
    window = mods.runs.cutoff_hello("", "", (), "canvas")
    seen = []
    mods.runs.add_cutoff_listener(seen.append)
    mine = eid()
    sub, prompt = _bind(mods, origin, _pending(mods, mine))
    mods.cutoff.pin_work_once()
    assert mods.runs.cutoff_pin_state()[sub]["pins"] == {}  # still waits for this page's edit
    _save_as(mods, window["page_id"], mutate=lambda p: setattr(
        p.get_scene("scene-1").clips[0], "timeline_start_frame", 7))
    _save_as(mods, origin["page_id"], mine)
    mods.cutoff.pin_work_once()
    _save_as(mods, window["page_id"])  # after the pin: neither rendered nor told
    _result, rendered = _run_editor(mods, prompt, "pr-1", monkeypatch)
    assert rendered == {"user-clip": 7}
    assert told(seen) == [(origin["page_id"], sub, "pr-1", ["window"])]
    # Said before the pin, and nowhere in what ComfyUI keeps.
    types = [e["type"] for e in seen]
    assert types.index("overlap") < types.index("pinned")
    assert "overlap" not in json.dumps(prompt)
    mods.runs.release_cutoff_prompts(["pr-1"])
    mods.cutoff.pin_work_once()
    mods.runs.reset_for_tests()


def test_check_and_repair_is_told(tmp_path, monkeypatch):
    """The real repair, on a project with a damaged History, between the Run and its pin."""
    import importlib
    from test_editor_node import TEST_PACKAGE
    from test_project_repair import component, damage, make
    mods = _world(tmp_path, monkeypatch)
    repair = importlib.import_module(f"{TEST_PACKAGE}.server.project_repair")
    project_dir = str(make(tmp_path))
    origin = mods.runs.cutoff_hello("", "", (), "canvas")
    since = mods.project_commit_journal.baseline()
    damage(component(project_dir, "prompt_history"), "absent")
    report = repair.inspect_storage(project_dir)
    assert report["status"] == "damaged"
    repair.repair_storage(project_dir, report["digest"])
    root = mods.project_commit_journal.identity_of(os.stat(os.path.join(project_dir, "project.json")))
    entries, certain = mods.project_commit_journal.changes(project_dir, since, root)
    sub = origin["ids"][0]
    mods.runs.bind_cutoff("pr-1", stamped(sub, p=0))
    assert mods.runs.cutoff_note_overlap(sub, entries, certain) == ["repair"]
    mods.runs.reset_for_tests()


@pytest.mark.parametrize("what", ["nothing", "silent", "take", "claim", "own", "not read"])
def test_what_a_run_is_not_told(tmp_path, monkeypatch, what):
    mods = _world(tmp_path, monkeypatch)
    origin = mods.runs.cutoff_hello("", "", (), "canvas")
    window = mods.runs.cutoff_hello("", "", (), "canvas")
    seen = []
    mods.runs.add_cutoff_listener(seen.append)
    if what == "claim":
        live = mods.pm.load_project(mods.project_dir)
        live.generation_queue.append(mods.state.GenerationJob(job_id="job-1", scene_id="scene-1"))
        mods.pm.save_project(live)
    time.sleep(0.05)
    mine = eid()
    sub, _prompt = _bind(mods, origin, _pending(mods, mine))
    if what == "silent":
        _save_as(mods, window["page_id"], bump_modified_at=False)
    elif what == "take":
        produced = mods.pm.load_project(mods.project_dir)
        base, before = produced.modified_at, mods.project_commit.snapshot_item_ids(produced)
        produced.add_asset(mods.state.Asset(asset_id="a1", asset_type="video", path="media/take.mp4"))
        mods.project_commit.save_generated_project(
            produced, base, created_ids=mods.project_commit.created_ids_since(before, produced))
        assert any(a.asset_id == "a1" for a in mods.pm.load_project(mods.project_dir).assets)
    elif what == "claim":
        assert mods.project_commit.claim_queue_job(mods.project_dir, ["job-1"])[0] == "job-1"
    elif what == "not read":
        _save_as(mods, run_write=False)
    _save_as(mods, origin["page_id"], mine)
    mods.cutoff.pin_work_once()
    assert mods.runs.cutoff_pin_state()[sub]["pins"]
    assert told(seen) == []
    mods.runs.release_cutoff_prompts(["pr-1"])
    mods.cutoff.pin_work_once()
    mods.runs.reset_for_tests()


@pytest.mark.parametrize("what, kinds", [
    ("own later edit", ["after_click"]), ("peer", ["unknown"]), ("client", ["client"]), ("nothing", [])])
def test_a_run_with_nothing_pending(tmp_path, monkeypatch, what, kinds):
    """Pinned as soon as it binds; what lands between the bind and the worker's link."""
    mods = _world(tmp_path, monkeypatch)
    origin = mods.runs.cutoff_hello("", "", (), "canvas")
    seen = []
    mods.runs.add_cutoff_listener(seen.append)
    time.sleep(0.05)
    sub, _prompt = _bind(mods, origin)
    if what == "own later edit":
        _save_as(mods, origin["page_id"])
    elif what == "client":
        _save_as(mods)
    elif what == "peer":
        time.sleep(0.05)
        foreign_save(mods)
    mods.cutoff.pin_work_once()
    assert mods.runs.cutoff_pin_state()[sub]["pins"]
    assert [k for _p, _s, _q, k in told(seen)] == ([kinds] if kinds else [])
    mods.runs.release_cutoff_prompts(["pr-1"])
    mods.cutoff.pin_work_once()
    mods.runs.reset_for_tests()


def test_a_failure_to_check_never_fails_the_pin(tmp_path, monkeypatch):
    mods = _world(tmp_path, monkeypatch)
    origin = mods.runs.cutoff_hello("", "", (), "canvas")
    sub, _prompt = _bind(mods, origin)
    monkeypatch.setattr(mods.project_commit_journal, "changes", lambda *_a, **_k: 1 / 0)
    mods.cutoff.pin_work_once()
    assert mods.runs.cutoff_pin_state()[sub]["pins"]
    mods.runs.release_cutoff_prompts(["pr-1"])
    mods.cutoff.pin_work_once()
    mods.runs.reset_for_tests()
