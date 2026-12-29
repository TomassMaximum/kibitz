"""Regression coverage for opt-in live analysis and the single meeting session."""
from argparse import Namespace
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent / 'skills' / 'meeting' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

import meeting
from meeting_live import ANSWER, LIVE, MINUTES, LiveMeeting
from meeting_runtime import recent_speech
from meeting_store import read_json, write_json


STAMP = '2026-11-24T10:00:00.000+08:00'
ACTION = dict(kind='action', text='核对固件版本', owner='', due='', evidence=[2])


class FakeCodex:
    def __init__(self, *_):
        self.starts = 0
        self.calls = []
        self.closed = False

    def start(self):
        self.starts += 1

    def ask(self, payload, schema, *_):
        self.calls.append((payload, schema))
        if schema == LIVE:
            return dict(summary='在核对固件版本', items=[ACTION],
                        translations=[dict(text='请核对固件版本。', evidence=[2])])
        if schema == ANSWER:
            return dict(answer='会中提出核对固件版本。')
        if schema == MINUTES:
            return dict(summary='会议讨论了固件版本。', items=[ACTION], background=[])
        raise AssertionError(schema)

    def close(self):
        self.closed = True


def write_capture(directory):
    directory.mkdir(exist_ok=True)
    frame = directory / 'frames' / 'screen.jpg'
    frame.parent.mkdir()
    frame.write_bytes(b'synthetic image')
    audio = directory / 'audio' / 'system_audio-fixture'
    audio.mkdir(parents=True)
    (audio / '000001.caf').write_bytes(b'synthetic audio')
    rows = [
        dict(seq=1, event='frame', time=STAMP,
             data=dict(artifact='frames/screen.jpg', captured_at=STAMP, changed=True)),
        dict(seq=2, event='audio', time=STAMP, data=dict(source='system_audio', payload=dict(
            event='segment', final=True, start_at=STAMP, end_at=STAMP, text='Check the firmware.'))),
        dict(seq=3, event='frame', time=STAMP,
             data=dict(artifact='frames/screen.jpg', captured_at=STAMP, changed=False)),
    ]
    (directory / 'events.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


class MeetingLiveTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.knowledge = self.root / 'kb'
        self.knowledge.mkdir()
        self.home = self.root / 'runtime'

    def begin(self, live):
        options = Namespace(title='Firmware meeting', knowledge_root=self.knowledge, reference=[],
                            no_screen=False, no_system_audio=False, no_microphone=False, display=1,
                            audio_app=[], language='en_US', live=live, live_images=False, context_root=None)
        with patch.object(meeting.sys, 'platform', 'darwin'), \
             patch.object(meeting.subprocess, 'Popen'), \
             patch.object(meeting, 'codex_executable', return_value='fixture-codex') as resolve, \
             patch.object(meeting.subprocess, 'run') as open_window:
            state = meeting.start(self.home, options)
        self.assertEqual(resolve.call_count, int(live))
        self.assertEqual(open_window.call_count, int(live))
        return Path(state['directory']), state

    def test_basic_mode_has_no_live_session_or_window(self):
        run, state = self.begin(False)
        self.assertNotIn('live_enabled', state)
        self.assertNotIn('exclude_screen_bundle', state['capture'])
        self.assertFalse((run / 'live.json').exists())
        self.assertFalse((self.knowledge / 'meetings').exists())

    def ready_run(self):
        run, state = self.begin(False)
        write_capture(run / 'capture')
        write_json(run / 'manifest.json', dict(state, status='ready'))
        draft = run / 'minutes.json'
        write_json(draft, dict(summary='核对版本。', items=[ACTION]))
        return run, Namespace(minutes=str(draft))

    def check_media(self, run, present):
        self.assertEqual((run / 'capture/frames/screen.jpg').exists(), present)
        self.assertEqual((run / 'capture/audio/system_audio-fixture/000001.caf').exists(), present)
        self.assertTrue((run / 'capture/events.jsonl').is_file())
        self.assertTrue((run / 'minutes.json').is_file())

    def test_archive_removes_only_this_capture_after_text_is_saved(self):
        run, args = self.ready_run()
        another, _ = self.ready_run()
        notes = run / 'capture/frames/ocr.txt'
        notes.write_text('OCR')
        meeting.stop(self.home, run)
        self.check_media(run, True)
        result = meeting.archive(self.home, run, args)
        self.assertEqual(result['media_cleanup'], 'done')
        self.assertEqual(result['media_removed'], 2)
        self.check_media(run, False)
        self.check_media(another, True)
        self.assertEqual(notes.read_text(), 'OCR')
        self.assertIn('Check the firmware.', Path(result['transcript']).read_text())
        self.assertNotIn('Check the firmware.', Path(result['archive']).read_text())
        self.assertEqual(meeting.archive(self.home, run, args), result)

    def test_missing_or_inconsistent_text_keeps_media(self):
        run, args = self.ready_run()
        with patch.object(meeting, 'publish', side_effect=OSError('index write failed')):
            with self.assertRaises(OSError):
                meeting.archive(self.home, run, args)
        self.check_media(run, True)
        (run / 'transcript.txt').write_text('other transcript')
        result = meeting.archive(self.home, run, args)
        self.assertEqual(result['media_cleanup'], 'incomplete')
        self.check_media(run, True)
        (run / 'transcript.txt').unlink()
        index = self.knowledge / 'meetings/INDEX.md'
        original = index.read_text()
        index.write_text('')
        self.assertEqual(meeting.archive(self.home, run, args)['media_cleanup'], 'incomplete')
        self.check_media(run, True)
        index.write_text(original)
        self.assertEqual(meeting.archive(self.home, run, args)['media_cleanup'], 'done')
        self.check_media(run, False)

    def test_no_transcription_or_incomplete_tail_retains_recordings(self):
        for missing in (True, False):
            run, args = self.ready_run()
            events = run / 'capture/events.jsonl'
            if missing:
                events.write_text(events.read_text().splitlines()[0] + '\n')
                write_json(run / 'minutes.json', dict(summary='仅画面', items=[]))
            else:
                with events.open('ab') as stream:
                    stream.write(b'{"event":')
            self.assertEqual(meeting.archive(self.home, run, args)['media_cleanup'], 'incomplete')
            self.check_media(run, True)

    def test_symlink_cannot_target_another_meeting(self):
        run, args = self.ready_run()
        another, _ = self.ready_run()
        (run / 'capture/audio/linked').symlink_to(another / 'capture/audio')
        self.assertEqual(meeting.archive(self.home, run, args)['media_cleanup'], 'incomplete')
        self.check_media(run, True)
        self.check_media(another, True)

    def test_screen_only_requires_real_minutes_before_deleting_frames(self):
        for recognized in (False, True):
            run, args = self.ready_run()
            capture = run / 'capture'
            (capture / 'audio/system_audio-fixture/000001.caf').unlink()
            events = capture / 'events.jsonl'
            events.write_text(events.read_text().splitlines()[0] + '\n')
            if recognized:
                minutes = dict(summary='屏幕上确认了固件版本。', items=[dict(ACTION, evidence=[1])])
            else:
                state = read_json(run / 'manifest.json')
                live = LiveMeeting(run, state, Event(), FakeCodex, lambda paths: {})
                minutes = live.final()
                live.close()
            write_json(run / 'minutes.json', minutes)
            result = meeting.archive(self.home, run, args)
            self.assertEqual(result['media_cleanup'], 'done' if recognized else 'incomplete')
            self.assertEqual((capture / 'frames/screen.jpg').exists(), not recognized)

    def test_live_window_previews_complete_speech_while_capture_appends(self):
        capture = self.root / 'capture'
        write_capture(capture)
        with (capture / 'events.jsonl').open('ab') as stream:
            stream.write(b'{"event":"audio"')
        self.assertEqual(recent_speech(capture), [dict(source='system_audio', at=STAMP,
                                                       text='Check the firmware.')])

    def test_preview_question_and_final_share_one_session(self):
        run, state = self.begin(True)
        self.assertEqual(state['capture']['exclude_screen_bundle'], 'local.kibitz.meeting')
        topics = self.knowledge / 'topics'
        topics.mkdir()
        (topics / 'Firmware.md').write_text(
            'Firmware version is tracked per test device and release channel.', encoding='utf-8')
        write_capture(run / 'capture')
        fake = FakeCodex()
        frame_calls = []

        def read_frames(paths):
            frame_calls.append(paths)
            return {path: 'Firmware version' for path in paths}

        live = LiveMeeting(run, state, Event(), lambda *_: fake, read_frames)
        live.update(live.pending(80))
        question = run / 'question.json'
        write_json(question, dict(question='固件有什么待办？'))
        live.answer(question)
        minutes = live.final()
        live.close()

        self.assertTrue(fake.closed)
        self.assertEqual(fake.starts, 1)
        self.assertEqual([schema for _, schema in fake.calls], [LIVE, ANSWER, MINUTES])
        first, _ = fake.calls[0]
        self.assertEqual([entry['id'] for entry in first['evidence']], [1, 2])
        self.assertIn('topics/Firmware.md', first['project_background'])
        self.assertEqual(len(frame_calls), 1)
        self.assertEqual(minutes['items'], [ACTION])
        self.assertEqual(read_json(run / 'live.json')['answer'], '会中提出核对固件版本。')

    def test_worker_finalizes_and_archives_live_run(self):
        run, state = self.begin(True)
        fake = FakeCodex()

        def live_factory(run, state, stopping):
            return LiveMeeting(run, state, stopping, lambda *_: fake,
                               lambda paths: {path: 'Firmware version' for path in paths})

        old_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            with meeting.lease(self.home) as lock, \
                 patch.object(meeting, 'record', lambda path, *_: write_capture(path)), \
                 patch.object(meeting, 'LiveMeeting', live_factory):
                self.assertEqual(meeting.worker(self.home, run, os.dup(lock.fileno())), 0)
        finally:
            for sig, handler in old_handlers.items():
                signal.signal(sig, handler)
        result = meeting.status(self.home, run)
        self.assertEqual(result['status'], 'archived')
        self.assertEqual(result['media_cleanup'], 'done')
        self.check_media(run, False)
        self.assertEqual(result['live']['summary'], '会议讨论了固件版本。')
        self.assertIn('#2', Path(result['archive']).read_text(encoding='utf-8'))
        self.assertEqual(fake.starts, 1)


if __name__ == '__main__':
    unittest.main()
