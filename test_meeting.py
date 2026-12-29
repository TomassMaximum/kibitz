import argparse
import json
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent / 'skills' / 'meeting' / 'scripts'))
import meeting
from capture_core.archive import CaptureArchive
from meeting_runtime import Timeline
from meeting_store import local_context, read_json, write_json


class MeetingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'private'
        self.knowledge = self.root / 'project-notes'
        self.knowledge.mkdir()
        self.run = meeting.locate(self.home, uuid4().hex)
        self.run.mkdir(parents=True)
        self.capture = CaptureArchive(self.run / 'capture')
        self.at = '2026-11-22T08:00:06.000Z'
        self.state = dict(meeting_id=self.run.name, status='ready', created_at=meeting.stamp(),
                          finished_at=meeting.stamp(), title='同步会', knowledge_root=str(self.knowledge))
        write_json(self.run / 'manifest.json', self.state)

    def emit(self, text, source='system_audio'):
        self.capture.audio_event(source, 1, dict(event='segment', start_at=self.at, end_at=self.at,
                                                text=text, final=True))

    def test_selected_context_is_bounded(self):
        source = self.root / '设计.md'
        source.write_text('设计' * 10_000, encoding='utf-8')
        result = local_context([source, source])
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0]['text']), 8000)
        self.assertTrue(result[0]['truncated'])
        self.capture.close()

    def test_timeline_paginates_through_final_segment(self):
        self.emit('第一段')
        timeline = Timeline(self.capture.path)
        timeline.read()
        self.emit('最后一句', source='microphone')
        self.capture.close()
        with (self.capture.path / 'events.jsonl').open('ab') as f:
            f.write(b'{"seq":3')
        timeline.read()
        self.assertEqual(timeline.evidence[2]['text'], '最后一句')
        self.assertEqual(timeline.evidence[2]['at'], self.at)
        page = meeting.evidence(self.run, argparse.Namespace(after=0, limit=1, kind='speech'))
        self.assertTrue(page['more'])
        next_page = meeting.evidence(self.run, argparse.Namespace(after=page['after'], limit=1, kind='speech'))
        self.assertEqual(next_page['events'][0]['source'], 'microphone')
        self.assertFalse(next_page['more'])

    def test_archive_validates_evidence_and_is_idempotent(self):
        self.emit('先联调再上线')
        self.capture.close()
        minutes = self.root / 'minutes.json'
        arg = argparse.Namespace(minutes=str(minutes))
        summary = dict(summary='讨论上线步骤', background=['前期设计定义了联调流程'], items=[
            dict(kind='decision', text='先联调再上线', evidence=[99]),
            dict(kind='proposal', text='周五发布', evidence=[1]),
        ])
        write_json(minutes, summary)
        with self.assertRaisesRegex(ValueError, '实际截图或转写'):
            meeting.archive(self.home, self.run, arg)
        self.assertFalse((self.knowledge / 'meetings').exists())
        summary['items'][0]['evidence'] = [1]
        write_json(minutes, summary)
        result = meeting.archive(self.home, self.run, arg)
        self.assertEqual(meeting.archive(self.home, self.run, arg), result)
        self.assertEqual(read_json(self.run / 'manifest.json')['status'], 'archived')
        archive = Path(result['archive'])
        text = archive.read_text()
        self.assertIn('已确认决定', text)
        self.assertIn('周五发布', text)
        self.assertNotIn(str(self.home), text)
        self.assertEqual((archive.parent / 'INDEX.md').read_text().count(archive.name), 1)

    def test_partial_capture_can_be_archived(self):
        self.emit('部分内容仍可读')
        self.capture.audio_event('system_audio', 1, dict(event='bridge_gap'))
        self.capture.close()
        self.assertEqual(len(meeting.timeline(self.run).coverage_gaps), 1)
        write_json(self.run / 'manifest.json', dict(self.state, status='failed'))
        minutes = self.root / 'minutes.json'
        minutes.write_text(json.dumps(dict(summary='已知部分内容', items=[])))
        result = meeting.archive(self.home, self.run, argparse.Namespace(minutes=str(minutes)))
        self.assertIn('采集缺失', Path(result['archive']).read_text())


if __name__ == '__main__':
    unittest.main()
