import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from test_kibitz import kibitz, options, agent_envelope
from run_log import RunLog, rebuild, retention, feedback
from capture_core.audio_bridge import AudioBridge


class RunLogTests(unittest.TestCase):
    def make_log(self, root):
        return RunLog(Path(root), dict(session_key='agent:main:kibitz'))

    def test_frames_survive_cleanup_and_same_bytes_are_deduplicated(self):
        with tempfile.TemporaryDirectory() as folder:
            log = self.make_log(folder)
            src = Path(folder)/'frame.jpg'; src.write_bytes(b'fixture-image')
            first = log.frame(src, 'first')
            src.unlink()
            other = Path(folder)/'other.jpg'; other.write_bytes(b'fixture-image')
            second = log.frame(other, 'second')
            log.close()
            self.assertNotEqual(first['frame_id'], second['frame_id'])
            self.assertEqual(first['artifact'], second['artifact'])
            self.assertEqual((log.path/first['artifact']).read_bytes(), b'fixture-image')
            self.assertEqual(len(list((log.path/'artifacts').glob('*.jpg'))), 1)
            self.assertEqual((log.path/'report.html').stat().st_mode & 0o777, 0o600)

    def test_failed_parse_keeps_exact_request_and_raw_response(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            worker = kibitz.Worker(options(no_notify=True), home)
            worker.log = self.make_log(folder)
            def command(argv, timeout=60):
                if argv[0].endswith('screencapture'):
                    Path(argv[-1]).write_bytes(b'frame'); return ''
                return json.dumps(agent_envelope('this is not JSON'))
            worker.command = command
            try:
                with self.assertRaises(ValueError): worker.cycle(home)
            finally: worker.log.close()
            events = [json.loads(x) for x in (worker.log.path/'events.jsonl').read_text().splitlines()]
            self.assertIn('turn_error', [e['event'] for e in events])
            request = next(e for e in events if e['event']=='request')
            response = next(e for e in events if e['event']=='model_response')
            self.assertEqual(request['turn_id'], response['turn_id'])
            self.assertIn('this is not JSON', (worker.log.path/response['data']['artifact']).read_text())
            self.assertIn('previous_activity_notes', (worker.log.path/request['data']['artifact']).read_text())

    def test_model_report_validated_before_ack_and_delivery(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            worker = kibitz.Worker(options(no_notify=True), home)
            worker.log = self.make_log(folder)
            worker.command = lambda argv, timeout=60: Path(argv[-1]).write_bytes(b'frame')
            def reply(message):
                worker.state['agent_session'] = dict(session_id='fixture')
                return dict(summary='fixture', activity_notes='ongoing', screen_changed=True,
                    interest='normal', comment='candidate', frame_observations=[dict(frame_id='invented',
                        status='read', observed='scene', visible_text='', uncertainties='')],
                    decision=dict(action='comment', basis='fixture', evidence=[]))
            worker.agent_turn = reply
            try:
                with self.assertRaisesRegex(ValueError, 'identifiers'): worker.cycle(home)
                self.assertEqual(worker.state['cycles'], 0)
                self.assertEqual(worker.state['comments'], 0)
            finally: worker.log.close()

    def test_audio_records_all_arrivals_even_before_model_consumes(self):
        with tempfile.TemporaryDirectory() as folder:
            log = self.make_log(folder)
            audio = AudioBridge('/fake', source='microphone')
            audio.on_event = lambda event: log.audio_event(audio.source, audio.capture_epoch, event)
            event = dict(event='segment', id=1, source='microphone', final=True, start_at='start',
                         end_at='end', text='听到的内容', language='zh_CN', received_at='arrived')
            audio.accept(event); audio.acknowledge(audio.pending())
            log.close()
            report = (log.path/'report.md').read_text()
            self.assertIn('听到的内容', report)
            self.assertIn('arrived', report)
            self.assertIn(audio.capture_epoch, report)

    def test_html_escapes_untrusted_screen_content_and_rebuild_recovers(self):
        with tempfile.TemporaryDirectory() as folder:
            log = self.make_log(folder)
            log.emit('feedback', dict(text='<script>alert(1)</script> ![x](https://bad)'))
            log.close()
            page = (log.path/'report.html').read_text()
            self.assertNotIn('<script>', page)
            self.assertIn('&lt;script&gt;', page)
            with (log.path/'events.jsonl').open('a') as out: out.write('{partial')
            rebuild(log.path)
            self.assertIn('&lt;script&gt;', (log.path/'report.html').read_text())

    def test_retention_preserves_pinned_and_active_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            for name, pid in [('old', 99999999), ('pinned', 99999999), ('active', os.getpid())]:
                path=root/name; path.mkdir()
                (path/'manifest.json').write_text(json.dumps(dict(pid=pid)))
                os.utime(path, (1, 1))
            (root/'pinned'/'KEEP').touch()
            retention(root, days=0, limit=0)
            self.assertFalse((root/'old').exists())
            self.assertTrue((root/'active').exists()); self.assertTrue((root/'pinned').exists())

    def test_writer_failure_is_visible_and_prevents_silent_continuation(self):
        with tempfile.TemporaryDirectory() as folder:
            log=self.make_log(folder)
            log.emit('feedback', dict(text='before'))
            time.sleep(.1)
            with patch.object(log, '_write', side_effect=OSError('disk full')):
                log.emit('feedback', dict(text='after'))
                log.thread.join(timeout=2)
            self.assertIn('writer failed', log.error)
            self.assertTrue((log.path/'recording-error.json').exists())
            log.close()
            self.assertEqual(json.loads((log.path/'manifest.json').read_text())['status'], 'incomplete')

    def test_feedback_targets_delivered_comment_and_updates_stopped_report(self):
        with tempfile.TemporaryDirectory() as folder:
            log=self.make_log(folder)
            for turn, suppression in [('delivered', None), ('suppressed','ordinary_spacing')]:
                log.emit('turn_result', dict(reply=dict(comment='hello'), execution=dict(suppression=suppression)), turn)
            log.close()
            with patch('run_log.alive', return_value=False):
                result=feedback(log.path, '这句话不准确')
            self.assertEqual(result['turn_id'], 'delivered')
            self.assertIn('这句话不准确', (log.path/'report.md').read_text())


if __name__=='__main__': unittest.main()
