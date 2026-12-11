# SPDX-License-Identifier: MIT
"""Offline verification of result classification and WebDriver transport."""
import copy
import itertools
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import run as probe


def sample(seconds, frames, tracking, renders, ready=True):
    return {'elapsedSeconds': seconds, 'snapshot': {
        'validFramesReceived': frames, 'trackingAccepted': tracking,
        'renderCompleted': renders, 'streamReady': ready,
        'xrPresenting': True, 'xrFrameAvailable': True, 'poseToRenderMs': 20 + seconds
    }, 'motion': {'steps': seconds * 10, 'maxDisplacementM': 0.02, 'errors': []}}


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.graphics = {'webgl2': True, 'renderer': 'ANGLE (NVIDIA Corporation, GTX 1660 Ti, Vulkan)'}
        self.samples = [sample(10, 100, 100, 100), sample(12, 180, 200, 200),
                        sample(14, 260, 300, 300)]

    def assess(self, samples=None, graphics=None):
        return probe.assess(samples or self.samples, graphics or self.graphics, 72, 6, 10)

    def test_received_rate_uses_counter_delta_and_actual_elapsed_time(self):
        result = self.assess()
        self.assertTrue(result['passed'])
        self.assertEqual(result['validFrameDelta'], 160)
        self.assertEqual(result['receivedFramesPerSecond'], 40)
        self.assertEqual(result['acceptedTrackingCallsPerSecond'], 50)
        self.assertFalse(result['performance']['remoteNetworkTested'])
        self.assertFalse(result['performance']['visualCorrectnessTested'])

    def test_missing_metrics_never_pass(self):
        for s in self.samples:
            s['snapshot']['validFramesReceived'] = None
        self.assertFalse(self.assess()['passed'])

    def test_zero_new_frames_never_pass(self):
        for s in self.samples:
            s['snapshot']['validFramesReceived'] = 100
        self.assertFalse(self.assess()['passed'])

    def test_reset_counter_is_detected(self):
        self.samples[1]['snapshot']['validFramesReceived'] = 5
        self.assertIn('SDK frame counter reset during measurement', self.assess()['reasons'])

    def test_intermediate_disconnect_is_not_hidden_by_recovery(self):
        self.samples[1]['snapshot']['streamReady'] = False
        self.assertFalse(self.assess()['passed'])

    def test_missing_render_or_tracking_progress_is_detected(self):
        for key in ['trackingAccepted', 'renderCompleted']:
            samples = copy.deepcopy(self.samples)
            for s in samples:
                s['snapshot'][key] = 100
            self.assertIn(key + ' did not advance', self.assess(samples)['reasons'])

    def test_motion_must_advance_during_measurement(self):
        for s in self.samples:
            s['motion']['steps'] = 20
        self.assertFalse(self.assess()['passed'])

    def test_software_renderer_is_not_a_gpu_performance_pass(self):
        result = self.assess(graphics={'webgl2': True, 'renderer': 'ANGLE (SwiftShader Device)'})
        self.assertTrue(result['passed'])
        self.assertFalse(result['performance']['clientNvidiaWebGLVerified'])
        self.assertEqual(result['performance']['classification'], 'software_client_functional_only')

    def test_observed_frame_stall_is_detected(self):
        samples = [sample(10, 100, 100, 100), sample(14, 100, 200, 200),
                   sample(18, 100, 300, 300), sample(20, 300, 400, 400)]
        self.assertFalse(self.assess(samples)['passed'])

    def test_slow_poll_does_not_invent_a_frame_stall_if_frames_advanced(self):
        samples = [sample(10, 100, 100, 100), sample(20, 300, 400, 400)]
        self.assertTrue(self.assess(samples)['passed'])

    def test_invalid_resolutions_and_bitrates_are_rejected(self):
        for arguments in [['--width', '513'], ['--height', '513'], ['--bitrate-mbps', '0'],
                          ['--bitrate-mbps', '101'], ['--runtime', 'bad;name']]:
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit), patch('sys.stderr'):
                probe.parse_args(arguments)


class TransportTests(unittest.TestCase):
    def test_complete_lifecycle_saves_samples_and_cleans_only_its_own_container(self):
        calls = []

        class FakeDriver:
            def __init__(self, endpoint):
                self.endpoint, self.session, self.counter = endpoint, None, 0
                self.configuration = None

            def request(self, method, path, data=None, timeout=45):
                if path == '/status':
                    return {'ready': True}
                if path == '/session':
                    options = data['capabilities']['alwaysMatch']['goog:chromeOptions']['args']
                    self_outer.assertIn('--headless=new', options)
                    return {'sessionId': 'fixture-session', 'capabilities': {'browserVersion': 'fixture'}}
                raise AssertionError(path)

            def call(self, method, path, data=None):
                if path == '/element':
                    return {probe.ELEMENT: 'fixture-button'}
                if path == '/log':
                    return [{'level': 'INFO', 'message': 'fixture console'}]

            def navigate(self, url):
                calls.append(('navigate', url))

            def execute(self, script, operation, configuration):
                if operation == 'graphics':
                    return {'webgl2': True, 'renderer': 'ANGLE (NVIDIA Corporation, fixture GPU)'}
                if operation == 'ready':
                    return {'ready': True}
                if operation == 'configure':
                    self.configuration = configuration
                    return {'configured': True}
                if operation in ('motion', 'stop'):
                    return True
                if operation == 'sample':
                    self.counter += 1
                    result = sample(self.counter * 2, self.counter * 50, self.counter * 75, self.counter * 75)
                    result['snapshot']['configuration'] = {
                        'codec': 'h264', 'perEyeWidth': 512, 'perEyeHeight': 512,
                        'targetFPS': 72, 'bitrateKbps': 10000}
                    return result
                raise AssertionError(operation)

            def close(self):
                self.session = None

        def checked(arguments, timeout=30):
            calls.append(arguments)
            if arguments[1] == 'info':
                return '["name=rootless"]'
            if arguments[1] == 'inspect' and arguments[-1] == 'cloudxr-linux-test':
                return '{"id":"fixture-runtime","running":true,"autoRemove":false}'
            if arguments[1] == 'run':
                return 'fixture-new-browser'
            return 'fixture-image'

        def command(arguments, timeout=30):
            calls.append(arguments)
            text = 'false' if arguments[1] == 'inspect' else 'fixture log'
            return probe.subprocess.CompletedProcess(arguments, 0, text, '')

        self_outer = self
        temp_root = Path(__file__).resolve().parents[3] / 'build' / 'headless-unit-tests'
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root) as temp:
            self.assertTrue(Path(temp).resolve().is_relative_to(temp_root.resolve()))
            args = probe.parse_args(['--output', temp, '--restart-server', '--duration', '15', '--warmup', '0'])
            with patch.object(probe.sys, 'platform', 'linux'), patch.object(probe, 'Driver', FakeDriver), \
                 patch.object(probe, 'checked', side_effect=checked), patch.object(probe, 'command', side_effect=command), \
                 patch.object(probe.socket, 'create_connection'), patch.object(probe.time, 'sleep'), \
                 patch.object(probe.time, 'monotonic', side_effect=itertools.count(0, 1)):
                code, output = probe.run(args)
            report = json.loads((output / 'summary.json').read_text(encoding='utf-8'))
            self.assertEqual(code, 0)
            self.assertEqual(report['status'], 'FUNCTIONAL_PASS')
            self.assertGreater(report['assessment']['validFrameDelta'], 10)
            self.assertTrue((output / 'samples.ndjson').exists())
            self.assertTrue((output / 'server.log').exists())
            self.assertIn(['docker', 'restart', 'cloudxr-linux-test'], calls)
            removals = [call for call in calls if isinstance(call, list) and call[:2] == ['docker', 'rm']]
            self.assertEqual(removals, [['docker', 'rm', '-f', 'fixture-new-browser']])

    def test_webdriver_request_format_and_error_handling(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path, body))
                self.send_response(500 if self.path.endswith('/error') else 200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                if self.path.endswith('/error'):
                    value = {'error': 'javascript error', 'message': 'example'}
                elif body.get('args') and isinstance(body['args'][0], dict):
                    value = body['args'][0]
                else:
                    value = 42
                self.wfile.write(json.dumps({'value': value}).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            driver = probe.Driver('http://127.0.0.1:' + str(server.server_port))
            driver.session = 'sample-session'
            self.assertEqual(driver.execute('return arguments[0];', 'value'), 42)
            self.assertEqual(requests[0], ('/session/sample-session/execute/sync',
                                         {'script': 'return arguments[0];', 'args': ['value']}))
            for payload in [
                {'ready': True, 'button': 'CONNECT',
                 'error': 'CloudXR.js SDK is supported. Using IWER.'},
                {'error': 'CloudXR.js SDK is supported.',
                 'snapshot': {'state': 'no-session', 'streamReady': False}},
                {'error': 'javascript error', 'message': 'Application data, not a protocol error'},
            ]:
                with self.subTest(payload=payload):
                    self.assertEqual(driver.execute('return arguments[0];', payload), payload)
            with self.assertRaises(probe.ProbeError):
                driver.call('POST', '/error', {})
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_docker_failure_still_creates_an_inconclusive_report(self):
        temp_root = Path(__file__).resolve().parents[3] / 'build' / 'headless-unit-tests'
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root) as temp:
            # Verify the cleanup target before TemporaryDirectory removes its tree.
            self.assertTrue(Path(temp).resolve().is_relative_to(temp_root.resolve()))
            args = probe.parse_args(['--output', temp])
            with patch.object(probe.sys, 'platform', 'linux'), \
                 patch.object(probe, 'checked', side_effect=probe.ProbeError('Docker not reachable')), \
                 patch.object(probe, 'command', return_value=probe.subprocess.CompletedProcess([], 1, '', 'offline')):
                code, output = probe.run(args)
            report = json.loads((Path(output) / 'summary.json').read_text(encoding='utf-8'))
            self.assertEqual(code, 2)
            self.assertEqual(report['status'], 'INCONCLUSIVE')
            self.assertEqual(report['lastStage'], 'preflight')
            self.assertIn('Docker not reachable', report['error'])


if __name__ == '__main__':
    unittest.main()
