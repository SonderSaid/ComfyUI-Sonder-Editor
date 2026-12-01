"""Inspect pauses timeline playback (quick wins Phase 1, 2026-12).

Opening Inspect from the gallery, a Reference or a View pane stops the timeline
where it is: the playhead is preserved even with Return to playback start on,
closing resumes nothing, and a View pane's Inspect pauses at the press, before
its media has loaded.
"""
from pathlib import Path

from test_project_mutation_queue import _run_node

ROOT = Path(__file__).resolve().parents[1]

_HARNESS = f"""
    import assert from 'node:assert/strict';
    globalThis.window = {{
        comfyAPI: {{ api: {{ api: {{ apiURL: (path) => path }} }} }},
        localStorage: {{ getItem: () => null }},
    }};
    globalThis.location = {{ href: 'http://test/' }};
    globalThis.requestAnimationFrame = () => 0;
    const {{ EditorWidget }} = await import({(ROOT / "web/js/editor_widget.js").as_uri()!r});
    function makeWidget({{ playing }}) {{
        const log = [];
        const widget = Object.create(EditorWidget.prototype);
        Object.assign(widget, {{
            isPlaying: playing,
            _audioOwnership: {{ suspend: (on) => log.push(['suspend', on]) }},
            _viewportSurface: {{
                stopPlayback: (options) => {{ log.push(['stop', options]); widget.isPlaying = false; }},
                startPlayback: () => log.push(['start']),
                togglePlayback: () => log.push(['toggle']),
            }},
        }});
        return {{ widget, log }};
    }}
"""


def test_opening_inspect_while_playing_stops_on_the_shown_frame():
    _run_node(_HARNESS + """
        const { widget, log } = makeWidget({ playing: true });
        widget._onInspectOpenChange(true);
        assert.deepEqual(log, [
            ['stop', { preservePlayhead: true, reason: 'inspect-open' }],
            ['suspend', true],
        ]);
        assert.equal(widget.isPlaying, false);
    """)


def test_opening_inspect_while_paused_only_suspends_pane_audio():
    _run_node(_HARNESS + """
        const { widget, log } = makeWidget({ playing: false });
        widget._onInspectOpenChange(true);
        assert.deepEqual(log, [['suspend', true]]);
    """)


def test_closing_inspect_resumes_nothing():
    _run_node(_HARNESS + """
        const { widget, log } = makeWidget({ playing: true });
        widget._onInspectOpenChange(true);
        log.length = 0;
        widget._onInspectOpenChange(false);
        assert.deepEqual(log, [['suspend', false]]);
        assert.equal(widget.isPlaying, false);
    """)


def test_a_plain_stop_keeps_the_surface_default_reason():
    # Every other caller still sends only `preservePlayhead`, so the surface's
    # own default reason ("playback-stop") labels their perf runs as before.
    _run_node(_HARNESS + """
        const { widget, log } = makeWidget({ playing: true });
        widget._stopPlayback();
        widget._stopPlayback({ preservePlayhead: true });
        assert.deepEqual(log, [
            ['stop', { preservePlayhead: false }],
            ['stop', { preservePlayhead: true }],
        ]);
    """)


def test_the_editor_gallery_routes_its_inspect_hook_to_the_pause():
    # The gallery the editor mounts (fullscreen, Mount in Tab, Sonder App) must
    # hand its open/close hook to `_onInspectOpenChange`, or gallery and Reference
    # Inspect would stop pausing while every behavioural test above still passed.
    widget = (ROOT / "web/js/editor_widget.js").read_text(encoding="utf-8")
    mount = widget.index("this._assetGallery = mountSharedAssetGallery(this.assetGrid, {")
    options = widget[mount:widget.index("\n        });", mount)]
    assert "onInspectOpenChange: (open) => this._onInspectOpenChange(open)," in options


def test_a_stop_that_throws_still_suspends_pane_audio():
    _run_node(_HARNESS + """
        const { widget, log } = makeWidget({ playing: true });
        widget._viewportSurface.stopPlayback = () => { throw new Error('surface failed'); };
        const warn = console.warn; console.warn = () => {};
        try { widget._onInspectOpenChange(true); } finally { console.warn = warn; }
        assert.deepEqual(log, [['suspend', true]]);
    """)


def test_a_view_pane_inspect_pauses_at_the_press_before_its_media_loads():
    # The pause comes first, before the previous Inspect is closed and before the
    # session (whose media may take seconds) is even opened. `_closeViewInspect`
    # throws a sentinel here so nothing after it runs.
    _run_node(_HARNESS + """
        const { widget, log } = makeWidget({ playing: true });
        const sentinel = new Error('stop here');
        widget._closeViewInspect = () => { log.push(['close-previous']); throw sentinel; };
        await assert.rejects(widget._inspectViewPane(0, { startTime: 1.25 }), (error) => error === sentinel);
        assert.deepEqual(log, [
            ['stop', { preservePlayhead: true, reason: 'inspect-open' }],
            ['close-previous'],
        ]);
    """)
