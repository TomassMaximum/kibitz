#!/usr/bin/env python3
"""Full-agent multi-thread + no-op + spoken answer verification. No device capture or audible presentation."""
from copy import deepcopy
from datetime import datetime, timezone
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid
import wave

PROJECT=Path(__file__).resolve().parent
sys.path.insert(0,str(PROJECT/'skills/kibitz/scripts'))
from kibitz import Worker
from run_log import RunLog
from capture_core.audio_bridge import AudioBridge, prepare_helper
from verify_log_context import png


def main():
    checks=PROJECT/'.checks';checks.mkdir(exist_ok=True)
    home=checks/('notebook-'+uuid.uuid4().hex[:8]);home.mkdir()
    workspace=Path.home()/'.openclaw/workspace'
    key='kibitz-notebook-'+uuid.uuid4().hex[:10]
    args=argparse.Namespace(model='deepseek/deepseek-v4-flash',interval=5,frames=2,display=1,
        openclaw='/opt/homebrew/bin/openclaw',timeout=100,no_notify=False,no_speech=False,
        voice='Tingting',no_system_audio=True,no_microphone=False,no_audio_archive=False,
        audio_language='zh_CN',audio_app=[],agent='main',session_key=key,workspace=workspace,
        agent_transport='sdk',fixed_frequency=False)
    worker=Worker(args,home);worker.enable_notebook()
    initial=dict(base_revision=0,changes=[
        dict(thread_id='video',set=dict(title='观看游戏试玩',status='active'),sections=dict(context='合成测试中的游戏试玩视频',purpose='未知')),
        dict(thread_id='project',set=dict(title='Codex 推进项目',status='background'),sections=dict(context='合成测试中的项目',progress='等待构建结果')),
        dict(thread_id='chat',set=dict(title='微信交流',status='background'),sections=dict(context='合成测试中的聊天',progress='等待回复'))])
    worker.notebook.commit(worker.notebook.prepare(initial,dict(ask=None,answers=[]),{}))
    worker.log=RunLog(home,dict(session_key=worker.state['session_key'],synthetic=True,presentation_simulated=True))
    original=worker.command; presentations=[]
    def command(argv, timeout=60):
        if argv[0].endswith('screencapture'):
            Path(argv[-1]).write_bytes(png((0,70,240)));return ''
        if argv[0] in ('/usr/bin/osascript','/usr/bin/say'):
            presentations.append(argv[0]);return ''  # Test channel submission without popups or playback.
        return original(argv,timeout)
    worker.command=command
    inbox=home/'inbox';inbox.mkdir()
    count=[0]
    def note(text):
        count[0]+=1
        (inbox/(str(count[0])+'.json')).write_text(json.dumps(dict(id='fixture-'+str(count[0]),text=text),ensure_ascii=False))
    report=dict(passed=False,run_directory=str(worker.log.path),device_capture=False,presentation_simulated=True)
    root=workspace/'state/kibitz';root.mkdir(exist_ok=True,parents=True)
    bridge=None
    try:
        with tempfile.TemporaryDirectory(prefix='notebook-fixture-',dir=root) as folder:
            folder=Path(folder)
            note('这是独立合成测试，不是真实用户活动，不写brain、不研究、不调用外部通知。三条笔记是已知合成状态，图片只是无语义占位色块。本轮没有新进展，不改笔记、不评论。')
            before=worker.notebook.snapshot();worker.cycle(folder)
            report['initial_noop']=worker.notebook.snapshot()==before
            note('合成测试新进展：Codex 中的项目构建已成功。只修改 project 的 progress，视频与微信没有变化；不要评论。')
            before=worker.notebook.snapshot();worker.cycle(folder)
            report['only_project_changed']=(worker.notebook.data['threads']['video']==before['threads']['video'] and
                worker.notebook.data['threads']['chat']==before['threads']['chat'] and
                worker.notebook.data['threads']['project']['sections']['progress']!=before['threads']['project']['sections']['progress'])
            note('现在合成测试切回游戏视频。观看目的依然未知，值得直接询问我。请提出一次简短的观看目的问题，comment 就是问题正文，dialogue.ask 关联 video；不改写旧笔记，不做研究。后续我会直接口头回答。')
            worker.cycle(folder)
            pending=worker.notebook.pending()
            report['question_registered']=len(pending)==1
            if not pending: raise RuntimeError('Real agent did not submit the requested test question')
            qid=pending[0]['id']
            # Produce a real ASR answer after the submitted question; keep device capture off.
            speech=folder/'reply.aiff';pcm=folder/'reply.wav';fixture=folder/'stream.wav'
            subprocess.run(['/usr/bin/say','-v','Tingting','-o',str(speech),'我想参考这款游戏的战斗设计。'],check=True)
            subprocess.run(['/usr/bin/afconvert','-f','WAVE','-d','LEI16',str(speech),str(pcm)],check=True)
            with wave.open(str(pcm),'rb') as audio:
                params=audio.getparams();data=audio.readframes(audio.getnframes())
                bytes_per_second=audio.getframerate()*audio.getsampwidth()*audio.getnchannels()
            with wave.open(str(fixture),'wb') as audio:
                audio.setparams(params);audio.writeframes(bytes(bytes_per_second*2));audio.writeframes(data);audio.writeframes(bytes(bytes_per_second*6))
            bridge=AudioBridge(prepare_helper(Path.home()/'.kibitz'),source='microphone')
            archive=worker.log.audio_directory('microphone',bridge.capture_epoch)
            bridge.argv+=['--fixture-stream',str(fixture),'--record-dir',str(archive)]
            bridge.on_event=lambda event:worker.log.audio_event('microphone',bridge.capture_epoch,event)
            bridge.start();bridge.set_attention(0)
            deadline=time.monotonic()+35
            while time.monotonic()<deadline:
                text=''.join(s['text'] for s in bridge.pending()['segments'])
                if '设计' in text and bridge.snapshot().get('transcription_mode')=='detecting':break
                time.sleep(.25)
            transcript=''.join(s['text'] for s in bridge.pending()['segments'])
            report['asr_text']=transcript
            bridge.close()
            worker.microphone=bridge
            # Closing preserves finalized text; prevent actual playback path in a silent answer round.
            note('这是合成测试的下一轮。microphone 是在刚才问题之后采到的真实本机ASR测试语句，请按语义关联待答问题并更新 video 的已知目的；没有系统音轨或旁人。不要播报确认，不修改 project/chat。')
            before=worker.notebook.snapshot();worker.cycle(folder)
            report['spoken_answer_linked']=worker.notebook.data['questions'][qid]['status']=='answered'
            report['other_threads_preserved_on_answer']=(worker.notebook.data['threads']['project']==before['threads']['project'] and
                worker.notebook.data['threads']['chat']==before['threads']['chat'])
            report['purpose_sections']=worker.notebook.data['threads']['video']['sections']
            worker.microphone=None
            before=worker.notebook.snapshot();mtime=worker.notebook.path.stat().st_mtime_ns
            note('合成测试结束前复查：三条活动没有新进展，没有新语句；刚才问题已回答，不重复问、不评论、不改笔记。')
            worker.cycle(folder)
            report['final_noop']=(worker.notebook.snapshot()==before and worker.notebook.path.stat().st_mtime_ns==mtime)
            report['presentation_channels']=presentations
            report['helper_reaped']=bridge.process.poll() is not None
            report['startup_verified']=worker.state['agent_session']['startup_verified']
    except Exception as error:
        report['error']=str(error)
    finally:
        if bridge: bridge.close()
        worker.close_transport();worker.log.close(worker.state.get('last_error'))
    manifest=json.loads((worker.log.path/'manifest.json').read_text())
    report['missing_host_input_snapshots']=manifest['missing_host_input_snapshots']
    required=['initial_noop','only_project_changed','question_registered','spoken_answer_linked',
              'other_threads_preserved_on_answer','final_noop','helper_reaped','startup_verified']
    report['passed']=all(report.get(k) for k in required) and not manifest['missing_host_input_snapshots'] and not worker.log.error
    (checks/'notebook-verification-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__=='__main__':raise SystemExit(main())
