"""A drag or drop the fullscreen editor's areas did not take never reaches ComfyUI."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "web" / "js"

SCRIPT = r"""
const { installDropGuard } = await import(MODULE_URL);
const target = new EventTarget();
const remove = installDropGuard(target);
const send = (type, { types = ["Files"], field = false, taken = false } = {}) => {
    const event = new Event(type, { cancelable: true });
    const transfer = { types, dropEffect: "copy" };
    let stopped = false;
    Object.defineProperties(event, {
        dataTransfer: { value: transfer },
        target: { value: { closest: () => (field ? {} : null) } },
        stopPropagation: { value: () => { stopped = true; } },
    });
    if (taken) event.preventDefault();
    target.dispatchEvent(event);
    return [stopped, event.defaultPrevented, transfer.dropEffect];
};
const out = {
    over: send("dragover"), drop: send("drop"), link: send("drop", { types: ["text/uri-list"] }),
    taken: send("dragover", { taken: true }), text: send("drop", { types: ["text/plain"], field: true }),
    file_on_field: send("drop", { field: true }),
};
remove();
out.removed = send("drop");
console.log(JSON.stringify(out));
"""


def test_what_the_guard_stops():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    header = f"const MODULE_URL={json.dumps((JS / 'editor_drop_guard.js').as_uri())};"
    run = subprocess.run([node, "--input-type=module", "-e", header + SCRIPT], capture_output=True,
                         text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    refused = [True, True, "none"]
    assert json.loads(run.stdout) == {
        "over": refused, "drop": refused, "link": refused, "file_on_field": refused,
        "taken": [True, True, "copy"],  # an area's own answer stays
        "text": [True, False, "copy"],  # the browser writes it into the field
        "removed": [False, False, "copy"],
    }


def test_the_guard_lives_as_long_as_the_fullscreen_editor_shows():
    source = (JS / "editor_widget.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert source.count("this._removeDropGuard ??= installDropGuard(document.body);") == 1
    assert source.count("this._removeDropGuard?.();") == 2  # Exit, and destroy
