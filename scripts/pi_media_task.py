#!/usr/bin/env python3
"""Manage a non-waking Mini media or Studio speech log LaunchAgent."""
import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import sys

DOMAIN = f'gui/{os.getuid()}'
HOME = Path.home()
APP = HOME / 'Library/Application Support/ComfyBridge'
SCRIPT = APP / 'media_retention.py'


def ctl(*args, check=True):
    return subprocess.run(['launchctl', *args], text=True, capture_output=True, check=check)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['install', 'start', 'stop', 'restart', 'status', 'run'])
    parser.add_argument('--site', choices=('pi', 'studio'), default='pi')
    args = parser.parse_args()
    action = args.action
    label = f'local.comfybridge.{args.site}-media-retention'
    job = f'{DOMAIN}/{label}'
    plist = HOME / 'Library/LaunchAgents' / (label + '.plist')
    state = HOME / ('.pi/agent' if args.site == 'pi' else 'workspace/tts-runtime/logs') / 'media-retention.json'
    if sys.platform != 'darwin' or sys.version_info < (3, 12):
        parser.error('Mac and Python 3.12+ required')
    current = ctl('print', job, check=False)
    loaded = current.returncode == 0
    if loaded and str(SCRIPT) not in current.stdout:
        parser.error('job label belongs to another command')
    if action == 'status':
        print('loaded' if loaded else 'unloaded', job)
        print('\n'.join(s.strip() for s in current.stdout.splitlines()
                        if s.startswith(('\tstate =', '\truns =', '\tpid =', '\tlast exit code ='))))
        if state.exists():
            print(state.read_text())
        return
    if action == 'run':
        ctl('kickstart', job)
        return
    if action in ('stop', 'restart', 'install') and loaded:
        if 'state = running' in current.stdout:
            parser.error('maintenance is running')
        ctl('bootout', job)
        loaded = False
    if action == 'install':
        APP.mkdir(mode=0o700, parents=True, exist_ok=True)
        plist.parent.mkdir(parents=True, exist_ok=True)
        spec = dict(Label=label, ProgramArguments=[sys.executable, '-IB', str(SCRIPT), args.site, '--apply'],
                    StartInterval=900, RunAtLoad=True, ProcessType='Background')
        for dest, data in [(SCRIPT, Path(__file__).with_name(SCRIPT.name).read_bytes()),
                           (APP / 'pi_media_task.py', Path(__file__).read_bytes()),
                           (plist, plistlib.dumps(spec))]:
            tmp = dest.with_suffix('.new')
            with tmp.open('xb') as output:
                output.write(data)
            tmp.chmod(0o600)
            tmp.replace(dest)
    if action != 'stop' and not loaded:
        ctl('bootstrap', DOMAIN, str(plist))


if __name__ == '__main__':
    main()
