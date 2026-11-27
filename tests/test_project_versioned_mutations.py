"""A stale client precondition is refused by default, and rebased only for the queue.

`_apply_project_versioned_sync` used to swallow the `ProjectVersionConflict` its own
initial load raised, which is the client's `If-Match` failure and nothing else. That is
correct only where an operation is addressed by durable identity and is idempotent —
true of the queue routes it was written for, false in general.
"""
import asyncio
import json
import logging
from pathlib import Path

import pytest

from test_project_mutation_pipeline_backend import (
    DummyRequest, _load_route_module, _route_handler)
from server import project_manager as pm


def _project_overtaken_by_another_writer(tmp_path):
    """Return (project_dir_name, version the client still believes in)."""
    project = pm.create_project("Versioned", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    stale_version = str(project.modified_at)

    other = pm.load_project(project_dir)
    other.name = "Moved on"
    pm.save_project(other, notify=False)
    assert str(pm.load_project(project_dir).modified_at) != stale_version

    return project_dir, Path(project_dir).name, stale_version


def test_stale_precondition_is_refused_rather_than_rebased(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name, stale_version = _project_overtaken_by_another_writer(tmp_path)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    reached = []

    def apply_fn(loaded):
        reached.append(str(loaded.name))
        loaded.name = "Applied against a document the caller never saw"
        return True, {}

    request = DummyRequest(match_info={"project_id": dir_name},
                           method="POST", headers={"If-Match": stale_version})

    with pytest.raises(routes.ProjectVersionConflict):
        routes._apply_project_versioned_sync(request, apply_fn)

    # The point of the refusal: the mutation never ran, so it could not resolve a
    # position or an id against state the caller had not seen.
    assert reached == []
    assert pm.load_project(project_dir).name == "Moved on"


def test_queue_mutations_still_rebase_a_stale_precondition(tmp_path, monkeypatch):
    """Preserve 5eab30c: coalesced queue gestures legitimately lag their own write."""
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name, stale_version = _project_overtaken_by_another_writer(tmp_path)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    reached = []

    def apply_fn(loaded):
        reached.append(str(loaded.name))
        loaded.name = "Rebased"
        return True, {}

    request = DummyRequest(match_info={"project_id": dir_name},
                           method="POST", headers={"If-Match": stale_version})

    project, _payload = routes._commit_registered_write(
        request, "POST /sonder-editor/project/{project_id}/queue/mutations", apply_fn)

    assert reached == ["Moved on"], "queue path must rebase onto the newer document"
    assert pm.load_project(project_dir).name == "Rebased"
    assert project is not None


def test_a_cas_retry_remembers_the_object_that_committed(tmp_path, monkeypatch):
    """The version header must name the object that committed, not the first load.

    `_load_project_from_request` already remembers the object it loaded, so a test
    without a retry proves nothing — it passes with or without the helper's own
    `_remember_request_project`. Only a real CAS retry discriminates, because the
    reload goes through `load_project` directly and remembers nothing.
    """
    routes = _load_route_module(monkeypatch)
    project = pm.create_project("Retried", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    real_save = routes.save_project
    saves = []

    def save_losing_the_first_race(saved, **kwargs):
        saves.append(saved)
        if len(saves) == 1:
            # Another writer lands between this load and this commit, so the real
            # compare-and-swap below refuses and the helper must reload and retry.
            other = pm.load_project(project_dir)
            other.name = "Concurrent"
            pm.save_project(other, notify=False)
        return real_save(saved, **kwargs)

    monkeypatch.setattr(routes, "save_project", save_losing_the_first_race)
    seen = []

    def apply_fn(loaded):
        seen.append(loaded)
        loaded.name = "Committed"
        return True, {}

    request = DummyRequest(match_info={"project_id": Path(project_dir).name}, method="POST")
    committed, _payload = routes._apply_project_versioned_sync(
        request, apply_fn, addressing="identity")

    assert len(saves) == 2, "the first commit must have been refused by the CAS"
    assert len(seen) == 2, "the mutation must re-run against the reloaded document"
    assert committed is seen[-1]
    assert request.get("sonder_editor_project") is committed
    # The discriminating assertion: without the helper's own remember, the request
    # would still hold the object the initial load stamped on it.
    assert request.get("sonder_editor_project") is not seen[0]
    assert pm.load_project(project_dir).name == "Committed"


def test_a_positional_caller_cannot_acquire_a_retry_by_omission(tmp_path, monkeypatch):
    """`addressing` sets both re-application policies, so neither is opt-out."""
    routes = _load_route_module(monkeypatch)
    project = pm.create_project("Positional", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    real_save = routes.save_project
    saves = []

    def save_losing_the_first_race(saved, **kwargs):
        saves.append(saved)
        if len(saves) == 1:
            other = pm.load_project(project_dir)
            other.name = "Concurrent"
            pm.save_project(other, notify=False)
        return real_save(saved, **kwargs)

    monkeypatch.setattr(routes, "save_project", save_losing_the_first_race)
    seen = []

    def apply_fn(loaded):
        seen.append(loaded)
        loaded.name = "Committed"
        return True, {}

    request = DummyRequest(match_info={"project_id": Path(project_dir).name}, method="POST")

    # Default addressing is positional: the conflict surfaces instead of the
    # operation being re-resolved against a document the caller never saw.
    with pytest.raises(routes.ProjectVersionConflict):
        routes._apply_project_versioned_sync(request, apply_fn)

    assert len(seen) == 1, "a positional mutation must not be re-applied"
    assert pm.load_project(project_dir).name == "Concurrent"


def test_addressing_rejects_an_unknown_policy(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    with pytest.raises(ValueError, match="addressing"):
        routes._apply_project_versioned_sync(
            DummyRequest(match_info={"project_id": "x"}), lambda p: (False, {}),
            addressing="whatever")


# ---------------------------------------------------------------------------
# Route-level regressions for the handlers phase 3 left without a precondition.
# ---------------------------------------------------------------------------

def _project_with_scenes(tmp_path, *names):
    from server.timeline_state import Scene
    project = pm.create_project("Concurrent", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    for name in names:
        loaded = pm.load_project(project_dir)
        loaded.add_scene(Scene(name=name))
        pm.save_project(loaded, notify=False)
    ids = {scene.name: scene.scene_id for scene in pm.load_project(project_dir).scenes}
    return project_dir, Path(project_dir).name, ids


def test_concurrent_deletes_of_different_scenes_both_survive(tmp_path, monkeypatch):
    """The regression phase 3 introduced: both requests returned 200, one was lost."""
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name, ids = _project_with_scenes(tmp_path, "scene-A", "scene-B")
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    delete = _route_handler(
        routes, "DELETE", "/sonder-editor/project/{project_id}/scenes/{scene_id}")

    async def run():
        async def delete_one(name):
            return await delete(DummyRequest(
                match_info={"project_id": dir_name, "scene_id": ids[name]}, method="DELETE"))
        return await asyncio.gather(delete_one("scene-A"), delete_one("scene-B"))

    responses = asyncio.run(run())

    assert [response.status for response in responses] == [200, 200]
    assert [scene.name for scene in pm.load_project(project_dir).scenes] == [], (
        "a delete that reported success was discarded by the other writer")


def test_concurrent_duplicates_do_not_collide_on_the_copy_name(tmp_path, monkeypatch):
    """Each attempt re-resolves the unique name against whatever landed meanwhile."""
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name, ids = _project_with_scenes(tmp_path, "Source")
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    duplicate = _route_handler(
        routes, "POST", "/sonder-editor/project/{project_id}/scenes/{scene_id}/duplicate")

    async def run():
        async def duplicate_once():
            return await duplicate(DummyRequest(
                match_info={"project_id": dir_name, "scene_id": ids["Source"]}, method="POST"))
        return await asyncio.gather(duplicate_once(), duplicate_once())

    responses = asyncio.run(run())

    assert [response.status for response in responses] == [201, 201]
    names = [scene.name for scene in pm.load_project(project_dir).scenes]
    assert sorted(names) == ["Source", "Source (copy)", "Source (copy) 2"], names
    scene_ids = [scene.scene_id for scene in pm.load_project(project_dir).scenes]
    assert len(set(scene_ids)) == len(scene_ids), "duplicate minted a colliding scene id"


def _project_with_linked_scene(tmp_path):
    """A saved project whose one scene links a clip to its audio, with fields
    from a newer version on the clip, the track, the group and a group item."""
    from server.timeline_state import Scene

    project = pm.create_project("Linked", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    loaded = pm.load_project(project_dir)
    loaded.add_scene(Scene.from_dict({
        "scene_id": "source", "name": "Source", "duration_frames": 48,
        "clips": [{"clip_id": "clip-1", "timeline_start_frame": 0, "timeline_end_frame": 24,
                   "future_clip_field": "kept"}],
        "audio_tracks": [{"track_id": "track-1", "timeline_start_frame": 0, "timeline_end_frame": 24,
                          "future_track_field": "kept"}],
        "linked_item_groups": [{"group_id": "g-1", "future_group_field": "kept", "items": [
            {"type": "clip", "id": "clip-1", "future_ref_field": "kept"},
            {"type": "audio", "id": "track-1"},
        ]}],
    }))
    pm.save_project(loaded, notify=False)
    return project_dir, Path(project_dir).name


def _copy_of(project, source_id="source"):
    copies = [scene for scene in project.scenes if scene.scene_id != source_id]
    assert len(copies) == 1, [scene.name for scene in project.scenes]
    return copies[0].to_dict()


def test_a_duplicate_keeps_its_links_and_fields_from_a_newer_version_through_save_and_load(
        tmp_path, monkeypatch):
    """The copy's ids are minted before the scene is built, so the unknown-field
    overlay can still match its records by id after the copy is saved."""
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name = _project_with_linked_scene(tmp_path)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))
    duplicate = _route_handler(
        routes, "POST", "/sonder-editor/project/{project_id}/scenes/{scene_id}/duplicate")

    response = asyncio.run(duplicate(DummyRequest(
        match_info={"project_id": dir_name, "scene_id": "source"}, method="POST")))
    assert response.status == 201

    reloaded = pm.load_project(project_dir)
    copy = _copy_of(reloaded)
    clip, track = copy["clips"][0], copy["audio_tracks"][0]
    assert clip["clip_id"] != "clip-1" and track["track_id"] != "track-1"
    assert clip["future_clip_field"] == "kept"
    assert track["future_track_field"] == "kept"
    [group] = copy["linked_item_groups"]
    assert group["group_id"] != "g-1"
    assert group["future_group_field"] == "kept"
    assert [(item["type"], item["id"]) for item in group["items"]] == [
        ("clip", clip["clip_id"]), ("audio", track["track_id"])]
    assert group["items"][0]["future_ref_field"] == "kept"
    source = reloaded.get_scene("source").to_dict()
    assert source["linked_item_groups"][0]["items"] == [
        {"type": "clip", "id": "clip-1", "future_ref_field": "kept"},
        {"type": "audio", "id": "track-1"}]


def test_a_duplicate_retried_after_a_lost_race_links_the_ids_of_the_attempt_that_landed(
        tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name = _project_with_linked_scene(tmp_path)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    real_save = routes.save_project
    attempts = []

    def save_losing_the_first_race(saved, **kwargs):
        # A load may also save (a load repair); only a save carrying the copy
        # is a duplicate attempt.
        if len(saved.scenes) < 2:
            return real_save(saved, **kwargs)
        attempts.append(_copy_of(saved))
        if len(attempts) == 1:
            other = pm.load_project(project_dir)
            other.name = "Moved on"
            pm.save_project(other, notify=False)
        return real_save(saved, **kwargs)

    monkeypatch.setattr(routes, "save_project", save_losing_the_first_race)
    duplicate = _route_handler(
        routes, "POST", "/sonder-editor/project/{project_id}/scenes/{scene_id}/duplicate")

    response = asyncio.run(duplicate(DummyRequest(
        match_info={"project_id": dir_name, "scene_id": "source"}, method="POST")))

    assert response.status == 201
    assert len(attempts) == 2, "the first commit should have lost the race and retried"
    assert attempts[0]["clips"][0]["clip_id"] != attempts[1]["clips"][0]["clip_id"], (
        "each attempt mints its own ids")
    reloaded = pm.load_project(project_dir)
    assert reloaded.name == "Moved on"
    landed = _copy_of(reloaded)
    assert landed["clips"][0]["clip_id"] == attempts[1]["clips"][0]["clip_id"]
    assert [item["id"] for item in landed["linked_item_groups"][0]["items"]] == [
        landed["clips"][0]["clip_id"], landed["audio_tracks"][0]["track_id"]]


def test_deleting_an_already_deleted_scene_on_a_retry_reports_success(tmp_path, monkeypatch):
    """A completed delete must not be reported as a 404 just because we lost a race."""
    routes = _load_route_module(monkeypatch)
    project_dir, dir_name, ids = _project_with_scenes(tmp_path, "Doomed", "Bystander")
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    real_save = routes.save_project
    saves = []

    def save_losing_the_first_race(saved, **kwargs):
        saves.append(saved)
        if len(saves) == 1:
            # Another writer removes the same scene AND bumps the version, so our
            # commit is refused and the retry finds the target already gone.
            other = pm.load_project(project_dir)
            other.remove_scene(ids["Doomed"])
            pm.save_project(other, notify=False)
        return real_save(saved, **kwargs)

    monkeypatch.setattr(routes, "save_project", save_losing_the_first_race)
    delete = _route_handler(
        routes, "DELETE", "/sonder-editor/project/{project_id}/scenes/{scene_id}")

    response = asyncio.run(delete(DummyRequest(
        match_info={"project_id": dir_name, "scene_id": ids["Doomed"]}, method="DELETE")))

    assert response.status == 200
    remaining = [scene.name for scene in pm.load_project(project_dir).scenes]
    assert remaining == ["Bystander"], remaining


def test_a_positional_saved_selection_delete_refuses_rather_than_shifting(tmp_path, monkeypatch):
    """`idx` means what the caller's document said; refuse rather than re-resolve it."""
    from server.timeline_state import Scene
    routes = _load_route_module(monkeypatch)
    project = pm.create_project("Selections", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    loaded = pm.load_project(project_dir)
    scene = Scene(name="Only")
    scene.saved_selections = [{"name": "keep-0"}, {"name": "target-1"}, {"name": "keep-2"}]
    loaded.add_scene(scene)
    pm.save_project(loaded, notify=False)
    scene_id = pm.load_project(project_dir).scenes[0].scene_id
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    real_save = routes.save_project
    saves = []

    def save_losing_the_first_race(saved, **kwargs):
        saves.append(saved)
        if len(saves) == 1:
            other = pm.load_project(project_dir)
            other.scenes[0].saved_selections.insert(0, {"name": "inserted"})
            pm.save_project(other, notify=False)
        return real_save(saved, **kwargs)

    monkeypatch.setattr(routes, "save_project", save_losing_the_first_race)
    delete = _route_handler(
        routes, "DELETE",
        "/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections/{index}")

    with pytest.raises(routes.ProjectVersionConflict):
        asyncio.run(delete(DummyRequest(
            match_info={"project_id": Path(project_dir).name, "scene_id": scene_id, "index": "1"},
            method="DELETE")))

    # The refusal is the point: index 1 now names "keep-0", not "target-1".
    names = [item["name"] for item in pm.load_project(project_dir).scenes[0].saved_selections]
    assert names == ["inserted", "keep-0", "target-1", "keep-2"], names


def _strip_version(project_dir, how):
    """Make the stored root versionless the way a hand edit or outside tool would."""
    path = Path(project_dir) / "project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if how == "missing":
        data.pop("modified_at", None)
    else:
        data["modified_at"] = {"empty": "", "null": None}[how]
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


@pytest.mark.parametrize("how", ["missing", "empty", "null"])
def test_a_versionless_project_gets_its_first_version_from_a_guarded_write(
        how, tmp_path, monkeypatch):
    """A project is never locked by a missing version: the empty version is the
    precondition "no version yet", and the first guarded commit gives it one."""
    routes = _load_route_module(monkeypatch)
    project = pm.create_project("Unversioned", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    before = _strip_version(project_dir, how)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    loaded = pm.load_project(project_dir)
    assert loaded.modified_at == "", "a version is read, never invented per load"
    assert pm.load_project(project_dir).modified_at == ""

    def rename(target):
        target.name = "Versioned now"
        return True, {}

    committed, _payload = routes._apply_project_versioned_sync(
        DummyRequest(match_info={"project_id": Path(project_dir).name}, method="POST"),
        rename, addressing="identity")

    after = json.loads((Path(project_dir) / "project.json").read_text(encoding="utf-8"))
    assert after["modified_at"] and committed.modified_at == after["modified_at"]
    assert after["name"] == "Versioned now"
    assert {key for key in before if key != "modified_at"} <= set(after)


def test_a_second_writer_meets_the_first_version_as_a_conflict(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    project = pm.create_project("Unversioned", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    _strip_version(project_dir, "empty")
    stale = pm.load_project(project_dir)
    first = pm.load_project(project_dir)
    first.metadata["first"] = True
    pm.save_project(first, expected_modified_at="", notify=False)

    stale.metadata["second"] = True
    with pytest.raises(pm.ProjectVersionConflict):
        pm.save_project(stale, expected_modified_at="", notify=False)
    assert "second" not in pm.load_project(project_dir).metadata


def test_an_empty_version_never_stands_for_a_missing_file(tmp_path):
    project = pm.create_project("Gone", 24, 512, 512, "free", str(tmp_path))
    loaded = pm.load_project(project.project_dir)
    (Path(project.project_dir) / "project.json").unlink()

    with pytest.raises(FileNotFoundError):
        pm.save_project(loaded, expected_modified_at="", notify=False)
    assert not (Path(project.project_dir) / "project.json").exists()


@pytest.mark.parametrize("versioned", [True, False])
def test_a_read_never_writes_a_versionless_project(versioned, tmp_path, monkeypatch):
    """The loader's back-fill repair saves a versioned project in place, but a read
    never gives a versionless one its first version: that is its first edit's job."""
    from server.timeline_state import ClipReference, Scene
    routes = _load_route_module(monkeypatch)
    project = pm.create_project("Repair", 24, 512, 512, "free", str(tmp_path))
    loaded = pm.load_project(project.project_dir)
    if not loaded.scenes:
        loaded.scenes.append(Scene(scene_id="s1", name="S"))
    # A clip missing `total_source_frames`: every load would back-fill it.
    clip = ClipReference(source_path="media/a.mp4", source_out_frame=10, timeline_end_frame=10)
    clip.total_source_frames = 0
    loaded.scenes[0].clips.append(clip)
    pm.save_project(loaded, notify=False)
    if not versioned:
        _strip_version(project.project_dir, "missing")
    path = Path(project.project_dir) / "project.json"
    before = path.read_bytes()
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    routes._load_project_from_request(DummyRequest(
        match_info={"project_id": Path(project.project_dir).name}, method="GET"))

    rewritten = path.read_bytes() != before
    assert rewritten is versioned
    if not versioned:
        assert "modified_at" not in json.loads(path.read_text(encoding="utf-8"))


def test_a_version_conflict_409_carries_the_editor_security_headers(tmp_path, monkeypatch):
    """The project error middleware is outermost, so nothing downstream adds them for it.

    `_sonder_security_middleware` applies the headers on its way out, which never runs
    when a handler raises: the exception unwinds past it to the project error middleware,
    which builds the 409 itself. Versioned mutations make that an ordinary response.
    """
    routes = _load_route_module(monkeypatch)

    async def raising_handler(request):
        raise routes.ProjectVersionConflict(
            project_dir=str(tmp_path), expected_modified_at="ours",
            actual_modified_at="theirs", current_data={})

    request = DummyRequest(match_info={"project_id": "project"}, method="PUT",
                           path="/sonder-editor/project/project")
    response = asyncio.run(routes._project_error_middleware(request, raising_handler))

    assert response.status == 409
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"]
    assert response.headers["Cross-Origin-Resource-Policy"]
    assert "Content-Security-Policy" in response.headers
    # The version headers it already carried must survive.
    assert response.headers["X-Sonder-Project-Modified-At"] == "theirs"


def _project_with_selections(tmp_path, selections):
    """A one-scene project whose saved selections are exactly `selections`."""
    from server.timeline_state import Scene
    project = pm.create_project("Selections", 24, 512, 512, "free", str(tmp_path))
    project_dir = project.project_dir
    loaded = pm.load_project(project_dir)
    scene = Scene(name="Only")
    scene.saved_selections = [dict(entry) for entry in selections]
    loaded.add_scene(scene)
    pm.save_project(loaded, notify=False)
    return project_dir, pm.load_project(project_dir).scenes[0].scene_id


def _selection(name, start=0, end=10):
    return {"name": name, "start": start, "end": end, "pre_context_frames": 0,
            "post_context_frames": 0, "mask_pre_offset": 0, "mask_post_offset": 0}


def _delete_selection(routes, project_dir, scene_id, index, body=None):
    handler = _route_handler(
        routes, "DELETE",
        "/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections/{index}")
    return asyncio.run(handler(DummyRequest(
        match_info={"project_id": Path(project_dir).name,
                    "scene_id": scene_id, "index": str(index)},
        method="DELETE", body=body)))


def _selection_names(project_dir):
    return [item["name"] for item in
            pm.load_project(project_dir).scenes[0].saved_selections]


def _lose_the_first_save_to(routes, monkeypatch, project_dir, mutate):
    """Make the first save lose a race to `mutate`, as a real competing writer would.

    Writing the competing state synchronously and then delegating to the real
    `save_project` produces a genuine `ProjectVersionConflict` out of the
    compare-and-swap rather than a synthesized one, so the retry path under test is the
    production path.
    """
    real_save = routes.save_project
    saves = []

    def save_losing_the_first_race(saved, **kwargs):
        saves.append(saved)
        if len(saves) == 1:
            other = pm.load_project(project_dir)
            mutate(other)
            pm.save_project(other, notify=False)
        return real_save(saved, **kwargs)

    monkeypatch.setattr(routes, "save_project", save_losing_the_first_race)


def test_a_snapshot_lets_a_saved_selection_delete_survive_an_unrelated_commit(
        tmp_path, monkeypatch):
    """The gesture's usability problem: any concurrent commit refused it.

    The compare-and-swap fails on *any* newer version, not only one that touched
    `saved_selections`, and the prompt worker commits job status out of band on every
    queue transition. Without an identity snapshot the only safe answer was a refusal,
    so during a render the user was told no by a writer that never read this list.
    """
    routes = _load_route_module(monkeypatch)
    project_dir, scene_id = _project_with_selections(
        tmp_path, [_selection("keep-0"), _selection("target-1"), _selection("keep-2")])
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def rename_the_project(other):
        other.name = "Renamed by a writer that never read this list"

    _lose_the_first_save_to(routes, monkeypatch, project_dir, rename_the_project)

    response = _delete_selection(routes, project_dir, scene_id, 1,
                                 body={"expected": _selection("target-1")})

    assert response.status == 200
    assert _selection_names(project_dir) == ["keep-0", "keep-2"]
    # The competing write survives: the retry rebased onto it rather than clobbering it.
    assert pm.load_project(project_dir).name == "Renamed by a writer that never read this list"


def test_a_snapshot_follows_the_row_when_the_list_shifts_underneath(tmp_path, monkeypatch):
    """Why the index alone could never be retried.

    A writer inserting ahead of the target makes `idx` name a different row. The
    snapshot re-resolves to the row the caller actually clicked, wherever it drifted.
    """
    routes = _load_route_module(monkeypatch)
    project_dir, scene_id = _project_with_selections(
        tmp_path, [_selection("keep-0"), _selection("target-1"), _selection("keep-2")])
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def insert_ahead_of_the_target(other):
        other.scenes[0].saved_selections.insert(0, _selection("inserted"))

    _lose_the_first_save_to(routes, monkeypatch, project_dir, insert_ahead_of_the_target)

    response = _delete_selection(routes, project_dir, scene_id, 1,
                                 body={"expected": _selection("target-1")})

    assert response.status == 200
    # Index 1 named "keep-0" by the time the retry ran. Position did not decide.
    assert _selection_names(project_dir) == ["inserted", "keep-0", "keep-2"]


def test_two_indistinguishable_selections_refuse_rather_than_guess(tmp_path, monkeypatch):
    """Identical rows are separated only by position, and position is what moved."""
    routes = _load_route_module(monkeypatch)
    twin = _selection("twin", 4, 8)
    project_dir, scene_id = _project_with_selections(
        tmp_path, [twin, _selection("between"), twin])
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def insert_ahead_of_both(other):
        other.scenes[0].saved_selections.insert(0, _selection("inserted"))

    _lose_the_first_save_to(routes, monkeypatch, project_dir, insert_ahead_of_both)

    response = _delete_selection(routes, project_dir, scene_id, 0, body={
        "expected": twin, "expected_list": [twin, _selection("between"), twin]})

    assert response.status == 409
    assert json.loads(response.body)["code"] == "identity_ambiguous"
    assert _selection_names(project_dir) == ["inserted", "twin", "between", "twin"], (
        "an ambiguous delete removed a row anyway")


def test_a_shifted_hint_that_lands_on_the_other_twin_refuses(tmp_path, monkeypatch):
    """The user clicks the second of two twins; an insert ahead of both moves the first
    twin into the clicked index. Its row still matches, but it is not the clicked one."""
    routes = _load_route_module(monkeypatch)
    twin_a = _selection("twin", 4, 8)
    twin_b = _selection("twin", 4, 8)
    listed = [_selection("a"), twin_a, twin_b]
    project_dir, scene_id = _project_with_selections(tmp_path, listed)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def insert_at_front(other):
        other.scenes[0].saved_selections.insert(0, _selection("inserted"))

    _lose_the_first_save_to(routes, monkeypatch, project_dir, insert_at_front)

    response = _delete_selection(routes, project_dir, scene_id, 2, body={
        "expected": twin_b, "expected_list": listed})

    assert response.status == 409
    assert json.loads(response.body)["code"] == "identity_ambiguous"
    assert _selection_names(project_dir) == ["inserted", "a", "twin", "twin"]


def test_an_unchanged_list_proves_the_clicked_twin_through_an_unrelated_commit(
        tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    twin = _selection("twin", 4, 8)
    listed = [twin, _selection("between"), dict(twin, mask_post_offset=0)]
    project_dir, scene_id = _project_with_selections(tmp_path, listed)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def unrelated(other):
        other.metadata["unrelated"] = True

    _lose_the_first_save_to(routes, monkeypatch, project_dir, unrelated)

    response = _delete_selection(routes, project_dir, scene_id, 2, body={
        "expected": twin, "expected_list": listed})

    assert response.status == 200, response.body
    assert json.loads(response.body)["index"] == 2
    assert _selection_names(project_dir) == ["twin", "between"]


def _rename_selection(routes, project_dir, scene_id, index, body):
    handler = _route_handler(
        routes, "PUT",
        "/sonder-editor/project/{project_id}/scenes/{scene_id}/saved_selections/{index}")
    return asyncio.run(handler(DummyRequest(
        match_info={"project_id": Path(project_dir).name,
                    "scene_id": scene_id, "index": str(index)},
        method="PUT", body=body)))


def test_a_rename_follows_the_same_proof_and_refuses_a_shifted_twin(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    twin = _selection("twin", 4, 8)
    listed = [_selection("a"), twin, dict(twin)]
    project_dir, scene_id = _project_with_selections(tmp_path, listed)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def insert_at_front(other):
        other.scenes[0].saved_selections.insert(0, _selection("inserted"))

    _lose_the_first_save_to(routes, monkeypatch, project_dir, insert_at_front)

    response = _rename_selection(routes, project_dir, scene_id, 2, {
        "name": "renamed", "expected": twin, "expected_list": listed})

    assert response.status == 409
    assert json.loads(response.body)["code"] == "identity_ambiguous"
    assert _selection_names(project_dir) == ["inserted", "a", "twin", "twin"]


def test_a_rename_with_an_unchanged_list_renames_the_clicked_row(tmp_path, monkeypatch):
    routes = _load_route_module(monkeypatch)
    twin = _selection("twin", 4, 8)
    listed = [twin, dict(twin)]
    project_dir, scene_id = _project_with_selections(tmp_path, listed)
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    response = _rename_selection(routes, project_dir, scene_id, 1, {
        "name": "renamed", "expected": twin, "expected_list": listed})

    assert response.status == 200, response.body
    assert json.loads(response.body)["name"] == "renamed"
    assert _selection_names(project_dir) == ["twin", "renamed"]


def test_a_row_that_changed_under_the_caller_is_an_identity_mismatch(tmp_path, monkeypatch):
    """Re-resolution is not permission to delete whatever occupies the slot now."""
    routes = _load_route_module(monkeypatch)
    project_dir, scene_id = _project_with_selections(
        tmp_path, [_selection("keep-0"), _selection("target-1")])
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def rename_the_target(other):
        other.scenes[0].saved_selections[1]["name"] = "renamed by someone else"

    _lose_the_first_save_to(routes, monkeypatch, project_dir, rename_the_target)

    response = _delete_selection(routes, project_dir, scene_id, 1,
                                 body={"expected": _selection("target-1")})

    assert response.status == 409
    assert json.loads(response.body)["code"] == "identity_mismatch"
    assert _selection_names(project_dir) == ["keep-0", "renamed by someone else"]


def test_a_snapshot_that_constrains_nothing_does_not_buy_a_retry(tmp_path, monkeypatch):
    """The omission hazard, from the other direction.

    `addressing` now follows the request body, so a field-less `expected` must NOT be
    treated as identity: it would grant re-resolution on the strength of a snapshot
    that matches every row. Degrading to positional is the safe direction.
    """
    routes = _load_route_module(monkeypatch)
    project_dir, scene_id = _project_with_selections(
        tmp_path, [_selection("keep-0"), _selection("target-1")])
    monkeypatch.setattr(routes, "_get_base_dir", lambda: str(tmp_path))

    def insert_ahead(other):
        other.scenes[0].saved_selections.insert(0, _selection("inserted"))

    _lose_the_first_save_to(routes, monkeypatch, project_dir, insert_ahead)

    with pytest.raises(routes.ProjectVersionConflict):
        _delete_selection(routes, project_dir, scene_id, 1, body={"expected": {}})

    assert _selection_names(project_dir) == ["inserted", "keep-0", "target-1"]


def test_only_a_snapshot_carrying_identity_fields_counts_as_one(monkeypatch):
    """The gate `addressing` now depends on, pinned directly."""
    routes = _load_route_module(monkeypatch)
    for vacuous in ({}, {"unrelated": "field"}, "not a dict", None, 7, []):
        assert routes.saved_selection_identity_snapshot(vacuous) is None, vacuous
    usable = {"name": "x"}
    assert routes.saved_selection_identity_snapshot(usable) is usable
    assert routes.saved_selection_identity_snapshot({"start": 0}) is not None


# ---------------------------------------------------------------------------
# The same middleware owns the other condition a handler signals by raising: durable
# storage the server cannot read. It is not a client error, its message can carry an
# absolute path, and a raise that reaches aiohttp loses the editor security headers
# entirely — the exact hole the 409 arm above was written to close.
# ---------------------------------------------------------------------------

STORAGE_SENTINEL_PATH = r"C:\__SECRET_ABSOLUTE_PATH__\state\ab.json"


def _storage_failure_response(routes, *, method="POST"):
    from server.project_storage import ProjectStorageError

    async def raising_handler(_request):
        raise ProjectStorageError(
            f"provenance_ab: missing or unreadable component: {STORAGE_SENTINEL_PATH}")

    request = DummyRequest(match_info={"project_id": "project"}, method=method,
                           path="/sonder-editor/project/project/assets/empty-trash")
    return asyncio.run(routes._project_error_middleware(request, raising_handler))


def _storage_failure_body(response):
    return json.loads(response.body.decode("utf-8"))


def test_unreadable_storage_is_a_shaped_server_error(monkeypatch):
    """One condition, one code. A SHA-256 mismatch is not fixed by resubmitting."""
    routes = _load_route_module(monkeypatch)
    response = _storage_failure_response(routes)
    payload = _storage_failure_body(response)

    assert response.status == 500
    assert payload["code"] == "project_storage_unreadable"
    assert payload["error"] == routes.PROJECT_STORAGE_UNREADABLE_MESSAGE
    assert set(payload) == {"error", "code"}


def test_unreadable_storage_never_renders_the_server_path(monkeypatch):
    """Redaction is unconditional.

    Only one of the raise sites interpolates a path today, so a policy that redacted
    conditionally would keep working right up to the moment a new raise site added one,
    and would then fail silently.
    """
    routes = _load_route_module(monkeypatch)
    response = _storage_failure_response(routes)
    payload = _storage_failure_body(response)

    # Decoded values, not the wire text: JSON escapes the backslashes in a Windows
    # path, so `sentinel not in response.body` passes today while the path is in it.
    assert all(STORAGE_SENTINEL_PATH not in str(value) for value in payload.values())
    assert "__SECRET_ABSOLUTE_PATH__" not in response.body.decode("utf-8")
    assert "ab.json" not in response.body.decode("utf-8")


def test_unreadable_storage_carries_the_editor_security_headers(monkeypatch):
    """`_sonder_security_middleware` is inner, so it never runs on a raise.

    Without the arm this response is built by aiohttp outside the application: plain
    text, a force-closed connection, and none of the four headers or the CSP.
    """
    routes = _load_route_module(monkeypatch)
    response = _storage_failure_response(routes)

    for header in routes._SONDER_SECURITY_HEADERS:
        assert response.headers[header] == routes._SONDER_SECURITY_HEADERS[header]
    assert response.headers["Content-Security-Policy"] == routes._SONDER_CSP


def test_unreadable_storage_advertises_no_project_version(monkeypatch):
    """Version headers do not widen to failed responses, and this one would be a lie:

    the version we could report is read from the state we have just failed to read.
    """
    routes = _load_route_module(monkeypatch)
    response = _storage_failure_response(routes)

    assert "X-Sonder-Project-Modified-At" not in response.headers


def test_unreadable_storage_diag_event_carries_no_message(monkeypatch):
    """The diag ring is client-reachable, so it is a second copy of the same secret.

    `get_diag_state` is served at `GET /sonder-editor/session/{project_id}/diag`, so an
    arm written as `record_diag_event(..., error=str(exc))` would ship the path through
    a route none of the redaction checks touch. Mirror the 409 arm's fields exactly.
    """
    routes = _load_route_module(monkeypatch)
    events = []
    monkeypatch.setattr(routes, "record_diag_event",
                        lambda kind, **details: events.append((kind, details)))

    _storage_failure_response(routes)

    assert len(events) == 1, events
    kind, details = events[0]
    assert kind == "project_storage_unreadable_500"
    assert set(details) == {"project_id", "path", "method"}
    assert all(STORAGE_SENTINEL_PATH not in str(value) for value in details.values())
    assert all("__SECRET_ABSOLUTE_PATH__" not in str(value) for value in details.values())


def test_unreadable_storage_logs_the_component_and_path_it_hides(monkeypatch, caplog):
    """The redacted message points at the server log, so the log must actually have it.

    `logger.exception` in the arm replaces aiohttp's own `log_exception`, which stops
    firing once the middleware returns a response instead of letting the raise through.
    """
    routes = _load_route_module(monkeypatch)
    with caplog.at_level(logging.ERROR):
        _storage_failure_response(routes)

    records = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert any(STORAGE_SENTINEL_PATH in record.getMessage()
               or STORAGE_SENTINEL_PATH in str(record.exc_info[1] if record.exc_info else "")
               for record in records), [record.getMessage() for record in records]
