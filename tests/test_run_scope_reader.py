"""ComfyUI's own graph readers keep a prompt's scope known (cache-gaps plan, D1); ComfyUI root on PYTHONPATH.

``tests/helpers/run_scope_reader.py`` loads ComfyUI's built-in extra and API
nodes in a subprocess, as a server does, and reports what ``run_scope`` says
about each listed reader, ComfyUI's loop nodes and stand-ins.
"""
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEST_PACKAGE = "sonder_run_scope_reader_test_pkg"
# Listed readers that ComfyUI before 0.49 does not have (Chat Input; Kling 4.5).
NEWER_THAN_047 = {"ChatInput", "Kling45ImageToVideoNode", "Kling45TextToVideoNode"}
# The test tripwire (not a runtime check): a listed reader's module, or the API
# nodes' shared helper they read the graph through, that gains one of these
# may edit the graph, and must leave the list until it is checked again.
MUTATION_TOKENS = ("override_node(", "add_ephemeral_node(", "ephemeral_prompt", "node_overrides", "expand=",
                   '"expand"', "'expand'", "execution_list", "original_prompt", "ephemeral_parents",
                   "ephemeral_display", '["inputs"][')
_REPORT: dict = {}


def _report() -> dict:
    if _REPORT:
        return _REPORT
    spec = importlib.util.find_spec("comfy_api")
    if spec is None:
        pytest.skip("real ComfyUI required; add its root to PYTHONPATH")
    comfy = Path(next(iter(spec.submodule_search_locations))).parent
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tests" / "helpers" / "run_scope_reader.py"), str(comfy), str(ROOT)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-8000:]
    line = next(line for line in result.stdout.splitlines() if line.startswith("SONDER_RUN_SCOPE_READER_REPORT="))
    _REPORT.update(json.loads(line.split("=", 1)[1]))
    return _REPORT


def _required(report: dict) -> set:
    version = tuple(int(part) for part in report["version"].split(".")[:2])
    listed = set(report["listed"])
    return listed if version >= (0, 49) else listed - NEWER_THAN_047


def _listed() -> list:
    # The list itself, without ComfyUI: run_scope imports nothing of ComfyUI at load.
    if TEST_PACKAGE not in sys.modules:
        package = types.ModuleType(TEST_PACKAGE)
        package.__path__ = [str(ROOT)]
        sys.modules[TEST_PACKAGE] = package
    return sorted(importlib.import_module(f"{TEST_PACKAGE}.server.run_scope").GRAPH_READERS)


@pytest.mark.parametrize("class_id", _listed())
def test_every_listed_reader_is_a_reader_on_this_comfyui(class_id):
    report = _report()
    if class_id not in _required(report) and not report["registered"][class_id]:
        pytest.skip(f"{class_id} is not in ComfyUI {report['version']}")
    assert report["registered"][class_id], f"{class_id} did not register on ComfyUI {report['version']}"
    assert report["readers"][class_id] == {"sees_graph": False, "reads_only": True}


def test_the_registry_is_not_empty():
    # A ComfyUI whose nodes failed to load must fail here, not skip every reader.
    report = _report()
    assert sum(report["registered"].values()) >= len(_required(report)) >= 10


def test_comfyuis_loop_nodes_still_make_the_scope_unknown():
    report = _report()
    assert report["loops"] == {"EndLoop": True, "LoopResult": True, "StartLoop": True}


def test_a_listed_id_outside_comfyuis_folders_is_not_a_reader():
    report = _report()
    assert report["outside_listed_id"] == {"sees_graph": True, "reads_only": False}
    assert report["outside_subclass"] == {"sees_graph": True, "reads_only": False}
    # One stand-in per folder check, so neither check covers for the other.
    assert report["mixed_in"] == {"sees_graph": True, "reads_only": False}  # an outside base class
    assert report["base_folder"] == {"sees_graph": True, "reads_only": False}  # filed under comfy_api


def test_a_listed_reader_that_expands_or_takes_the_execution_list_is_not_a_reader():
    report = _report()
    assert report["with_expand"] == {"sees_graph": True, "reads_only": False}
    assert report["with_execution_list"] == {"sees_graph": True, "reads_only": False}
    assert report["after"] == {"sees_graph": False, "reads_only": True}


def test_no_listed_reader_module_holds_a_graph_mutation_token():
    report = _report()
    files = sorted(set(report["files"].values()) | set(report["mro_files"]) | {report["helpers_file"]})
    found = {}
    for path in files:
        text = Path(path).read_text(encoding="utf-8")
        hits = [token for token in MUTATION_TOKENS if token in text]
        if hits:
            found[path] = hits
    assert found == {}, ("A listed reader's module may now edit the graph; check it and update "
                         "run_scope.GRAPH_READERS", found)


def test_the_dynamic_prompt_is_read_only_where_it_was_checked():
    # A listed reader that hands the dynamic prompt to another module, or a new
    # node that takes it, shows up as a new file here: read it, then list it.
    report = _report()
    known = {str(Path(path).resolve()) for path in report["mro_files"]}
    known |= {str(Path(report["helpers_file"]).resolve())} | set(report["refused_files"])
    assert sorted(set(report["dynprompt_files"]) - known) == []
    assert report["dynprompt_files"], "no ComfyUI node file mentions the dynamic prompt: the scan is broken"
