import time
import json
from pathlib import Path
from unittest.mock import patch
import sys
import tempfile
import threading
import unittest

from test_kibitz import kibitz, options, envelope, request_payload
from capture_core.audio_bridge import AudioBridge


def segment(ident, text='测试台词', final=True):
    return dict(event='segment', id=ident, source='system_audio', final=final,
                start_at='2026-10-29T12:00:01.000Z', end_at='2026-10-29T12:00:03.000Z',
                received_at='2026-10-29T12:00:09.000Z', text=text, language='zh_CN')


class SystemAudioTests(unittest.TestCase):
    def bridge(self, capacity=1000):
        bridge = AudioBridge('/not-launched', capacity=capacity)
        bridge.accept(dict(event='ready', language='zh_CN', source='system_audio'))
        return bridge

    def test_only_final_new_segments_preserve_audio_time(self):
        bridge = self.bridge()
        bridge.accept(segment(1, final=False))
        self.assertEqual(bridge.pending()['segments'], [])
        bridge.accept(segment(1))
        bridge.accept(segment(1))
        payload = bridge.pending()
        self.assertEqual(len(payload['segments']), 1)
        self.assertEqual(payload['segments'][0]['start_at'], '2026-10-29T12:00:01.000Z')
        self.assertNotIn('received_at', payload['segments'][0])
        bridge.accept(segment(2, '后到的台词'))
        bridge.acknowledge(payload)
        self.assertEqual([s['id'] for s in bridge.pending()['segments']], [2])

    def test_overflow_is_explicit_and_does_not_ack_new_gaps(self):
        bridge = self.bridge(capacity=1)
        bridge.accept(segment(1))
        bridge.accept(segment(2))
        payload = bridge.pending()
        self.assertEqual(payload['gaps'][0]['reason'], 'transcript_buffer_overflow')
        bridge.accept(segment(3))
        bridge.acknowledge(payload)
        self.assertEqual([s['id'] for s in bridge.pending()['segments']], [3])
        self.assertEqual(len(bridge.pending()['gaps']), 1)
        self.assertEqual(bridge.snapshot()['gap_count'], 2)

    def test_audio_failure_is_not_silently_treated_as_silence(self):
        bridge = self.bridge()
        bridge.accept(dict(event='level', captured_at='now', peak=0.6, buffers=10))
        self.assertEqual(bridge.pending()['segments'], [])
        self.assertEqual(bridge.snapshot()['peak'], 0.6)
        bridge.accept(dict(event='error', message='Capture stopped'))
        with self.assertRaisesRegex(RuntimeError, 'Capture stopped'):
            bridge.pending()
        bridge.accept(dict(event='stopped'))
        self.assertEqual(bridge.snapshot()['error'], 'Capture stopped')

    def test_failed_turn_retries_audio_and_static_picture_can_have_new_speech(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            worker = kibitz.Worker(options(no_notify=True), home)
            bridge = self.bridge()
            worker.audio = bridge
            worker.abort_agent = lambda _: None
            payloads = []
            def command(argv, timeout=60):
                if argv[0].endswith('screencapture'):
                    Path(argv[-1]).write_bytes(b'fake-image')
                    return ''
                payloads.append(request_payload(argv)[1])
                if len(payloads) == 2:
                    raise RuntimeError('Model temporarily unavailable')
                if len(payloads) == 3:
                    bridge.accept(segment(2, '模型思考时的新语句'))
                    return envelope(comment='这句话似乎解释了刚才的请求。', changed=False)
                return envelope(changed=False)
            worker.command = command
            worker.cycle(home)
            bridge.accept(segment(1))
            with self.assertRaisesRegex(RuntimeError, 'Model temporarily unavailable'):
                worker.cycle(home)
            self.assertEqual([s['id'] for s in bridge.pending()['segments']], [1])
            result = worker.cycle(home)
            self.assertIsNone(result['suppression'])
            self.assertTrue(result['comment'])
            self.assertEqual(payloads[1]['system_audio']['segments'],
                             payloads[2]['system_audio']['segments'])
            self.assertEqual([s['id'] for s in bridge.pending()['segments']], [2])

    def test_speech_is_synthesized_to_file_then_played_in_excluded_helper(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = kibitz.Worker(options(), Path(directory))
            played, commands = [], []
            class Player:
                def play(self, path, stop_event, timeout):
                    self.assertion = Path(path).exists()
                    played.append((Path(path).suffix, Path(path).read_bytes()))
            player = Player()
            worker.audio = player
            def command(argv, timeout=60):
                commands.append(argv)
                if argv[0] == '/usr/bin/say':
                    self.assertIn('-o', argv)
                    Path(argv[argv.index('-o') + 1]).write_bytes(b'synthesized')
                return ''
            worker.command = command
            worker.notify('自己的评论。')
            self.assertTrue(player.assertion)
            self.assertEqual(played, [('.aiff', b'synthesized')])
            self.assertEqual(len(commands), 2)
            self.assertEqual(list(Path(directory).glob('speech-*')), [])

    def test_sidecar_playback_and_shutdown_reap_process(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'fake-audio'
            script.write_text('#!' + sys.executable + '\n' + '''import json,sys
print(json.dumps(dict(event='ready',language='zh_CN')),flush=True)
for line in sys.stdin:
    value=json.loads(line)
    if value['command']=='stop':
        print(json.dumps(dict(event='stopped')),flush=True)
        break
    print(json.dumps(dict(event='playback_done',id=value['id'],success=True)),flush=True)
''')
            script.chmod(0o700)
            bridge = AudioBridge(script)
            try:
                bridge.start(timeout=3)
                bridge.play('/fake/speech.aiff', threading.Event(), timeout=3)
            finally:
                bridge.close()
            self.assertIsNotNone(bridge.process.poll())
            self.assertFalse(bridge.reader.is_alive())
            self.assertEqual(bridge.snapshot()['status'], 'stopped')

    def test_playback_timeout_cancels_sound_without_stopping_capture(self):
        bridge = self.bridge()
        sent = []
        bridge.send = sent.append
        with self.assertRaisesRegex(RuntimeError, 'playback timed out'):
            bridge.play('/fake/speech.aiff', threading.Event(), timeout=0)
        self.assertEqual([value['command'] for value in sent], ['play', 'stop_playback'])
        self.assertEqual(bridge.snapshot()['status'], 'ready')

    def test_stop_interrupts_audio_startup_before_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'slow-audio'
            script.write_text('#!' + sys.executable + '\n' + '''import json,sys
for line in sys.stdin:
    if json.loads(line)['command']=='stop':break
''')
            script.chmod(0o700)
            bridge = AudioBridge(script)
            timer = threading.Timer(0.1, bridge.cancel)
            timer.start()
            try:
                with self.assertRaises(InterruptedError):
                    bridge.start(timeout=3)
            finally:
                timer.cancel(); timer.join(); bridge.close()
            self.assertIsNotNone(bridge.process.poll())

    def test_sources_cannot_be_mislabelled(self):
        bridge = AudioBridge('/not-launched', source='microphone')
        with self.assertRaisesRegex(ValueError, 'source mismatch'):
            bridge.accept(segment(1))
        item = dict(segment(1), source='microphone')
        bridge.accept(item)
        self.assertEqual(bridge.pending()['segments'][0]['source'], 'microphone')

    def test_system_and_microphone_same_id_are_delivered_and_acknowledged_separately(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            worker = kibitz.Worker(options(no_notify=True), home)
            worker.audio = self.bridge()
            worker.microphone = AudioBridge('/not-launched', source='microphone')
            worker.microphone.accept(dict(event='ready', source='microphone', language='zh_CN'))
            payloads = []
            def command(argv, timeout=60):
                if argv[0].endswith('screencapture'):
                    Path(argv[-1]).write_bytes(b'fake-image'); return ''
                payloads.append(request_payload(argv)[1])
                return envelope(comment='这句话补上了前情。' if worker.state['cycles'] else '', changed=False)
            worker.command = command
            worker.cycle(home)
            worker.audio.accept(segment(1, '系统播放内容'))
            worker.microphone.accept(dict(segment(1, '麦克风收音内容'), source='microphone'))
            reply = worker.cycle(home)
            self.assertIsNone(reply['suppression'])
            self.assertEqual(payloads[-1]['system_audio']['segments'][0]['id'], 1)
            self.assertEqual(payloads[-1]['microphone']['segments'][0]['id'], 1)
            self.assertEqual(worker.audio.pending()['segments'], [])
            self.assertEqual(worker.microphone.pending()['segments'], [])

    def test_microphone_alone_can_supply_new_context(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            worker = kibitz.Worker(options(no_notify=True), home)
            worker.state['cycles'] = 1
            worker.microphone = AudioBridge('/not-launched', source='microphone')
            worker.microphone.accept(dict(segment(1), source='microphone'))
            def command(argv, timeout=60):
                if argv[0].endswith('screencapture'):
                    Path(argv[-1]).write_bytes(b'fake-image'); return ''
                return envelope(comment='听到了新的内容。', changed=False)
            worker.command = command
            self.assertIsNone(worker.cycle(home)['suppression'])

    def test_microphone_suppression_requires_ack_and_preserves_gap_times(self):
        bridge = AudioBridge('/not-launched', source='microphone')
        bridge.accept(dict(event='ready', source='microphone'))
        def send(command):
            bridge.accept(dict(event='suppression_done', id=command['id'], suppressed=command['suppressed']))
        bridge.send = send
        bridge.set_suppressed(True)
        self.assertTrue(bridge.snapshot()['input_suppressed'])
        bridge.accept(dict(event='gap', reason='kibitz_speech_suppression', source='microphone',
                           start_at='begin', end_at='end'))
        bridge.set_suppressed(False)
        self.assertFalse(bridge.snapshot()['input_suppressed'])
        self.assertEqual(bridge.pending()['gaps'][0]['start_at'], 'begin')
        self.assertEqual(bridge.pending()['gaps'][0]['end_at'], 'end')
        bridge.send = lambda command: None
        with self.assertRaisesRegex(RuntimeError, 'handshake timed out'):
            bridge.set_suppressed(True, timeout=0)

    def test_microphone_resumes_after_speech_success_or_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                worker = kibitz.Worker(options(), Path(directory))
                calls = []
                class Microphone:
                    closing = False
                    def set_suppressed(self, value): calls.append(('suppressed', value))
                class Player:
                    def play(self, path, stop_event, timeout):
                        self_test.assertEqual(calls[-1], ('suppressed', True))
                        calls.append(('play', None))
                        if fail: raise RuntimeError('Playback failed')
                self_test = self
                worker.microphone = Microphone()
                worker.audio = Player()
                def command(argv, timeout=60):
                    if argv[0] == '/usr/bin/say':
                        Path(argv[argv.index('-o') + 1]).write_bytes(b'audio')
                    return ''
                worker.command = command
                with patch.object(worker.stopping, 'wait', return_value=False):
                    worker.notify('自己的播报。')
                self.assertEqual(calls, [('suppressed', True), ('play', None), ('suppressed', False)])
                self.assertEqual(worker.state['speech_error'], 'Playback failed' if fail else None)

    def test_stop_cancels_both_input_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = kibitz.Worker(options(), Path(directory))
            calls = []
            class Input:
                def cancel(self): calls.append('cancel')
            worker.audio = Input(); worker.microphone = Input()
            worker.stop()
            self.assertEqual(calls, ['cancel', 'cancel'])

    def test_microphone_startup_failure_closes_already_started_system_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            worker = kibitz.Worker(options(workspace=home), home)
            closed = []
            class Capture:
                def __init__(self, executable, source, **kwargs):
                    self.source = source; self.status = 'starting'
                    self.capture_epoch = 'fixture-'+source; self.argv = []
                def snapshot(self): return dict(source=self.source, status=self.status)
                def start(self):
                    if self.source == 'microphone':
                        self.status = 'error'
                        raise RuntimeError('Microphone permission denied')
                    self.status = 'ready'
                def close(self):
                    closed.append(self.source)
                    if self.status != 'error': self.status = 'stopped'
                def export_pending(self): return []
            class System:
                def __init__(self, *args):
                    self.info = dict(status='ready')
                    self.last_update = time.monotonic()
                def start(self, **kwargs): pass
                def close(self): pass
                def snapshot(self): return dict(known=True, pause_reasons=[])
            with (patch('capture_core.inputs.prepare_helper', return_value=Path('/fake')),
                 patch('capture_core.inputs.prepare_observer', return_value=Path('/fake-system')),
                 patch('capture_core.inputs.SystemBridge', System),
                 patch('capture_core.inputs.Sampler.loop', return_value=None),
                 patch('capture_core.inputs.AudioBridge', Capture),
                 patch.object(kibitz.signal, 'signal')):
                with self.assertRaisesRegex(RuntimeError, 'Microphone permission denied'):
                    worker.run(once=True)
            self.assertEqual(closed, ['system_audio', 'microphone'])
            self.assertFalse(worker.state['running'])
            self.assertEqual(worker.state['system_audio']['status'], 'stopped')


if __name__ == '__main__':
    unittest.main()
