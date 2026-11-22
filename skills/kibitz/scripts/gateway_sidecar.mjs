// Persistent process for OpenClaw Gateway agent RPCs.
// Authentication remains inside OpenClaw. No credentials are printed or copied.
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';

const protocolWrite = process.stdout.write.bind(process.stdout);
const emit = value => protocolWrite(JSON.stringify(value) + '\n');
for (const name of ['log', 'info', 'warn', 'error', 'debug']) {
  console[name] = () => {}; // SDK/plugin logs must not enter the protocol or leak auth.
}
const started = performance.now();
let callGatewayFromCli;
try {
  ({ callGatewayFromCli } = await import(pathToFileURL(process.argv[2]).href));
  if (typeof callGatewayFromCli !== 'function') throw new Error('Unsupported SDK');
} catch {
  emit({ type: 'fatal', code: 'sdk_unavailable' });
  process.exit(1);
}

let active = null;
let closing = false;
const scoped = key => /^agent:[a-zA-Z0-9_-]+:[a-zA-Z0-9_-]+$/.test(key)
  && !['main', 'global', 'unknown'].includes(key.split(':').at(-1).toLowerCase());
const extra = params => params.model
  ? { clientName: 'gateway-client', mode: 'backend', scopes: ['operator.admin'], progress: false }
  : { clientName: 'cli', mode: 'cli', progress: false };

async function rpc(method, params, options = {}) {
  return callGatewayFromCli(method, { json: true, timeout: String(options.timeoutMs ?? 5000),
    expectFinal: method === 'agent' }, params, { ...extra(options.identity ?? params), ...options.extra });
}

async function cancel(run) {
  if (!run) return true;
  if (run.cancelling) return run.cancelling;
  run.cancelling = (async () => {
    let submitted = false;
    try {
      // OpenClaw uses idempotencyKey as runId, including pre-admission aborts.
      await rpc('chat.abort', { sessionKey: run.params.sessionKey, runId: run.id },
        { timeoutMs: 3000, identity: run.params });
      submitted = true;
    } catch { /* Only a static status leaves this process. */ }
    run.controller.abort();
    return submitted;
  })();
  return run.cancelling;
}

async function shutdown() {
  if (closing) return;
  closing = true;
  const deadline = setTimeout(() => process.exit(1), 4500);
  deadline.unref();
  await cancel(active);
  process.exit(0);
}

async function handle(message) {
  if (message.type === 'shutdown') { await shutdown(); return; }
  if (message.type === 'cancel') {
    const submitted = active?.id === message.id ? await cancel(active) : false;
    emit({ type: 'cancelled', id: message.id, abort_submitted: submitted });
    return;
  }
  if (message.type !== 'agent' || closing || active) {
    emit({ type: 'error', id: message.id, code: 'busy_or_invalid_request' });
    return;
  }
  const p = message.params ?? {};
  if (typeof message.id !== 'string' || !message.id || message.id.length > 128
      || !scoped(p.sessionKey ?? '') || p.sessionKey.split(':')[1] !== p.agentId
      || typeof p.message !== 'string' || !p.message.trim()
      || !Number.isInteger(p.timeout) || p.timeout <= 0) {
    emit({ type: 'error', id: message.id, code: 'invalid_agent_scope' });
    return;
  }
  const controller = new AbortController();
  const run = { id: message.id, params: p, controller };
  active = run;
  const begin = performance.now();
  try {
    const meetingModel = p.modelRun === true && /^meeting-[a-f0-9]{32}-[a-f0-9]{10}$/.test(p.sessionKey.split(':').at(-1));
    const response = await rpc('agent', {
      agentId: p.agentId, sessionKey: p.sessionKey, message: p.message,
      ...(p.model ? { model: p.model } : {}), timeout: p.timeout, thinking: 'off',
      deliver: false,
      ...(meetingModel
        ? { modelRun: true, promptMode: 'none', attachments: p.attachments ?? [] }
        : { promptMode: 'full', bootstrapContextMode: 'full',
            bootstrapContextRunKind: 'default', cleanupBundleMcpOnRunEnd: true }),
      idempotencyKey: message.id,
    }, { timeoutMs: (p.timeout + 10) * 1000, extra: { signal: controller.signal } });
    active = null;
    emit({ type: 'result', id: message.id, response,
      timing: { rpc_ms: Math.round(performance.now() - begin),
                gateway_duration_ms: response.result?.meta?.durationMs ?? null } });
  } catch {
    const submitted = await cancel(run);
    active = null;
    emit({ type: 'error', id: message.id, code: 'gateway_request_failed',
      abort_submitted: submitted });
  }
}

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
input.on('line', line => {
  try {
    const value = JSON.parse(line);
    handle(value).catch(() => emit({ type: 'error', id: value.id, code: 'request_failed' }));
  } catch { emit({ type: 'fatal', code: 'invalid_protocol' }); }
});
input.on('close', shutdown);
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
emit({ type: 'ready', protocol: 1, sdk_load_ms: Math.round(performance.now() - started) });
