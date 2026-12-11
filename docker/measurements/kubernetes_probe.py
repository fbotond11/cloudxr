"""Read runtime cgroup/NVIDIA and VPN observations through namespace-scoped exec."""
# SPDX-License-Identifier: MIT
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import PurePosixPath
import platform
import re
import time

from host_probe import HostProbe, command, tailscale_peer


LAYOUT_SCRIPT = r'''
printf '@CXR:cgroup\n'
cat /proc/self/cgroup
printf '@CXR:mountinfo\n'
cat /proc/self/mountinfo
'''

COUNTER_SCRIPT = r'''
printf '@CXR:pid\n%s\n' "$$"
printf '@CXR:processes\n'
cat "$1/cgroup.procs"
printf '@CXR:uptime\n'
cat /proc/uptime
printf '@CXR:cpu\n'
cat "$1/cpu.stat"
printf '@CXR:memory\n'
cat "$1/memory.current"
printf '@CXR:memory_stat\n'
cat "$1/memory.stat"
printf '@CXR:memory_max\n'
cat "$1/memory.max"
printf '@CXR:cpu_max\n'
cat "$1/cpu.max"
'''


def sections(text):
    """Decode the fixed read-only shell protocol; no shell output is executed."""
    result, current = {}, None
    for line in text.splitlines():
        if line.startswith('@CXR:'):
            current = line[5:]
            result[current] = []
        elif current is not None:
            result[current].append(line)
    return {key: '\n'.join(lines).strip() for key, lines in result.items()}


def mount_path(value):
    """Unescape proc mountinfo paths before comparing whole path components."""
    value = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), value)
    path = PurePosixPath(value)
    if not value.startswith('/') or '..' in path.parts:
        raise ValueError('Cgroup path is outside the visible hierarchy')
    return path


def resolve_cgroup(cgroup, mountinfo):
    """Resolve the process's own v2 cgroup, never an arbitrary ancestor's totals."""
    entries = [line[3:] for line in cgroup.splitlines() if line.startswith('0::')]
    if len(entries) != 1:
        raise ValueError('A unique cgroup v2 membership is required')
    member = mount_path(entries[0])
    for line in mountinfo.splitlines():
        before, separator, after = line.partition(' - ')
        fields = before.split()
        if not separator or not after.startswith('cgroup2 ') or len(fields) < 5:
            continue
        root, target = mount_path(fields[3]), mount_path(fields[4])
        try:
            relative = member.relative_to(root)
        except ValueError:
            continue
        return str(target / relative), str(member)
    raise ValueError('The runtime cgroup is not exposed by a visible cgroup2 mount')


def integer(value):
    """Accept nonnegative kernel counters only."""
    number = int(value)
    if number < 0:
        raise ValueError('Negative cgroup counter')
    return number


def keyed_counters(text):
    """Read flat kernel key/value counters without assuming field order."""
    return {parts[0]: integer(parts[1]) for line in text.splitlines()
            if len(parts := line.split()) == 2}


class KubernetesProbe(HostProbe):
    """Observe the named runtime container; the collector does not request a GPU."""
    def __init__(self, namespace, pod, pod_uid=None, runtime_container='runtime',
                 vpn_container='tailscale', vpn_peer=None):
        for value in [namespace, pod, runtime_container, vpn_container]:
            if value is not None and not re.fullmatch(r'[a-z0-9][a-z0-9.-]*', value):
                raise ValueError('Kubernetes namespace, pod and container names are required')
        if not namespace or not pod or not runtime_container:
            raise ValueError('Kubernetes namespace, pod and runtime container are required')
        super().__init__(runtime_container, vpn_container, vpn_peer)
        self.namespace, self.pod, self.pod_uid = namespace, pod, pod_uid
        self.location = None
        self.previous_cpu = None

    def exec_prefix(self, container):
        """Use projected in-cluster credentials and a writable discovery cache."""
        return ['kubectl', '--request-timeout=3s', '--cache-dir=/tmp/kubectl-cache',
                '--namespace', self.namespace, 'exec', self.pod,
                '--container', container, '--']

    def gpu_command(self):
        return self.exec_prefix(self.runtime) + ['nvidia-smi']

    def reset_interval(self):
        """Do not average a new measurement's CPU over an idle session gap."""
        self.previous_cpu = None

    def container(self):
        """Compute per-core CPU percentages from cumulative runtime CPU counters."""
        identity = {'backend': 'kubernetes', 'source': 'cgroup-v2 via kubectl exec',
                    'namespace': self.namespace, 'pod': self.pod,
                    'podUid': self.pod_uid, 'name': self.runtime}
        try:
            if self.location is None:
                layout = command(self.exec_prefix(self.runtime) + ['sh', '-ec', LAYOUT_SCRIPT])
                if not layout['ok']:
                    raise ValueError(layout['error'] or layout['stdout'][:500])
                parts = sections(layout['stdout'])
                self.location = resolve_cgroup(parts['cgroup'], parts['mountinfo'])
            directory, membership = self.location
            raw = command(self.exec_prefix(self.runtime) +
                          ['sh', '-ec', COUNTER_SCRIPT, 'cgroup-probe', directory])
            if not raw['ok']:
                raise ValueError(raw['error'] or raw['stdout'][:500])
            parts = sections(raw['stdout'])
            observer_pid = integer(parts['pid'])
            members = {integer(pid) for pid in parts['processes'].split()}
            if observer_pid == 0 or observer_pid not in members:
                raise ValueError('Observer is not a direct member of the resolved cgroup; refusing ancestor totals')
            uptime_text = parts['uptime'].split()[0]
            uptime = float(uptime_text)
            if not math.isfinite(uptime) or uptime < 0:
                raise ValueError('Invalid runtime uptime clock')
            cpu, memory_stat = keyed_counters(parts['cpu']), keyed_counters(parts['memory_stat'])
            usage = cpu['usage_usec']
            memory = integer(parts['memory'])
            limit = None if parts['memory_max'] == 'max' else integer(parts['memory_max'])
            quota, period = parts['cpu_max'].split()
            cpu_limit = None if quota == 'max' else integer(quota) / integer(period)
            working_set = max(0, memory - memory_stat.get('inactive_file', 0))
            percentage, interval, reason = None, None, 'CPU needs two counter samples'
            if self.previous_cpu is not None:
                previous_uptime, previous_usage = self.previous_cpu
                interval = uptime - previous_uptime
                if interval > 0 and usage >= previous_usage:
                    percentage = 100 * (usage - previous_usage) / 1_000_000 / interval
                    reason = None
                else:
                    reason = 'Runtime CPU counter or uptime reset; starting a new interval'
            self.previous_cpu = uptime, usage
            return {**identity, 'available': True, 'cgroupPath': membership,
                    'cgroupDirectory': directory,
                    'metrics': {'cpuPercent': percentage, 'cpuIntervalSeconds': interval,
                                'cpuReason': reason, 'cpuQuotaCores': cpu_limit,
                                'memoryUsageBytes': memory, 'memoryWorkingSetBytes': working_set,
                                'memoryLimitBytes': limit,
                                'memoryPercent': 100 * working_set / limit if limit else None},
                    'counters': {'cpuStat': cpu, 'memoryStat': memory_stat,
                                 'runtimeUptimeSeconds': uptime_text},
                    'samplingNote': 'CPU includes read-only probe processes executed in the runtime; uptime has procfs clock resolution.'}
        except (KeyError, IndexError, ValueError, ZeroDivisionError, OverflowError) as error:
            self.location = None
            self.previous_cpu = None
            return {**identity, 'available': False, 'reason': str(error)[:1000]}

    def sample(self):
        begin = time.monotonic()
        result = {'serverUtc': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                  'serverMonotonicMs': (begin - self.origin) * 1000,
                  'clockDomain': 'server-probe; do not subtract client timestamps',
                  'platform': platform.system(), 'probeBackend': 'kubernetes',
                  'gpu': self.gpu(), 'container': self.container()}
        if self.vpn and self.peer:
            prefix = self.exec_prefix(self.vpn) + ['tailscale', '--socket=/tmp/tailscaled.sock']
            status, text = command(prefix + ['status', '--json']), command(prefix + ['status'])
            try:
                result['tailscale'] = tailscale_peer(json.loads(status['stdout']), text['stdout'], self.peer) if status['ok'] else {
                    'available': False, 'reason': status['error'] or status['stdout'][:500]}
            except ValueError:
                result['tailscale'] = {'available': False, 'reason': 'Invalid tailscale status JSON'}
        else:
            result['tailscale'] = {'available': False, 'reason': 'VPN peer probe not configured'}
        result['probeDurationMs'] = (time.monotonic() - begin) * 1000
        return result


def main(argv=None):
    """Print diagnostics without creating a measurement session or database row."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--namespace', default=os.environ.get('POD_NAMESPACE'))
    parser.add_argument('--pod', default=os.environ.get('POD_NAME'))
    parser.add_argument('--pod-uid', default=os.environ.get('POD_UID'))
    parser.add_argument('--runtime-container', default='runtime')
    parser.add_argument('--tailscale-container', default='tailscale')
    parser.add_argument('--tailscale-peer', default=os.environ.get('CXR_TAILSCALE_PEER'))
    parser.add_argument('--samples', type=int, default=2)
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--require-complete', action='store_true')
    args = parser.parse_args(argv)
    if not 1 <= args.samples <= 10 or not 1 <= args.interval <= 60:
        parser.error('Use 1–10 samples and 1–60 seconds between samples')
    try:
        probe = KubernetesProbe(args.namespace, args.pod, args.pod_uid, args.runtime_container,
                                args.tailscale_container, args.tailscale_peer)
    except ValueError as error:
        parser.error(str(error))
    for index in range(args.samples):
        if index:
            time.sleep(args.interval)
        sample = probe.sample()
        print(json.dumps(sample, ensure_ascii=False, allow_nan=False), flush=True)
    if args.require_complete and (not all(sample[key].get('available') for key in ['gpu', 'container', 'tailscale'])
                                  or sample['container'].get('metrics', {}).get('cpuPercent') is None):
        parser.exit(1, 'Probe incomplete; inspect the diagnostic JSON above.\n')


if __name__ == '__main__':
    main()
