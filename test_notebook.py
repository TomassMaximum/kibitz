from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import time
import unittest

from test_kibitz import kibitz, options
from activity_notebook import Notebook
from capture_core.audio_bridge import AudioBridge
from companion_runtime import CompanionRuntime
from test_adaptive import FakeSystem
from run_log import RunLog


def update(book, changes=None, **extra):
    return dict(base_revision=book.data['revision'],changes=changes or [],**extra)


def thread(tid, title, content):
    return dict(thread_id=tid,set=dict(title=title,status='active'),sections=dict(context=content))


def quiet(): return dict(ask=None,answers=[])


def seed(book):
    book.commit(book.prepare(update(book,[thread('video','游戏视频','观看视频，目的未知'),
        thread('project','Codex项目','正在等待构建结果'),thread('chat','微信交流','等待对方回复')]),quiet(),{}))


def answer(status='answered', ident='microphone:epoch:1'):
    return dict(question_id='purpose',status=status,answer='想参考战斗设计',evidence=[ident],basis='提问后直接回答目的')


class NotebookTests(unittest.TestCase):
    def test_no_progress_preserves_bytes_mtime_and_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            book=Notebook(folder,'agent:main:kibitz');seed(book)
            before=book.path.read_bytes();stamp=book.path.stat().st_mtime_ns
            candidate=book.prepare(update(book),quiet(),{})
            self.assertFalse(book.commit(candidate))
            self.assertEqual(book.path.read_bytes(),before)
            self.assertEqual(book.path.stat().st_mtime_ns,stamp)
            same=book.prepare(update(book,[dict(thread_id='video',sections=dict(context='观看视频，目的未知'))]),quiet(),{})
            self.assertFalse(book.commit(same))

    def test_partial_progress_preserves_other_threads_and_sections_across_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            book=Notebook(folder,'agent:main:kibitz');seed(book)
            before=book.snapshot()
            book.commit(book.prepare(update(book,[dict(thread_id='project',sections=dict(progress='构建通过'))]),quiet(),{}))
            for tid in ('video','chat'):
                self.assertEqual(book.data['threads'][tid],before['threads'][tid])
            self.assertEqual(book.data['threads']['project']['sections']['context'],'正在等待构建结果')
            self.assertEqual(Notebook(folder,'agent:main:kibitz').snapshot(),book.snapshot())

    def test_stale_revision_and_concurrent_edits_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            book=Notebook(folder,'agent:main:kibitz');seed(book)
            with self.assertRaisesRegex(ValueError,'Stale'): book.prepare(dict(base_revision=0,changes=[]),quiet(),{})
            candidate=book.prepare(update(book),quiet(),{})
            disk=book.snapshot();disk['revision']+=1;book.path.write_text(json.dumps(disk))
            with self.assertRaisesRegex(ValueError,'concurrently'): book.commit(candidate)
            self.assertEqual(json.loads(book.path.read_text()),disk)

    def test_spoken_answer_links_only_current_microphone_or_explicit_note(self):
        with tempfile.TemporaryDirectory() as folder:
            book=Notebook(folder,'agent:main:kibitz');seed(book)
            book.asked(dict(id='purpose',thread_id='video',text='为什么看这个视频？'),'2026-11-02T12:00:00Z')
            obs=dict(microphone=dict(capture_epoch='epoch',segments=[dict(id=1,end_at='2026-11-02T12:00:05Z',text='想参考战斗设计')]))
            for ident in ('system_audio:epoch:1','microphone:epoch:99'):
                with self.assertRaisesRegex(ValueError,'evidence'):
                    book.prepare(update(book),dict(ask=None,answers=[answer(ident=ident)]),obs)
            earlier=deepcopy(obs);earlier['microphone']['segments'][0]['end_at']='2026-11-02T11:59:59Z'
            with self.assertRaisesRegex(ValueError,'before a question'):
                book.prepare(update(book),dict(ask=None,answers=[answer()]),earlier)
            candidate=book.prepare(update(book,[dict(thread_id='video',sections=dict(purpose='想参考战斗设计'))]),
                dict(ask=None,answers=[answer()]),obs)
            book.commit(candidate)
            self.assertEqual(book.data['questions']['purpose']['status'],'answered')
            self.assertEqual(book.data['threads']['project']['sections']['context'],'正在等待构建结果')
            self.assertEqual(book.pending(),[])

    def test_uncertain_and_ignored_answers_do_not_get_promoted(self):
        with tempfile.TemporaryDirectory() as folder:
            book=Notebook(folder,'agent:main:kibitz');seed(book)
            book.asked(dict(id='purpose',thread_id='video',text='为什么看这个视频？'),'2026-11-02T12:00:00Z')
            self.assertFalse(book.commit(book.prepare(update(book),quiet(),{})))
            obs=dict(microphone=dict(capture_epoch='epoch',segments=[dict(id=1,end_at='2026-11-02T12:00:05Z')]))
            book.commit(book.prepare(update(book),dict(ask=None,answers=[answer('uncertain')]),obs))
            self.assertEqual(book.pending()[0]['status'],'uncertain')
            self.assertNotIn('purpose',book.data['threads']['video']['sections'])
            self.assertEqual(book.question_suppression(dict(id='purpose',text='别的问法')), 'question_already_asked')

    def worker(self, folder, **changes):
        worker=kibitz.Worker(options(**changes),Path(folder));worker.enable_notebook();seed(worker.notebook)
        worker.state['cycles']=1
        calls=[]
        def command(argv,timeout=60):
            calls.append(argv)
            if argv[0].endswith('screencapture'): Path(argv[-1]).write_bytes(b'frame')
            return ''
        worker.command=command
        def agent(message):
            worker.state['agent_session']=dict(session_id='fixture')
            return dict(summary='观察',notebook_update=update(worker.notebook),activity_notes='',screen_changed=False,
                interest='low',comment='为什么看这个视频？',attention=dict(screen=10,system_audio=10,microphone=10),
                dialogue=dict(ask=dict(id='purpose',thread_id='video',text='为什么看这个视频？'),answers=[]))
        worker.agent_turn=agent
        return worker,calls

    def test_question_is_registered_only_after_delivery_and_not_repeated(self):
        with tempfile.TemporaryDirectory() as folder:
            worker,calls=self.worker(folder)
            result=worker.cycle(Path(folder))
            self.assertIsNone(result['suppression'])
            self.assertEqual(len(worker.notebook.pending()),1)
            self.assertGreater(worker.reply_listen_until,time.monotonic())
            self.assertTrue(any(cmd[0]=='/usr/bin/osascript' for cmd in calls))
            self.assertTrue(any(cmd[0]=='/usr/bin/say' for cmd in calls))
            result=worker.cycle(Path(folder))
            self.assertEqual(result['suppression'],'question_already_asked')
            self.assertEqual(sum(cmd[0]=='/usr/bin/osascript' for cmd in calls),1)

    def test_muted_first_turn_and_rate_limited_questions_are_not_pending(self):
        for reason in ('muted','first','rate'):
            with self.subTest(reason=reason),tempfile.TemporaryDirectory() as folder:
                worker,calls=self.worker(folder,no_notify=reason=='muted')
                if reason=='first': worker.state['cycles']=0
                if reason=='rate': worker.pacer.credits=0
                worker.cycle(Path(folder))
                self.assertEqual(worker.notebook.pending(),[])
                self.assertFalse(any(cmd[0]=='/usr/bin/osascript' for cmd in calls))

    def test_failed_notification_and_speech_do_not_register_question(self):
        with tempfile.TemporaryDirectory() as folder:
            worker,_=self.worker(folder)
            original=worker.command
            def fail(argv,timeout=60):
                if argv[0].endswith('screencapture'): return original(argv,timeout)
                raise RuntimeError('simulated presentation failure')
            worker.command=fail
            worker.cycle(Path(folder))
            self.assertFalse(worker.notebook.pending())

    def test_notification_submitted_question_survives_interrupted_speech(self):
        with tempfile.TemporaryDirectory() as folder:
            worker,_=self.worker(folder)
            original=worker.command
            def command(argv,timeout=60):
                if argv[0]=='/usr/bin/say': raise InterruptedError('playback interrupted')
                return original(argv,timeout)
            worker.command=command
            with self.assertRaises(InterruptedError): worker.cycle(Path(folder))
            self.assertEqual(len(Notebook(folder,worker.state['session_key']).pending()),1)

    def test_worker_accepts_spoken_answer_while_comments_are_rate_limited(self):
        with tempfile.TemporaryDirectory() as folder:
            worker,calls=self.worker(folder)
            worker.cycle(Path(folder))
            previous=worker.notebook.snapshot()
            worker.microphone=AudioBridge('/fake',source='microphone')
            worker.microphone.accept(dict(event='ready'))
            answer_at=(datetime.fromisoformat(worker.notebook.pending()[0]['asked_at'])+timedelta(seconds=1)).isoformat()
            worker.microphone.accept(dict(event='segment',id=1,source='microphone',final=True,text='想参考战斗设计',
                start_at=answer_at,end_at=answer_at,language='zh_CN'))
            def agent(message):
                worker.state['agent_session']=dict(session_id='fixture')
                ident='microphone:'+worker.microphone.capture_epoch+':1'
                return dict(summary='回答已接续',notebook_update=update(worker.notebook,[
                    dict(thread_id='video',sections=dict(purpose='想参考战斗设计'))]),
                    activity_notes='',screen_changed=False,interest='low',comment='',
                    dialogue=dict(ask=None,answers=[answer(ident=ident)]))
            worker.agent_turn=agent
            worker.pacer.credits=0
            worker.cycle(Path(folder))
            self.assertEqual(worker.notebook.data['questions']['purpose']['status'],'answered')
            self.assertEqual(worker.notebook.data['threads']['project'],previous['threads']['project'])
            self.assertEqual(worker.microphone.pending()['segments'],[])
            self.assertEqual(sum(cmd[0]=='/usr/bin/osascript' for cmd in calls),1)

    def test_pending_reply_bypasses_slow_observation_and_requests_fresh_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            worker,_=self.worker(folder)
            worker.notebook.asked(dict(id='purpose',thread_id='video',text='为什么看这个视频？'),kibitz.now())
            runtime=CompanionRuntime(worker,Path(folder));runtime.system=FakeSystem();worker.runtime=runtime
            runtime.resume();runtime.last_model=time.monotonic()-2
            path=Path(folder)/'frame';path.write_bytes(b'frame');runtime.sampler.frames.append((path,'now'))
            runtime.sampler.last_capture=time.monotonic();runtime.sampler.last_changed=0
            worker.microphone=AudioBridge('/fake',source='microphone')
            worker.microphone.accept(dict(event='ready'))
            worker.microphone.accept(dict(event='segment',id=1,source='microphone',final=True,text='想参考设计',
                start_at='2026-11-02T12:00:02Z',end_at='2026-11-02T12:00:03Z',language='zh_CN'))
            runtime.schedule=lambda:dict(model_interval_s=300)
            self.assertTrue(runtime.ready())
            runtime.sampler.last_capture=time.monotonic()-3
            runtime.sampler.force=False
            self.assertFalse(runtime.ready());self.assertTrue(runtime.sampler.force)

    def test_audio_only_batches_ordinary_speech_without_waiting_five_minutes(self):
        with tempfile.TemporaryDirectory() as folder:
            worker,_=self.worker(folder)
            runtime=CompanionRuntime(worker,Path(folder));runtime.system=FakeSystem();worker.runtime=runtime
            runtime.resume()
            path=Path(folder)/'frame';path.write_bytes(b'frame');runtime.sampler.frames.append((path,'now'))
            runtime.sampler.last_capture=time.monotonic()
            worker.audio=AudioBridge('/fake');worker.audio.accept(dict(event='ready'))
            worker.audio.accept(dict(event='segment',id=1,source='system_audio',final=True,text='台词',
                start_at='a',end_at='b',language='zh_CN'))
            runtime.schedule=lambda:dict(model_interval_s=300)
            runtime.last_model=time.monotonic()-2;self.assertFalse(runtime.ready())
            runtime.last_model=time.monotonic()-11;self.assertTrue(runtime.ready())

    def test_audio_log_coalesces_meters_and_repeated_state_but_keeps_all_text(self):
        with tempfile.TemporaryDirectory() as folder:
            log=RunLog(folder,dict(session_key='agent:main:kibitz'))
            for _ in range(100):
                log.audio_event('microphone','epoch',dict(event='level',peak=.3,buffers=10))
                log.audio_event('microphone','epoch',dict(event='speech',detected=True))
            for i in range(10): log.audio_event('microphone','epoch',dict(event='segment',id=i,text='语句'+str(i)))
            log.audio_event('microphone','epoch',dict(event='speech',detected=False));log.close()
            items=[json.loads(line)['data']['payload'] for line in (log.path/'events.jsonl').read_text().splitlines()
                   if json.loads(line)['event']=='audio']
            self.assertEqual(sum(x['event']=='segment' for x in items),10)
            self.assertEqual(sum(x['event']=='speech' for x in items),2)
            levels=[x for x in items if x['event']=='level_summary']
            self.assertEqual(len(levels),1);self.assertEqual(levels[0]['samples'],100)


if __name__=='__main__': unittest.main()
