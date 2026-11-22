"""Capture CLI and shared file contract tests without accessing devices."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest


CAPTURE_SKILL = Path(__file__).resolve().parent / 'skills' / 'capture'
SIMULATED_RUNTIME = textwrap.dedent('''\
    from tempfile import TemporaryDirectory
    from pathlib import Path

    from capture import update_manifest
    from capture_core.archive import CaptureArchive

    CAPTURED_AT = '2026-11-17T01:02:03.000+00:00'

    def record(directory, config, stopping):
        archive = CaptureArchive(directory)
        try:
            update_manifest(directory, status='recording')
            if config['screen']:
                with TemporaryDirectory(dir=directory) as folder:
                    frame = Path(folder) / 'screenshot.jpg'
                    frame.write_bytes(b'simulated screenshot')
                    archive.frame(frame, CAPTURED_AT)
            for source, epochs in [('system_audio', ('one', 'two')), ('microphone', ('three',))]:
                if config[source]:
                    for epoch in epochs:
                        path = archive.audio_directory(source, epoch) / '000001.caf'
                        path.write_bytes(f'{source} {epoch}'.encode())
                        archive.audio_event(source, epoch, dict(
                            event='recording_chunk', phase='closed', path=str(path),
                            start_at=CAPTURED_AT, end_at=CAPTURED_AT, frames=16000))
                        archive.audio_event(source, epoch, dict(
                            event='segment', id=1, final=True, text=f'语音 {source} {epoch}',
                            start_at=CAPTURED_AT, end_at=CAPTURED_AT))
            archive.emit('fixture_ready', {})
            if not stopping.wait(20):
                raise RuntimeError('Fixture did not receive stop')
            archive.emit('fixture_stopped', {})
        finally:
            archive.close()
    ''')
SIMULATED_SCREEN = textwrap.dedent('''\
    from pathlib import Path
    from types import SimpleNamespace
    import time
    from unittest.mock import patch

    import installed_runtime
    from capture_core import inputs

    class KnownSystem:
        info = {'status': 'ready'}

        def __init__(self, executable, on_state):
            self.on_state = on_state

        @property
        def last_update(self):
            return time.monotonic()

        def start(self, timeout):
            self.on_state(self.snapshot())

        def snapshot(self):
            return dict(known=True, pause_reasons=[], idle_seconds=100)

        def fingerprint(self, path):
            return bytes(576)

        def close(self):
            pass

    class Screenshot:
        returncode = 0

        def __init__(self, argv, **kwargs):
            assert argv[0] == '/usr/sbin/screencapture'
            Path(argv[-1]).write_bytes(b'native screenshot fixture')

        def poll(self):
            return self.returncode

        def wait(self, **kwargs):
            return self.returncode

    def record(directory, config, stopping):
        with (patch.object(installed_runtime, 'sys', SimpleNamespace(platform='darwin')),
              patch.object(inputs, 'prepare_observer', return_value='mock-observer'),
              patch.object(inputs, 'SystemBridge', KnownSystem),
              patch.object(inputs.subprocess, 'Popen', Screenshot)):
            installed_runtime.record(directory, config, stopping)
    ''')


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()
        self.installed = self.root / 'capture-skill'
        shutil.copytree(CAPTURE_SKILL, self.installed, ignore=shutil.ignore_patterns('__pycache__'))
        self.script = self.installed / 'scripts' / 'capture.py'
        self.home = self.root / 'capture-data'
        self.addCleanup(self.stop_runs)

    def invoke(self, *arguments, timeout=12):
        return subprocess.run([sys.executable, '-B', str(self.script), '--home', str(self.home),
                               *arguments], cwd=self.root, text=True, capture_output=True,
                              timeout=timeout, check=False)

    def response(self, *arguments):
        result = self.invoke(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def stop_runs(self):
        for manifest in (self.home / 'runs').glob('*/manifest.json'):
            if not manifest.parent.is_symlink():
                self.invoke('stop', manifest.parent.name, timeout=50)

    @staticmethod
    def records(path):
        text = path.read_text(encoding='utf-8')
        return [json.loads(line) for line in text.splitlines(keepends=True) if line.endswith('\n')]

    def wait_for_event(self, directory, kind):
        events = directory / 'events.jsonl'
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if events.exists():
                records = self.records(events)
                if any(record['event'] == kind for record in records):
                    return records
            time.sleep(0.02)
        worker_log = directory / 'worker.log'
        self.fail(f'Capture did not write {kind!r}: {worker_log.read_text()}')

    def test_standalone_files_can_be_read_before_stop_and_survive_it(self):
        self.script.with_name('capture_runtime.py').write_text(SIMULATED_RUNTIME, encoding='utf-8')
        started = self.response('start', '--screen', '--system-audio', '--microphone')
        run_id = started['run_id']
        directory = Path(started['directory'])
        self.assertEqual(directory.parent, self.home / 'runs')
        events = Path(started['events'])
        detail_reader = self.wait_for_event(directory, 'fixture_ready')
        meeting_reader = self.records(events)
        self.assertEqual(detail_reader, meeting_reader)
        self.assertEqual([row['seq'] for row in detail_reader], list(range(1, len(detail_reader) + 1)))
        self.assertEqual(self.response('status', run_id)['status'], 'recording')

        frame, = [row['data'] for row in detail_reader if row['event'] == 'frame']
        self.assertEqual((directory / frame['artifact']).read_bytes(), b'simulated screenshot')
        self.assertTrue(frame['captured_at'].endswith('+00:00'))
        audio = [row['data'] for row in meeting_reader if row['event'] == 'audio']
        transcripts = [(row['source'], row['capture_epoch'], row['payload']['id'], row['payload']['text'])
                       for row in audio if row['payload']['event'] == 'segment']
        self.assertEqual(transcripts, [('system_audio', 'one', 1, '语音 system_audio one'),
                                      ('system_audio', 'two', 1, '语音 system_audio two'),
                                      ('microphone', 'three', 1, '语音 microphone three')])
        for row in audio:
            payload = row['payload']
            if payload.get('phase') == 'closed':
                artifact = Path(payload['artifact'])
                self.assertFalse(artifact.is_absolute())
                self.assertEqual((directory / artifact).read_bytes(),
                                 f"{row['source']} {row['capture_epoch']}".encode())

        refused = self.invoke('delete', run_id)
        self.assertNotEqual(refused.returncode, 0)
        self.assertTrue(directory.is_dir())
        stopped = self.response('stop', run_id)
        self.assertFalse(stopped['active'])
        self.assertEqual(stopped['status'], 'stopped')
        final_records = self.records(events)
        self.assertEqual(final_records[:len(meeting_reader)], meeting_reader)
        self.assertEqual(final_records[-1]['event'], 'fixture_stopped')
        self.assertEqual(self.response('stop', run_id)['status'], 'stopped')
        self.assertTrue(self.response('delete', run_id)['deleted'])
        self.assertFalse(directory.exists())
        self.assertTrue(self.response('delete', run_id)['already_deleted'])

    def test_runtime_archives_screen_and_cleans_up_temporary_samples(self):
        runtime = self.script.with_name('capture_runtime.py')
        runtime.rename(runtime.with_name('installed_runtime.py'))
        runtime.write_text(SIMULATED_SCREEN, encoding='utf-8')
        started = self.response('start', '--screen')
        directory = Path(started['directory'])
        frame = next(row['data'] for row in self.wait_for_event(directory, 'frame')
                     if row['event'] == 'frame')
        artifact = directory / frame['artifact']
        self.assertEqual(artifact.read_bytes(), b'native screenshot fixture')
        self.assertEqual(self.response('stop', started['run_id'])['status'], 'stopped')
        self.assertEqual(self.records(Path(started['events']))[-1]['event'], 'capture_stopped')
        self.assertEqual(list(directory.glob('samples-*')), [])
        self.assertEqual(artifact.read_bytes(), b'native screenshot fixture')

    def test_delete_rejects_paths_outside_run_directory(self):
        external = self.root / 'keep'
        external.mkdir()
        payload = external / 'important.txt'
        payload.write_text('keep', encoding='utf-8')
        runs = self.home / 'runs'
        runs.mkdir(parents=True)
        link = runs / ('a' * 32)
        link.symlink_to(external, target_is_directory=True)
        for run_id in ('../../keep', link.name):
            with self.subTest(run_id=run_id):
                self.assertNotEqual(self.invoke('delete', run_id).returncode, 0)
                self.assertEqual(payload.read_text(encoding='utf-8'), 'keep')

    def test_install_can_run_help_and_reject_empty_channel_selection(self):
        help_text = self.invoke('--help')
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        for command in ('start', 'status', 'stop', 'delete'):
            self.assertIn(command, help_text.stdout)
        empty = self.invoke('start')
        self.assertNotEqual(empty.returncode, 0)
        self.assertIn('at least one', empty.stderr)
        self.assertFalse((self.home / 'runs').exists())


if __name__ == '__main__':
    unittest.main()
