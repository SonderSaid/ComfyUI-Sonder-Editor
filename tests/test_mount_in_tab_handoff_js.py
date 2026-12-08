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


def _source(name):
    return (ROOT / "web" / "js" / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_a_rehomed_tab_rebinds_and_republishes_everything():
    """Phase 1b.1, bug C: on `session_rehomed`, a `rehomed` heartbeat or a `rehomed`
    refusal, the tab moves to its new key and resends its full widget state, since a
    publish made while its canvas was gone was never sent (audit M11)."""
    tab = _source("tab_entry.js")
    follow = tab[tab.index("function followRehome(next) {"):]
    follow = follow[:follow.index("\n    }\n") + 6]
    for step in ("hostId = next;", "host.hostId = next;", "writeHostIdToUrl(next);", "sync.resubscribe();",
                 "refreshCanvasPresence();", "controlsHost.refresh(true);", "readRunFeedback();",
                 "host.republishAll();", "sendSessionHeartbeat();"):
        assert step in follow, step
    assert follow.index("hostId = next;") < follow.index("sync.resubscribe();") < follow.index("host.republishAll();")
    assert "formerHostIds.push(hostId)" in follow
    assert '} else if (action === "rehomed") {\n                followRehome(result.host_id);' in tab
    assert 'onSessionRehomed: (event) => {' in tab
    assert 'if (code === "rehomed" && payload?.rehomed_host_id)' in tab
    # A claim answered under another key adopts it before anything reads the key.
    assert tab.index("if (claim.host_id && claim.host_id !== hostId) {") < tab.index("const host = new TabWidgetHost(")
    # Every reader of the key reads it live.
    assert "hostId: () => hostId," in tab
    assert "createMountedControlsHost({ projectId, hostId: () => hostId," in tab
    # Feedback of runs it started before the move still matches.
    assert "formerHostIds.some(id => record.host_ids.includes(id))" in tab


def test_a_publish_made_while_disconnected_is_sent_later():
    tab = _source("tab_entry.js")
    widget_host = tab[tab.index("class TabWidgetHost"):tab.index("async function main()")]
    assert "this.unsent = true;" in widget_host
    assert "republishAll()" in widget_host


def test_project_sync_dispatches_the_move_and_reads_its_key_live():
    sync = _source("cross_tab_sync.js")
    assert 'event.type === "session_rehomed") handlers.onSessionRehomed?.(event);' in sync
    assert "const valueOf = value => (typeof value === \"function\" ? value() : value);" in sync
    assert "host_id: valueOf(options.hostId) || \"\"," in sync
    assert "resubscribe() {" in sync


def test_the_mounted_controls_host_never_keeps_an_old_key():
    remote = _source("controls_host_remote.js")
    body = remote[remote.index("const currentHostId = () =>"):]
    # After the getter, the captured value is never read directly.
    import re
    direct = [m.group(0) for m in re.finditer(r"(?<![\w.])hostId(?!\s*\(|\w)", body.split("\n", 1)[1])]
    assert direct == [], direct


def test_the_canvas_takes_the_values_the_server_kept_for_a_tab():
    """The seed rule's page half: a `kept` answer is applied to this graph, through
    the relayed-change gate, so a Run serializes the tab's values."""
    controller = _source("editor_node_controller.js")
    seed = controller[controller.index("    _seedWidgetState(values"):controller.index("    _applyRemoteWidgetState(values")]
    assert "if (seed && payload?.kept && !this._destroyed && projectId === this._projectId() && hostId === this._hostId()) {" in seed
    assert 'this._applyRemoteWidgetState(kept, "seed_kept", "");' in seed
    # Answered or failed, the seed opens the fallback poll for this key only.
    assert seed.count("if (seed && hostId === this._hostId()) this._widgetSeedAnswered = true;") == 2


def test_the_fallback_poll_waits_for_the_seed_answer():
    """Audit finding 2: before the seed is answered the server holds what an earlier
    controller published; polling it in would undo a native Undo."""
    controller = _source("editor_node_controller.js")
    poll = controller[controller.index("    _pollWidgetStateFallback(projectId"):]
    poll = poll[:poll.index("this._widgetStatePollInFlight = true;")]
    assert "if (!this._widgetSeedAnswered) return;" in poll
    setup = controller[controller.index("    _setupProjectSync() {"):]
    setup = setup[:setup.index("\n    }\n")]
    assert "this._widgetSeedAnswered = false;" in setup
    # One wait for the workflow tab, however often setup is asked before it settles.
    assert "if (!this._projectSyncAwaitingTab) {" in setup


def test_only_a_final_answer_ends_a_mounted_tab():
    """Audit finding 3: a heartbeat with no code (a 502) retries; the tab shows
    Reconnecting, it is not torn down."""
    tab = _source("tab_entry.js")
    beat = tab[tab.index("} else if (action === \"released\") {"):]
    beat = beat[:beat.index("}).catch(")]
    assert "releaseThisTab(releaseReason(result.reason, result.owner));" in beat
    assert 'setSessionStatus("reconnecting");' in beat and 'updatePill("reconnecting");' in beat
