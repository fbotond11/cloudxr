"""Native process attribution and the shared, same-origin measurement/export path."""
# SPDX-License-Identifier: MIT
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analysis import analyze, export_session
from collector import Server, Store
from compare import main as compare
from windows_probe import WindowsProbe, read_process

PROFILE = {'label': 'Native local', 'access': 'unknown', 'vpn': 'none', 'serverLocation': 'local-lab'}
SESSION = '12345678-1234-4234-8234-123456789012'
KEY = 'f' * 64


def counters(cpu, created=1):
    return {'pid': 77, 'executable': 'C:/lab/lovr.exe', 'creationTime100ns': created, 'cpuSeconds': cpu,
            'memoryWorkingSetBytes': 20 * 1024 ** 2, 'memoryPrivateBytes': 30 * 1024 ** 2}


class WindowsProbeTests(unittest.TestCase):
    def test_cpu_is_per_core_and_first_or_idle_sample_is_missing(self):
        probe = WindowsProbe(77)
        with patch('windows_probe.read_process', side_effect=[counters(1), counters(4), counters(100)]), \
                patch('windows_probe.time.monotonic', side_effect=[100, 102, 200]):
            first, second = probe.process(), probe.process()
            probe.reset_interval()
            after_idle = probe.process()
        self.assertIsNone(first['metrics']['cpuPercent'])
        self.assertEqual(second['metrics']['cpuPercent'], 150)
        self.assertIsNone(after_idle['metrics']['cpuPercent'])
        self.assertEqual(second['metrics']['memoryWorkingSetBytes'], 20 * 1024 ** 2)

    def test_reused_pid_is_never_attributed_to_a_new_runtime(self):
        probe = WindowsProbe(77)
        with patch('windows_probe.read_process', side_effect=[counters(1), counters(100, created=2)]):
            probe.process()
            changed = probe.process()
        self.assertFalse(changed['available'])
        self.assertIn('PID was reused', changed['reason'])

    def test_exit_or_access_failure_does_not_become_zero_cpu(self):
        probe = WindowsProbe(77)
        with patch('windows_probe.read_process', side_effect=OSError('process exited')):
            result = probe.process()
        self.assertFalse(result['available'])
        self.assertNotIn('metrics', result)

    def test_sample_uses_native_gpu_and_tailscale_without_docker(self):
        probe = WindowsProbe(77, '100.1.2.3')
        peer = {'Peer': {'p': {'TailscaleIPs': ['100.1.2.3'], 'Active': True, 'CurAddr': '1.2.3.4:5'}}}
        with patch.object(probe, 'gpu', return_value={'available': True}), \
                patch('windows_probe.read_process', return_value=counters(1)), \
                patch('windows_probe.shutil.which', return_value='C:/Tailscale/tailscale.exe'), \
                patch('host_probe.command', side_effect=[{'ok': True, 'stdout': json.dumps(peer)},
                                                         {'ok': True, 'stdout': ''}]) as command:
            result = probe.sample()
        self.assertEqual(result['probeBackend'], 'native-windows')
        self.assertNotIn('container', result)
        self.assertEqual(result['tailscale']['connectionType'], 'direct')
        self.assertTrue(all(call.args[0][0] == 'C:/Tailscale/tailscale.exe' for call in command.call_args_list))

    @unittest.skipUnless(os.name == 'nt', 'Actual Win32 process counters')
    def test_actual_win32_process_memory_times_and_identity(self):
        current = read_process(os.getpid())
        self.assertEqual(current['pid'], os.getpid())
        self.assertEqual(Path(current['executable']).resolve(), Path(sys.executable).resolve())
        self.assertGreater(current['creationTime100ns'], 0)
        self.assertGreaterEqual(current['cpuSeconds'], 0)
        self.assertGreater(current['memoryWorkingSetBytes'], 0)
        self.assertGreater(current['memoryPrivateBytes'], 0)


class NativeAnalysisTests(unittest.TestCase):
    def test_process_and_container_scopes_stay_distinct_and_legacy_cpu_still_works(self):
        sample = {'probeBackend': 'native-windows', 'process': {'available': True, 'metrics': {
            'cpuPercent': 150, 'memoryWorkingSetBytes': 20 * 1024 ** 2, 'memoryPrivateBytes': 30 * 1024 ** 2}}}
        metadata = {'sessionId': SESSION, 'serverProfile': {'id': 'windows-native'}, 'networkProfile': PROFILE}
        native, _, _ = analyze(metadata, [], [sample], 'completed', '')
        self.assertEqual(native['metrics']['serverProcessCpuPercent']['mean'], 150)
        self.assertEqual(native['metrics']['serverRuntimeCpuPercent']['mean'], 150)
        self.assertEqual(native['metrics']['serverProcessWorkingSetMiB']['mean'], 20)
        self.assertIsNone(native['metrics']['serverContainerCpuPercent']['mean'])
        self.assertEqual(native['coverage']['serverProbeBackends'], ['native-windows'])
        legacy, _, _ = analyze(metadata, [], [{'container': {'stats': {'CPUPerc': '25%'}}}], 'completed', '')
        self.assertEqual(legacy['metrics']['serverRuntimeCpuPercent']['mean'], 25)
        self.assertIsNone(legacy['metrics']['serverProcessCpuPercent']['mean'])

    def test_recursive_comparison_accepts_existing_magnum_summaries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, profile in [('native', {'id': 'windows-native', 'backend': 'native-windows'}), ('magnum', {})]:
                session = root / name / SESSION
                export_session(session, {'sessionId': SESSION, 'networkProfile': PROFILE, 'serverProfile': profile},
                               [], [], 'completed', '')
                if name == 'magnum':
                    file = session / 'summary.json'
                    old = json.loads(file.read_text())
                    old['metrics'].pop('serverRuntimeCpuPercent')
                    old['metrics']['serverContainerCpuPercent']['mean'] = 25
                    old['coverage'].pop('serverProbeBackends')
                    old['coverage']['serverContainerBackends'] = ['kubernetes']
                    file.write_text(json.dumps(old), encoding='utf-8')
            output = root / 'compare.csv'
            with contextlib.redirect_stdout(io.StringIO()):
                compare([str(root), '--recursive', '--output', str(output)])
            with output.open(encoding='utf-8-sig', newline='') as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), 2)
            legacy = next(row for row in rows if row['serverBackend'] == 'kubernetes')
            self.assertEqual(legacy['serverRuntimeCpuPercentMean'], '25')
            self.assertTrue(any(row['serverProfileId'] == 'windows-native' for row in rows))


class NativeWebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.web = self.directory / 'web'
        self.web.mkdir()
        (self.web / 'index.html').write_text('<html>Measured client</html>', encoding='utf-8')
        (self.web / 'probe.wasm').write_bytes(b'\0asm')
        (self.directory / 'private.json').write_text('not a web asset', encoding='utf-8')
        self.store = Store(self.directory / 'data', PROFILE, server_profile={'id': 'windows-native'})
        self.server = Server(('127.0.0.1', 0), self.store)
        self.server.web_root = self.web.resolve()
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()
        self.store.close()
        self.temp.cleanup()

    def post(self, path, body, key=None):
        headers = {'Content-Type': 'application/json', 'Origin': self.url}
        if key:
            headers['X-Measurement-Key'] = key
        return self.client.open(urllib.request.Request(self.url + path, json.dumps(body).encode(), headers))

    def test_client_api_and_durable_native_export_share_one_origin(self):
        with self.client.open(self.url + '/') as response:
            self.assertIn(b'Measured client', response.read())
        with self.client.open(self.url + '/probe.wasm') as response:
            self.assertEqual(response.headers['Content-Type'], 'application/wasm')
        with self.client.open(self.url + '/measurements/api/config') as response:
            self.assertEqual(json.load(response)['serverProfile']['id'], 'windows-native')
        with self.post('/measurements/api/sessions', {'sessionId': SESSION, 'writeKey': KEY,
                       'networkProfile': PROFILE, 'serverProfile': {'id': 'browser-spoof'}}):
            pass
        self.store.server_sample({'probeBackend': 'native-windows', 'process': {'available': True,
                                 'metrics': {'cpuPercent': 125}}})
        with self.post('/measurements/api/sessions/' + SESSION + '/finish', {'nextSequence': 0}, KEY):
            pass
        with self.client.open(self.url + '/measurements/api/sessions/' + SESSION + '/export.zip') as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                metadata = json.loads(archive.read('metadata.json'))
                summary = json.loads(archive.read('summary.json'))
                self.assertEqual(metadata['serverProfile']['id'], 'windows-native')
                self.assertEqual(summary['metrics']['serverProcessCpuPercent']['mean'], 125)
                self.assertIn('windows-native', archive.read('report.html').decode())

    def test_static_files_cannot_escape_the_build_directory(self):
        for path in ['/../private.json', '/%2e%2e/private.json', '/%2e%2e%5cprivate.json', '/%2f../private.json']:
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as caught:
                self.client.open(self.url + path)
            self.assertEqual(caught.exception.code, 404)

    def test_signaling_upgrade_relays_bytes_to_only_the_fixed_backend(self):
        class Backend(socketserver.BaseRequestHandler):
            def handle(self):
                request = b''
                while b'\r\n\r\n' not in request:
                    request += self.request.recv(4096)
                self.request.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n')
                data = self.request.recv(64)
                self.request.sendall(data)

        with socketserver.TCPServer(('127.0.0.1', 0), Backend) as backend:
            worker = threading.Thread(target=backend.handle_request, daemon=True)
            worker.start()
            self.server.signaling_target = backend.server_address
            with socket.create_connection(self.server.server_address, timeout=3) as client:
                host = f'127.0.0.1:{self.server.server_port}'
                client.sendall((f'GET / HTTP/1.1\r\nHost: {host}\r\nOrigin: {self.url}\r\n'
                                'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                                'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n').encode())
                response = b''
                while b'\r\n\r\n' not in response:
                    response += client.recv(4096)
                self.assertIn(b'101 Switching Protocols', response)
                payload = b'\x82\x05hello'
                client.sendall(payload)
                self.assertEqual(client.recv(64), payload)
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

    def test_cross_origin_signaling_is_rejected_before_backend_access(self):
        self.server.signaling_target = ('127.0.0.1', 1)
        request = urllib.request.Request(self.url, headers={'Upgrade': 'websocket', 'Origin': 'https://unrelated.invalid'})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.client.open(request)
        self.assertEqual(caught.exception.code, 403)


if __name__ == '__main__':
    unittest.main()
