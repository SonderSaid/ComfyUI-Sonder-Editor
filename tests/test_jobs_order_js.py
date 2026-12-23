"""Where a dragged or keyed job goes (web/js/jobs_order.js), run under Node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_drop_places_and_move_requests(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    script = tmp_path / "order.mjs"
    script.write_text(f"""
import assert from 'node:assert/strict';
const {{ dropIndex, moveRequest }} = await import({json.dumps((ROOT / "web/js/jobs_order.js").as_uri())});
const rects = [0, 40, 80].map(top => ({{ top, height: 40 }}));
// Above a row's middle is before it; its middle itself still is; below the last is the end.
assert.deepEqual([-5, 20, 21, 60, 61, 500].map(y => dropIndex(rects, y)), [0, 0, 1, 1, 2, 3]);
assert.equal(dropIndex([], 10), 0);
// Rows of different heights.
assert.equal(dropIndex([{{ top: 0, height: 200 }}, {{ top: 200, height: 40 }}], 150), 1);
const ids = ['a', 'b', 'c'];
assert.deepEqual(moveRequest(ids, 'c', 0), {{ before: 'a', ids: ['c', 'a', 'b'] }});
assert.deepEqual(moveRequest(ids, 'a', 1), {{ before: 'c', ids: ['b', 'a', 'c'] }});
assert.deepEqual(moveRequest(ids, 'a', 2), {{ before: null, ids: ['b', 'c', 'a'] }});
assert.deepEqual(moveRequest(ids, 'a', 99), {{ before: null, ids: ['b', 'c', 'a'] }});
// Nothing to ask for: its own place, past either end, a job that has gone.
for (const [id, at] of [['b', 1], ['a', -1], ['c', 9], ['x', 0]]) assert.equal(moveRequest(ids, id, at), null);
assert.deepEqual(ids, ['a', 'b', 'c']);
""", encoding="utf-8")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert result.returncode == 0, result.stderr
