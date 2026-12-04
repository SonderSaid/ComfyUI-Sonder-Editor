"""Rollback Phase 4b: a prompt-format history step deletes or re-creates exactly the
format it names, and a refused one is skipped like a scene step.

Drives the real press, project queue, `_mutateReferences`, `_runVersionedProjectMutation`
and notification bus (the `test_history_skip_refused.py` harness) against a small
in-memory profile server that answers as the routes do.
"""
import pytest
from test_history_skip_refused import _run

BOTH = pytest.mark.parametrize("operation", ["undo", "redo"])

SERVER = """
        const server={profiles:[{profile_id:'p',version:'1',name:'P',content_hash:'hp'}],
            tick:1,inUse:new Set(),requests:[],next:{},committed:[]};
        const hashOf=(create)=>`h:${create.profile_id}:${JSON.stringify(create.definition||{})}`;
        const stored=(create)=>({profile_id:String(create.profile_id).trim(),
            version:String(create.version).trim(),name:create.name,...(create.definition||{}),
            content_hash:hashOf(create)});
        const payload=()=>({project_id:'project',prompt_context_profiles:structuredClone(server.profiles),
            prompt_semantic_units:[],prompt_context_catalog:{profiles:[]},references:[]});
        const ans=(status,body)=>new Response(JSON.stringify(body),{status,headers:{
            'Content-Type':'application/json','X-Sonder-Project-Id':'project',
            'X-Sonder-Project-Modified-At':`2026-12-03T10:00:00.${String(server.tick).padStart(6,'0')}`}});
        const keys=()=>server.profiles.map(p=>`${p.profile_id}@${p.version}`);
        const scripted=(kind)=>{const list=server.next[kind]; return list?.length?list.shift():null;};
        globalThis.fetch=async(url,init={})=>{
            url=String(url); const method=String(init.method||'GET').toUpperCase();
            const body=init.body?JSON.parse(init.body):null;
            const short=url.replace('/sonder-editor/project/project','P');
            server.requests.push({method,url:short,body});
            if(method==='GET'&&/\\/references$/.test(url)) return ans(200,payload());
            if(method==='POST'&&/\\/references\\/mutations$/.test(url)){
                const s=scripted('delete'); if(s) return s();
                const op=body.operations[0];
                const i=server.profiles.findIndex(p=>`${p.profile_id}@${p.version}`===op.profile_key);
                if(i<0) return ans(404,{error:'Prompt format not found',code:'item_not_found'});
                for(const [k,v] of Object.entries(op.expected||{}))
                    if(server.profiles[i][k]!==v) return ans(409,{error:'Prompt format identity mismatch',code:'identity_mismatch'});
                if(server.inUse.has(op.profile_key)) return ans(409,{error:'in use',code:'prompt_context_profile_in_use',usages:[{type:'scene'}]});
                server.profiles.splice(i,1); server.tick++; server.committed.push(['delete',op.profile_key]);
                return ans(200,{...payload(),results:[{type:'delete_prompt_context_profile'}]});
            }
            if(method==='POST'&&/\\/profiles\\/verify$/.test(url)){
                const s=scripted('verify'); if(s) return s();
                const want=stored(body);
                return ans(200,{matches:server.profiles.some(p=>p.content_hash===want.content_hash
                    &&p.profile_id===want.profile_id&&p.version===want.version),
                    prompt_context_profiles:structuredClone(server.profiles)});
            }
            if(method==='PUT'&&/\\/sonder-editor\\/project\\/project$/.test(url)){
                const s=scripted('create'); if(s) return s(body);
                const create=body.create_prompt_context_profile;
                const value=stored(create);
                if(keys().includes(`${value.profile_id}@${value.version}`))
                    return ans(409,{error:'That prompt format version already exists',code:'immutable_prompt_context_profile'});
                server.profiles.push(value); server.tick++; server.committed.push(['create',`${value.profile_id}@${value.version}`]);
                return ans(200,payload());
            }
            throw new Error(`unexpected ${method} ${url}`);
        };
        // A commit whose answer is lost: the write lands, the page sees a dropped connection.
        const lost=(kind)=>server.next[kind]=[...(server.next[kind]||[]),(body)=>{
            if(kind==='create'){const value=stored(body.create_prompt_context_profile);
                server.profiles.push(value); server.tick++;}
            throw new TypeError('Failed to fetch');}];
        Object.assign(w,{_referenceFetchSeq:0,_referenceMutationSeq:0,_promptContextProfiles:
            structuredClone(server.profiles),_references:[],_customReferenceRecipes:[]});
        w._applyReferencePayload=(p)=>{w._promptContextProfiles=p.prompt_context_profiles; return true;};
        w._fetchReferences=async()=>{const r=await fetch('/sonder-editor/project/project/references');
            w._promptContextProfiles=(await r.json()).prompt_context_profiles; return true;};
        const create=(id,extra={})=>({profile_id:id,version:'1',name:id.toUpperCase(),definition:{template_id:'standard',...extra}});
        const formatStep=(action,create)=>({kind:'prompt_profile',sceneId:'scene',label:'create prompt format',
            action,create,identity:action==='delete'?{profile_id:create.profile_id,version:create.version,
                name:create.name,content_hash:hashOf(create)}:undefined});
        const profileIds=()=>server.profiles.map(p=>p.profile_id).join(',');
        const writes=(re)=>server.requests.filter(r=>r.method!=='GET'&&re.test(r.url));
        const reads=()=>server.requests.filter(r=>r.method==='GET').length;
        const kinds=(stack)=>stack.map(e=>`${e.kind}:${e.action}`);
        const fast=()=>{globalThis.setTimeout=((real)=>(fn,_ms)=>real(fn,0))(setTimeout);};
"""


def _profile(operation, body):
    _run(operation, SERVER + body)


def test_undo_of_a_create_removes_only_that_format():
    """The pre-plan probe (A/B): another window's format survives the Undo."""
    _profile("undo", """
        await w._createPromptContextProfile(create('a'));
        assert.deepEqual(kinds(w._undoStack),['prompt_profile:delete']);
        assert.equal(w._undoStack[0].identity.content_hash,hashOf(create('a')));
        server.profiles.push(stored(create('b'))); server.tick++;     // the other window
        const before=server.requests.length;
        await press();
        assert.equal(profileIds(),'p,b');
        const [del]=writes(/references\\/mutations$/);
        assert.deepEqual(del.body.operations,[{type:'delete_prompt_context_profile',profile_key:'a@1',
            expected:{profile_id:'a',version:'1',name:'A',content_hash:hashOf(create('a'))}}]);
        // No forced Library read: the delete's own reply is applied.
        assert.equal(server.requests.slice(before).filter(r=>r.method==='GET').length,0);
        assert.deepEqual(w._promptContextProfiles.map(p=>p.profile_id),['p','b']);
        assert.deepEqual(kinds(w._undoStack),[]);
        assert.deepEqual(kinds(w._redoStack),['prompt_profile:create']);
        assert.deepEqual(notices(),[]);
    """)


def test_undo_then_redo_round_trip_and_redo_is_not_held_by_its_own_slot():
    _profile("undo", """
        await w._createPromptContextProfile(create('a'));
        await press();
        assert.equal(profileIds(),'p');
        // Redo's PUT is sent inline while its own history slot is held: queued
        // behind the slot it would never be sent.
        const redo=w._redo();
        const timeout=new Promise((_,reject)=>setTimeout(()=>reject(new Error('redo deadlocked')),3000));
        await Promise.race([redo,timeout]);
        assert.equal(profileIds(),'p,a');
        assert.deepEqual(writes(/^P$/).map(r=>Object.keys(r.body)),
            [['create_prompt_context_profile'],['create_prompt_context_profile']]);
        assert.deepEqual(kinds(w._undoStack),['prompt_profile:delete']);
        assert.deepEqual(kinds(w._redoStack),[]);
        // The re-created format's identity comes from the reply, by its fields.
        assert.deepEqual(w._undoStack[0].identity,{profile_id:'a',version:'1',name:'A',content_hash:hashOf(create('a'))});
        await press();
        assert.equal(profileIds(),'p');
    """)


def test_a_version_with_an_at_sign_is_found_by_its_fields():
    _profile("undo", """
        const odd={profile_id:'a',version:'1@beta',name:'A',definition:{}};
        await w._createPromptContextProfile(odd);
        assert.deepEqual(w._undoStack[0].identity,{profile_id:'a',version:'1@beta',name:'A',content_hash:hashOf(odd)});
        await press();
        assert.equal(profileIds(),'p');
    """)


def test_a_create_whose_reply_lacks_the_format_records_no_step():
    _profile("undo", """
        server.next.create=[(body)=>ans(200,payload())];     // committed elsewhere-shaped: not in the reply
        await w._createPromptContextProfile(create('a'));
        assert.deepEqual(w._undoStack,[]);
        assert.ok(window.__SONDER_CANVAS_DIAG.events.some(e=>e.kind==='prompt_profile_undo_unrecorded'));
    """)


@pytest.mark.parametrize("code", ["prompt_context_profile_in_use", "identity_mismatch"])
def test_an_undo_refused_for_use_or_identity_is_skipped_by_the_second_press(code):
    _profile("undo", """
        w._undoStack.push(step('mute'),formatStep('delete',create('a')));
        server.profiles.push(stored(create('a')));
        if(""" + repr(code) + """==='prompt_context_profile_in_use') server.inUse.add('a@1');
        else server.profiles.at(-1).name='Renamed';
        await press();
        assert.equal(profileIds(),'p,a');
        assert.deepEqual(kinds(w._undoStack),['undefined:undefined','prompt_profile:delete']);
        // One notice: history's, in words, with the skip offer; no queue toast beside it.
        assert.equal(notices().length,1,JSON.stringify(notices()));
        assert.equal(notices()[0][1],'undo-refused');
        assert.match(notices()[0][2],
            /^Undo was refused: prompt format “A” (is in use|changed elsewhere)\\. Press Undo again to skip it\\.$/);
        await press();
        assert.deepEqual(labels(w._undoStack),['mute']);
        assert.deepEqual(w._redoStack,[]);
        assert.deepEqual(notices().map(n=>n[1]),['undo-skipped']);
        assert.equal(profileIds(),'p,a');
    """)


def test_undo_of_a_format_already_gone_completes_and_keeps_its_redo():
    _profile("undo", """
        const heals=[]; w._deferProjectBackedRefresh=(keys,reason)=>heals.push([keys.join(),reason,w._deferredReferencesForce]);
        w._undoStack.push(formatStep('delete',create('a')));          // not on the server
        await press();
        assert.deepEqual(w._undoStack,[]);
        assert.deepEqual(kinds(w._redoStack),['prompt_profile:create']);
        assert.deepEqual(notices(),[]);
        // No reply was applied: one forced Library read shows the format gone.
        assert.ok(heals.some(([keys,reason,force])=>keys==='references'
            &&reason==='prompt_profile_already_gone'&&force===true),JSON.stringify(heals));
        await w._redo();
        assert.equal(profileIds(),'p,a');
    """)


@BOTH
@pytest.mark.parametrize("kind", ["codeless 404", "version conflict", "server error", "lost answer",
                                  "busy", "missing identity"])
def test_any_other_failure_keeps_the_step_and_never_skips(operation, kind):
    answer = {
        "codeless 404": "()=>ans(404,{error:'project missing'})",
        "version conflict": "()=>ans(409,{error:'stale',code:'project_version_conflict',actual_modified_at:'x'})",
        "server error": "()=>ans(500,{error:'boom',code:'identity_mismatch'})",
        "lost answer": "()=>{throw new TypeError('Failed to fetch');}",
        "busy": "()=>ans(503,{error:'busy',code:'project_busy'})",
        "missing identity": "()=>ans(400,{error:'no',code:'missing_expected_identity'})",
    }[kind]
    _profile(operation, """
        fast();
        const kind=op==='undo'?'delete':'create';
        const fstep=formatStep(op==='undo'?'delete':'create',create('a'));
        if(op==='undo') server.profiles.push(stored(create('a')));
        own().push(fstep);
        server.next[kind]=Array.from({length:12},()=>""" + answer + """);
        for(let i=0;i<4;i++){
            await press();
            assert.deepEqual(own(),[fstep]);
            assert.equal(offered(),false,JSON.stringify(notices()));
            assert.equal(w._refusedHistoryStep,null);
        }
        assert.deepEqual(other(),[]);
    """)


def test_a_version_conflict_is_retried_once_then_applies():
    _profile("redo", """
        w._redoStack.push(formatStep('create',create('a')));
        server.next.create=[()=>ans(409,{error:'stale',code:'project_version_conflict',actual_modified_at:'x'})];
        await press();
        assert.equal(profileIds(),'p,a');
        assert.equal(writes(/^P$/).length,2);
        assert.deepEqual(kinds(w._undoStack),['prompt_profile:delete']);
    """)


@pytest.mark.parametrize("code", ["invalid_prompt_context_profile", "reserved_prompt_context_profile_field"])
def test_a_redo_whose_create_is_invalid_now_is_skipped(code):
    _profile("redo", """
        w._redoStack.push(step('mute'),formatStep('create',create('a')));
        server.next.create=[()=>ans(400,{error:'template gone',code:""" + repr(code) + """}),
            ()=>ans(400,{error:'template gone',code:""" + repr(code) + """})];
        await press();
        assert.equal(offered(),true);
        await press();
        assert.deepEqual(labels(w._redoStack),['mute']);
        assert.deepEqual(notices().map(n=>n[1]),['redo-skipped']);
    """)


def test_a_redo_refused_because_the_key_exists_is_skipped_without_a_verify():
    _profile("redo", """
        server.profiles.push(stored(create('a',{other:true})));     // re-created elsewhere
        w._redoStack.push(formatStep('create',create('a')));
        await press(); await press();
        assert.deepEqual(w._redoStack,[]);
        assert.deepEqual(w._undoStack,[]);
        assert.equal(writes(/verify$/).length,0);
        assert.deepEqual(notices().map(n=>n[1]),['redo-skipped']);
    """)


def test_a_redo_whose_answer_was_lost_is_confirmed_by_verify_and_enrolls_no_undo():
    _profile("redo", """
        w._redoStack.push(formatStep('create',create('a')));
        lost('create');
        await press();
        assert.equal(profileIds(),'p,a','the lost write committed');
        assert.equal(w._redoStack.length,1);
        assert.equal(w._redoStack[0].outcomeUnknown,true);
        assert.deepEqual(notices().map(n=>[n[1],n[2]]),[['redo-restore-ambiguous',
            'Redo was sent and is still being confirmed. Try Redo again to reconcile it.']]);
        await press();
        assert.equal(writes(/verify$/).length,1);
        assert.deepEqual(w._redoStack,[]);
        assert.deepEqual(w._undoStack,[],'a verify match may be another writer\\'s definition');
        assert.ok(notices().some(n=>n[1]==='redo-prompt-profile-verified'
            && /can no longer be undone here/.test(n[2])),JSON.stringify(notices()));
        assert.equal(profileIds(),'p,a');
    """)


def test_a_redo_after_a_lost_answer_finding_another_definition_is_skippable():
    _profile("redo", """
        w._redoStack.push(step('mute'),formatStep('create',create('a')));
        server.next.create=[()=>{server.profiles.push(stored(create('a',{other:true})));
            throw new TypeError('Failed to fetch');}];
        await press();
        await press();
        assert.equal(writes(/verify$/).length,1);
        assert.equal(offered(),true);
        await press();
        assert.deepEqual(labels(w._redoStack),['mute']);
        assert.deepEqual(w._undoStack,[]);
    """)


@pytest.mark.parametrize("verify", ["network", "server error"])
def test_a_redo_whose_verify_is_unanswered_is_kept_and_never_skipped(verify):
    answer = ("()=>{throw new TypeError('Failed to fetch');}" if verify == "network"
              else "()=>ans(500,{error:'boom'})")
    _profile("redo", """
        fast();
        const fstep=formatStep('create',create('a'));
        w._redoStack.push(fstep);
        lost('create');
        await press();
        server.next.verify=Array.from({length:6},()=>""" + answer + """);
        for(let i=0;i<3;i++){
            await press();
            assert.deepEqual(w._redoStack,[fstep]);
            assert.equal(fstep.outcomeUnknown,true);
            assert.equal(offered(),false);
        }
        assert.ok(notices().every(n=>n[1]==='redo-restore-ambiguous'),JSON.stringify(notices()));
    """)


def test_a_redo_whose_verify_finds_the_template_gone_is_skippable():
    _profile("redo", """
        w._redoStack.push(step('mute'),formatStep('create',create('a')));
        lost('create');
        await press();
        server.next.verify=[()=>ans(400,{error:'gone',code:'invalid_prompt_context_profile'}),
            ()=>ans(400,{error:'gone',code:'invalid_prompt_context_profile'})];
        await press();
        assert.equal(offered(),true);
        await press();
        assert.deepEqual(labels(w._redoStack),['mute']);
    """)


def test_a_project_switch_during_the_redo_put_applies_nothing():
    _profile("redo", """
        w._redoStack.push(formatStep('create',create('a')));
        const profilesBefore=structuredClone(w._promptContextProfiles);
        server.next.create=[(body)=>{
            // The project changes while the write is out; the switch empties history.
            w._projectDirName=()=>'other'; w._undoStack=[]; w._redoStack=[];
            const value=stored(body.create_prompt_context_profile);
            server.profiles.push(value); server.tick++;
            return ans(200,payload());
        }];
        const readsBefore=reads();
        await press();
        assert.deepEqual(w._promptContextProfiles,profilesBefore);
        assert.equal(reads(),readsBefore,'no Library read for a project no longer shown');
        assert.deepEqual(w._undoStack,[]);
        assert.deepEqual(w._redoStack,[]);
    """)


def test_a_lost_undo_answer_then_already_gone_completes():
    """The delete committed but its answer was lost: the next press finds the
    format gone (`item_not_found`) and completes, with its Redo."""
    _profile("undo", """
        server.profiles.push(stored(create('a')));
        w._undoStack.push(formatStep('delete',create('a')));
        server.next.delete=[()=>{server.profiles=server.profiles.filter(p=>p.profile_id!=='a');
            throw new TypeError('Failed to fetch');}];
        await press();
        assert.equal(w._undoStack.length,1);
        assert.equal(w._undoStack[0].outcomeUnknown,true);
        assert.deepEqual(notices().map(n=>n[1]),['undo-restore-ambiguous']);
        await press();
        assert.deepEqual(w._undoStack,[]);
        assert.deepEqual(kinds(w._redoStack),['prompt_profile:create']);
    """)



def test_a_refusal_after_a_scene_switch_offers_no_skip():
    """Audit F1: a scene switch while the step was out replaced the stacks; the
    refusal is told, but the offer would only take a press back."""
    _profile("undo", """
        server.profiles.push(stored(create('a'))); server.inUse.add('a@1');
        w._undoStack.push(formatStep('delete',create('a')));
        server.next.delete=[()=>{w._undoStack=[]; w._redoStack=[];
            return ans(409,{error:'in use',code:'prompt_context_profile_in_use'});}];
        await press();
        assert.equal(offered(),false,JSON.stringify(notices()));
        assert.equal(w._refusedHistoryStep,null);
        assert.deepEqual(notices().map(n=>n[1]),['undo-refused']);
        assert.deepEqual(w._undoStack,[]);
    """)


@pytest.mark.parametrize("answer", ["refused", "lost"])
def test_a_project_switch_during_the_delete_tells_nothing(answer):
    """Audit F1: the step's project is no longer shown."""
    reply = ("ans(409,{error:'in use',code:'prompt_context_profile_in_use'})" if answer == "refused"
             else "(()=>{throw new TypeError('Failed to fetch');})()")
    _profile("undo", """
        server.profiles.push(stored(create('a')));
        w._undoStack.push(formatStep('delete',create('a')));
        server.next.delete=[()=>{w._projectDirName=()=>'other'; w._undoStack=[]; w._redoStack=[];
            return """ + reply + """;}];
        await press();
        assert.deepEqual(notices().filter(n=>n[0]==='warning'),[],JSON.stringify(notices()));
        assert.equal(w._refusedHistoryStep,null);
    """)


def test_a_project_switch_during_the_verify_applies_nothing():
    _profile("redo", """
        w._redoStack.push(formatStep('create',create('a')));
        lost('create');
        await press();
        const profilesBefore=structuredClone(w._promptContextProfiles);
        server.next.verify=[()=>{w._projectDirName=()=>'other'; w._undoStack=[]; w._redoStack=[];
            return ans(200,{matches:true,prompt_context_profiles:structuredClone(server.profiles)});}];
        const readsBefore=reads();
        await press();
        assert.deepEqual(w._promptContextProfiles,profilesBefore);
        assert.equal(reads(),readsBefore);
        assert.deepEqual(w._undoStack,[]);
        assert.ok(!notices().some(n=>n[1]==='redo-prompt-profile-verified'));
    """)


def test_a_busy_verify_keeps_the_redo_and_never_skips():
    _profile("redo", """
        fast();
        const fstep=formatStep('create',create('a'));
        w._redoStack.push(fstep);
        lost('create');
        await press();
        server.next.verify=Array.from({length:6},()=>()=>ans(503,{error:'busy',code:'project_busy'}));
        for(let i=0;i<3;i++){
            await press();
            assert.deepEqual(w._redoStack,[fstep]);
            assert.equal(offered(),false,JSON.stringify(notices()));
        }
    """)


@pytest.mark.parametrize("case", ["undo identity changed", "redo key taken", "redo verify mismatch"])
def test_a_refusal_that_left_the_list_stale_reads_the_library_once(case):
    """Audit F2: an answer that applied no list arms one forced Library read."""
    operation = "undo" if case.startswith("undo") else "redo"
    setup = {
        "undo identity changed": """
            server.profiles.push({...stored(create('a')),name:'Renamed'});
            w._undoStack.push(formatStep('delete',create('a')));""",
        "redo key taken": """
            server.profiles.push(stored(create('a',{other:true})));
            w._redoStack.push(formatStep('create',create('a')));""",
        "redo verify mismatch": """
            w._redoStack.push(formatStep('create',create('a')));
            server.next.create=[()=>{server.profiles.push(stored(create('a',{other:true})));
                throw new TypeError('Failed to fetch');}];
            await press();""",
    }[case]
    _profile(operation, """
        const heals=[]; w._deferProjectBackedRefresh=(keys,reason)=>heals.push([keys.join(),reason,w._deferredReferencesForce]);
        """ + setup + """
        heals.length=0;
        await press();
        assert.ok(heals.some(([keys,_reason,force])=>keys==='references'&&force===true),JSON.stringify(heals));
        assert.equal(offered(),true);
    """)


def test_an_in_use_refusal_needs_no_library_read():
    _profile("undo", """
        const heals=[]; w._deferProjectBackedRefresh=(keys,reason)=>heals.push(reason);
        server.profiles.push(stored(create('a'))); server.inUse.add('a@1');
        w._undoStack.push(formatStep('delete',create('a')));
        await press();
        assert.ok(!heals.some((reason)=>String(reason).startsWith('prompt_profile_')),JSON.stringify(heals));
    """)
