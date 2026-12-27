"""Paused video uses real seek timeouts and controllable decoder events."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from test_playback_prebuffer_js import _SURFACE_LOADER


MODULE = Path(__file__).resolve().parents[1] / "web/js/viewport_surface.js"


def run_surface(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for viewport tests")
    script = _SURFACE_LOADER + HARNESS.replace("MODULE_URL", json.dumps(MODULE.as_uri())) + body
    result = subprocess.run([node, "--input-type=module"], input=script, capture_output=True,
                            text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr[-3500:]


HARNESS = r"""
import assert from 'node:assert/strict';
import {getEventListeners} from 'node:events';
import {setTimeout as sleep} from 'node:timers/promises';
const {createViewportSurface}=await loadSurface(MODULE_URL, 'state,');
class Video extends EventTarget {
    constructor() {
        super();
        Object.assign(this, {videoWidth:320, videoHeight:180, duration:100,
            readyState:4, paused:true, seeking:false, time:0, writes:[]});
    }
    set currentTime(t) {
        this.writes.push(t);
        this.time=t;
        this.seeking=true;
        this.readyState=1;
    }
    get currentTime() { return this.time; }
    requestVideoFrameCallback(cb) { this.cb=cb; return 1; }
    cancelVideoFrameCallback() { this.cb=null; }
    release(name='seeked', ready=4) {
        this.seeking=false;
        this.readyState=ready;
        this.dispatchEvent(new Event(name));
        if (ready>=2) this.cb?.(performance.now(),{mediaTime:this.time});
    }
    play() { this.paused=false; return Promise.resolve(); }
    pause() { this.paused=true; }
    load() {}
    removeAttribute(k) { delete this[k]; }
}
globalThis.window={setTimeout,clearTimeout};
globalThis.document={createElement:()=>new Video(),visibilityState:'visible',hasFocus:()=>true};
globalThis.requestAnimationFrame=()=>1;
globalThis.cancelAnimationFrame=()=>{};
globalThis.Image=class {
    set src(v) { this.width=320; this.height=180; queueMicrotask(()=>this.onload()); }
};
globalThis.fetch=async()=>({ok:true,blob:async()=>new Blob(['video'])});
const until=async fn=>{
    for(let i=0;i<300;i++) { if(fn()) return; await sleep(10); }
    assert.fail('condition not reached: '+fn);
};
let size=1;
const clip=(id,track=0,opacity=1)=>({clip_id:id,track_index:track,opacity,
    source_path:id+'.mp4',timeline_start_frame:0,timeline_end_frame:200,source_in_frame:0});
function fixture(clips=[clip('a')],fps=24,guide=false) {
    const scene={scene_id:'one',clips,audio_tracks:[],
        guide_frames:guide?[{asset_id:'guide',frame_index:0}]:[]};
    let frame=25;
    const draws=[], cache={};
    const ctx=new Proxy({globalAlpha:1,drawImage(el){
        draws.push({el,time:el.currentTime,ready:el.readyState,seeking:el.seeking});
    }},{get:(o,k)=>o[k]??(()=>{})});
    const surface=createViewportSurface({
        canvas:{width:320,height:180,getContext:()=>ctx},videoCache:cache,
        initialLiveMediaEnabled:true,getScene:()=>scene,getFrame:()=>frame,
        setFrame:v=>frame=v,getFps:()=>fps,getTotalFrames:()=>200,
        getAssetForSourcePath:()=>({width:320,height:180,asset_type:'video',size_bytes:size}),
        getGuideAsset:()=>({path:'guide.png'}),buildViewUrl:p=>'https://test/'+p,
        isPrebufferEnabled:()=>false,
    });
    const render=f=>{frame=f;surface.renderFrame()};
    render(frame);
    return {surface,scene,draws,cache,render};
}
const watching=v=>getEventListeners(v,'canplay').length;
"""


def test_late_layer_replaces_guide_once_only_when_ready():
    run_surface("""
const {draws,cache,surface}=fixture([clip('a')],24,true);
await until(()=>draws.length>0);
const v=cache.a;
assert.ok(draws[0].el instanceof Image);
assert.equal(draws.at(-1).ready,1);
assert.equal(watching(v),1);
const count=draws.length;
v.release('seeked',1);
v.release('loadeddata',1);
v.time+=1;
v.release('canplay');
assert.equal(draws.length,count);
v.time=v.writes[0];
v.release('canplay');
const final=draws.length;
assert.ok(final>count);
assert.equal(draws.at(-1).el,v);
assert.equal(draws.at(-1).ready,4);
v.release();
assert.equal(draws.length,final);
assert.equal(watching(v),0);
assert.equal(v.writes.length,1);
surface.destroy();
""")


def test_two_late_layers_repaint_without_restarting_either_seek():
    run_surface("""
const {draws,cache,surface}=fixture([clip('a'),clip('b',1,.5)]);
await until(()=>draws.length>0);
const count=draws.length;
cache.b.release();
assert.equal(draws.length,2*count);
assert.equal(draws.at(-1).ready,4);
cache.b.release('canplay');
assert.equal(draws.length,2*count);
cache.a.release('loadeddata');
assert.equal(draws.length,3*count);
for(const v of [cache.a,cache.b]) {
    assert.equal(v.writes.length,1);
    assert.equal(watching(v),0);
}
surface.destroy();
""")


@pytest.mark.parametrize("action", ["new", "play", "scene", "clear", "destroy", "resolving"])
def test_obsolete_frame_cannot_repaint(action):
    run_surface("const action="+json.dumps(action)+";" + """
const {surface,cache,scene,draws,render}=fixture();
await until(()=>cache.a?.seeking);
const v=cache.a;
if(action!=='resolving') {
    await until(()=>draws.length>0);
    assert.equal(watching(v),1);
}
if(action==='new') render(201);
if(action==='play') surface.startPlayback();
if(action==='scene') scene.scene_id='two';
if(action==='clear'||action==='resolving') surface.clearMediaCache();
if(action==='destroy') surface.destroy();
const count=draws.length;
v.release();
assert.equal(draws.length,count);
assert.equal(watching(v),0);
if(action==='resolving') {
    await sleep(520);
    assert.equal(draws.length,0);
    assert.equal(watching(v),0);
}
if(action!=='destroy') surface.destroy();
""")


@pytest.mark.parametrize("failure", ["lost", "changed", "error"])
def test_late_layer_rechecks_coverage_after_another_video_is_lost(failure):
    run_surface("const failure="+json.dumps(failure)+";" + """
const {surface,cache,scene,draws}=fixture([clip('a'),clip('b',1),clip('c',2,.5)]);
await until(()=>draws.length>0);
assert.equal(cache.a,undefined);
const b=cache.b;
b.release();
if(failure==='error') b.error={code:4};
else b.src=failure==='lost'?'':'other.mp4';
// The next resolution can no longer use b as an opaque cover.
scene.clips[1].muted=true;
cache.c.release();
await until(()=>cache.a?.seeking);
cache.a.release();
await until(()=>draws.some(d=>d.el===cache.a && d.ready===4));
surface.destroy();
""")


@pytest.mark.parametrize("fps", [24, 30, 60, 120])
def test_in_time_frame_steps_seek_and_paint_once(fps):
    run_surface(f"const fps={fps};" + """
const {surface,cache,render,draws}=fixture([clip('a')],fps);
for(const f of [25,26,27]){
    if(f!==25) render(f);
    await until(()=>cache.a?.seeking || draws.length>f-25);
    const v=cache.a;
    assert.equal(v.currentTime,(f+.5)/fps);
    assert.ok(v.seeking);
    v.release();
    await until(()=>draws.length>f-25);
    assert.equal(draws.at(-1).time,(f+.5)/fps);
    assert.equal(draws.at(-1).ready,4);
    assert.equal(watching(v),0);
    assert.equal(draws.length,f-24);
}
surface.destroy();
""")


def test_asset_refresh_replaces_only_pending_video_without_a_ready_event():
    run_surface("""
const {surface,cache,draws}=fixture();
await until(()=>draws.length>0);
const v=cache.a, src=v.src;
size++;
surface.clearPlaybackWarmState('assets-refresh');
await until(()=>v.src && v.src!==src && v.writes.length===2);
v.release();
await until(()=>draws.at(-1).ready===4);
assert.equal(v.writes.length,2);
assert.equal(watching(v),0);
surface.destroy();
""")


def test_play_takes_over_a_pending_paused_readiness_wait():
    run_surface("""
const {surface,cache,render}=fixture(undefined,60);
await until(()=>cache.a?.seeking);
const v=cache.a;
render(26);
await until(()=>watching(v)===1);
surface.startPlayback();
const active=surface.state.activePlaybackVideos.get('a');
await until(()=>watching(v)>0 && active.pendingPrepare);
v.release('canplay');
await active.pendingPrepare;
assert.ok(surface.state.isPlaying && active.readyForDraw);
// Playback accepts the adjacent frame within its existing start tolerance.
// The cancelled paused request must not force a new seek on that element.
assert.deepEqual(v.writes,[25.5/60]);
surface.destroy();
""")
