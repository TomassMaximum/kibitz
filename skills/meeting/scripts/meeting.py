#!/usr/bin/env python3
"""Start, follow, stop and archive project meetings on macOS."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from urllib.parse import quote, urlencode
from uuid import uuid4

SCRIPT = Path(__file__).resolve()
SKILLS = SCRIPT.parents[2]
for skill in ('capture', 'kibitz'):
    sys.path.insert(0, str(SKILLS / skill / 'scripts'))

from agent_backend import session_key
from gateway_transport import sdk_location
from meeting_runtime import Meeting, stamp
from meeting_store import project_path, read_json, write_json

TERMINAL = {'archived', 'failed', 'stopped'}
WORKSPACE = Path('~/.openclaw/workspace')


@contextmanager
def lease(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / 'active.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield lock


def directory(home, ident=None):
    if ident is None:
        pointer = home / 'current.json'
        if not pointer.exists():
            return None
        ident = read_json(pointer)['meeting_id']
    if not re.fullmatch(r'[a-f0-9]{32}', ident):
        raise ValueError('无效的会议编号')
    return home / 'runs' / ident


def status(home, ident=None):
    run = directory(home, ident)
    if run is None:
        return dict(status='idle')
    state = read_json(run / 'manifest.json')
    if state['status'] not in TERMINAL:
        with lease(home) as lock:
            if lock:
                state = read_json(run / 'manifest.json')
                if state['status'] not in TERMINAL:
                    state.update(status='failed', error='会议进程中断，可以尝试整理已保存的资料')
        if state['status'] in ('starting', 'recording', 'paused') and (run / 'stop').exists():
            state['status'] = 'stopping'
    return state


def select(args):
    workspace = args.workspace.expanduser().resolve(strict=True)
    brain = (args.brain or workspace / 'brain').expanduser().resolve(strict=True)
    project = project_path(brain, args.project).relative_to(brain).as_posix()
    return workspace, brain, project


def spawn(home, run, lock, retry=False):
    argv = [sys.executable, str(SCRIPT), '--home', str(home), '_worker',
            run.name, str(lock.fileno())]
    if retry:
        argv.append('--retry')
    with (run / 'worker.log').open('ab') as log:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         pass_fds=(lock.fileno(),), start_new_session=True)


def openclaw_backend(requested):
    executable = shutil.which(requested)
    if not executable:
        raise RuntimeError('找不到 OpenClaw，请安装或指定 --openclaw')
    candidates = [executable]
    if requested == 'openclaw':
        for folder in os.get_exec_path():
            candidate = shutil.which(requested, path=folder)
            if candidate:
                candidates.append(candidate)
    if shutil.which('node'):
        for candidate in dict.fromkeys(candidates):
            try:
                sdk_location(candidate)
            except RuntimeError:
                continue
            return candidate
    raise RuntimeError('会议模式需要 Node.js 和带 Gateway SDK 的 OpenClaw，请用 --openclaw 指定实际安装入口')


def start(args, home):
    if sys.platform != 'darwin':
        raise RuntimeError('本机会议采集需要 macOS')
    workspace, brain, project = select(args)
    for reference in args.reference:
        project_path(brain, reference)
    session_key(args.agent, 'meeting')
    openclaw = openclaw_backend(args.openclaw)
    if args.display < 1 or (args.no_screen and args.no_microphone and args.no_system_audio):
        raise ValueError('请选择有效显示器，并至少启用一路采集')
    with lease(home) as lock:
        if not lock:
            raise RuntimeError('已有会议正在采集或整理')
        ident = uuid4().hex
        run = directory(home, ident)
        run.mkdir(mode=0o700, parents=True)
        sources = dict(screen=not args.no_screen, system_audio=not args.no_system_audio,
                       microphone=not args.no_microphone)
        capture = dict(**sources, display=args.display, audio_language=args.language,
                       audio_app=args.audio_app, screen_interval=5, fixed_screen_interval=5,
                       helper_home=str(home))
        state = dict(meeting_id=ident, status='starting', created_at=stamp(), project=project,
                     title=args.title.strip() or Path(project).stem, workspace=str(workspace),
                     brain=str(brain), references=args.reference, capture=capture,
                     openclaw=openclaw, model=args.model, agent=args.agent, directory=str(run))
        write_json(run / 'manifest.json', state)
        write_json(home / 'current.json', dict(meeting_id=ident))
        try:
            spawn(home, run, lock)
        except OSError as error:
            state.update(status='failed', error=str(error))
            write_json(run / 'manifest.json', state)
            raise
    return state


def retry(home, ident):
    run = directory(home, ident)
    if run is None:
        raise ValueError('没有可归档的会议')
    with lease(home) as lock:
        if not lock:
            raise RuntimeError('已有会议正在采集或整理')
        state = read_json(run / 'manifest.json')
        if state['status'] == 'archived':
            return state
        if not (run / 'capture' / 'events.jsonl').exists():
            raise ValueError('没有可恢复的会议采集记录')
        state.update(status='stopping', error=None)
        write_json(run / 'manifest.json', state)
        write_json(home / 'current.json', dict(meeting_id=run.name))
        try:
            spawn(home, run, lock, retry=True)
        except OSError as error:
            state.update(status='failed', error=str(error))
            write_json(run / 'manifest.json', state)
            raise
    return state


def stop(home, ident):
    state = status(home, ident)
    if state['status'] in TERMINAL or state['status'] == 'idle':
        return state
    run = directory(home, state['meeting_id'])
    (run / 'stop').touch(mode=0o600)
    return status(home, state['meeting_id'])


def history(home, ident):
    state = status(home, ident)
    if state['status'] == 'idle':
        return state
    path = directory(home, state['meeting_id']) / 'summaries.jsonl'
    if path.exists():
        with path.open('rb') as handle:
            state['history'] = [json.loads(line) for line in handle if line.endswith(b'\n')]
    return state


def follow(home, ident):
    run = directory(home, ident)
    if run is None:
        return dict(status='idle')
    offset = 0
    path = run / 'summaries.jsonl'
    while True:
        state = status(home, run.name)
        if path.exists():
            with path.open('rb') as handle:
                handle.seek(offset)
                for line in handle:
                    if not line.endswith(b'\n'):
                        break
                    offset += len(line)
                    print(line.decode('utf-8').rstrip(), flush=True)
        if state['status'] in TERMINAL:
            return state
        time.sleep(0.25)


def worker(home, args):
    run = directory(home, args.meeting_id)
    with os.fdopen(args.lease_fd, 'a+b') as lock:
        if not os.path.samestat(os.fstat(lock.fileno()), (home / 'active.lock').stat()):
            raise ValueError('无效的会议进程锁')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = read_json(run / 'manifest.json')
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: (run / 'stop').touch(mode=0o600))
        try:
            Meeting(run, state).run(args.retry)
        except Exception:
            traceback.print_exc()
            return 1
    return 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path('~/.kibitz-meeting'))
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('status', 'stop', 'follow', 'history', 'retry'):
        commands.add_parser(name).add_argument('meeting_id', nargs='?')
    for name in ('start', 'link'):
        sub = commands.add_parser(name)
        sub.add_argument('--project', required=True, help='Project Markdown path relative to brain')
        sub.add_argument('--title', default='')
        sub.add_argument('--workspace', type=Path, default=WORKSPACE)
        sub.add_argument('--brain', type=Path)
    start_parser = commands.choices['start']
    for option in ('screen', 'microphone', 'system-audio'):
        start_parser.add_argument('--no-' + option, action='store_true')
    start_parser.add_argument('--display', type=int, default=1)
    start_parser.add_argument('--language', default='zh_CN')
    start_parser.add_argument('--audio-app', action='append', default=[])
    start_parser.add_argument('--reference', action='append', default=[])
    start_parser.add_argument('--agent', default='main')
    start_parser.add_argument('--openclaw', default='openclaw')
    start_parser.add_argument('--model', default='inherit')
    internal = commands.add_parser('_worker')
    internal.add_argument('meeting_id')
    internal.add_argument('lease_fd', type=int)
    internal.add_argument('--retry', action='store_true')
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    try:
        if args.command == 'link':
            workspace, brain, project = select(args)
            query = urlencode(dict(project=project, title=args.title, brain=str(brain),
                                   workspace=str(workspace)), quote_via=quote)
            print('[准备会议](kibitz-meeting://prepare?' + query + ')')
            return 0
        if args.command == '_worker':
            return worker(home, args)
        operation = dict(status=status, stop=stop, follow=follow, history=history, retry=retry)
        result = start(args, home) if args.command == 'start' else operation[args.command](home, args.meeting_id)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps(dict(error=str(error)), ensure_ascii=False), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
