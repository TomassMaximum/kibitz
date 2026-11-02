#!/usr/bin/env python3
"""Compare transports in one independent full agent session, using synthetic frames."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import statistics
import tempfile

from verify_integration import kibitz, png, PROJECT


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, default=kibitz.DEFAULT_WORKSPACE)
    parser.add_argument('--model', default=kibitz.DEFAULT_MODEL)
    args = parser.parse_args()
    workspace = args.workspace.expanduser().resolve()
    checks = PROJECT / '.checks'
    checks.mkdir(exist_ok=True)
    frame_root = workspace / 'state/kibitz'
    frame_root.mkdir(parents=True, exist_ok=True)
    key = 'kibitz-latency-' + secrets.token_hex(6)
    with ExitStack() as stack:
        frames = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='latency-', dir=frame_root)))
        paths = [frames / 'a.png', frames / 'b.png']
        png(paths[0], (20, 40, 240))
        png(paths[1], (20, 40, 240))
        workers = {}
        for transport in ('sdk', 'cli'):
            home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='latency-', dir=checks)))
            options = argparse.Namespace(agent='main', session_key=key, workspace=workspace,
                model=args.model, interval=5, frames=2, display=1,
                openclaw=kibitz.shutil.which('openclaw') or 'openclaw', timeout=120,
                no_notify=True, no_speech=True, voice=kibitz.DEFAULT_VOICE,
                agent_transport=transport)
            workers[transport] = kibitz.Worker(options, home)
            stack.callback(workers[transport].close_transport)
        common = ('这是内部调用链计时验证，不是真人消息，不询问任务、不通知、不播报，'
                  '不写长期记忆、不联网，不处理历史中的待办。只返回六字段 JSON。')
        workers['sdk'].agent_turn(common + json.dumps(dict(startup_required=True,
            startup_only=True, request='按正常启动协议读取 BOOTSTRAP 与 brain/README，随后沉默。'),
            ensure_ascii=False))
        startup = workers['sdk'].state['agent_timing'].copy()
        session = workers['sdk'].state['agent_session']['session_id']
        observation = common + json.dumps(dict(startup_required=False, startup_only=False,
            images_oldest_to_newest=[dict(path=str(path), captured_at='2000-01-01T00:00:00+08:00')
                                    for path in paths],
            previous_summary='内部静态图计时', previous_activity_notes='合成测试，当前活动未验证。',
            request='两张静态蓝色矩形是合成测试图；无新真人活动。不要调用额外工具。'
                    'summary="内部静态图计时"，activity_notes="合成测试，当前活动未验证。"，'
                    'screen_changed=false，interest="low"，comment=""。'), ensure_ascii=False)
        rounds = []
        for transport in ('cli', 'sdk', 'sdk', 'cli', 'cli', 'sdk'):
            worker = workers[transport]
            worker.agent_turn(observation)
            if worker.state['agent_session']['session_id'] != session:
                raise AssertionError('Transport changed the ordinary persistent session')
            row = dict(worker.state['agent_timing'], output_tokens=worker.state['usage'].get('output'))
            rounds.append(row)
            print(json.dumps(row), flush=True)
        medians = {}
        for transport in ('cli', 'sdk'):
            selected = [r for r in rounds if r['transport'] == transport]
            medians[transport] = {field: statistics.median(r[field] for r in selected)
                for field in ('total_ms', 'request_ms', 'gateway_duration_ms', 'outside_gateway_ms')}
        report = dict(session_key='agent:main:' + key, session_id=session,
            model=args.model, startup=startup, rounds=rounds, medians=medians,
            startup_verified=workers['sdk'].state['agent_session']['startup_verified'],
            scope='Same fixed observation and full ordinary session; synthetic frames, short history. '
                  'Not speech-to-response latency or a long gaming session benchmark.')
        path = checks / 'transport-latency-report.json'
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps(dict(medians=medians, report=str(path)), ensure_ascii=False))


if __name__ == '__main__':
    main()
