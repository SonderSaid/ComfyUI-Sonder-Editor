"""`run_reading_routes.js` mirrors the server's run-reading routes (Run Marks the
Cutoff, Part 1.2): every route whose registry record says `run_reads`, and no other."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import project_write_registry as registry  # noqa: E402


def _node(body: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for browser module tests")
    url = (ROOT / "web" / "js" / "run_reading_routes.js").as_uri()
    script = f"const mod = await import({json.dumps(url)});\nconst out = [];\n{body}\n" \
             'console.log("RESULT=" + JSON.stringify(out));\n'
    result = subprocess.run([node, "--input-type=module"], input=script, capture_output=True,
                            encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


def test_the_mirror_matches_the_server_run_reading_routes():
    (keys,) = _node("out.push(mod.RUN_READING_ROUTES.map((route) => `${route.method} ${route.template}`));")
    server = {key for key, route in {**registry.ROUTES, **registry.SDK_ROUTES}.items() if route.run_reads}
    assert len(keys) == len(set(keys))
    assert set(keys) == server


def test_every_exclusion_names_a_run_reading_route_and_why():
    (exclusions, keys) = _node("""
out.push(mod.CANVAS_EXCLUSIONS);
out.push(mod.RUN_READING_ROUTES.map((route) => `${route.method} ${route.template}`));
""")
    assert set(exclusions) <= set(keys)
    assert all(isinstance(reason, str) and reason for reason in exclusions.values())


def test_matching_reads_the_path_alone_and_honours_the_canvas_exclusions():
    (result,) = _node("""
const m = (method, url, opts) => mod.matchRunReading(method, url, opts)?.key || null;
out.push({
    scene: m("POST", "http://h/api/sonder-editor/project/P%20x/scenes/S1/mutations?x=1"),
    put: m("PUT", "/sonder-editor/project/P"),
    open: m("POST", "/sonder-editor/project"),
    get: m("GET", "/sonder-editor/project/P/scenes"),
    token: m("POST", "/sonder-editor/project/P/scenes/S/restore-token"),
    relay: m("POST", "/sonder-editor/project/P/control_changes"),
    relayOff: m("POST", "/sonder-editor/project/P/control_changes", { canvas: false }),
    sdk: m("PUT", "/sonder-editor/sdk/session/abc/values"),
    nested: m("PUT", "/sonder-editor/project/P/extra/segment"),
});
""")
    assert result == {
        "scene": "POST /sonder-editor/project/{project_id}/scenes/{scene_id}/mutations",
        "put": "PUT /sonder-editor/project/{project_id}",
        "open": "POST /sonder-editor/project",
        "get": None,
        "token": None,
        "relay": None,
        "relayOff": "POST /sonder-editor/project/{project_id}/control_changes",
        "sdk": "PUT /sonder-editor/sdk/session/{session_id}/values",
        "nested": None,
    }
