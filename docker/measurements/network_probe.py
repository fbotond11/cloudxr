#!/usr/bin/env python3
"""Record a separate network baseline and optional iperf3 test on the chosen route."""
# SPDX-License-Identifier: MIT
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import subprocess


def run(arguments, timeout=20):
    """Retain commands and results so network baselines can be reproduced."""
    try:
        process = subprocess.run(arguments, capture_output=True, text=True, encoding='utf-8',
                                 errors='replace', timeout=timeout)
        return {'command': arguments, 'exitCode': process.returncode,
                'stdout': process.stdout[:250000], 'stderr': process.stderr[:8000]}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'command': arguments, 'exitCode': None, 'error': str(error)}


def main(argv=None):
    """Collect route/radio observations and explicitly requested load-test results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True, help='Use the same IP/route as CloudXR media')
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--iperf', action='store_true', help='Run a separate, traffic-generating capacity test')
    parser.add_argument('--udp-mbps', type=float, help='Additionally run UDP at this explicit offered rate')
    parser.add_argument('--iperf-port', type=int, default=5201)
    parser.add_argument('--seconds', type=int, default=10)
    parser.add_argument('--interface', help='Optional iperf local source IP, passed as -B')
    args = parser.parse_args(argv)
    if args.seconds < 1 or args.seconds > 300 or (args.udp_mbps is not None and args.udp_mbps <= 0):
        parser.error('Use 1–300 seconds and a positive UDP offered rate')
    if args.udp_mbps and not args.iperf:
        parser.error('--udp-mbps requires --iperf')
    profile = json.loads(args.profile.read_text(encoding='utf-8-sig'))
    data = {'schemaVersion': 1, 'createdUtc': datetime.now(timezone.utc).isoformat(),
            'server': args.server, 'networkProfile': profile, 'platform': platform.platform(),
            'scope': 'separate network baseline; not CloudXR stream loss or optical latency', 'observations': {}}
    if platform.system() == 'Windows':
        # Network utilities are invoked directly; destination strings never become shell code.
        data['observations']['routes'] = run(['route', 'print', '-4'])
        data['observations']['adapters'] = run(['ipconfig', '/all'])
        data['observations']['wifi'] = run(['netsh', 'wlan', 'show', 'interfaces'])
        data['observations']['mobileBroadband'] = run(['netsh', 'mbn', 'show', 'interfaces'])
        data['observations']['ping'] = run(['ping', '-n', '10', args.server], timeout=45)
    else:
        data['observations']['route'] = run(['ip', '-j', 'route', 'get', args.server])
        data['observations']['adapters'] = run(['ip', '-j', 'address'])
        data['observations']['wifi'] = run(['iw', 'dev'])
        data['observations']['ping'] = run(['ping', '-n', '-c', '10', args.server], timeout=45)
    if args.iperf:
        base = ['iperf3', '-c', args.server, '-p', str(args.iperf_port), '-t', str(args.seconds), '-J']
        if args.interface:
            base += ['-B', args.interface]
        tests = [('downlinkTcp', ['-R']), ('uplinkTcp', [])]
        if args.udp_mbps:
            # 1000-byte datagrams also fit the current Tailscale interface MTU.
            tests += [('downlinkUdp', ['-R', '-u', '-b', str(args.udp_mbps) + 'M', '-l', '1000']),
                      ('uplinkUdp', ['-u', '-b', str(args.udp_mbps) + 'M', '-l', '1000'])]
        data['iperf'] = {}
        for name, options in tests:
            result = run(base + options, timeout=args.seconds + 30)
            try:
                result['json'] = json.loads(result.pop('stdout', ''))
            except ValueError:
                pass
            data['iperf'][name] = result
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print(args.output.resolve())


if __name__ == '__main__':
    main()
