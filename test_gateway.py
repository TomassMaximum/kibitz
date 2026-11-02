"""Exercise the real sidecar protocol with a local fake SDK, without Gateway calls."""
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest

from test_kibitz import kibitz, options, envelope
from gateway_transport import GatewayTransport, SIDECAR, sdk_location


@unittest.skipUnless(shutil.which('node'), 'Node.js required for SDK protocol checks')
class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.log = self.home / 'calls.jsonl'
        sdk = self.home / 'fake-sdk.mjs'
        sdk.write_text("""
import { appendFileSync } from 'node:fs';
const log = LOG_PATH;
console.log('fixture plugin log must not corrupt JSON protocol');
export async function callGatewayFromCli(method, opts, params, extra) {
  appendFileSync(log, JSON.stringify({ method, opts, params,
    clientName: extra.clientName, mode: extra.mode, scopes: extra.scopes }) + '\\n');
  if (method === 'chat.abort') return { ok: true };
  if (params.message === 'crash') process.exit(7);
  if (params.message === 'secret-error') throw new Error('token=secret-fixture');
  if (params.message === 'hold') return new Promise((resolve, reject) => {
    const timer = setTimeout(resolve, 60000);
    extra.signal.addEventListener('abort', () => {
      clearTimeout(timer); reject(new Error('cancelled'));
    }, { once: true });
  });
  const response = ENVELOPE;
  response.result.meta.durationMs = 10;
  if (params.message.includes('bad-context'))
    response.result.meta.systemPromptReport.tools.entries = [];
  return response;
}
""".replace('LOG_PATH', json.dumps(str(self.log))).replace('ENVELOPE', envelope()))
        self.stopping = threading.Event()
        self.transport = GatewayTransport('unused', self.stopping,
            argv=[shutil.which('node'), str(SIDECAR), str(sdk)])
        self.addCleanup(self.transport.close)
        self.params = dict(agentId='main', sessionKey='agent:main:kibitz',
                           message='observation', model='test/vision', timeout=5)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_resident_process_preserves_full_agent_and_context_validation(self):
        worker = kibitz.Worker(options(agent_transport='sdk'), self.home)
        worker.gateway = self.transport
        for index in range(2):
            reply = worker.agent_turn('observation ' + str(index))
            self.assertEqual(reply['activity_notes'], '活动尚未确认。')
            self.assertTrue(worker.state['agent_session']['startup_verified'])
            self.assertEqual(worker.state['agent_session']['session_id'], 'test-persistent-session')
            self.assertEqual(worker.state['agent_timing']['transport_pid'], self.transport.process.pid)
            if index:
                self.assertEqual(worker.state['agent_timing']['transport_startup_ms'], 0)
        self.assertEqual(len(self.calls()), 2)
        for call in self.calls():
            p = call['params']
            self.assertEqual(p['sessionKey'], 'agent:main:kibitz')
            self.assertEqual(p['promptMode'], 'full')
            self.assertEqual(p['bootstrapContextMode'], 'full')
            self.assertEqual(p['bootstrapContextRunKind'], 'default')
            self.assertTrue(p['cleanupBundleMcpOnRunEnd'])
            self.assertFalse(p['deliver'])
            self.assertIn(kibitz.SESSION_PROMPT.read_text(), p['message'])
            self.assertIn(kibitz.PROMPT.read_text(), p['message'])
            self.assertEqual(call['clientName'], 'gateway-client')
            self.assertEqual(call['scopes'], ['operator.admin'])
        self.assertNotEqual(self.calls()[0]['params']['idempotencyKey'],
                            self.calls()[1]['params']['idempotencyKey'])
        self.assertEqual(list(self.home.glob('request-*.md')), [])

    def test_inherited_model_uses_normal_cli_identity(self):
        params = dict(self.params)
        del params['model']
        self.transport.request(params, 'inherited')
        call = self.calls()[0]
        self.assertEqual(call['clientName'], 'cli')
        self.assertEqual(call['mode'], 'cli')
        self.assertNotIn('model', call['params'])

    def test_stop_aborts_remote_run_then_reaps_process(self):
        timer = threading.Timer(0.2, self.stopping.set)
        timer.start()
        try:
            with self.assertRaises(InterruptedError):
                self.transport.request(dict(self.params, message='hold'), 'active')
            self.assertTrue(self.transport.abort('active'))
            self.transport.close()
            self.assertIsNotNone(self.transport.process.poll())
            self.assertFalse(self.transport.reader.is_alive())
            aborts = [r for r in self.calls() if r['method'] == 'chat.abort']
            self.assertEqual([r['params'] for r in aborts],
                             [{'sessionKey': 'agent:main:kibitz', 'runId': 'active'}])
        finally:
            timer.cancel()

    def test_parent_pipe_eof_aborts_inflight_without_python_cleanup(self):
        self.transport.start()
        self.transport.send(dict(type='agent', id='eof', params=dict(self.params, message='hold')))
        deadline = time.monotonic() + 2
        while not self.log.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.transport.process.stdin.close()
        self.assertEqual(self.transport.process.wait(timeout=3), 0)
        self.assertTrue(any(r['method'] == 'chat.abort' for r in self.calls()))

    def test_gateway_error_is_redacted_and_aborted(self):
        with self.assertRaises(RuntimeError) as error:
            self.transport.request(dict(self.params, message='secret-error'), 'error')
        self.assertNotIn('secret-fixture', str(error.exception))
        self.assertTrue(any(r['method'] == 'chat.abort' for r in self.calls()))

    def test_crash_never_replays_a_dispatched_request(self):
        with self.assertRaises(RuntimeError):
            self.transport.request(dict(self.params, message='crash'), 'crash')
        with self.assertRaises(RuntimeError):
            self.transport.request(self.params, 'next')
        self.assertEqual(len(self.calls()), 1)

    def test_sdk_result_still_rejects_missing_memory_tools(self):
        worker = kibitz.Worker(options(agent_transport='sdk'), self.home)
        worker.gateway = self.transport
        with self.assertRaisesRegex(ValueError, 'read/write tools'):
            worker.agent_turn('bad-context')
        self.assertFalse((self.home / 'session.json').exists())

    def test_sdk_discovery_uses_public_package_export(self):
        package = self.home / 'openclaw-package'
        package.mkdir()
        (package / 'openclaw.mjs').touch()
        (package / 'public-sdk.mjs').touch()
        (package / 'package.json').write_text(json.dumps(dict(name='openclaw', exports={
            './plugin-sdk/gateway-runtime': dict(default='./public-sdk.mjs')})))
        binary = self.home / 'openclaw'
        binary.symlink_to(package / 'openclaw.mjs')
        self.assertEqual(sdk_location(binary), (package / 'public-sdk.mjs').resolve())


if __name__ == '__main__':
    unittest.main()
