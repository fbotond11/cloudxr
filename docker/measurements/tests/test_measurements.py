"""Measurement contracts: units, availability, recovery and HTTP boundaries."""
import json
from pathlib import Path
import ssl
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analysis import analyze, distribution, export_session
from collector import Handler, RequestError, Server, Store, open_collector, validate_records
from host_probe import tailscale_peer

ID = '12345678-1234-4234-8234-123456789012'
KEY = 'f' * 64
PROFILE = {'label': 'Wi-Fi baseline', 'access': 'wifi', 'vpn': 'none', 'serverLocation': 'local-lab', 'radio': {}}
WORKSPACE = Path(__file__).resolve().parents[3]
TEST_TEMP = (WORKSPACE / 'tmp' / 'measurement-tests').resolve()
TEST_TEMP.relative_to(WORKSPACE)
TEST_TEMP.mkdir(parents=True, exist_ok=True)


def metadata():
    return {'sessionId': ID, 'networkProfile': PROFILE, 'settings': {'warmupSeconds': 0}}


def heartbeat(t, frames):
    return {'type': 'heartbeat', 'tMs': t, 'validFramesReceived': frames,
            'renderCompleted': frames * 2, 'trackingAccepted': frames * 2,
            'lastFrameAgeMs': 0, 'visibility': 'visible'}


def rtc(t, n):
    return {'type': 'webrtc', 'tMs': t, 'stats': [
        {'id': 'video', 'type': 'inbound-rtp', 'kind': 'video', 'timestamp': t,
         'bytesReceived': n * 125000, 'packetsReceived': n * 1000, 'packetsLost': n * 2,
         'jitter': .003, 'framesDecoded': n * 60, 'framesReceived': n * 61,
         'framesDropped': n, 'totalDecodeTime': n * .3,
         'jitterBufferDelay': n * .6, 'jitterBufferEmittedCount': n * 60, 'qpSum': n * 1200},
        {'id': 'transport', 'type': 'transport', 'timestamp': t, 'selectedCandidatePairId': 'pair'},
        {'id': 'pair', 'type': 'candidate-pair', 'timestamp': t, 'currentRoundTripTime': .02},
    ]}


class AnalysisTests(unittest.TestCase):
    def test_raw_pose_percentiles_and_observed_fps(self):
        records = [{'type': 'event', 'tMs': 0, 'name': 'stream_started'}, heartbeat(0, 0),
                   heartbeat(1000, 60), heartbeat(2000, 120),
                   *[{'type': 'sdk', 'tMs': i * 100 + 10,
                      'metrics': {'render.pose_to_render_time': value, 'streaming.frame_count': i + 1}}
                     for i, value in enumerate([10, 10, 10, 100])]]
        summary, _, _ = analyze(metadata(), records, [], 'completed', '')
        self.assertEqual(summary['metrics']['receivedFps'], 60)
        self.assertEqual(summary['metrics']['poseToRenderMs']['p95'], 100)
        self.assertEqual(summary['metrics']['poseToRenderMs']['samples'], 4)
        self.assertFalse(summary['coverage']['opticalMotionToPhotonMeasured'])
        self.assertNotIn('No stream-start event observed', summary['issues'])

    def test_rtp_units_and_interval_averages(self):
        summary, _, network = analyze(metadata(), [rtc(0, 0), rtc(1000, 1), rtc(2000, 2)], [], 'completed', '')
        metrics = summary['metrics']
        self.assertEqual(metrics['rttMs']['mean'], 20)
        self.assertEqual(metrics['rtpJitterMs']['mean'], 3)
        self.assertEqual(metrics['videoPayloadMbps']['mean'], 1)
        self.assertAlmostEqual(metrics['decodeMs']['mean'], 5)
        self.assertAlmostEqual(metrics['jitterBufferMs']['mean'], 10)
        self.assertEqual(metrics['qp']['mean'], 20)
        self.assertAlmostEqual(metrics['packetLossPercent'], 400 / 2004)
        self.assertIsNone(network[0]['videoPayloadMbps'])

    def test_absence_is_not_zero_loss(self):
        result, _, _ = analyze(metadata(), [], [], 'failed', 'no connection')
        self.assertIsNone(result['metrics']['packetLossPercent'])
        self.assertIsNone(result['metrics']['receivedFps'])
        self.assertEqual(result['metrics']['rttMs']['samples'], 0)

    def test_frozen_tail_is_included_in_fps_window(self):
        records = [heartbeat(0, 0), heartbeat(1000, 60), heartbeat(2000, 60)]
        records[-1]['lastFrameAgeMs'] = 1000
        result, _, _ = analyze(metadata(), records, [], 'completed', '')
        self.assertEqual(result['metrics']['receivedFps'], 30)
        self.assertEqual(result['metrics']['maxObservedFrameAgeMs'], 1000)

    def test_counter_reset_is_not_reported_as_valid_fps(self):
        result, _, _ = analyze(metadata(), [heartbeat(0, 100), heartbeat(1000, 5)], [], 'completed', '')
        self.assertIsNone(result['metrics']['receivedFps'])
        self.assertIn('Counter decreased: validFramesReceived', result['issues'])

    def test_leading_absent_sdk_counter_does_not_hide_later_valid_fps(self):
        records = [heartbeat(0, 0), heartbeat(1000, 60), heartbeat(2000, 120)]
        records[0]['validFramesReceived'] = None
        result, _, _ = analyze(metadata(), records, [], 'completed', '')
        self.assertEqual(result['metrics']['receivedFps'], 60)
        self.assertEqual(result['stream']['observedWindowSeconds'], 1)

    def test_middle_reset_cannot_be_hidden_by_higher_final_count(self):
        records = [heartbeat(0, 100), heartbeat(1000, 5), heartbeat(2000, 200)]
        result, _, _ = analyze(metadata(), records, [], 'completed', '')
        self.assertIsNone(result['metrics']['receivedFps'])

    def test_loss_corrections_do_not_become_fake_zero_loss(self):
        a, b = rtc(0, 1), rtc(1000, 2)
        b['stats'][0]['packetsLost'] = 1
        result, _, _ = analyze(metadata(), [a, b], [], 'completed', '')
        self.assertIsNone(result['metrics']['packetLossPercent'])

    def test_replacement_track_does_not_create_cross_track_delta(self):
        a, b = rtc(0, 1), rtc(1000, 2)
        b['stats'][0]['id'] = 'replacement-video'
        result, _, _ = analyze(metadata(), [a, b], [], 'completed', '')
        self.assertEqual(result['metrics']['videoPayloadMbps']['samples'], 0)

    def test_warmup_filters_samples(self):
        meta = metadata(); meta['settings']['warmupSeconds'] = 1
        result, _, _ = analyze(meta, [heartbeat(0, 0), heartbeat(1000, 10), heartbeat(2000, 70)], [], 'completed', '')
        self.assertEqual(result['metrics']['receivedFps'], 60)

    def test_nearest_rank_and_missing_values(self):
        self.assertEqual(distribution([1, 2, 100, None, float('nan')])['p95'], 100)
        self.assertIsNone(distribution([])['mean'])

    def test_exports_escape_user_metadata(self):
        with tempfile.TemporaryDirectory(dir=TEST_TEMP) as directory:
            meta = metadata(); meta['networkProfile'] = {**PROFILE, 'notes': '<script>alert(1)</script>'}
            export_session(directory, meta, [], [], 'failed', '')
            text = (Path(directory) / 'report.html').read_text(encoding='utf-8')
            self.assertNotIn('<script>alert(1)</script>', text)
            self.assertIn('&lt;script&gt;', text)
            self.assertTrue((Path(directory) / 'network.csv').is_file())


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEST_TEMP)
        self.store = Store(self.temp.name, PROFILE)
        self.body = {'sessionId': ID, 'writeKey': KEY, 'networkProfile': PROFILE}
        self.store.create(self.body)

    def tearDown(self):
        self.store.close(); self.temp.cleanup()

    def test_lost_response_retry_is_idempotent(self):
        body = {'sequence': 0, 'records': [heartbeat(1000, 60)]}
        self.store.batch(ID, KEY, body)
        result = self.store.batch(ID, KEY, body)
        self.assertTrue(result['duplicate'])
        self.assertEqual(self.store.list_sessions()[0]['next_sequence'], 1)

    def test_duplicate_sequence_cannot_replace_data(self):
        self.store.batch(ID, KEY, {'sequence': 0, 'records': [heartbeat(1000, 60)]})
        with self.assertRaises(RequestError):
            self.store.batch(ID, KEY, {'sequence': 0, 'records': [heartbeat(1000, 50)]})

    def test_out_of_order_and_wrong_key_rejected(self):
        for key, sequence in [(KEY, 1), ('wrong', 0)]:
            with self.assertRaises(RequestError):
                self.store.batch(ID, key, {'sequence': sequence, 'records': []})

    def test_finish_requires_all_sequences_and_exports_no_secret(self):
        with self.assertRaises(RequestError):
            self.store.finish(ID, KEY, {'nextSequence': 1})
        self.store.finish(ID, KEY, {'nextSequence': 0})
        files = Path(self.temp.name) / ID
        self.assertTrue((files / 'report.html').is_file())
        self.assertNotIn(KEY, (files / 'metadata.json').read_text(encoding='utf-8'))

    def test_restart_retains_batches_and_marks_interruption(self):
        self.store.batch(ID, KEY, {'sequence': 0, 'records': [heartbeat(1000, 60)]})
        self.store.close()
        self.store = Store(self.temp.name, PROFILE)
        self.assertEqual(self.store.list_sessions()[0]['reason'], 'collector_restarted')
        raw = (Path(self.temp.name) / ID / 'client-metrics.jsonl').read_text(encoding='utf-8')
        self.assertIn('validFramesReceived', raw)

    def test_expired_run_accepts_late_outbox_and_finalization(self):
        self.store.expire(0)
        self.store.batch(ID, KEY, {'sequence': 0, 'records': [heartbeat(1000, 60)]})
        self.store.finish(ID, KEY, {'nextSequence': 1, 'status': 'completed'})
        self.assertEqual(self.store.list_sessions()[0]['status'], 'completed')

    def test_validate_nonfinite_and_malformed_records(self):
        for record in [{'type': 'sdk', 'tMs': -1, 'metrics': {}},
                       {'type': 'sdk', 'tMs': 0, 'metrics': {'bad': float('nan')}},
                       {'type': 'webrtc', 'tMs': 0, 'stats': [{}]}]:
            with self.assertRaises(RequestError): validate_records([record])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEST_TEMP); self.store = Store(self.temp.name, PROFILE)
        self.server = Server(('127.0.0.1', 0), self.store)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True); self.worker.start()
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.worker.join()
        self.store.close(); self.temp.cleanup()

    def post(self, path, body, **headers):
        request = urllib.request.Request(self.url + path, json.dumps(body).encode(), method='POST',
                                         headers={'Content-Type': 'application/json', **headers})
        return self.client.open(request)

    def test_actual_http_roundtrip_and_zip(self):
        with self.post('/measurements/api/sessions', {'sessionId': ID, 'writeKey': KEY, 'networkProfile': PROFILE}) as response:
            self.assertEqual(response.status, 200)
        with self.post('/measurements/api/sessions/' + ID + '/finish', {'nextSequence': 0}, **{'X-Measurement-Key': KEY}): pass
        with self.client.open(self.url + '/measurements/api/sessions/' + ID + '/export.zip') as response:
            self.assertTrue(response.read().startswith(b'PK'))

    def test_duplicate_start_cannot_interrupt_the_live_collectors_session(self):
        self.store.create({'sessionId': ID, 'writeKey': KEY, 'networkProfile': PROFILE})
        with self.assertRaises(OSError):
            open_collector(self.server.server_address, self.temp.name, PROFILE)
        self.assertEqual(self.store.list_sessions()[0]['status'], 'active')
        self.assertIsNone(self.store.list_sessions()[0]['reason'])
        self.assertFalse((Path(self.temp.name) / ID / 'summary.json').exists())

    def test_cross_origin_json_write_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post('/measurements/api/sessions', {}, Origin='http://unrelated.invalid')
        self.assertEqual(caught.exception.code, 403)

    def test_linux_web_shows_the_serving_mode_without_editing_the_build(self):
        root = Path(self.temp.name) / 'web'
        root.mkdir()
        index = root / 'index.html'
        original = '<html><head><title>Example</title></head><body><h1>Example</h1></body></html>'
        index.write_text(original, encoding='utf-8')
        self.server.web_root = root
        for mode, label in [('linux-docker', 'Docker'), ('linux-native', 'Natív Linux')]:
            with self.subTest(mode=mode):
                self.store.server_profile = {'id': mode, 'hostname': 'lab & host'}
                with self.client.open(self.url + '/') as response:
                    html = response.read().decode('utf-8')
                    self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                self.assertIn(f'<title>CloudXR · {label}</title>', html)
                self.assertIn(f'data-mode="{mode}"', html)
                self.assertIn(f'{label} · lab &amp; host', html)
        self.assertEqual(index.read_text(encoding='utf-8'), original)

    def test_path_traversal_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.client.open(self.url + '/measurements/api/sessions/../../files/metadata.json')


class TlsTests(unittest.TestCase):
    def test_listener_defers_tls_handshake(self):
        context = Mock(spec=ssl.SSLContext)
        with patch('collector.Server') as server_type, patch('collector.Store'):
            listener = server_type.return_value.socket
            server = open_collector(('127.0.0.1', 0), TEST_TEMP, PROFILE, tls=context)
        context.wrap_socket.assert_called_once_with(listener, server_side=True, do_handshake_on_connect=False)
        self.assertIs(server.socket, context.wrap_socket.return_value)

    def test_request_thread_bounds_handshake_and_handles_disconnect(self):
        address = ('127.0.0.1', 12345)
        for error in (None, TimeoutError('TLS timed out'), ssl.SSLError('Client disconnected')):
            with self.subTest(error=error), Server(('127.0.0.1', 0), None) as server, \
                    patch('collector.ThreadingHTTPServer.finish_request') as dispatch:
                connection = Mock(spec=ssl.SSLSocket)
                connection.do_handshake.side_effect = error
                server.finish_request(connection, address)
                self.assertEqual(connection.mock_calls, [call.settimeout(Handler.timeout), call.do_handshake()])
                if error is None:
                    dispatch.assert_called_once_with(connection, address)
                else:
                    dispatch.assert_not_called()


class VpnTests(unittest.TestCase):
    def test_configured_derp_is_not_a_relay_measurement(self):
        status = {'Peer': {'a': {'TailscaleIPs': ['100.1.2.3'], 'Active': True, 'CurAddr': '1.2.3.4:1234', 'Relay': 'fra'}}}
        self.assertEqual(tailscale_peer(status, '', '100.1.2.3')['connectionType'], 'direct')
        status['Peer']['a']['CurAddr'] = ''; status['Peer']['a']['Active'] = False
        self.assertEqual(tailscale_peer(status, '', '100.1.2.3')['connectionType'], 'unknown')

    def test_peer_relay_and_derp_text_are_distinct(self):
        status = {'Peer': {'a': {'TailscaleIPs': ['100.1.2.3']}}}
        self.assertEqual(tailscale_peer(status, '100.1.2.3 node active; peer-relay 100.2.3.4', '100.1.2.3')['connectionType'], 'peer-relay')
        self.assertEqual(tailscale_peer(status, '100.1.2.3 node active; relay "fra"', '100.1.2.3')['connectionType'], 'derp')


if __name__ == '__main__':
    unittest.main()
