#!/usr/bin/env python3
"""Exercise real local recording + transcription with synthetic audio, no device capture/playback."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import wave

PROJECT=Path(__file__).resolve().parent
sys.path.insert(0,str(PROJECT/'skills/capture/scripts'))
sys.path.insert(0,str(PROJECT/'skills/kibitz/scripts'))
from capture_core.audio_bridge import AudioBridge, prepare_helper
from capture_core.archive import CaptureArchive
from run_log import RunLog


def main():
    home=Path.home()/'.kibitz'
    checks=PROJECT/'.checks'; checks.mkdir(exist_ok=True)
    log=RunLog(home,dict(session_key='agent:main:kibitz-log-audio-fixture',synthetic=True), captures=True)
    archive=CaptureArchive(log.path/'capture')
    events=[]
    try:
        with tempfile.TemporaryDirectory(prefix='log-fixture-', dir=checks) as folder:
            folder=Path(folder)
            subprocess.run(['/usr/bin/say','-v','Tingting','-o',str(folder/'voice.aiff'),
                            '这是日志测试。蓝色钥匙可以打开前面的门。'],check=True)
            subprocess.run(['/usr/bin/afconvert','-f','WAVE','-d','LEI16',str(folder/'voice.aiff'),str(folder/'voice.wav')],check=True)
            with wave.open(str(folder/'voice.wav'),'rb') as src:
                params=src.getparams(); data=src.readframes(src.getnframes())
                silence=bytes(src.getframerate()*src.getsampwidth()*src.getnchannels()*3)
                bytes_per_second=src.getframerate()*src.getsampwidth()*src.getnchannels()
                fixture_seconds=(len(data)+len(silence)*4)/bytes_per_second
            with wave.open(str(folder/'stream.wav'),'wb') as dest:
                dest.setparams(params); dest.writeframes(silence); dest.writeframes(data); dest.writeframes(silence*3)
            bridges=[]
            try:
                for source in ('system_audio','microphone'):
                    bridge=AudioBridge(prepare_helper(home), source=source)
                    directory=archive.audio_directory(source,bridge.capture_epoch)
                    bridge.argv+=['--fixture-stream',str(folder/'stream.wav'),'--record-dir',str(directory)]
                    def receive(event, bridge=bridge):
                        events.append(dict(event,source=bridge.source))
                        archive.audio_event(bridge.source,bridge.capture_epoch,event)
                        log.audio_event(bridge.source,bridge.capture_epoch,event)
                    bridge.on_event=receive
                    bridges.append(bridge); bridge.start(); bridge.set_attention(0)
                started=time.monotonic()
                deadline=started+fixture_seconds*2+20
                while time.monotonic()<deadline:
                    # The fixture producer does conversion work between 20ms buffers;
                    # wall time can run ahead of the actual sample timeline.
                    if (all(bridge.snapshot().get('buffers',0)*.02>=fixture_seconds+1 for bridge in bridges) and
                        all(bridge.pending()['segments'] and bridge.snapshot().get('transcription_mode')=='detecting'
                            for bridge in bridges)): break
                    if archive.error or log.error: raise RuntimeError(archive.error or log.error)
                    time.sleep(.25)
                text_counts={b.source:len(b.pending()['segments']) for b in bridges}
            finally:
                for bridge in bridges: bridge.close()
            # CAF files must be decodable and have a nonempty duration after shutdown.
            files=list((archive.path/'audio').rglob('*.caf'))
            audio_events=[json.loads(line)['data'] for line in (archive.path/'events.jsonl').read_text().splitlines()]
            closed_files={archive.path/event['payload']['artifact'] for event in audio_events
                          if event['payload'].get('phase')=='closed'}
            archived_sources={event['source'] for event in audio_events
                              if event['payload']['event']=='segment' and event['payload']['final']}
            decoded=[]
            for file in files:
                converted=folder/(file.parent.name+'.wav')
                subprocess.run(['/usr/bin/afconvert','-f','WAVE','-d','LEI16',str(file),str(converted)],check=True)
                with wave.open(str(converted),'rb') as audio:
                    decoded.append(dict(source=file.parent.name.split('-')[0],frames=audio.getnframes(),
                                        duration=audio.getnframes()/audio.getframerate()))
            report=dict(passed=all(text_counts.values()) and len(files)==2 and all(x['duration']>=fixture_seconds for x in decoded)
                and not (archive.error or log.error) and set(files)==closed_files and archived_sources==set(text_counts),
                run_directory=str(log.path), text_counts=text_counts, recordings=decoded,
                fixture_seconds=fixture_seconds,
                final_modes={b.source:b.snapshot().get('transcription_mode') for b in bridges},
                recording_errors=[e for e in events if e.get('event')=='recording_error'],
                helper_reaped=all(b.process.poll() is not None for b in bridges),
                source_is_synthetic=True, devices_captured=False)
    finally:
        archive.close()
        if archive.error: log.fail(archive.error)
        log.close()
    (checks/'run-log-audio-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False))
    return 0 if report['passed'] and report['helper_reaped'] else 1


if __name__=='__main__': raise SystemExit(main())
