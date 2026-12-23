"""Launcher preference tolerance, list projections and all-problem ordering."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / 'web' / 'js'


def test_launcher_projections_and_import_safety():
    if not shutil.which('node'):
        pytest.skip('Node unavailable')
    script = r'''
globalThis.window = { addEventListener() {}, localStorage: {getItem() {return null;}} };
globalThis.localStorage = window.localStorage;
globalThis.document = { body: {dataset: {}}, createElement() {throw Error('DOM touched on import');}, querySelector() {return null;}, addEventListener() {} };
const base = __BASE__;
const modules = {};
for (const name of ['launcher_view', 'launcher_dialog', 'launcher_header', 'launcher_workflows', 'launcher_projects', 'launcher_open_bar', 'sdk_landing']) modules[name] = await import(base + name + '.js');
const settings = await import(base + 'editor_settings.js');
const defaults = settings.normalizeEditorSettings().sdk.launcher;
const invalid = settings.normalizeEditorSettings({sdk:{launcher:{thumbnails:'bad',view:'bad',tileSize:'XL',showHidden:'false'}}}).sdk.launcher;
const valid = settings.normalizeEditorSettings({sdk:{launcher:{thumbnails:'still',view:'list',tileSize:'S',showHidden:true}}}).sdk.launcher;
const problems = modules.launcher_open_bar.pairProblems({too_new:true, format_version:4, written_with:'0.8',upgrade:{from:1,to:2,when:'prompt_history'}}, {validation:{blocking:['blocked'],warnings:['note']},missing_models:[{file:'m.pt',folder:'vae',node:'VAE'}]}, {install:{ready:false}}, {2:'0.4.0'});
const state = {projects:[{folder:'a',name:'Same',modified_at:'2026-10-01',hidden:false},{folder:'b',name:'Same',modified_at:'2026-10-07',hidden:true},{folder:'c',name:'Other',modified_at:'2026-10-05'}], projectData:{unreadable:[{folder:'broken',hidden:false}]},projectSearch:'',prefs:{showHidden:false,view:'grid'},sort:{key:'name',direction:1}};
const visible = modules.launcher_projects.visibleProjects(state).map(p=>p.folder);
state.prefs.showHidden=true;state.projectSearch='b';
const searched = modules.launcher_projects.visibleProjects(state).map(p=>p.folder);
const lw = modules.launcher_workflows, mappings = {
    'comfyui-kjnodes': [['VAELoaderKJ', 'LTXVAudioVideoMask'], {title_aux: 'KJNodes for ComfyUI'}],
    'rgthree-comfy': [['Seed (rgthree)'], {title_aux: 'rgthree-comfy', nodename_pattern: ' \\(rgthree\\)$'}],
    'py-only': [[], {title_aux: 'Python only', nodename_pattern: '(?i)never'}],
    'dup-a': [['Shared'], {title: 'Pack A'}], 'dup-b': [['Shared'], {title_aux: 'Pack B'}],
};
const classes = ['LTXVAudioVideoMask', 'Power Lora Loader (rgthree)', 'Shared', 'VAELoaderKJ', 'Unknown'];
const missingTemplate = {validation: {ok: false, errors: [], missing_nodes: ['VAELoaderKJ']}};
const missingCases = {
    packs: lw.missingNodePacks(classes, mappings),
    withManager: lw.missingNodesMessage(['VAELoaderKJ', 'Power Lora Loader (rgthree)'], mappings),
    withoutManager: lw.missingNodesMessage(['VAELoaderKJ'], null),
    badge: lw.workflowBadge(missingTemplate),
    problems: modules.launcher_open_bar.pairProblems({}, missingTemplate, {}, {}, mappings).map(p => [p.kind, p.text]),
    // Once the row's check answered: what the current Modes need is bad and names the
    // choice; what only other Modes use is a dim note.
    checked: modules.launcher_open_bar.pairProblems({}, {validation: {ok: true, errors: [], missing_nodes: ['VAELoaderKJ', 'Other']},
        run_missing_nodes: [{class_type: 'VAELoaderKJ', needed_by: ['Task → Edit With Words']}], run_problems: ['routing']},
        {}, {}, null).map(p => [p.kind, p.text]),
    checkedBadge: lw.workflowBadge({validation: {missing_nodes: ['Other']}, run_missing_nodes: [], missing_models: []}),
    hiddenNoMore: lw.workflowBadge({validation: {missing_nodes: ['Other']}, run_missing_nodes: [], missing_models: [{}]}),
    runProblem: lw.workflowBadge({validation: {missing_nodes: ['Other']}, run_missing_nodes: [], missing_models: [], run_problems: ['Switch a Save on.']}),
    failedCheck: modules.launcher_open_bar.pairProblems({}, {...missingTemplate, requirements_error: 'x'}, {}, {}, mappings).map(p => [p.kind, p.text])[0],
    helpWhenNeeded: lw.asksForInstall(lw.missingNodeLines({validation: {missing_nodes: ['X']}, run_missing_nodes: [{class_type: 'X'}]}, null)),
    helpOtherModes: lw.asksForInstall(lw.missingNodeLines({validation: {missing_nodes: ['X']}, run_missing_nodes: []}, null)),
    neededBadge: lw.workflowBadge({validation: {missing_nodes: ['X']}, run_missing_nodes: [{class_type: 'X'}]}),
    neededModel: modules.launcher_view.modelMessage({file: 'a.safetensors', relative: 'models/loras/a.safetensors', node: 'L', needed_by: ['Passes → Upscale Pass Only']}),
    models: [
        modules.launcher_view.modelMessage({file: 'LTX\\IC Lora\\a.safetensors', relative: 'models/loras/LTX/IC Lora/a.safetensors', path: 'D:\\c\\models\\loras\\LTX\\IC Lora\\a.safetensors', node: 'Load LoRA'}),
        modules.launcher_view.modelMessage({file: 'LTX/a.safetensors', relative: 'models/loras/LTX/a.safetensors', node: 'Load LoRA'}),
        modules.launcher_view.modelMessage({file: 'm.pt', folder: null, relative: null, node: 'Odd', input: 'model'}),
    ],
};
const roots = ['/sonder-editor/app', '/api/sonder-editor/app', '/comfy/api/sonder-editor/app', '/comfy/sonder-editor/app/'].map(modules.launcher_header.comfyRoot);
const next = modules.launcher_workflows.nextExitNotice;
// The server's jobs after an Exit from P: one runs, one waits in the gap behind it, one
// failed, one of another project, and an Output View's own run.
const job = (id, state, extra = {}) => ({id, state, project: 'P', workflow: 'Alpha', ...extra});
const all = [job('j1', 'sent'), job('j2', 'waiting', {workflow: 'Beta'}), job('j3', 'failed'), job('j4', 'waiting', {project: 'Q'})];
const read = (jobs, extra = {}) => next(null, {ok: true, jobs, output_runs: [], ...extra}, {project: 'P', workflow: 'Now'});
const exitNotices = {
    all: read(all, {output_runs: [{project: 'P', workflow: 'Alpha'}, {project: 'Q', workflow: 'Alpha'}]}),
    gap: read([job('j2', 'waiting')]), paused: read([job('j2', 'waiting', {workflow: ''})], {paused: {by: 'restart'}}),
    pausedRunning: read([job('j1', 'sent')], {paused: {by: 'user'}}),
    over: next({generating: 1}, {ok: true, jobs: [all[2]]}, {project: 'P'}), never: read([all[2], all[3]]),
    unreadable: [next({generating: 2}, null, {project: 'P'}), next({generating: 2}, {ok: false}, {project: 'P'}),
        next(null, {ok: false, output_runs: [{project: 'P', workflow: 'Alpha'}]}, {project: 'P'})?.generating],
};
const exitTexts = ['all', 'gap', 'paused', 'over'].map(k => modules.launcher_workflows.exitNoticeText(exitNotices[k]));
console.log(JSON.stringify({defaults,invalid,valid,problems,visible,searched,exitNotices,exitTexts,missingCases,roots,sample:modules.launcher_workflows.SAMPLE_PROJECTS_URL}));
'''.replace('__BASE__', json.dumps(JS.as_uri() + '/'))
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout.strip().splitlines()[-1])
    assert value['defaults'] == value['invalid'] == {'thumbnails':'animated','view':'grid','tileSize':'M','showHidden':False}
    assert value['valid'] == {'thumbnails':'still','view':'list','tileSize':'S','showHidden':True}
    assert [p['kind'] for p in value['problems']] == ['bad','bad','warn','dim','warn','warn']
    assert 'prompt history' in value['problems'][4]['text'] and '0.4.0' in value['problems'][4]['text']
    assert value['visible'] == ['c','a','broken']
    assert value['searched'] == ['b','broken']
    # The exit notice counts what of the project is still to come, waiting takes too, so
    # it does not end between two of them, and names each one's own workflow.
    exits = value['exitNotices']
    assert exits['all'] == {'generating': 3, 'paused': False, 'project': 'P', 'workflow': 'Alpha and Beta',
                            'ids': ['j1', 'j2'], 'outputs': 1}
    assert (exits['gap']['generating'], exits['gap']['ids']) == (1, ['j2'])
    assert exits['paused']['paused'] is True and exits['paused']['workflow'] == 'Now'
    assert exits['pausedRunning']['paused'] is False  # the running one still ends
    assert exits['over']['generating'] == 0 and exits['never'] is None
    # A list that can't be read leaves no stale "still generating… Cancel" notice behind,
    # but an Output View's own run is not in it and still counts.
    assert exits['unreadable'] == [None, None, 1]
    assert value['exitTexts'] == [
        '3 takes are still generating in P with Alpha and Beta.', '1 take is still generating in P with Alpha.',
        '1 take is waiting in P with Now. Jobs are paused.', 'No more takes are running or waiting in P.']
    assert f"({value['sample']})" in (ROOT / 'README.md').read_text(encoding='utf-8')
    # ComfyUI's logos resolve at its root however the Launcher was opened (#29).
    assert value['roots'] == ['/', '/', '/comfy/', '/comfy/']
    missing = value['missingCases']
    # Packs by exact class list, then by a pack's name pattern; a class several
    # packs list names them all; a Python-only pattern is skipped, not fatal.
    assert missing['packs'] == [
        {'pack': 'KJNodes for ComfyUI', 'classes': ['LTXVAudioVideoMask', 'VAELoaderKJ']},
        {'pack': 'rgthree-comfy', 'classes': ['Power Lora Loader (rgthree)']},
        {'pack': 'Pack A or Pack B', 'classes': ['Shared']},
        {'pack': '', 'classes': ['Unknown']},
    ]
    assert missing['withManager'] == ('Missing node packs: KJNodes for ComfyUI (VAELoaderKJ), rgthree-comfy '
                                      '(Power Lora Loader (rgthree)). Install them, restart ComfyUI, then reload this page.')
    assert missing['withoutManager'] == ('Missing nodes: VAELoaderKJ. Install the node packs that provide them, '
                                         'restart ComfyUI, then reload this page.')
    # Before the row's check answers, nothing is said about nodes: the Modes may not
    # use them. If the check can't answer, the list stands alone rather than being lost.
    assert missing['badge'] == ['Select to check', '']
    assert missing['problems'] == []
    assert missing['failedCheck'] == ['warn', 'Missing node packs: KJNodes for ComfyUI (VAELoaderKJ). Install them, restart ComfyUI, then reload this page.']
    assert missing['checked'] == [
        ['bad', 'Missing nodes: VAELoaderKJ. Install the node packs that provide them, restart ComfyUI, then reload this page.'
                ' VAELoaderKJ is needed by Task → Edit With Words.'],
        ['dim', 'Some Modes of this workflow use nodes that aren’t installed: Other. The current Modes don’t need them.'],
        ['bad', 'routing']]
    # Only what the current Modes need sets the badge, and it no longer hides models.
    assert missing['checkedBadge'] == ['Ready', 'good'] and missing['neededBadge'] == ['Missing nodes', 'bad']
    assert missing['hiddenNoMore'] == ['1 model missing', 'warn']
    # Never Ready in green above a line saying it can't generate.
    assert missing['runProblem'] == ['Can’t generate', 'bad']
    # Help installing comes only with a line that asks for an install, at both call sites.
    assert missing['helpWhenNeeded'] is True and missing['helpOtherModes'] is False
    for name in ('launcher_open_bar', 'launcher_workflows'):
        assert 'asksForInstall(' in (JS / f'{name}.js').read_text(encoding='utf-8')
    assert missing['neededModel'] == 'a.safetensors → models/loras/a.safetensors (L) Needed by Passes → Upscale Pass Only.'
    # Missing nodes never disable Open: the workflow's Modes may not use them.
    bar = (JS / 'launcher_open_bar.js').read_text(encoding='utf-8')
    disabled = bar.split('disabled:', 1)[1].splitlines()[0]
    assert 'missingNodes' not in disabled and 'too_new' in disabled
    assert missing['models'] == [
        r'a.safetensors → D:\c\models\loras\LTX\IC Lora\a.safetensors (Load LoRA)',
        'a.safetensors → models/loras/LTX/a.safetensors (Load LoRA)',
        'm.pt → folder unknown (Odd · model)',
    ]
    landing = (JS / 'sdk_landing.js').read_text(encoding='utf-8')
    gate = landing.split('async function loadNodePacks()', 1)[1].split('\n}', 1)[0]
    # Fetched once, and only when a listed workflow has missing nodes.
    assert "state.nodePacks !== undefined || !state.templates.some(t => missingNodes(t).length)" in gate
    assert "fetchNodePackMappings(api.apiURL(NODE_PACKS_PATH))" in gate
    assert '"/v2/customnode/getmappings?mode=cache"' in (JS / 'node_pack_mappings.js').read_text(encoding='utf-8')


def _run_module_script(body):
    script = r'''
globalThis.window = { addEventListener() {}, localStorage: {getItem() {return null;}} };
globalThis.localStorage = window.localStorage;
globalThis.document = { body: {dataset: {}}, createElement() {throw Error('DOM touched on import');}, querySelector() {return null;}, addEventListener() {} };
const base = __BASE__;
const m = {};
for (const name of ['launcher_view', 'launcher_header', 'launcher_workflows', 'launcher_projects', 'launcher_open_bar', 'sdk_landing']) m[name] = await import(base + name + '.js');
'''.replace('__BASE__', json.dumps(JS.as_uri() + '/')) + body
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_launcher_status_precedence_and_row_badge():
    """A missing package reads Generate unavailable even after a failed Generate set
    the proxy's error; no answer yet reads Checking, never Unreachable (cold start)."""
    if not shutil.which('node'):
        pytest.skip('Node unavailable')
    value = _run_module_script(r'''
const env = m.launcher_header.environmentState, pkg = (installed, supported) => ({installed, supported, version: installed ? '0.1.0' : ''});
const missing = {install: {sdk: pkg(true, true), proxy: pkg(false, false), ready: false}};
const ready = {install: {sdk: pkg(true, true), proxy: pkg(true, true), ready: true}};
const unsupported = {install: {sdk: pkg(true, false), proxy: pkg(true, true), ready: false}};
const proxyError = {error: 'The comfy-api-proxy package is not installed.'};
const states = {
    pending: env(null), slow: env({slow: true}),
    network: env({error: 'ComfyUI didn’t answer.', network: true}), server: env({error: 'Something went wrong.'}),
    missingAfterGenerate: env({...missing, proxy: proxyError}), unsupportedWithError: env({...unsupported, proxy: proxyError}),
    readyWithError: env({...ready, proxy: {error: 'Port taken.'}}), ready: env(ready),
};
const badge = m.launcher_workflows.workflowBadge, checked = {validation: {}, missing_models: []};
const badges = {
    notReady: badge(checked, missing), unsupported: badge(checked, unsupported), ready: badge(checked, ready),
    unknown: badge(checked, null), unreachable: badge(checked, {error: 'x'}),
    missingNodesWin: badge({validation: {missing_nodes: ['X']}}, missing), modelsWin: badge({validation: {}, missing_models: [{}]}, missing),
    unchecked: badge({validation: {}}, missing),
};
const problems = m.launcher_open_bar.pairProblems({}, checked, missing).map(p => p.text);
const nested = env({error: 'ComfyUI returned an unreadable response (502).'}).message;
console.log(JSON.stringify({states, badges, problems, nested, needed: m.launcher_header.PACKAGES_NEEDED, short: m.launcher_open_bar.PACKAGES_MISSING}));
''')
    s = value['states']
    assert [s['pending']['label'], s['pending']['kind']] == ['Checking…', '']
    assert [s['slow']['label'], s['slow']['kind']] == ['Checking…', 'warn'] and 'Check again' in s['slow']['message']
    assert s['network']['label'] == 'Unreachable' and 'didn’t answer' in s['network']['message'] and 'Check again' in s['network']['message']
    assert s['server']['label'] == 'Unreachable' and 'status: Something went wrong. Click ComfyUI' in s['server']['message']
    # The server's own sentence is quoted, not nested in parentheses.
    assert value['nested'].startswith('ComfyUI couldn’t report its status: ComfyUI returned an unreadable response (502). Click')
    assert [s['missingAfterGenerate']['label'], s['missingAfterGenerate']['kind']] == ['Generate unavailable', 'warn']
    assert s['missingAfterGenerate']['message'] == value['needed']
    # The install sentence names the route, as the docs give it.
    route = 'click ⚙ at the right end of the toolbar above the timeline, then go to Settings ▸ Sonder App (experimental)'
    assert route in value['needed'] and route in s['unsupportedWithError']['message']
    assert s['unsupportedWithError']['label'] == 'Unsupported'
    assert s['readyWithError']['label'] == 'Connection problem'
    assert s['ready'] == {'label': 'Ready', 'kind': 'good', 'message': ''}
    b = value['badges']
    assert b['notReady'] == b['unsupported'] == ['Generate unavailable', 'warn']
    assert b['ready'] == b['unknown'] == b['unreachable'] == ['Ready', 'good']
    assert b['missingNodesWin'] == ['Select to check', ''] and b['modelsWin'] == ['1 model missing', 'warn']
    assert b['unchecked'] == ['Select to check', '']
    # The notice says how to install; the Open bar points back to it.
    assert value['problems'] == [value['short']] and 'see the note at the top' in value['short']
    sources = ''.join((JS / f'{name}.js').read_text(encoding='utf-8') for name in ('launcher_header', 'launcher_open_bar', 'launcher_workflows', 'sdk_landing'))
    assert sources.count('comfy-sdk and comfy-api-proxy packages') == 1


def test_launcher_refresh_loading_failure_and_selection():
    """Until a list has loaded its pane says so; a failed first load says couldn't load
    and keeps the selection the page came back with; later failures keep the data."""
    if not shutil.which('node'):
        pytest.skip('Node unavailable')
    value = _run_module_script(r'''
const apply = m.sdk_landing.applyRefreshResults;
const fresh = extra => ({templates: [], projects: [], memory: {}, thumbnails: {}, projectData: {workflow_order: [], unreadable: []},
    loaded: {templates: false, projects: false}, loadFailed: {templates: false, projects: false},
    prefs: {showHidden: false}, selectedProject: '', selectedTemplateId: '', projectSearch: '', ...extra});
const ok = value => ({status: 'fulfilled', value}), fail = message => ({status: 'rejected', reason: Object.assign(new Error(message), {network: true, detail: 'Failed to fetch'})});
const templates = ok({templates: [{template_id: 't1', name: 'One'}, {template_id: 't2', name: 'Two'}]});
const projects = ok({projects: [{folder: 'old', modified_at: '2026-01-01', workflow: 't1'}, {folder: 'back', modified_at: '2025-01-01', workflow: 't1'}],
    workflow_order: ['t1', 't2'], unreadable: []});
const memory = ok({hidden: {workflows: []}});
const texts = st => ({projects: m.launcher_projects.projectsNotice(st), workflows: m.launcher_workflows.workflowsNotice(st, st.projectData.workflow_order.length, 0),
    summary: m.launcher_open_bar.openSummary(st, null, null), list: m.launcher_view.listState(st, 'templates', 'projects')});
const out = {};
const pending = fresh(); out.pending = texts(pending);
// Templates in, projects failed: the workflows pane must not show its import hint.
const half = fresh({selectedProject: 'back', selectedTemplateId: 't2'});
out.halfFailures = apply(half, [templates, fail('ComfyUI didn’t answer.'), memory]).map(e => [e.message, e.detail]);
out.half = {...texts(half), selected: [half.selectedProject, half.selectedTemplateId]};
// Check again recovers: the selection the page came back with survives.
apply(half, [templates, projects, memory]);
out.recovered = {...texts(half), selected: [half.selectedProject, half.selectedTemplateId], failed: half.loadFailed};
// Loaded, then a later refresh fails: the data stays and nothing reads as loading.
apply(half, [fail('x'), fail('y'), fail('z')]);
out.later = {...texts(half), projects: half.projects.length, templates: half.templates.length, failed: half.loadFailed};
// A first load that succeeds with nothing in it shows the real empty states.
const empty = fresh(); apply(empty, [ok({templates: []}), ok({projects: [], workflow_order: [], unreadable: []}), memory]); out.empty = texts(empty);
// With no selection, the newest project is preselected once both lists are in.
const pick = fresh(); apply(pick, [templates, projects, memory]); out.pick = [pick.selectedProject, pick.selectedTemplateId];
// A first load past LISTS_SLOW_MS says so; only the list that failed is named.
out.slow = texts(fresh({listsSlow: true}));
const templatesOnly = fresh(); apply(templatesOnly, [fail('a'), projects, memory]); out.templatesOnly = openSummaryOf(templatesOnly);
function openSummaryOf(st) { return m.launcher_open_bar.openSummary(st, null, null); }
const status = m.sdk_landing.statusFromResult;
out.status = [status(ok({ok: true})), status(fail('ComfyUI didn’t answer.')), status({status: 'rejected', reason: new Error('Something went wrong.')})];
console.log(JSON.stringify(out));
''')
    assert value['pending'] == {'projects': {'text': 'Loading projects…', 'failed': False},
                                'workflows': {'text': 'Loading workflows…', 'failed': False},
                                'summary': 'Loading projects and workflows…', 'list': 'loading'}
    assert value['halfFailures'] == [['ComfyUI didn’t answer.', 'Failed to fetch']]
    half = value['half']
    assert half['projects'] == {'text': 'Projects couldn’t load.', 'failed': True}
    assert half['workflows'] == {'text': 'Workflows couldn’t load.', 'failed': True}
    assert half['summary'].startswith('Projects couldn’t load.') and 'Check again' in half['summary']
    assert value['templatesOnly'].startswith('Workflows couldn’t load.')
    assert value['slow']['projects']['text'].startswith('Still loading projects.') and value['slow']['list'] == 'slow'
    assert value['slow']['workflows']['text'] == 'Still loading workflows…'
    assert value['slow']['summary'] == 'Still loading projects and workflows…'
    assert half['selected'] == ['back', 't2']
    rec = value['recovered']
    assert rec['projects'] is None and rec['list'] == 'ready' and rec['summary'] == 'Choose a project and a workflow.'
    assert rec['selected'] == ['back', 't2'] and rec['failed'] == {'templates': False, 'projects': False}
    later = value['later']
    assert later['projects'] == 2 and later['templates'] == 2 and later['list'] == 'ready'
    assert later['failed'] == {'templates': False, 'projects': False}
    assert value['empty']['projects'] == {'text': 'Start your first project', 'failed': False}
    assert value['empty']['workflows']['text'].startswith('Export an API workflow')
    assert value['pick'] == ['old', 't1']
    assert value['status'] == [{'ok': True}, {'error': 'ComfyUI didn’t answer.', 'network': True},
                               {'error': 'Something went wrong.', 'network': False}]
    # The panes and the bar draw their empty lines through these helpers, never by
    # testing the arrays themselves (an unloaded list is empty too).
    projects_js = (JS / 'launcher_projects.js').read_text(encoding='utf-8')
    workflows_js = (JS / 'launcher_workflows.js').read_text(encoding='utf-8')
    bar_js = (JS / 'launcher_open_bar.js').read_text(encoding='utf-8')
    assert 'projectsNotice(state)' in projects_js.split('export function mountProjects', 1)[1]
    assert "!state.projects.length && !state.projectData.unreadable.length) scroll.append" not in projects_js
    assert 'workflowsNotice(state, ordered.length, list.children.length)' in workflows_js
    assert 'openSummary(state, project, template)' in bar_js.split('export function mountOpenBar', 1)[1]
    # "No projects match" only once the list has loaded.
    assert "state.projectSearch && !rows.length && listState(state, 'projects') === 'ready'" in projects_js
    landing = (JS / 'sdk_landing.js').read_text(encoding='utf-8')
    lists = landing.split('async function refreshLists()', 1)[1].split('\n}', 1)[0]
    # The lists go through the tested reducer; the status through the shared checker,
    # never awaited by the lists (callers act on the lists only).
    assert 'applyRefreshResults(state, lists)' in lists and 'void statusCheck()' in lists
    assert 'LIST_TIMEOUT_MS' in lists and 'LISTS_SLOW_MS' in lists and 'await status' not in lists
    boot = landing.split('function boot()', 1)[1]
    assert "request: () => call('/sonder-editor/sdk/status', {}, STATUS_TIMEOUT_MS), slowMs: STATUS_SLOW_MS" in boot
    # Every Check again (the panes and the ComfyUI menu) goes through checkAgain.
    assert 'checkAgain: () => void run(checkAgain)' in landing
    assert "button('Check again', () => { close(); void run(checkAgain); })" in landing
    assert landing.count('void run(refresh)') == 0


def test_launcher_status_checker_shares_one_call():
    """Check again on a slow ComfyUI joins the status call in flight instead of
    dropping it; the slow state fires once, only while the page is still waiting."""
    if not shutil.which('node'):
        pytest.skip('Node unavailable')
    value = _run_module_script(r'''
const timers = {pending: new Map(), next: 1, setTimeout(fn) { const id = this.next++; this.pending.set(id, fn); return id; }, clearTimeout(id) { this.pending.delete(id); },
    fire() { const fns = [...this.pending.values()]; this.pending.clear(); fns.forEach(fn => fn()); }};
const events = [], resolvers = [];
let waiting = true;
const check = m.sdk_landing.statusChecker({timers, slowMs: 15000, waiting: () => waiting,
    request: () => new Promise((resolve, reject) => resolvers.push({resolve, reject})),
    slow: () => events.push('slow'), apply: status => events.push(['apply', status])});
const a = check(), b = check();
const out = {sameCall: a === b, requests: resolvers.length, timers: timers.pending.size};
timers.fire(); out.afterSlow = [...events];
resolvers[0].resolve({ok: true}); await a;
out.afterAnswer = [...events]; out.timersAfter = timers.pending.size;
// A later check is a new call; with an answer on screen it sets no slow timer.
waiting = false; const c = check(); out.newCall = c !== a && resolvers.length === 2; out.noTimer = timers.pending.size === 0;
resolvers[1].reject(Object.assign(new Error('ComfyUI didn’t answer.'), {network: true})); await c;
out.last = events.at(-1);
// An answer before the slow mark cancels it.
waiting = true; const d = check(); resolvers[2].resolve({ok: 1}); await d; timers.fire(); out.noLateSlow = events.filter(e => e === 'slow').length === 1;
console.log(JSON.stringify(out));
''')
    assert value['sameCall'] is True and value['requests'] == 1 and value['timers'] == 1
    assert value['afterSlow'] == ['slow']
    assert value['afterAnswer'] == ['slow', ['apply', {'ok': True}]] and value['timersAfter'] == 0
    assert value['newCall'] is True and value['noTimer'] is True
    assert value['last'] == ['apply', {'error': 'ComfyUI didn’t answer.', 'network': True}]
    assert value['noLateSlow'] is True


def test_phase5_badge_order_needed_by_and_controls_off_line():
    """An unchecked row says so before its notes; "Needed by" names its own node
    inside a multi-pack sentence; Controls off for a missing node get one capped
    dim line once the check answered (UX pass Phase 5)."""
    value = _run_module_script(r'''
const lw = m.launcher_workflows, badge = lw.workflowBadge;
const mappings = {
    'comfyui-ltxvideo': [['LTXVSetVideoLatentNoiseMasks'], {title_aux: 'ComfyUI-LTXVideo'}],
    'comfyui-kjnodes': [['ModelPreviewOverrideKJ', 'VAELoaderKJ'], {title_aux: 'KJNodes for ComfyUI'}],
};
const run = [{class_type: 'LTXVSetVideoLatentNoiseMasks'}, {class_type: 'ModelPreviewOverrideKJ', needed_by: ['Passes → Refining Pass Only']},
    {class_type: 'VAELoaderKJ'}];
const off = Array.from({length: 10}, (_, i) => ({label: `C${i % 9}`, class_type: 'GrowMaskWithBlur'}));
const badges = {
    uncheckedWithNotes: badge({validation: {warnings: ['a', 'b', 'c']}}),
    checkedWithNotes: badge({validation: {warnings: ['a', 'b', 'c']}, missing_models: []}),
    oneNote: badge({validation: {warnings: ['a']}, missing_models: []}),
    errorsWin: badge({validation: {errors: ['bad'], warnings: ['a']}}),
    twoModels: badge({validation: {}, missing_models: [{}, {}]}),
};
const lines = {
    twoPacks: lw.missingNodeLines({validation: {missing_nodes: run.map(r => r.class_type)}, run_missing_nodes: run}, mappings).map(l => [l.kind, l.text]),
    offUnchecked: lw.missingNodeLines({validation: {missing_nodes: ['GrowMaskWithBlur'], controls_off_missing: off}}, null),
    offChecked: lw.missingNodeLines({validation: {missing_nodes: [], controls_off_missing: off}, run_missing_nodes: []}, null).map(l => [l.kind, l.text]),
    offFailedCheck: lw.missingNodeLines({validation: {controls_off_missing: off.slice(0, 2)}, requirements_error: 'x'}, null).map(l => [l.kind, l.text]),
    offAbsent: lw.missingNodeLines({validation: {missing_nodes: []}, run_missing_nodes: []}, null),
    offHelp: lw.asksForInstall(lw.missingNodeLines({validation: {controls_off_missing: off}, run_missing_nodes: []}, null)),
};
const bar = m.launcher_open_bar.pairProblems({}, {validation: {missing_nodes: [], controls_off_missing: off.slice(0, 1)}, run_missing_nodes: [], missing_models: []}, {}, {}, null).map(p => [p.kind, p.text]);
const parity = lw.nodesNeededBy(['A', 'B', 'C'], [{class_type: 'A', needed_by: ['X → Y', 'Z → W']}, {class_type: 'C', needed_by: ['Q → R']}]);
console.log(JSON.stringify({badges, lines, bar, parity, plural: [m.launcher_view.plural(1, 'note'), m.launcher_view.plural(0, 'note')]}));
''')
    b = value['badges']
    assert b['uncheckedWithNotes'] == ['Select to check', '']
    assert b['checkedWithNotes'] == ['3 notes', 'warn'] and b['oneNote'] == ['1 note', 'warn']
    assert b['errorsWin'] == ['Can’t generate', 'bad'] and b['twoModels'] == ['2 models missing', 'warn']
    assert value['plural'] == ['1 note', '0 notes']
    lines = value['lines']
    # The attribution names its own node, after the whole pack sentence.
    assert lines['twoPacks'] == [['bad', 'Missing node packs: ComfyUI-LTXVideo (LTXVSetVideoLatentNoiseMasks), KJNodes for ComfyUI '
                                         '(ModelPreviewOverrideKJ, VAELoaderKJ). Install them, restart ComfyUI, then reload this page.'
                                         ' ModelPreviewOverrideKJ is needed by Passes → Refining Pass Only.']]
    # Nothing before the check answers; deduped and capped after it, also with no
    # missing-node line (a pack removed after import); never asks for an install.
    assert lines['offUnchecked'] == [] and lines['offAbsent'] == [] and lines['offHelp'] is False
    assert lines['offChecked'] == [['dim', 'Controls off until their nodes are installed: C0, C1, C2, C3, C4, C5, C6, C7 (+1 more).']]
    assert lines['offFailedCheck'] == [['dim', 'Controls off until their nodes are installed: C0, C1.']]
    assert value['bar'] == [['dim', 'Controls off until their nodes are installed: C0.']]
    # The Generate refusal writes the same sentence (SdkRunner._missing_nodes_text).
    from server.sdk_runner import SdkRunner
    from server.sdk_templates import missing_nodes_message
    readiness = {'missing_nodes': ['A', 'B', 'C'], 'needed_by_nodes': {'A': ['X → Y', 'Z → W'], 'C': ['Q → R']}}
    server_text = SdkRunner._missing_nodes_text(readiness)
    assert server_text.startswith(missing_nodes_message(['A', 'B', 'C']))
    assert server_text[len(missing_nodes_message(['A', 'B', 'C'])):] == value['parity']


def _node_json(script):
    if not shutil.which('node'):
        pytest.skip('Node unavailable')
    done = subprocess.run(['node', '--input-type=module'], input=script.replace('__BASE__', json.dumps(JS.as_uri() + '/')),
                          capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_REPAIR_PRELUDE = r"""
globalThis.window = { addEventListener() {}, removeEventListener() {}, localStorage: {getItem() {return null;}} };
globalThis.localStorage = window.localStorage;
class Node {
    constructor(tag) { Object.assign(this, { tag, children: [], attrs: {}, dataset: {}, style: {}, listeners: {}, className: '', disabled: false, text: '' }); this.classList = { add() {}, toggle() {}, remove() {} }; }
    append(...nodes) { this.children.push(...nodes); } replaceChildren(...nodes) { this.children = nodes; }
    setAttribute(k, v) { this.attrs[k] = v; } removeAttribute(k) { delete this.attrs[k]; } getAttribute(k) { return this.attrs[k] ?? null; } addEventListener(k, f) { this.listeners[k] = f; }
    removeEventListener() {} showModal() { this.open = true; } close() { this.open = false; } remove() { this.removed = true; } focus() { globalThis.focused = this; }
    set textContent(v) { this.text = v; } get textContent() { return this.text + this.children.map(c => c.textContent ?? String(c)).join(''); }
}
globalThis.document = { body: new Node('body'), head: new Node('head'), createElement: tag => new Node(tag), querySelector() { return null; }, addEventListener() {}, removeEventListener() {}, activeElement: null };
const { repairSummary, mountRepairDialog } = await import(__BASE__ + 'launcher_repair.js');
const tick = () => new Promise(r => setTimeout(r, 0));
"""


def test_repair_summary_says_what_is_lost():
    cases = {
        'healthy': {'status': 'healthy', 'problems': []},
        'unavailable': {'status': 'unrepairable', 'reason': 'unavailable', 'problems': []},
        'unknown': {'status': 'unrepairable', 'reason': 'something_new', 'problems': []},
        'damaged': {'status': 'damaged', 'problems': [
            {'kind': 'history', 'outcome': 'entries_dropped', 'kept': 1, 'lost': 2},
            *[{'kind': 'details', 'outcome': 'dropped', 'name': f'take{i}.mp4'} for i in range(7)],
            {'kind': 'details', 'outcome': 'restored', 'name': 'back.mp4'},
            {'kind': 'job', 'outcome': 'dropped'}, {'kind': 'unused', 'outcome': 'dropped'},
            {'kind': 'leftover', 'outcome': 'set_aside', 'count': 2}]},
    }
    for outcome, kept, lost in (('restored', 3, 0), ('previous', 2, 0), ('previous', 2, 1),
                                ('previous', None, 0), ('salvaged', 1, 4), ('emptied', 0, None)):
        cases[f'{outcome}-{kept}-{lost}'] = {'status': 'damaged', 'problems': [
            {'kind': 'history', 'outcome': outcome, 'kept': kept, 'lost': lost}]}
    out = _node_json(_REPAIR_PRELUDE + f"const cases = {json.dumps(cases)};\n"
                     "console.log(JSON.stringify(Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, repairSummary(v)]))));")
    assert out['healthy'] == {'lines': ['Nothing is missing or damaged.'], 'canRepair': False}
    assert not out['unavailable']['canRepair'] and 'can’t be read right now' in out['unavailable']['lines'][0]
    assert not out['unknown']['canRepair'] and 'backup' in out['unknown']['lines'][0]
    assert out['damaged'] == {'canRepair': True, 'lines': [
        'Prompt history: 2 entries are lost. 1 entry stays.',
        '1 part is restored in full.',
        '7 assets lose their generation details: take0.mp4, take1.mp4, take2.mp4, take3.mp4, take4.mp4 and 2 more. '
        'The media and its place on the timeline stay.',
        '1 Render Queue job is removed, because the settings can’t be found.',
        '1 unused part is removed.',
        '2 damaged unused files are set aside, so they can’t stop a save.']}
    assert out['restored-3-0']['lines'] == ['Prompt history: restored in full.']
    assert out['previous-2-1']['lines'] == [
        'Prompt history: goes back to the version before (2 entries; 1 more can’t be found).']
    assert out['previous-2-0']['lines'] == ['Prompt history: goes back to the version before (2 entries).']
    assert out['previous-None-0']['lines'] == ['Prompt history: goes back to the version before.']
    assert 'never saved' in out['salvaged-1-4']['lines'][0]
    assert out['emptied-0-None']['lines'] == ['Prompt history: lost. It starts empty.']


def test_every_reason_the_server_gives_has_its_own_sentence():
    from server import project_repair
    import inspect as source_of
    import re
    reasons = set(re.findall(r'(?:_Unrepairable|RepairRefused)\("([a-z_]+)"\)', source_of.getsource(project_repair)))
    reasons |= set(re.findall(r'self\.reason = "([a-z_]+)"', source_of.getsource(project_repair)))
    reasons -= {'healthy'}
    text = (JS / 'launcher_repair.js').read_text(encoding='utf-8')
    assert reasons and all(f'    {reason}: ' in text for reason in reasons), reasons


def test_repair_dialog_repairs_only_the_plan_it_showed():
    out = _node_json(_REPAIR_PRELUDE + r"""
const log = []; let failRepair = true, digest = 'one';
const damaged = () => ({ status: 'damaged', digest, problems: [{ kind: 'job', outcome: 'dropped' }] });
mountRepairDialog({ name: 'P', check: async () => { log.push('check'); return damaged(); },
    repair: async d => { log.push('repair ' + d); if (failRepair) throw new Error('The project changed since it was checked. Check it again.'); return { backup: 'state/x.bak' }; },
    onClose: () => log.push('closed') });
await tick(); await tick();
const dialog = document.body.children[0], [, , body, error, actions] = dialog.children;
const labels = () => actions.children.map(b => b.textContent), press = async label => { const b = actions.children.find(b => b.textContent === label); b.listeners.click({}); await tick(); await tick(); };
const steps = [[labels(), globalThis.focused?.textContent]];
await press('Repair'); steps.push([labels(), error.textContent, body.textContent]);
digest = 'two'; failRepair = false;
await press('Check again'); steps.push([labels(), error.textContent]);
await press('Repair'); steps.push([labels(), body.textContent]);
await press('Close');
console.log(JSON.stringify({ log, steps, removed: !!dialog.removed }));
""")
    assert out['steps'][0] == [['Close', 'Repair'], 'Close']  # Enter never repairs by accident
    assert out['steps'][1] == [['Close', 'Check again'], 'The project changed since it was checked. Check it again.', '']
    assert out['steps'][2] == [['Close', 'Repair'], '']
    assert out['steps'][3] == [['Close'], 'Repaired. The copy of project.json is state/x.bak in the project’s folder.']
    assert out['log'] == ['check', 'repair one', 'check', 'repair two', 'closed'] and out['removed']


def test_repair_dialog_ignores_an_answer_after_it_was_closed():
    out = _node_json(_REPAIR_PRELUDE + r"""
let answer; const closed = [];
const close = mountRepairDialog({ name: 'P', check: () => new Promise(r => { answer = r; }), repair: async () => ({}), onClose: () => closed.push(1) });
await tick(); close();
const before = document.body.children[0].textContent;
answer({ status: 'damaged', digest: 'x', problems: [{ kind: 'job', outcome: 'dropped' }] }); await tick(); await tick();
console.log(JSON.stringify({ same: document.body.children[0].textContent === before, closed: closed.length }));
""")
    assert out == {'same': True, 'closed': 1}


def test_repair_dialog_says_what_stays_undone_and_why_it_was_refused():
    out = _node_json(_REPAIR_PRELUDE + r"""
const answers = [{ backup: 'state/x.bak', left_in_place: ['a', 'b'], reopened: false }];
let refuse = true;
mountRepairDialog({ name: 'P', check: async () => ({ status: 'damaged', digest: 'd', problems: [{ kind: 'job', outcome: 'dropped' }] }),
    repair: async () => { if (refuse) { const err = new Error('generic'); err.payload = { reason: 'no_locks' }; throw err; } return answers[0]; } });
await tick(); await tick();
const [, , body, error, actions] = document.body.children[0].children;
const labels = () => actions.children.map(b => b.textContent), press = async label => { actions.children.find(b => b.textContent === label).listeners.click({}); await tick(); await tick(); };
await press('Repair'); const refused = error.textContent;
refuse = false; await press('Check again'); await press('Repair');
console.log(JSON.stringify({ refused, body: body.textContent, labels: labels(), role: error.attrs.role }));
""")
    assert 'drive doesn’t support file locks' in out['refused'] and out['role'] == 'alert'
    assert '2 damaged files couldn’t be set aside' in out['body'] and 'couldn’t be opened afterwards' in out['body']
    assert out['labels'] == ['Close', 'Check again']


def test_repair_dialog_can_be_left_while_it_checks_but_not_while_it_repairs():
    out = _node_json(_REPAIR_PRELUDE + r"""
let finish, repairs = 0, closed = 0;
mountRepairDialog({ name: 'P', check: async () => ({ status: 'damaged', digest: 'd', problems: [{ kind: 'job', outcome: 'dropped' }] }),
    repair: () => { repairs++; return new Promise(r => { finish = r; }); }, onClose: () => closed++ });
const dialog = document.body.children[0], actions = dialog.children[4];
const during = actions.children.map(b => [b.textContent, b.disabled]);
await tick(); await tick();
const go = actions.children.find(b => b.textContent === 'Repair');
go.listeners.click({}); go.listeners.click({});
const repairing = actions.children.map(b => [b.textContent, b.disabled]);
dialog.listeners.cancel({ preventDefault() {} });
const closedWhileRepairing = closed;
finish({ backup: 'b', left_in_place: [], reopened: true }); await tick(); await tick();
dialog.listeners.cancel({ preventDefault() {} });
console.log(JSON.stringify({ during, repairing, repairs, closedWhileRepairing, closed }));
""")
    assert out['during'] == [['Close', False]]
    assert out['repairing'] == [['Close', True], ['Repair', True]]
    assert (out['repairs'], out['closedWhileRepairing'], out['closed']) == (1, 0, 1)


def test_the_project_menu_offers_check_and_repair():
    source = (JS / 'sdk_landing.js').read_text(encoding='utf-8')
    assert "button('Check and repair…', () => { close(); checkAndRepair(project); }, { disabled: !!project.too_new })" in source
    assert "{ digest }) }); void run(async () => { await refresh(); }); return result;" in source
    assert '/storage`' in source and '${path}/check' in source and '${path}/repair' in source
