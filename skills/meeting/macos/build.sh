#!/bin/zsh
set -euo pipefail
source_dir=${0:A:h}
repo_dir=${source_dir:h:h:h}
bundle=${1:-"$HOME/Applications/Kibitz Meeting.app"}
contents="$bundle/Contents"
mkdir -p "$contents/MacOS"
python_bin=$(command -v python3)
"$python_bin" - "$contents/Info.plist" "$repo_dir/skills/meeting/scripts/meeting.py" "$python_bin" <<'PY'
import os
import plistlib
import sys

plist, script, python = sys.argv[1:]
with open(plist, 'wb') as handle:
    plistlib.dump({
        'CFBundleIdentifier': 'local.kibitz.meeting',
        'CFBundleName': 'Kibitz Meeting',
        'CFBundleExecutable': 'KibitzMeeting',
        'CFBundlePackageType': 'APPL',
        'CFBundleVersion': '1',
        'CFBundleShortVersionString': '0.1',
        'LSUIElement': True,
        'CFBundleURLTypes': [{'CFBundleURLName': 'Kibitz Meeting',
                             'CFBundleURLSchemes': ['kibitz-meeting']}],
        'NSMicrophoneUsageDescription': '为当前会议录音并转写。',
        'NSAudioCaptureUsageDescription': '为当前会议录制和转写系统音轨。',
        'KibitzMeetingScript': script,
        'KibitzMeetingPython': python,
        'KibitzMeetingPATH': os.environ['PATH'],
    }, handle)
PY
swiftc -O "$source_dir/MeetingApp.swift" -o "$contents/MacOS/KibitzMeeting"
codesign --force --sign - "$bundle"
print -r -- "$bundle"
