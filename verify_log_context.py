#!/usr/bin/env python3
"""Verify same-turn frame reports, full-agent host hooks and tool continuations on synthetic images."""
import argparse
import json
from pathlib import Path
import struct
import sys
import tempfile
import uuid
import zlib

PROJECT=Path(__file__).resolve().parent
sys.path.insert(0,str(PROJECT/'skills/kibitz/scripts'))
from kibitz import Worker
from run_log import RunLog


def png(rgb):
    width,height=320,180
    raw=b''.join(b'\0'+bytes(rgb)*width for _ in range(height))
    def chunk(tag,data): return struct.pack('>I',len(data))+tag+data+struct.pack('>I',zlib.crc32(tag+data)&0xffffffff)
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,height,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b'')


def main():
    checks=PROJECT/'.checks'; checks.mkdir(exist_ok=True)
    home=checks/'log-context-home'; home.mkdir(exist_ok=True)
    workspace=Path.home()/'.openclaw/workspace'
    key='kibitz-log-context-'+uuid.uuid4().hex[:10]
    args=argparse.Namespace(model='deepseek/deepseek-v4-flash',interval=5,frames=2,display=1,
        openclaw='/opt/homebrew/bin/openclaw',timeout=100,no_notify=True,no_speech=True,
        voice='Tingting',no_system_audio=True,no_microphone=True,no_audio_archive=True,
        audio_language='zh_CN',audio_app=[],agent='main',session_key=key,workspace=workspace,
        agent_transport='sdk',fixed_frequency=False)
    worker=Worker(args,home)
    worker.enable_notebook()
    worker.log=RunLog(home,dict(session_key=worker.state['session_key'],synthetic=True))
    original=worker.command
    capture=[0]
    def command(argv, timeout=60):
        if argv[0].endswith('screencapture'):
            capture[0]+=1
            Path(argv[-1]).write_bytes(png((0,70,240) if capture[0]==1 else (245,120,0)))
            return ''
        return original(argv,timeout)
    worker.command=command
    report=dict(passed=False,synthetic_images=True,run_directory=str(worker.log.path))
    folder_root=workspace/'state/kibitz'; folder_root.mkdir(exist_ok=True,parents=True)
    try:
        with tempfile.TemporaryDirectory(prefix='log-fixture-',dir=folder_root) as folder:
            folder=Path(folder)
            marker=folder/'fixture.txt'; marker.write_text('KIBITZ_LOG_TOOL_FIXTURE_'+key)
            inbox=home/'inbox'; inbox.mkdir(exist_ok=True)
            (inbox/'fixture.json').write_text(json.dumps(dict(id='fixture',text=
                '这是独立的合成截图链路测试，不是真实用户活动。请用read工具读取 '+str(marker)+
                '，在活动笔记记录读到的测试标记。请分别识别每张图片的主色块，保持comment为空，不做研究或长期记忆写入。'),ensure_ascii=False))
            replies=[worker.cycle(folder),worker.cycle(folder)]
            report.update(cycles=worker.state['cycles'],frame_reports=[len(r['frame_observations']) for r in replies],
                decisions_present=all(bool(r['decision']['basis']) for r in replies),
                startup_verified=worker.state['agent_session']['startup_verified'])
    finally:
        worker.close_transport()
        worker.log.close(worker.state.get('last_error'))
    hooks={}
    for file in (worker.log.path/'observer').glob('event-*.json'):
        event=json.loads(file.read_text()); hooks[event['hook']]=hooks.get(event['hook'],0)+1
    manifest=json.loads((worker.log.path/'manifest.json').read_text())
    report.update(hooks=hooks,missing_host_input_snapshots=manifest['missing_host_input_snapshots'],
        recording_error=worker.log.error,provider_wire_payloads_recorded=False)
    report['passed']=(report.get('cycles')==2 and report['frame_reports']==[1,2] and report['startup_verified']
        and hooks.get('llm_input',0)>=2 and hooks.get('agent_end',0)>=2 and hooks.get('after_tool_call',0)>0
        and not manifest['missing_host_input_snapshots'] and not worker.log.error)
    (checks/'run-log-context-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__=='__main__': raise SystemExit(main())
