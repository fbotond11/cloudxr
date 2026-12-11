"""Runtime attribution, CPU units and fail-closed cgroup collection contracts."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analysis import analyze
from kubernetes_probe import KubernetesProbe, resolve_cgroup
from host_probe import tailscale_peer, wait_tailscale_ready


MOUNT = '3514 3505 0:30 / /sys/fs/cgroup ro,nosuid,nodev,noexec - cgroup2 cgroup rw,nsdelegate'
LAYOUT = '@CXR:cgroup\n0::/\n@CXR:mountinfo\n' + MOUNT


def ok(stdout):
    return {'ok': True, 'stdout': stdout, 'error': None}


def counters(uptime, usage, pid=77, members='1 77', memory=1000, inactive=200):
    return (f'@CXR:pid\n{pid}\n@CXR:processes\n{members}\n'
            f'@CXR:uptime\n{uptime} 0.00\n@CXR:cpu\nusage_usec {usage}\n'
            f'@CXR:memory\n{memory}\n@CXR:memory_stat\ninactive_file {inactive}\n'
            '@CXR:memory_max\n2000\n@CXR:cpu_max\n200000 100000\n')


class KubernetesProbeTests(unittest.TestCase):
    def probe(self):
        return KubernetesProbe('cloudxr', 'cloudxr-example', 'uid-123', vpn_peer='100.123.84.110')

    def test_null_or_partial_peer_status_is_unavailable_not_an_exception(self):
        for status in [None, {'Peer': None}, {'BackendState': 'Starting', 'Peer': None},
                       {'BackendState': 'Running', 'Peer': None}, {'Peer': []},
                       {'Peer': {'one': None, 'two': {'TailscaleIPs': None}}}]:
            with self.subTest(status=status):
                result = tailscale_peer(status, '', '100.123.84.110')
                self.assertFalse(result['available'])
                self.assertTrue(result['reason'])

    def test_starting_vpn_does_not_discard_gpu_and_cpu_observations(self):
        probe = self.probe()
        with patch.object(probe, 'gpu', return_value={'available': True}), \
                patch.object(probe, 'container', return_value={'available': True}), \
                patch('kubernetes_probe.command', side_effect=[
                    ok(json.dumps({'BackendState': 'Starting', 'Peer': None})), ok('Starting')]):
            sample = probe.sample()
        self.assertTrue(sample['gpu']['available'])
        self.assertTrue(sample['container']['available'])
        self.assertFalse(sample['tailscale']['available'])
        self.assertEqual(sample['tailscale']['backendState'], 'Starting')

    def test_wait_handles_real_subprocess_startup_null_then_running(self):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / 'status.py'
            program.write_text('''import json\nfrom pathlib import Path\np=Path(__file__).with_suffix('.count')\nn=int(p.read_text()) if p.exists() else 0\np.write_text(str(n+1))\nprint(json.dumps({'BackendState':'Starting','Peer':None} if n==0 else {'BackendState':'Running','TailscaleIPs':['100.105.230.51'],'Peer':None} if n==1 else {'BackendState':'Running','TailscaleIPs':['100.105.230.51'],'Peer':{'windows':{'TailscaleIPs':['100.123.84.110'],'Online':True}}}))\n''')
            progress = []
            result = wait_tailscale_ready([sys.executable, '-B', str(program)], '100.123.84.110',
                                          timeout=5, interval=.01, on_status=progress.append)
        self.assertTrue(result['available'])
        self.assertEqual(result['selfIps'], ['100.105.230.51'])
        self.assertEqual([item['available'] for item in progress], [False, False, True])

    def test_actual_magnum_private_namespace_layout(self):
        self.assertEqual(resolve_cgroup('0::/\n', MOUNT), ('/sys/fs/cgroup', '/'))

    def test_host_namespace_resolves_child_not_node_totals(self):
        self.assertEqual(resolve_cgroup('0::/kubepods/pod-a/container-b', MOUNT),
                         ('/sys/fs/cgroup/kubepods/pod-a/container-b', '/kubepods/pod-a/container-b'))
        rooted = MOUNT.replace('0:30 / /sys', '0:30 /kubepods/pod-a /sys')
        self.assertEqual(resolve_cgroup('0::/kubepods/pod-a/container-b', rooted)[0],
                         '/sys/fs/cgroup/container-b')
        with self.assertRaises(ValueError):
            resolve_cgroup('0::/different-parent/container-b', rooted)

    def test_cpu_interval_is_per_core_and_first_sample_is_missing(self):
        probe = self.probe()
        with patch('kubernetes_probe.command', side_effect=[ok(LAYOUT), ok(counters('100.00', 1_000_000)),
                                                           ok(counters('102.00', 4_000_000))]) as run:
            first, second = probe.container(), probe.container()
        self.assertIsNone(first['metrics']['cpuPercent'])
        self.assertEqual(second['metrics']['cpuPercent'], 150)
        self.assertEqual(second['metrics']['memoryWorkingSetBytes'], 800)
        self.assertEqual(second['metrics']['memoryPercent'], 40)
        self.assertEqual(second['metrics']['cpuQuotaCores'], 2)
        self.assertEqual(second['podUid'], 'uid-123')
        for invocation in run.call_args_list:
            self.assertEqual(invocation.args[0][0], 'kubectl')
            self.assertIn('cloudxr-example', invocation.args[0])
            self.assertIn('runtime', invocation.args[0])

    def test_ancestor_or_foreign_cgroup_is_rejected(self):
        probe = self.probe()
        with patch('kubernetes_probe.command', side_effect=[ok(LAYOUT), ok(counters('100', 3, members='1 2 3'))]):
            result = probe.container()
        self.assertFalse(result['available'])
        self.assertIn('refusing ancestor totals', result['reason'])
        self.assertIsNone(probe.location)

    def test_counter_reset_is_not_a_negative_or_large_cpu_sample(self):
        probe = self.probe()
        with patch('kubernetes_probe.command', side_effect=[ok(LAYOUT), ok(counters('100', 1_000_000)),
                                                           ok(counters('102', 10)), ok(counters('104', 1_000_010))]):
            probe.container()
            reset, recovered = probe.container(), probe.container()
        self.assertIsNone(reset['metrics']['cpuPercent'])
        self.assertEqual(recovered['metrics']['cpuPercent'], 50)

    def test_new_session_does_not_average_cpu_over_an_idle_gap(self):
        probe = self.probe()
        with patch('kubernetes_probe.command', side_effect=[ok(LAYOUT), ok(counters('100', 1_000_000)),
                                                           ok(counters('102', 3_000_000)), ok(counters('900', 4_000_000))]):
            probe.container()
            self.assertEqual(probe.container()['metrics']['cpuPercent'], 100)
            probe.reset_interval()
            self.assertIsNone(probe.container()['metrics']['cpuPercent'])

    def test_forbidden_exec_reports_unavailable_without_docker_fallback(self):
        with patch('kubernetes_probe.command', return_value={'ok': False, 'stdout': '', 'error': 'Forbidden'}) as run:
            result = self.probe().container()
        self.assertFalse(result['available'])
        self.assertEqual(result['reason'], 'Forbidden')
        self.assertEqual(run.call_count, 1)

    def test_gpu_exec_targets_runtime_not_collector(self):
        prefix = self.probe().gpu_command()
        self.assertEqual(prefix[-4:], ['--container', 'runtime', '--', 'nvidia-smi'])
        self.assertNotIn('docker', prefix)

    def test_analysis_supports_both_backends_and_missing_first_cpu_sample(self):
        metadata = {'sessionId': 'sample', 'settings': {'warmupSeconds': 0}}
        samples = [{'container': {'available': True, 'stats': {'CPUPerc': '25.0%'}}},
                   {'container': {'available': True, 'backend': 'kubernetes', 'metrics': {'cpuPercent': None}}},
                   {'container': {'available': True, 'backend': 'kubernetes', 'metrics': {'cpuPercent': 150}}}]
        summary, _, _ = analyze(metadata, [], samples, 'completed', 'test')
        self.assertEqual(summary['metrics']['serverContainerCpuPercent']['samples'], 2)
        self.assertEqual(summary['metrics']['serverContainerCpuPercent']['mean'], 87.5)
        self.assertEqual(summary['coverage']['serverContainerBackends'], ['docker', 'kubernetes'])
        json.dumps(summary, allow_nan=False)

if __name__ == '__main__':
    unittest.main()
