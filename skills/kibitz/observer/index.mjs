import fs from 'node:fs/promises';
import {existsSync} from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';

const registry = path.join(os.homedir(), '.kibitz', 'observer-routes');
const safeId = value => typeof value === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(value);
const privateWrite = async (file, value) => {
  const temp = `${file}.${crypto.randomUUID()}.tmp`;
  await fs.writeFile(temp, JSON.stringify(value, null, 2), {mode: 0o600});
  await fs.rename(temp, file);
};
const forbidden = /^(authorization|proxy-authorization|cookie|set-cookie|api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret)$/i;
function sanitize(value) {
  if (Array.isArray(value)) return value.map(sanitize);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([k,v]) => [k, forbidden.test(k) ? '[authentication omitted]' : sanitize(v)]));
  return value;
}
export function createObserver(api, routeRoot = registry) {
  const sessions = new Map();
  const running = new Set();
  async function route(event, ctx) {
    let ident = event.runId ?? ctx.runId;
    // Tool hooks on this version omit runId; use only the registered active session.
    if (!ident && ctx.sessionKey) ident = sessions.get(ctx.sessionKey);
    if (!safeId(ident)) return;
    let entry;
    try { entry = JSON.parse(await fs.readFile(path.join(routeRoot, `${ident}.json`), 'utf8')); }
    catch { return; }
    if (entry.runId !== ident || entry.sessionKey !== ctx.sessionKey || entry.expires < Date.now()/1000) return;
    if (!Number.isInteger(entry.pid) || entry.pid <= 1 || typeof entry.directory !== 'string') return;
    try { process.kill(entry.pid, 0); } catch { return; }
    const dir = await fs.realpath(entry.directory);
    const manifest = JSON.parse(await fs.readFile(path.join(dir, 'manifest.json'), 'utf8'));
    if (manifest.pid !== entry.pid || manifest.status !== 'running' || manifest.config.session_key !== entry.sessionKey) return;
    return {...entry, directory: dir};
  }
  async function blob(dir, value) {
    const content = JSON.stringify(sanitize(value));
    const name = `blob-${crypto.createHash('sha256').update(content).digest('hex')}.json`;
    const file = path.join(dir, 'observer', name);
    try { await fs.writeFile(file, content, {mode: 0o600, flag:'wx'}); }
    catch (error) { if (error.code !== 'EEXIST') throw error; }
    return {$ref: name};
  }
  async function capture(hook, event, ctx) {
    let entry;
    try {
      entry = await route(event, ctx);
      if (!entry) return;
      sessions.set(entry.sessionKey, entry.runId);
      const payload = {...event};
      for (const key of ['historyMessages','messages']) {
        if (Array.isArray(payload[key])) payload[key] = await Promise.all(payload[key].map(v => blob(entry.directory, v)));
      }
      for (const key of ['systemPrompt','prompt','tools','lastAssistant','params','result']) {
        if (payload[key] !== undefined) payload[key] = await blob(entry.directory, payload[key]);
      }
      await privateWrite(path.join(entry.directory, 'observer', `event-${Date.now()}-${crypto.randomUUID()}.json`), {
        schema:1, hook, runId:entry.runId, sessionKey:entry.sessionKey, time:new Date().toISOString(),
        coverage: hook === 'llm_input' ? 'assembled input snapshot; not per-call final wire payload' : 'OpenClaw public hook',
        payload: sanitize(payload),
      });
      if (hook === 'agent_end') sessions.delete(entry.sessionKey);
    } catch {
      if (entry) {
        try { await privateWrite(path.join(entry.directory, 'observer-error.json'), {error:'Observer could not persist a host event', hook}); }
        catch { api.logger?.error('Kibitz observer could not write its local error marker'); }
      }
    }
  }
  for (const hook of ['llm_input','llm_output','model_call_started','model_call_ended',
                      'before_tool_call','after_tool_call','agent_end','before_compaction','after_compaction']) {
    api.on(hook, (event, ctx) => {
      const ident = event.runId ?? ctx.runId ?? sessions.get(ctx.sessionKey);
      if (!safeId(ident) || !existsSync(path.join(routeRoot, `${ident}.json`))) return;
      // Freeze synchronously: core may mutate message objects after the hook returns.
      const snapshot = JSON.parse(JSON.stringify(event, (key, value) => typeof value === 'function' ? undefined : value));
      const work = capture(hook, snapshot, {...ctx});
      running.add(work); work.finally(() => running.delete(work));
      return work;
    });
  }
  return {drain: () => Promise.allSettled([...running])};
}
export default {id:'kibitz-observer', name:'Kibitz local observer', register(api) { createObserver(api); }};
