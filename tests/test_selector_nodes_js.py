"""Dynamic dropdowns across ComfyUI definition refresh and graph load."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest


JS = Path(__file__).resolve().parents[1] / "web" / "js"


def run_js(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for frontend tests")
    result = subprocess.run(
        [node, "--input-type=module"], input=script, text=True,
        capture_output=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def selector():
    source = (JS / "selector_nodes.js").read_text(encoding="utf-8")
    source = source.replace('import { app } from "/scripts/app.js";', '')
    source = source.replace('"./control_bindings.js"', json.dumps((JS / "control_bindings.js").as_uri()))
    return """
import assert from 'node:assert/strict';
const app = {registerExtension(ext) { this.ext = ext; }};
globalThis.requestAnimationFrame = fn => fn();
""" + source + r"""
class Selector {}
await app.ext.beforeRegisterNodeDef(Selector, {name:'SonderSelector'});
const defaults = Object.freeze(['Option 1','Option 2']);
const root = {nodes:[]};
app.graph = root;
function make(graph, text = ' A \r\n B\n') {
    const choice = {name:'choice', value:'B', options:{values:defaults}, calls:0,
        callback() {this.calls++}};
    const list = {name:'choice_list',value:text};
    const node = Object.assign(new Selector(), {id:1, graph, type:'SonderSelector',
        widgets:[choice,list],inputs:[{name:'choice',widget:{name:'choice'}},{name:'choice_list'}]});
    graph.nodes.push(node);
    node.onNodeCreated();
    return {choice,list,node};
}
function sub(rootGraph, name='choice') {
    return {rootGraph, nodes:[], inputs:[{name,linkIds:[1]}],
        getLink:()=>({target_id:1,target_slot:0}), getNodeById(id){return this.nodes.find(n=>n.id===id)}};
}
function host(graph, subgraph, value='B') {
    const widget = {value, options:{values:defaults, flag:true}};
    const input = {name:subgraph.inputs[0].name};
    graph.nodes.push({id:graph.nodes.length+1, subgraph, inputs:[input],
        getWidgetFromSlot(slot){assert.equal(slot,input);return widget}});
    return widget;
}
"""


def test_refresh_preserves_pick_and_edit_semantics(selector):
    run_js(selector + r"""
const {choice,list}=make(root);
choice.options.values=defaults;
choice.value='missing';
app.ext.refreshComboInNodes();
assert.deepEqual(choice.options.values,['A','B']);
assert.equal(choice.value,'missing');
const options=choice.options.values;
list.value='A\nB';
list.callback();
assert.equal(choice.options.values,options);
assert.equal(choice.calls,1);
list.value='C\nD';
list.callback();
assert.equal(choice.value,'C');
assert.equal(choice.calls,2);
list.value='';
list.callback();
assert.equal(choice.value,'');
assert.deepEqual(choice.options.values,['']);
const empty=make(root,'');
app.ext.afterConfigureGraph([], app, {graph:root});
assert.deepEqual(empty.choice.options.values,['']);
assert.equal(empty.choice.value,'B');
""")


def test_promoted_instances_nested_hosts_and_other_graph(selector):
    run_js(selector + r"""
const graph=sub(root), nested=sub(root,'outer');
const {node,choice,list}=make(graph);
node.inputs[0].link=1;
const first=host(root,graph,'A'), second=host(root,graph), inner=host(nested,graph);
const outer=host(root,nested);
const locked=Object.freeze(host(root,graph));
const all=[first, second, inner, outer, choice];
app.rootGraph=root;
app.graph=graph;
for(const hook of ['refreshComboInNodes','afterConfigureGraph']) {
    for(const w of all) w.options.values=defaults;
    if (hook === 'afterConfigureGraph') app.ext.afterConfigureGraph([], app, {graph:root});
    else app.ext.refreshComboInNodes();
    for(const w of all) assert.deepEqual(w.options.values,['A','B']);
}
const other={nodes:[]}, otherSub=sub(other);
const empty=make(otherSub,'');
empty.node.inputs[0].link=1;
const copy=host(other,otherSub);
app.ext.afterConfigureGraph([], app, {graph:other});
assert.deepEqual(copy.options.values,['']);
assert.deepEqual(empty.choice.options.values,['']);
assert.equal(copy.value,'B');
list.value='C\nD';
list.callback();
for(const w of all) assert.deepEqual(w.options.values,['C','D']);
assert.equal(first.options.flag,true);
assert.notEqual(first.options.values,second.options.values);
assert.equal(first.value,'A');
assert.equal(second.value,'B');
assert.equal(choice.value,'C');
assert.equal(locked.options.values,defaults);
node.inputs[1].link=0;
first.options.values=defaults;
choice.options.values=defaults;
app.ext.refreshComboInNodes();
assert.equal(first.options.values,defaults);
assert.equal(choice.options.values,defaults);
list.value='linked';
list.callback();
assert.equal(first.options.values,defaults);
""")


def test_promoted_menu_stops_at_first_widget_in_each_shared_definition(selector):
    run_js(selector + r"""
const graph=sub(root), nested=sub(root);
const {node,list}=make(graph);
node.inputs[0].link=1;
host(nested,graph);
const outer=host(root,nested);
for(const g of [graph,nested]) {
    g.inputs[0].linkIds=[1,2];
    g.getLink=id=>{
        assert.equal(id,1,'expanded a second branch');
        return {target_id:1,target_slot:0};
    };
}
list.value='Blue';
list.callback();
assert.deepEqual(outer.options.values,['Blue']);
""")


def test_save_video_refresh_only_restores_output_menu():
    source = (JS / "extension.js").read_text(encoding="utf-8")

    def between(start, end):
        begin = source.index(start)
        return source[begin:source.index(end, begin)]

    run_js(f"""
import assert from 'node:assert/strict';
import {{graphsOf,nodesOf}} from {json.dumps((JS / 'control_bindings.js').as_uri())};
const CUSTOM_OUTPUT_KIND_VIDEO='Video File', CUSTOM_OUTPUT_KIND_OPTIONS=['Video File','PNG Sequence'];
{between('function findWidget(', 'function setWidgetVisible(')}
{between('function syncSaveVideoOutputKinds(', 'function installSaveVideoPresetUi(')}
const extension = {{{between('    name: "sonder.editor",', '    async beforeRegisterNodeDef(')}}};
""" + """
function save(value,values) {
    return {type:'SonderSaveVideo',widgets:[{name:'mode',value},
        {name:'custom_output_kind',value:'Video File',options:{values}}],
        setSize(){assert.fail('resized')},_sonderSyncSavePresetUi(){assert.fail('full sync')}};
}
const take=save('Take',CUSTOM_OUTPUT_KIND_OPTIONS), video=save('Video',['Video File']);
const app={rootGraph:{nodes:[video,{subgraph:{nodes:[take]}}]}};
extension.refreshComboInNodes();
assert.deepEqual(take.widgets[1].options.values,['Video File']);
assert.deepEqual(video.widgets[1].options.values,['Video File','PNG Sequence']);
""")
