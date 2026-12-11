#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run commands in and copy files to/from the win11 guest through the QEMU guest agent.

No network path into the guest is needed: the commands go through libvirt in the
virt-launcher pod (virsh qemu-agent-command), so this works while the VM's ports are closed.

  python3 guest.py exec <exe> [args...]          # e.g. exec C:/Windows/System32/nvidia-smi.exe
  python3 guest.py ps "<PowerShell command>"
  python3 guest.py push <local file> <guest path>
  python3 guest.py pull <guest dir or file> <local dir> [--only name1,name2]
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import time

CONTEXT, NAMESPACE, VM = os.environ.get('CXR_WIN_CONTEXT', 'kubevirt'), 'winvm', 'win11'
DOMAIN = f'{NAMESPACE}_{VM}'
CHUNK = 48 * 1024  # the agent channel is slow; large reads time out
POWERSHELL = 'C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'


def launcher_pod():
    out = subprocess.check_output(['kubectl', '--context', CONTEXT, 'get', 'pod', '-n', NAMESPACE,
                                   '-l', f'kubevirt.io/domain={VM}', '-o', 'name'], text=True).split()
    if not out:
        sys.exit(f'No virt-launcher pod for {NAMESPACE}/{VM}; is the VM running?')
    return out[0]


POD = None


def agent(command):
    global POD
    POD = POD or launcher_pod()
    out = subprocess.check_output(['kubectl', '--context', CONTEXT, 'exec', '-n', NAMESPACE, POD, '-c', 'compute',
                                   '--', 'virsh', 'qemu-agent-command', DOMAIN, json.dumps(command),
                                   '--timeout', '60'], text=True)
    return json.loads(out)['return']


def run(path, args, timeout=900):
    pid = agent({'execute': 'guest-exec', 'arguments': {'path': path, 'arg': list(args), 'capture-output': True}})['pid']
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = agent({'execute': 'guest-exec-status', 'arguments': {'pid': pid}})
        if status.get('exited'):
            for key, stream in (('out-data', sys.stdout), ('err-data', sys.stderr)):
                if status.get(key):
                    stream.write(base64.b64decode(status[key]).decode('utf-8', 'replace'))
            return status.get('exitcode', 1)
        time.sleep(0.5)
    sys.exit(f'Guest command did not finish within {timeout}s')


def push(local, remote):
    handle = agent({'execute': 'guest-file-open', 'arguments': {'path': remote, 'mode': 'wb'}})
    try:
        with open(local, 'rb') as source:
            while chunk := source.read(CHUNK):
                agent({'execute': 'guest-file-write',
                       'arguments': {'handle': handle, 'buf-b64': base64.b64encode(chunk).decode()}})
    finally:
        agent({'execute': 'guest-file-close', 'arguments': {'handle': handle}})
    print(f'{local} -> {remote} ({os.path.getsize(local)} B)')


def read_file(remote, local):
    os.makedirs(os.path.dirname(local) or '.', exist_ok=True)
    handle = agent({'execute': 'guest-file-open', 'arguments': {'path': remote, 'mode': 'rb'}})
    try:
        with open(local, 'wb') as target:
            while True:
                part = agent({'execute': 'guest-file-read', 'arguments': {'handle': handle, 'count': CHUNK}})
                target.write(base64.b64decode(part.get('buf-b64', '')))
                if part.get('eof'):
                    break
    finally:
        agent({'execute': 'guest-file-close', 'arguments': {'handle': handle}})


def pull(remote, local, only):
    script = (f"$p = '{remote}'; if (Test-Path -LiteralPath $p -PathType Leaf) {{ (Get-Item -LiteralPath $p).FullName }} "
              f"else {{ Get-ChildItem -LiteralPath $p -Recurse -File | Where-Object {{ $_.Name -notlike '*.sqlite3*' }} "
              f"| ForEach-Object {{ $_.FullName }} }}")
    pid = agent({'execute': 'guest-exec', 'arguments': {'path': POWERSHELL, 'arg': ['-NoProfile', '-Command', script],
                                                        'capture-output': True}})['pid']
    while not (status := agent({'execute': 'guest-exec-status', 'arguments': {'pid': pid}})).get('exited'):
        time.sleep(0.5)
    files = base64.b64decode(status.get('out-data', '')).decode('utf-8', 'replace').split()
    # Guest paths use backslashes, so os.path.dirname (POSIX on the host) cannot split them.
    single = len(files) == 1 and files[0].lower() == remote.lower()
    root = remote.rsplit('\\', 1)[0] if single else remote.rstrip('\\')
    for path in files:
        if only and os.path.basename(path.replace('\\', '/')) not in only:
            continue
        rel = path[len(root):].lstrip('\\').replace('\\', '/')
        read_file(path, os.path.join(local, rel))
        print(rel, os.path.getsize(os.path.join(local, rel)))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('exec'); p.add_argument('path'); p.add_argument('args', nargs=argparse.REMAINDER)
    p = sub.add_parser('ps'); p.add_argument('command')
    p = sub.add_parser('push'); p.add_argument('local'); p.add_argument('remote')
    p = sub.add_parser('pull'); p.add_argument('remote'); p.add_argument('local'); p.add_argument('--only', default='')
    args = parser.parse_args()
    if args.cmd == 'exec':
        sys.exit(run(args.path, args.args))
    if args.cmd == 'ps':
        sys.exit(run(POWERSHELL, ['-NoProfile', '-Command', args.command]))
    if args.cmd == 'push':
        push(args.local, args.remote)
    else:
        pull(args.remote, args.local, {n for n in args.only.split(',') if n})


if __name__ == '__main__':
    main()
