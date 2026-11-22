import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_kibitz import kibitz, options, agent_envelope
from capture_core.adaptive import Adaptive, CHANNELS, attention, interval
from companion_runtime import CompanionRuntime
from capture_core.system_bridge import SystemBridge
from capture_core.audio_bridge import AudioBridge


class FakeSystem:
    def __init__(self):
        self.state = dict(known=True, pause_reasons=[], idle_seconds=100)

    def snapshot(self):
        return dict(self.state)

    def fingerprint(self, path):
        return [50] * 576


class AdaptiveTests(unittest.TestCase):
    def test_curves_are_continuous_monotonic_and_bounded(self):
        for column in (1, 2):
            values = [interval(i/10, column) for i in range(1001)]
            self.assertTrue(all(a >= b for a, b in zip(values, values[1:])))
            self.assertAlmostEqual(values[0], 300)
            self.assertAlmostEqual(values[-1], 1 if column == 1 else 2)
            for anchor in (10, 25, 50, 75):
                self.assertLess(abs(interval(anchor-0.0001, column)-interval(anchor+0.0001, column)), .01)
        self.assertGreater(interval(60), interval(75))
        self.assertLess(interval(60), interval(50))

    def test_attention_is_independent_of_comment_interest_and_rejects_bad_scores(self):
        for bad in (None, {}, dict.fromkeys(CHANNELS, True), dict.fromkeys(CHANNELS, float('nan')),
                    dict.fromkeys(CHANNELS, float('inf')), dict.fromkeys(CHANNELS, -1),
                    dict.fromkeys(CHANNELS, 101)):
            with self.assertRaises(ValueError):
                attention(bad)
        self.assertEqual(attention(dict(screen=12.5, system_audio=90, microphone=0))['screen'], 12.5)

    def test_fast_wake_slow_decay_and_stale_recommendation(self):
        now = [0.0]
        controller = Adaptive(clock=lambda: now[0])
        controller.recommend(dict.fromkeys(CHANNELS, 0))
        now[0] = 31
        decayed = controller.tick()['screen']
        self.assertGreater(decayed, 25)
        controller.boost('microphone', 90)
        scores = controller.tick()
        self.assertEqual(scores['microphone'], 90)
        self.assertLess(scores['screen'], scores['microphone'])
        now[0] = 2000
        self.assertLess(controller.tick()['screen'], 1)
        self.assertGreater(controller.snapshot()['screen_interval_s'], 250)

    def make_runtime(self, home):
        worker = kibitz.Worker(options(no_system_audio=True, no_microphone=True), home)
        runtime = CompanionRuntime(worker, home)
        runtime.system = FakeSystem()
        worker.runtime = runtime
        worker.interruption = runtime.interrupt
        self.assertTrue(runtime.resume())
        return worker, runtime

    def test_lock_unlock_latch_and_manual_stop_has_priority(self):
        with tempfile.TemporaryDirectory() as folder:
            worker, runtime = self.make_runtime(Path(folder))
            runtime.system.state['pause_reasons'] = ['locked', 'lid_closed']
            runtime.on_system(runtime.system.snapshot())
            self.assertFalse(runtime.allowed())
            runtime.system.state['pause_reasons'] = ['lid_closed']
            self.assertFalse(runtime.resume())
            runtime.system.state['pause_reasons'] = []
            runtime.on_system(runtime.system.snapshot())
            self.assertFalse(runtime.allowed(), 'unlock must not resurrect an old in-flight turn')
            self.assertTrue(runtime.resume())
            self.assertTrue(runtime.resume_silent)
            self.assertTrue(runtime.gaps)
            worker.stop()
            self.assertFalse(runtime.resume())
            self.assertFalse(runtime.allowed())

    def test_system_watcher_failure_pauses_instead_of_becoming_idle(self):
        with tempfile.TemporaryDirectory() as folder:
            _, runtime = self.make_runtime(Path(folder))
            runtime.system.state.update(known=False, pause_reasons=['system_state_unknown'])
            runtime.health()
            self.assertFalse(runtime.allowed())
            self.assertTrue(runtime.interrupt.is_set())

    def test_frame_leases_survive_sampling_and_are_cleaned_after_use(self):
        with tempfile.TemporaryDirectory() as folder:
            _, runtime = self.make_runtime(Path(folder))
            sampler = runtime.sampler
            old = Path(folder)/'old.jpg'; old.write_bytes(b'frame')
            sampler.frames.append((old, 'old'))
            selected, _ = sampler.acquire()
            for i in range(3):
                path = Path(folder)/f'new{i}.jpg'; path.write_bytes(b'frame')
                sampler.frames.append((path, 'new'))
                sampler._prune()
            self.assertEqual(len(sampler.frames), 2)
            self.assertTrue(old.exists())
            sampler.release(selected)
            self.assertFalse(old.exists())
            sampler.pause()
            self.assertEqual(list(Path(folder).glob('*.jpg')), [])

    def test_sampler_continues_while_consumer_is_busy(self):
        with tempfile.TemporaryDirectory() as folder:
            worker, runtime = self.make_runtime(Path(folder))
            worker.args.fixed_frequency = True; worker.args.interval = .02
            class Capture:
                returncode = 0
                pid = -1
                def __init__(self, argv, **kwargs): Path(argv[-1]).write_bytes(b'frame')
                def wait(self, **kwargs): return 0
                def poll(self): return 0
            with patch('capture_core.inputs.subprocess.Popen', Capture):
                runtime.sampler.thread.start()
                try:
                    deadline = time.monotonic()+2
                    while runtime.sampler.sequence < 3 and time.monotonic() < deadline:
                        time.sleep(.02)  # No consumer runs during this period.
                    self.assertGreaterEqual(runtime.sampler.sequence, 3)
                    self.assertLessEqual(len(runtime.sampler.frames), 2)
                    runtime.suspend(['locked'])
                    previous = runtime.sampler.sequence
                    time.sleep(.15)
                    self.assertEqual(runtime.sampler.sequence, previous)
                finally:
                    runtime.sampler.close()

    def test_pause_during_turn_never_acknowledges_notes_or_delivers_comment(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            worker, runtime = self.make_runtime(home)
            frame = home/'current.jpg'; frame.write_bytes(b'frame')
            runtime.sampler.frames.append((frame, kibitz.now()))
            (home/'inbox').mkdir()
            (home/'inbox'/'note.json').write_text(json.dumps(dict(id='n1', text='explicit note')))
            reply = dict(summary='test', activity_notes='current context', screen_changed=True,
                         interest='high', comment='must not deliver', attention=dict.fromkeys(CHANNELS, 50))
            def command(argv, timeout=60):
                runtime.suspend(['locked'])
                return json.dumps(agent_envelope(json.dumps(reply)))
            worker.command = command
            with self.assertRaises(InterruptedError):
                worker.cycle(home)
            self.assertEqual(len(worker.pending_notes()), 1)
            self.assertEqual(worker.state['comments'], 0)
            self.assertEqual(worker.state['cycles'], 0)

    def test_resume_reestablishes_context_silently(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            worker, runtime = self.make_runtime(home)
            runtime.suspend(['locked'])
            self.assertTrue(runtime.resume())
            frame = home/'new.jpg'; frame.write_bytes(b'frame')
            runtime.sampler.frames.append((frame, kibitz.now()))
            worker.state['cycles'] = 5
            reply = dict(summary='resumed', activity_notes='retained and rechecked context',
                         screen_changed=True, interest='high', comment='old candidate',
                         attention=dict.fromkeys(CHANNELS, 50))
            worker.command = lambda *args, **kwargs: json.dumps(agent_envelope(json.dumps(reply)))
            result = worker.cycle(home)
            self.assertEqual(result['comment'], '')
            self.assertEqual(worker.state['comments'], 0)
            self.assertEqual(worker.state['activity_notes'], reply['activity_notes'])

    def test_watcher_staleness_is_unknown(self):
        bridge = SystemBridge('/unused', lambda _: None)
        bridge.accept(dict(event='system_state', known=True, pause_reasons=[]))
        self.assertTrue(bridge.snapshot()['known'])
        bridge.last_update -= 4
        self.assertFalse(bridge.snapshot()['known'])

    def test_disabled_audio_cannot_be_reenabled_by_model_or_wake_signal(self):
        controller = Adaptive()
        controller.disable('microphone')
        controller.recommend(dict.fromkeys(CHANNELS, 100))
        controller.boost('microphone', 100)
        self.assertEqual(controller.snapshot()['scores']['microphone'], 0)
        self.assertEqual(controller.snapshot()['targets']['microphone'], 0)

    def test_periodic_recheck_demands_a_fresh_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            _, runtime = self.make_runtime(Path(folder))
            frame = Path(folder)/'old.jpg'; frame.write_bytes(b'frame')
            runtime.sampler.frames.append((frame, 'old'))
            runtime.sampler.sequence = runtime.last_frame = 1
            runtime.last_model = time.monotonic()-301
            self.assertFalse(runtime.ready())
            self.assertTrue(runtime.sampler.force)
            runtime.sampler.sequence = 2
            self.assertTrue(runtime.ready())

    def test_busy_model_does_not_add_another_full_interval_after_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            _, runtime = self.make_runtime(Path(folder))
            runtime.turn_started = time.monotonic()-10
            runtime.after_reply(dict(attention=dict.fromkeys(CHANNELS, 75)), 1)
            self.assertGreater(time.monotonic()-runtime.last_model, 9)

    def test_pause_keeps_pending_audio_with_capture_epoch(self):
        with tempfile.TemporaryDirectory() as folder:
            worker, runtime = self.make_runtime(Path(folder))
            class Audio:
                def cancel(self, **kwargs): pass
                def close(self): pass
                def snapshot(self): return dict(status='stopped')
                def export_pending(self): return [dict(id=1, source='system_audio',
                    capture_epoch='original-capture', text='prior speech')]
            worker.audio = Audio()
            runtime.suspend(['locked'])
            self.assertTrue(runtime.resume())
            self.assertEqual(runtime.audio_before_pause[0]['capture_epoch'], 'original-capture')
            runtime.after_reply(dict(attention=dict.fromkeys(CHANNELS, 50)), 1)
            self.assertEqual(runtime.audio_before_pause, [])

    def test_model_can_lower_consumed_audio_but_not_newer_unseen_speech(self):
        now = [1.0]
        controller = Adaptive(clock=lambda: now[0])
        controller.boost('system_audio', 85)
        now[0] = 2
        controller.boost('microphone', 85)
        controller.recommend(dict.fromkeys(CHANNELS, 10), observed_through=1.5,
                             consumed=('system_audio', 'microphone'))
        self.assertEqual(controller.boosts['system_audio'][1], 0)
        self.assertGreater(controller.boosts['microphone'][1], now[0])

    def test_audio_safety_callback_runs_outside_audio_queue_lock(self):
        callbacks = []
        def paused(reasons):
            completed = threading.Event()
            def read_status():
                bridge.snapshot()
                completed.set()
            thread = threading.Thread(target=read_status, daemon=True)
            thread.start()
            self.assertTrue(completed.wait(.5))
            thread.join()
            callbacks.append(reasons)
        bridge = AudioBridge('/unused', on_safety_pause=paused)
        bridge.accept(dict(event='safety_pause', reasons=['locked']))
        self.assertEqual(callbacks, [['locked']])
        self.assertEqual(bridge.snapshot()['status'], 'error')

    def test_cached_unlocked_snapshot_cannot_override_a_new_native_audio_pause(self):
        with tempfile.TemporaryDirectory() as folder:
            _, runtime = self.make_runtime(Path(folder))
            runtime.system.last_update = time.monotonic()-1
            runtime.suspend(['locked'])
            self.assertFalse(runtime.resume())
            runtime.system.last_update = time.monotonic()+.01
            self.assertTrue(runtime.resume())

    def test_full_loop_pauses_recreates_inputs_and_manual_stop_disarms(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            worker = kibitz.Worker(options(workspace=home, no_notify=True), home)
            worker.args.fixed_frequency = True; worker.args.interval = .05
            instances, captures, watchers = [], [], []
            class Watcher:
                def __init__(self, executable, changed):
                    self.changed = changed; self.info = dict(status='ready')
                    self.last_update = time.monotonic()
                    self.state = dict(known=True, pause_reasons=[], idle_seconds=100)
                    self.count = 0
                    watchers.append(self)
                def start(self, **kwargs): self.changed(self.snapshot())
                def snapshot(self):
                    self.last_update = time.monotonic()
                    return dict(self.state)
                def fingerprint(self, path):
                    self.count += 1
                    return [255 if self.count % 2 else 0]*576
                def close(self): self.info['status'] = 'stopped'
            class Input:
                def __init__(self, executable, source, **kwargs):
                    self.source = source; self.closing = False; self.closed = False
                    self.capture_epoch = 'fixture-'+source; self.argv = []
                    instances.append(self)
                def start(self): pass
                def snapshot(self): return dict(status='stopped' if self.closed else 'ready')
                def pending(self, **kwargs): return dict(segments=[], gaps=[], status=self.snapshot())
                def acknowledge(self, payload): pass
                def cancel(self, **kwargs): self.closing = True
                def close(self): self.closed = True
                def export_pending(self): return []
                def set_attention(self, score): pass
            class Capture:
                pid = -1; returncode = 0
                def __init__(self, argv, **kwargs):
                    captures.append(time.monotonic()); Path(argv[-1]).write_bytes(b'frame')
                def wait(self, **kwargs): return 0
                def poll(self): return 0
            def agent(message):
                if not worker.runtime.allowed(): raise InterruptedError('paused')
                time.sleep(.15)
                worker.state['agent_session'] = dict(session_id='test-session')
                return dict(summary='test', activity_notes='retained context', screen_changed=True,
                            interest='low', comment='', attention=dict.fromkeys(CHANNELS, 50),
                            notebook_update=dict(base_revision=worker.notebook.data['revision'],changes=[]),
                            dialogue=dict(ask=None,answers=[]),
                            frame_observations=[dict(frame_id=f['frame_id'], status='read', observed='fixture',
                                visible_text='', uncertainties='') for f in worker.observation_frames],
                            decision=dict(action='silent', basis='fixture', evidence=[]))
            worker.agent_turn = agent
            times = {}
            def change(locked):
                watchers[0].state['pause_reasons'] = ['locked'] if locked else []
                watchers[0].changed(watchers[0].snapshot())
                times['locked' if locked else 'unlocked'] = time.monotonic()
            timers = [threading.Timer(.3, lambda: change(True)),
                      threading.Timer(.65, lambda: change(False)),
                      threading.Timer(2.0, worker.stop)]
            with (patch('capture_core.inputs.prepare_observer', return_value=Path('/fake')),
                  patch('capture_core.inputs.SystemBridge', Watcher),
                  patch('capture_core.inputs.prepare_helper', return_value=Path('/fake')),
                  patch('capture_core.inputs.AudioBridge', Input),
                  patch('capture_core.inputs.subprocess.Popen', Capture),
                  patch.object(kibitz.signal, 'signal')):
                try:
                    for timer in timers: timer.start()
                    worker.run()
                finally:
                    for timer in timers: timer.cancel(); timer.join()
            self.assertGreaterEqual(len(instances), 4)
            self.assertTrue(all(item.closed for item in instances))
            self.assertFalse(any(times['locked'] < stamp < times['unlocked'] for stamp in captures))
            self.assertFalse(worker.state['running'])
            self.assertFalse(worker.state['monitoring'])
            self.assertFalse(json.loads((home/'intent.json').read_text())['enabled'])
            self.assertFalse(worker.runtime.resume())
            capture = Path(worker.state['capture_directory'])
            raw = [json.loads(line) for line in (capture/'events.jsonl').read_text().splitlines()]
            frames = [entry['data'] for entry in raw if entry['event'] == 'frame']
            self.assertGreater(len(frames), 2)
            run = capture.parent
            report = [json.loads(line) for line in (run/'events.jsonl').read_text().splitlines()]
            self.assertEqual(
                [(frame['frame_id'], 'capture/'+frame['artifact']) for frame in frames],
                [(entry['data']['frame_id'], entry['data']['artifact'])
                 for entry in report if entry['event'] == 'frame'])
            self.assertFalse(list((run/'artifacts').glob('*.jpg')))
            self.assertEqual(len(list((capture/'frames').glob('*.jpg'))), 1)
            self.assertTrue(all((capture/frame['artifact']).read_bytes() == b'frame' for frame in frames))


if __name__ == '__main__':
    unittest.main()
