#!/usr/bin/env python3
"""Verify streaming speech detection, pre-roll and ASR restart with synthetic PCM.

No screen/audio devices are captured, and no sound is played. Requires macOS 26.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import wave

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT / 'skills/capture/scripts'))
from capture_core.audio_bridge import AudioBridge, prepare_helper


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path('~/.kibitz').expanduser())
    args = parser.parse_args()
    checks = PROJECT / '.checks'
    checks.mkdir(exist_ok=True)
    report = dict(fixture_stream=True, passed=False)
    with tempfile.TemporaryDirectory(prefix='adaptive-audio-', dir=checks) as folder:
        folder = Path(folder)
        speech, pcm, fixture = folder/'speech.aiff', folder/'speech.wav', folder/'stream.wav'
        subprocess.run(['/usr/bin/say', '-v', 'Tingting', '-o', str(speech),
                        '现在开始测试连续监听。蓝色钥匙可以打开前面的门。'], check=True)
        subprocess.run(['/usr/bin/afconvert', '-f', 'WAVE', '-d', 'LEI16', str(speech), str(pcm)], check=True)
        with wave.open(str(pcm), 'rb') as audio:
            parameters = audio.getparams()
            data = audio.readframes(audio.getnframes())
            bytes_per_second = audio.getframerate()*audio.getsampwidth()*audio.getnchannels()
        with wave.open(str(fixture), 'wb') as audio:
            audio.setparams(parameters)
            audio.writeframes(bytes(bytes_per_second*2))
            audio.writeframes(data)
            audio.writeframes(bytes(bytes_per_second*8))
            audio.writeframes(data)
            audio.writeframes(bytes(bytes_per_second*8))
        bridge = AudioBridge(prepare_helper(args.home.expanduser().resolve()))
        bridge.argv += ['--fixture-stream', str(fixture)]
        modes, groups = [], {}
        original_accept = bridge.accept
        def accept(event):
            if event.get('event') == 'transcription':
                modes.append(dict(event))
            if event.get('event') == 'segment':
                groups.setdefault(bridge.snapshot().get('asr_starts', 0), []).append(dict(event))
            original_accept(event)
        bridge.accept = accept
        try:
            bridge.start()
            bridge.set_attention(0)  # Three seconds of silence releases the transcriber.
            deadline = time.monotonic()+45
            while time.monotonic() < deadline:
                state = bridge.snapshot()
                if state['status'] == 'error':
                    raise RuntimeError(state['error'])
                if state.get('asr_starts', 0) >= 2 and state.get('transcription_mode') == 'detecting':
                    break
                time.sleep(.25)
            segments = bridge.pending()['segments']
            texts = {str(key): ''.join(item['text'] for item in items) for key, items in groups.items()}
            retained = len(texts) == 2 and all(
                all(word in text for word in ('现在', '开始')) for text in texts.values())
            keywords = {key: all(word in text for word in ('蓝色', '打开')) for key, text in texts.items()}
            ordered = all(a['end_at'] <= b['start_at'] for a, b in zip(segments, segments[1:]))
            coverage = state.get('pcm_coverage', {})
            pcm_complete = coverage.get('signal_frames_captured', 0) > 0 and (
                coverage.get('signal_frames_captured') == coverage.get('signal_frames_forwarded'))
            report.update(asr_starts=state.get('asr_starts'), modes=modes, groups=texts,
                          final_mode=state.get('transcription_mode'), beginnings_retained=retained,
                          content_keywords_verified=keywords,
                          pcm_coverage=coverage, synthetic_signal_fully_forwarded=pcm_complete,
                          timestamp_ordered=ordered, gap_count=state['gap_count'])
            report['passed'] = (len(texts) == 2 and all(texts.values()) and pcm_complete
                                and ordered and state.get('transcription_mode') == 'detecting')
        finally:
            bridge.close()
            report['helper_reaped'] = bridge.process is not None and bridge.process.poll() is not None
            report['recognition_note'] = 'passed covers lifecycle, synthetic signal PCM coverage and timestamp order. Transcript beginnings and keyword accuracy are reported separately; ASR may omit/repeat/substitute characters.'
            (checks/'adaptive-audio-fixture-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({key: value for key, value in report.items() if key != 'groups'}, ensure_ascii=False))
    if not report['passed'] or not report['helper_reaped']:
        raise AssertionError('Adaptive audio verification failed; inspect .checks/adaptive-audio-fixture-report.json')


if __name__ == '__main__':
    main()
