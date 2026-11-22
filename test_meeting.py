from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent / 'skills' / 'meeting' / 'scripts'))
import meeting

from capture_core.archive import CaptureArchive
from capture_core.manifest import update_manifest
from meeting_model import MeetingModel, validate
from meeting_runtime import Meeting, Timeline, stamp
from meeting_store import load_context, publish


class MeetingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.brain = self.root / 'brain'
        self.projects = self.brain / 'entities' / 'projects'
        self.projects.mkdir(parents=True)
        self.page = self.projects / '项目.md'
        self.page.write_text('# 项目\n\n[[依赖]]\n', encoding='utf-8')
        (self.projects / '依赖.md').write_text('项目相关背景', encoding='utf-8')
        self.project = 'entities/projects/项目.md'

    def state(self, run):
        return dict(meeting_id=run.name, status='starting', created_at=stamp(),
                    project=self.project, title='同步会', brain=str(self.brain),
                    references=[], capture={})

    def test_loads_project_links_and_rejects_escape(self):
        context = load_context(self.brain, self.project)
        self.assertEqual([item['path'] for item in context], [self.project, 'entities/projects/依赖.md'])
        with self.assertRaises(ValueError):
            load_context(self.brain, '../private.md')

    def test_timeline_reads_late_transcription_and_preserves_partial_line(self):
        archive = CaptureArchive(self.root / 'capture')
        timeline = Timeline(archive.path)
        archive.emit('capture_started', {})
        timeline.read()
        event = dict(event='segment', start_at='2026-11-22T08:00:01.000+00:00',
                     end_at='2026-11-22T08:00:06.000+00:00', text='跨窗结果', final=True)
        archive.audio_event('microphone', 1, event)
        archive.close()
        timeline.read()
        self.assertEqual(timeline.evidence[2]['text'], '跨窗结果')
        self.assertEqual(timeline.evidence[2]['at'], event['start_at'])
        with (archive.path / 'events.jsonl').open('ab') as handle:
            handle.write(b'{"seq":3')
        offset = timeline.offset
        timeline.read()
        self.assertEqual(timeline.offset, offset)

    def test_rejects_unsupported_evidence(self):
        with self.assertRaises(ValueError):
            validate('{"summary":"","items":[{"kind":"decision","text":"上线","evidence":[9]}]}', {1: {}})

    def test_live_model_sends_an_image_and_transcript_in_the_same_request(self):
        path = self.root / 'frame.jpg'
        path.write_bytes(b'test-frame')
        state = dict(agent='main', model='inherit', openclaw='/unused',
                     meeting_id=uuid4().hex, title='项目会')
        at = stamp()
        evidence = {1: dict(id=1, at=at, text='确认灰度', source='system_audio'),
                    2: dict(id=2, at=at, image=str(path))}
        with patch('meeting_model.GatewayTransport') as gateway:
            request = gateway.return_value.request
            request.return_value = (dict(status='ok', result=dict(payloads=[
                dict(text='{"summary":"已确认","items":[{"kind":"decision","text":"灰度","evidence":[1,2]}]}')
            ])), {})
            result = MeetingModel(state, threading.Event()).ask('live', [], list(evidence.values()), evidence)
        params = request.call_args.args[0]
        self.assertTrue(params['modelRun'])
        self.assertIn('确认灰度', params['message'])
        self.assertNotIn(str(path), params['message'])
        self.assertEqual(params['attachments'], [dict(type='image', mimeType='image/jpeg',
                                                      fileName='2.jpg', content='dGVzdC1mcmFtZQ==')])
        self.assertEqual(result['items'][0]['evidence'], [1, 2])

    def test_publish_is_idempotent_and_keeps_proposals_in_minutes(self):
        run = self.root / 'meeting'
        state = dict(self.state(run), coverage='采集已完成')
        evidence = {1: dict(id=1, at=stamp())}
        minutes = dict(summary='同步进展', items=[
            dict(kind='decision', text='采用灰度发布', evidence=[1]),
            dict(kind='proposal', text='周五发布', evidence=[1]),
        ])
        archive = Path(publish(self.brain, state, minutes, evidence))
        self.assertEqual(publish(self.brain, state, minutes, evidence), str(archive))
        page = self.page.read_text(encoding='utf-8')
        self.assertEqual(page.count('采用灰度发布'), 1)
        self.assertNotIn('周五发布', page)
        self.assertIn('周五发布', archive.read_text(encoding='utf-8'))

    def test_stop_drains_last_transcript_before_archiving(self):
        run = self.root / 'meeting'
        run.mkdir()
        calls = []
        live_seen = threading.Event()

        def recorder(path, config, stop):
            archive = CaptureArchive(path)
            update_manifest(path, status='recording')
            archive.audio_event('system_audio', 1, dict(event='segment', start_at=stamp(),
                                end_at=stamp(), text='第一段', final=True))
            if not stop.wait(3):
                raise RuntimeError('stop was not requested')
            archive.audio_event('microphone', 1, dict(event='segment', start_at=stamp(),
                                end_at=stamp(), text='最后一句', final=True))
            archive.close()

        class Model:
            def __init__(self, state, stopping):
                pass

            def ask(self, phase, context, source, evidence, previous=None):
                calls.append((phase, [event.get('text') for event in source]))
                if phase == 'live':
                    live_seen.set()
                return dict(summary='同步进展', items=[])

            def close(self):
                pass

        def end():
            if live_seen.wait(3):
                (run / 'stop').touch()

        trigger = threading.Thread(target=end)
        trigger.start()
        self.addCleanup(trigger.join, 3)
        session = Meeting(run, self.state(run), model_factory=Model, recorder=recorder)
        with patch('meeting_runtime.INTERVAL', 0.05):
            session.run()
        self.assertEqual(calls, [('live', ['第一段']), ('final', ['第一段', '最后一句'])])
        self.assertEqual(session.state['status'], 'archived')
        self.assertTrue(Path(session.state['archive']).is_file())


if __name__ == '__main__':
    unittest.main()
