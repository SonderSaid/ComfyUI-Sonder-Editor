"""Mount in Tab on the real controller (quick wins Phase 4): the canvas waits for
its tab as long as the handoff token can claim (`expires_in_ms` from the handoff
reply, 30 s without it), and stops waiting at once when an owner poll finds the
tab window closed, with no alert (the user closed it). A tab that claims ends the
wait with no alert; only a timeout alerts."""
from pathlib import Path

from test_project_mutation_queue import _run_gesture_node

ROOT = Path(__file__).resolve().parents[1]

HARNESS = f"""
        const {{ EditorNodeController }} = await import({(ROOT / 'web/js/editor_node_controller.js').as_uri()!r});
        const timers = [];
        const realSetTimeout = globalThis.setTimeout;
        // Handoff waits are recorded, never run on their own; everything else runs.
        globalThis.setTimeout = (fn, ms, ...rest) => {{
            if (ms >= 1000) {{ const t = {{ fn, ms, cleared: false }}; timers.push(t); return t; }}
            return realSetTimeout(fn, ms, ...rest);
        }};
        const realClearTimeout = globalThis.clearTimeout;
        globalThis.clearTimeout = (t) => {{ if (t && typeof t === 'object' && 'cleared' in t) t.cleared = true; else realClearTimeout(t); }};
        globalThis.setInterval = () => 0;
        globalThis.clearInterval = () => {{}};
        const alerts = [];
        window.alert = (message) => alerts.push(String(message));
        let handoffReply = {{ ok: true, token: 'tok', owner: {{ host_mode: 'fullscreen' }}, expires_in_ms: 45000 }};
        let owner = null;
        const requests = [];
        globalThis.fetch = async (url, init = {{}}) => {{
            const method = String(init.method || 'GET').toUpperCase();
            requests.push(`${{method}} ${{url}}`);
            if (/\\/handoff$/.test(url)) return new Response(JSON.stringify(handoffReply), {{ status: 200 }});
            return new Response(JSON.stringify({{ owner }}), {{ status: 200 }});
        }};
        let tabWindow = null;
        window.open = () => {{ tabWindow = {{ closed: false, close() {{ this.closed = true; }}, location: {{}} }}; return tabWindow; }};
        function makeCard() {{
            const c = Object.create(EditorNodeController.prototype);
            c.state = {{ projectDir: 'C:/projects/P', pendingTabHandoff: null, lastOwnerSignature: '' }};
            c.fullscreenSession = {{}};
            c._destroyed = false;
            c._editorSessionId = 'fs-1';
            c._mountedTabWindowName = 'sonder-editor-tab-1';
            c._projectId = () => 'P';
            c._hostId = () => 'h1';
            c._sourceNodeId = () => 'n1';
            c._workflowId = () => 'w1';
            c._rootEditorKey = () => '1';
            c._ensureFullscreenSessionOwner = async () => {{}};
            c._claimFullscreenSession = async () => {{}};
            c._recordDiagEvent = () => {{}};
            c._controlsRelay = null;
            c.render = () => {{}};
            c.polls = [];
            c._startOwnerPolling = (ms) => c.polls.push(ms);
            return c;
        }}
        const settle = async () => {{ for (let i = 0; i < 20; i++) await new Promise((r) => realSetTimeout(r, 0)); }};
        const handoffTimers = () => timers.filter((t) => !t.cleared);
"""


def _run(body: str) -> None:
    _run_gesture_node(HARNESS + body, debug=False)


def test_the_canvas_waits_as_long_as_the_token_lives():
    _run("""
        const c = makeCard();
        await c.mountFullscreenInTab();
        assert.ok(c.state.pendingTabHandoff, 'waiting for the tab');
        assert.match(String(tabWindow.location.href), /handoff=tok/);
        assert.deepEqual(handoffTimers().map((t) => t.ms), [45000], 'the reply says how long');
        // The wait runs out: one alert, the button back, polling at the normal pace.
        handoffTimers()[0].fn();
        assert.equal(c.state.pendingTabHandoff, null);
        assert.equal(alerts.length, 1);
        assert.match(alerts[0], /did not claim the session/);
        assert.equal(c.polls.at(-1), 4000);

        // A ComfyUI process older than the page: no `expires_in_ms`, so 30 s.
        timers.length = 0; alerts.length = 0;
        handoffReply = { ok: true, token: 'tok2', owner: { host_mode: 'fullscreen' } };
        const d = makeCard();
        await d.mountFullscreenInTab();
        assert.deepEqual(handoffTimers().map((t) => t.ms), [30000]);
    """)


def test_a_closed_tab_window_ends_the_wait_on_the_next_owner_poll():
    _run("""
        const c = makeCard();
        await c.mountFullscreenInTab();
        // Still open: a poll that finds no tab owner keeps waiting.
        c._pollOwnerState('handoff_poll');
        await settle();
        assert.ok(c.state.pendingTabHandoff);
        assert.equal(alerts.length, 0);
        // Closed before it claimed: the next poll ends the wait, the normal polling
        // pace back, and no popup-blocker alert (the user closed it).
        tabWindow.closed = true;
        c._pollOwnerState('handoff_poll');
        await settle();
        assert.equal(c.state.pendingTabHandoff, null);
        assert.equal(alerts.length, 0);
        assert.equal(c.polls.at(-1), 4000);
        assert.ok(timers.every((t) => t.cleared), 'the wait timer is cleared');
        assert.equal(c._pendingHandoffWindow, null);
    """)


def test_a_tab_that_claims_ends_the_wait_without_an_alert():
    _run("""
        const c = makeCard();
        await c.mountFullscreenInTab();
        owner = { host_mode: 'tab', session_tag: 'tab-tag', status: 'active' };
        c._pollOwnerState('handoff_poll');
        await settle();
        assert.equal(c.state.pendingTabHandoff, null);
        assert.equal(alerts.length, 0);
        assert.ok(timers.every((t) => t.cleared));
        // A window closed after the claim changes nothing.
        tabWindow.closed = true;
        c._pollOwnerState('poll');
        await settle();
        assert.equal(alerts.length, 0);
    """)
