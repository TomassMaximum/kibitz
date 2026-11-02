import {strict as assert} from 'node:assert';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {createObserver} from './skills/kibitz/observer/index.mjs';
const root = await fs.mkdtemp(path.join(os.tmpdir(), 'kibitz-observer-test-'));
try {
  const dir = path.join(root,'run'), routes = path.join(root,'routes');
  await fs.mkdir(path.join(dir,'observer'),{recursive:true}); await fs.mkdir(routes);
  const key = 'agent:main:kibitz-test', id='test-request';
  await fs.writeFile(path.join(dir,'manifest.json'), JSON.stringify({pid:process.pid,status:'running',config:{session_key:key}}));
  await fs.writeFile(path.join(routes,id+'.json'), JSON.stringify({pid:process.pid,directory:dir,runId:id,sessionKey:key,expires:Date.now()/1000+60}));
  const hooks = {}; createObserver({on:(name,fn)=>hooks[name]=fn, logger:{error:()=>{}}}, routes);
  const ctx = {runId:id,sessionKey:key};
  await hooks.llm_input({runId:id,systemPrompt:'PERSONA-FIXTURE',prompt:'observation',
    historyMessages:[{role:'user',content:'old context'}],tools:[{name:'read',execute:()=>{}}]},ctx);
  await hooks.before_tool_call({toolName:'read',params:{file_path:'fixture',authorization:'SECRET'}},{sessionKey:key});
  await hooks.after_tool_call({toolName:'read',result:{content:'memory evidence'}},ctx);
  await hooks.model_call_started({runId:id,callId:'call1'},ctx);
  await hooks.model_call_ended({runId:id,callId:'call1',durationMs:5,outcome:'completed'},ctx);
  await hooks.agent_end({runId:id,messages:[{role:'assistant',content:'final output'}],success:true},ctx);
  const files = await fs.readdir(path.join(dir,'observer'));
  const events = files.filter(f=>f.startsWith('event-'));
  assert.equal(events.length,6);
  const all = (await Promise.all(files.map(f=>fs.readFile(path.join(dir,'observer',f),'utf8')))).join('\n');
  assert(all.includes('PERSONA-FIXTURE')); assert(all.includes('memory evidence'));
  assert(!all.includes('SECRET'));
  await hooks.llm_input({runId:id,prompt:'unrelated'}, {runId:id,sessionKey:'agent:main:other'});
  await hooks.llm_input({runId:'unregistered',prompt:'other'}, {runId:'unregistered',sessionKey:key});
  assert.equal((await fs.readdir(path.join(dir,'observer'))).filter(f=>f.startsWith('event-')).length,6);
  console.log(JSON.stringify({passed:true,events:6,unrelated_sessions_excluded:true,auth_fields_omitted:true,tools_with_functions_supported:true}));
} finally { await fs.rm(root,{recursive:true,force:true}); }
