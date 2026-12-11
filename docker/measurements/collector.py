#!/usr/bin/env python3
"""Durable, same-origin CloudXR measurement collector. Python standard library only."""
# SPDX-License-Identifier: MIT
import argparse
import errno
from datetime import datetime, timezone
import hashlib
from html import escape
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import platform
import re
import signal
import socket
import sqlite3
import ssl
import threading
import time
from urllib.parse import unquote, urlsplit
import zipfile
import tempfile

from analysis import SCHEMA_VERSION, export_session, numeric

LOGGER = logging.getLogger('cloudxr.measurements')
SESSION_ID = re.compile(r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')
EXPORT_FILES = {'metadata.json', 'summary.json', 'client-metrics.jsonl', 'server-metrics.jsonl',
                'events.jsonl', 'observations.jsonl', 'frames.csv', 'network.csv', 'report.html'}
MAX_BODY = 2 * 1024 * 1024
LINUX_DEPLOYMENT_LABELS = {'linux-native': 'Natív Linux', 'linux-docker': 'Docker'}


def utc_now():
    """Return an unambiguous UTC timestamp for file correlation, not latency math."""
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class RequestError(Exception):
    """Represent an actionable HTTP validation or lifecycle error."""
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(condition, message, status=400):
    """Reject invalid input before it reaches persistent storage."""
    if not condition:
        raise RequestError(status, message)


def validate_profile(profile):
    """Keep network declarations portable and independent of IP address or VPN use."""
    require(isinstance(profile, dict), 'networkProfile must be an object')
    require(profile.get('access') in ['unknown', 'ethernet', 'wifi', 'private-5g', 'public-5g', 'other'],
            'Invalid network access type')
    require(profile.get('vpn') in ['none', 'tailscale', 'other', 'unknown'], 'Invalid VPN type')
    require(profile.get('serverLocation') in ['local-lab', 'remote', 'unknown'], 'Invalid server location')
    require(len(json.dumps(profile, ensure_ascii=False)) <= 16000, 'Network profile too large')
    return profile


def validate_device(profile):
    """Keep client-device identity separate from the network under test."""
    require(isinstance(profile, dict), 'deviceProfile must be an object')
    require(profile.get('kind', 'unknown') in ['unknown', 'desktop-emulated', 'headset', 'phone', 'other'],
            'Invalid client device kind')
    require(len(json.dumps(profile, ensure_ascii=False)) <= 16000, 'Device profile too large')
    return profile


def validate_records(records):
    """Check timestamp and payload shape without inventing absent SDK metric fields."""
    require(isinstance(records, list) and len(records) <= 4000, 'Expected at most 4000 records per batch')
    for record in records:
        require(isinstance(record, dict), 'Each record must be an object')
        require(record.get('type') in ['sdk', 'webrtc', 'heartbeat', 'event', 'observation'], 'Invalid record type')
        require(numeric(record.get('tMs')) and record['tMs'] >= 0, 'tMs must be finite and non-negative')
        require(len(json.dumps(record, ensure_ascii=False)) <= 128000, 'Record too large')
        if record['type'] == 'sdk':
            require(isinstance(record.get('metrics'), dict), 'SDK metrics must be an object')
            require(len(record['metrics']) <= 128 and all(numeric(value) for value in record['metrics'].values()),
                    'SDK metrics must contain finite numbers')
        if record['type'] == 'webrtc':
            require(isinstance(record.get('stats'), list) and len(record['stats']) <= 256, 'Invalid WebRTC stats')
            for stat in record['stats']:
                require(isinstance(stat, dict) and isinstance(stat.get('id'), str), 'Missing WebRTC stats ID')
                require(numeric(stat.get('timestamp')), 'Missing WebRTC stats timestamp')
                require(all(value is None or isinstance(value, (str, bool)) or numeric(value)
                            for value in stat.values()), 'WebRTC stats must contain finite scalar values')
        if record['type'] == 'event':
            require(isinstance(record.get('name'), str) and len(record['name']) <= 128, 'Invalid event name')


class Store:
    """Use SQLite transactions for crash-safe ordered batches and derived exports."""
    def __init__(self, output, profile, warmup_seconds=5, device_profile=None, server_profile=None):
        self.server_profile = {} if server_profile is None else server_profile
        require(isinstance(self.server_profile, dict), 'serverProfile must be an object')
        require(len(json.dumps(self.server_profile, allow_nan=False)) <= 32000, 'Server profile too large')
        self.output = Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.profile = validate_profile(profile)
        self.device_profile = validate_device(device_profile or {'kind': 'unknown', 'model': ''})
        self.warmup_seconds = warmup_seconds
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.output / 'measurements.sqlite3', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, key_hash TEXT NOT NULL, metadata TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', reason TEXT, next_sequence INTEGER NOT NULL DEFAULT 0,
                created_utc TEXT NOT NULL, last_seen REAL NOT NULL, last_received_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS batches (
                session_id TEXT NOT NULL, sequence INTEGER NOT NULL, records TEXT NOT NULL,
                received_utc TEXT NOT NULL, PRIMARY KEY(session_id, sequence)
            );
            CREATE TABLE IF NOT EXISTS server_samples (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, sample TEXT NOT NULL
            );
        ''')
        self.db.commit()
        # A new collector process cannot prove that an old browser stream is still live.
        with self.lock:
            previous = self.db.execute("SELECT id FROM sessions WHERE status='active'").fetchall()
            with self.db:
                for row in previous:
                    self._interrupt(row['id'], 'collector_restarted')
            for row in previous:
                self.export(row['id'])

    def _get(self, session_id):
        """Find a session after validating its safe directory name."""
        require(bool(SESSION_ID.fullmatch(session_id)), 'Invalid session ID')
        row = self.db.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        require(row is not None, 'Unknown session', 404)
        return row

    def _authorize(self, row, key):
        """Validate a per-session write capability without exporting its secret."""
        digest = hashlib.sha256(str(key).encode()).hexdigest()
        require(hmac.compare_digest(digest, row['key_hash']), 'Invalid session write key', 403)

    def _interrupt(self, session_id, reason):
        """Preserve collection interruptions even if a browser later repairs its uploads."""
        row = self._get(session_id)
        metadata = json.loads(row['metadata'])
        metadata.setdefault('collectorEvents', []).append({'name': reason, 'utc': utc_now()})
        self.db.execute('UPDATE sessions SET status=?,reason=?,metadata=? WHERE id=?',
                        ('interrupted', reason, json.dumps(metadata), session_id))

    def create(self, body):
        """Create or resume an idempotent client-generated measurement ID."""
        session_id, key = body.get('sessionId', ''), body.get('writeKey', '')
        require(isinstance(session_id, str) and bool(SESSION_ID.fullmatch(session_id)), 'Invalid session ID')
        require(isinstance(key, str) and 32 <= len(key) <= 128, 'A random writeKey of 32–128 characters is required')
        profile = validate_profile(body.get('networkProfile', {}))
        device = validate_device(body.get('deviceProfile', {'kind': 'unknown', 'model': ''}))
        settings = body.get('settings', {})
        require(isinstance(settings, dict), 'settings must be an object')
        warmup = settings.get('warmupSeconds', self.warmup_seconds)
        require(numeric(warmup) and 0 <= warmup <= 300, 'Invalid warmupSeconds')
        metadata = {key: body.get(key, {}) for key in ['client', 'streamOptions', 'build', 'capabilities']}
        require(all(isinstance(value, dict) for value in metadata.values()), 'Metadata sections must be objects')
        metadata.update({'schemaVersion': SCHEMA_VERSION, 'sessionId': session_id,
                         'networkProfile': profile, 'deviceProfile': device, 'createdUtc': utc_now(),
                         'serverProfile': self.server_profile,
                         'settings': {'warmupSeconds': warmup}})
        with self.lock:
            row = self.db.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
            if row:
                self._authorize(row, key)
                return {'sessionId': session_id, 'nextSequence': row['next_sequence'], 'status': row['status']}
            with self.db:
                self.db.execute('INSERT INTO sessions (id,key_hash,metadata,created_utc,last_seen,last_received_utc) VALUES (?,?,?,?,?,?)',
                                (session_id, hashlib.sha256(key.encode()).hexdigest(), json.dumps(metadata, allow_nan=False),
                                 metadata['createdUtc'], time.time(), utc_now()))
        return {'sessionId': session_id, 'nextSequence': 0, 'status': 'active'}

    def batch(self, session_id, key, body):
        """Commit each sequence exactly once, including after a lost HTTP response."""
        sequence, records = body.get('sequence'), body.get('records')
        require(isinstance(sequence, int) and not isinstance(sequence, bool) and sequence >= 0, 'Invalid sequence')
        validate_records(records)
        with self.lock:
            row = self._get(session_id)
            self._authorize(row, key)
            require(sequence <= row['next_sequence'], f"Expected sequence {row['next_sequence']}", 409)
            encoded = json.dumps(records, ensure_ascii=False, allow_nan=False)
            if sequence < row['next_sequence']:
                existing = self.db.execute('SELECT records FROM batches WHERE session_id=? AND sequence=?',
                                           (session_id, sequence)).fetchone()
                require(existing and existing['records'] == encoded, 'Sequence already contains different data', 409)
                return {'nextSequence': row['next_sequence'], 'duplicate': True}
            with self.db:
                self.db.execute('INSERT INTO batches VALUES (?,?,?,?)', (session_id, sequence, encoded, utc_now()))
                self.db.execute('UPDATE sessions SET next_sequence=?,last_seen=?,last_received_utc=? WHERE id=?',
                                (sequence + 1, time.time(), utc_now(), session_id))
            # Late browser-outbox delivery repairs exports of an interrupted session.
            if row['status'] != 'active':
                self.export(session_id)
        return {'nextSequence': sequence + 1, 'duplicate': False}

    def finish(self, session_id, key, body):
        """Close a session after its outbox is acknowledged and generate reports."""
        status = body.get('status', 'completed')
        require(status in ['completed', 'failed', 'interrupted'], 'Invalid final status')
        reason = str(body.get('reason', ''))[:2000]
        with self.lock:
            row = self._get(session_id)
            self._authorize(row, key)
            require(body.get('nextSequence') == row['next_sequence'], 'Pending batches must be delivered before finish', 409)
            with self.db:
                self.db.execute('UPDATE sessions SET status=?,reason=?,last_received_utc=? WHERE id=?',
                                (status, reason, utc_now(), session_id))
            summary = self.export(session_id)
        return {'sessionId': session_id, 'status': status, 'summary': summary,
                'reportUrl': f'/measurements/api/sessions/{session_id}/files/report.html',
                'exportUrl': f'/measurements/api/sessions/{session_id}/export.zip'}

    def export(self, session_id):
        """Rebuild all artifacts from committed data, never from browser screen values."""
        with self.lock:
            row = self._get(session_id)
            metadata = json.loads(row['metadata'])
            metadata['lastReceivedUtc'] = row['last_received_utc']
            records = []
            for batch in self.db.execute('SELECT records,received_utc FROM batches WHERE session_id=? ORDER BY sequence', (session_id,)):
                for record in json.loads(batch['records']):
                    record['collectorReceivedUtc'] = batch['received_utc']
                    records.append(record)
            samples = [json.loads(sample['sample']) for sample in self.db.execute(
                'SELECT sample FROM server_samples WHERE session_id=? ORDER BY id', (session_id,))]
            return export_session(self.output / session_id, metadata, records, samples, row['status'], row['reason'])

    def server_sample(self, sample):
        """Associate host observations with all currently collecting sessions."""
        with self.lock, self.db:
            active = self.db.execute("SELECT id FROM sessions WHERE status='active'").fetchall()
            for row in active:
                self.db.execute('INSERT INTO server_samples(session_id,sample) VALUES (?,?)',
                                (row['id'], json.dumps(sample, ensure_ascii=False, allow_nan=False)))

    def active(self):
        """Return whether host sampling currently has any measurement consumers."""
        with self.lock:
            return self.db.execute("SELECT 1 FROM sessions WHERE status='active' LIMIT 1").fetchone() is not None

    def expire(self, timeout):
        """Finalize sessions with missing heartbeats, retaining late-upload recovery."""
        with self.lock:
            rows = self.db.execute("SELECT id FROM sessions WHERE status='active' AND last_seen < ?",
                                   (time.time() - timeout,)).fetchall()
            for row in rows:
                with self.db:
                    self._interrupt(row['id'], 'client_timeout')
                self.export(row['id'])

    def list_sessions(self):
        """Expose compact history without tokens or raw SDK payloads."""
        with self.lock:
            return [dict(row) for row in self.db.execute(
                'SELECT id,status,reason,created_utc,last_received_utc,next_sequence FROM sessions ORDER BY created_utc DESC LIMIT 100')]

    def close(self):
        """Close the database after HTTP and background workers have stopped."""
        with self.lock:
            self.db.close()


def render_linux_index(source, profile):
    """Identify the serving deployment without rebuilding the measured client."""
    mode = profile['id']
    label = LINUX_DEPLOYMENT_LABELS[mode]
    hostname = str(profile.get('hostname') or '')
    status = f'{label} · {hostname}' if hostname else label
    badge = (f'<span id="cxr-server-mode" data-mode="{mode}" data-label="{label}" '
             f'role="status" title="A mérőoldalt kiszolgáló CloudXR példány">{escape(status)}</span>')
    document = re.sub(r'<title>[^<]*</title>', f'<title>CloudXR · {label}</title>', source, count=1)
    document = re.sub(r'<h1>[^<]*</h1>', lambda _: f'<h1>CloudXR {badge}</h1>', document, count=1)
    status_ui = Path(__file__).with_name('linux-server-status.html').read_text(encoding='utf-8')
    return document.replace('</body>', status_ui + '</body>', 1).encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    """Serve bounded JSON writes and session-scoped report downloads."""
    server_version = 'CloudXRMeasurements/1'
    timeout = 10

    def log_message(self, message, *args):
        """Keep routine polling out of the foreground measurement console."""
        LOGGER.debug(message, *args)

    def send_json(self, status, body):
        """Send strict JSON with no cross-origin read or write permissions."""
        data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        """Validate one same-origin JSON mutation and dispatch it to durable storage."""
        try:
            require(self.headers.get('Content-Type', '').split(';')[0] == 'application/json', 'Use application/json', 415)
            origin = self.headers.get('Origin')
            require(not origin or urlsplit(origin).netloc == self.headers.get('Host'), 'Cross-origin writes are not allowed', 403)
            length = int(self.headers.get('Content-Length', '0'))
            require(0 < length <= MAX_BODY, 'Invalid body size', 413)
            body = json.loads(self.rfile.read(length), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
            require(isinstance(body, dict), 'Expected a JSON object')
            parts = urlsplit(self.path).path.strip('/').split('/')
            store = self.server.store
            if parts == ['measurements', 'api', 'sessions']:
                result = store.create(body)
            elif len(parts) == 5 and parts[:3] == ['measurements', 'api', 'sessions']:
                session_id, action = parts[3:]
                key = self.headers.get('X-Measurement-Key', '')
                if action == 'batches':
                    result = store.batch(session_id, key, body)
                elif action == 'finish':
                    result = store.finish(session_id, key, body)
                else:
                    raise RequestError(404, 'Unknown action')
            else:
                raise RequestError(404, 'Unknown endpoint')
            self.send_json(200, result)
        except RequestError as error:
            self.send_json(error.status, {'error': str(error)})
        except (ValueError, TypeError, UnicodeError) as error:
            self.send_json(400, {'error': 'Invalid JSON or value: ' + str(error)[:160]})
        except Exception:
            LOGGER.exception('Collector write failed')
            self.send_json(500, {'error': 'Collector failed; buffered client data can be retried'})

    def do_GET(self):
        """Expose configuration, history and allowlisted derived files."""
        try:
            if (self.headers.get('Upgrade', '').lower() == 'websocket'
                    and getattr(self.server, 'signaling_target', None)):
                from signaling_proxy import relay
                return relay(self, self.server.signaling_target, self.server.stop_event)
            path = urlsplit(self.path).path
            if path == '/healthz':
                return self.send_json(200, {'ok': True, 'schemaVersion': SCHEMA_VERSION})
            if path == '/measurements/api/config':
                return self.send_json(200, {'schemaVersion': SCHEMA_VERSION, 'networkProfile': self.server.store.profile,
                                             'deviceProfile': self.server.store.device_profile,
                                             'serverProfile': self.server.store.server_profile,
                                             'warmupSeconds': self.server.store.warmup_seconds})
            if path == '/measurements/api/sessions':
                return self.send_json(200, {'sessions': self.server.store.list_sessions()})
            if not path.startswith('/measurements/api/') and getattr(self.server, 'web_root', None):
                return self.serve_web(path)
            parts = path.strip('/').split('/')
            require(len(parts) >= 5 and parts[:3] == ['measurements', 'api', 'sessions'], 'Unknown endpoint', 404)
            session_id = parts[3]
            with self.server.store.lock:
                self.server.store._get(session_id)
            directory = self.server.store.output / session_id
            if len(parts) == 5 and parts[4] == 'export.zip':
                require((directory / 'summary.json').is_file(), 'Report not finalized yet', 409)
                with tempfile.TemporaryFile(dir=self.server.store.output) as archive:
                    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as output:
                        for filename in sorted(EXPORT_FILES):
                            if (directory / filename).is_file():
                                output.write(directory / filename, filename)
                    length = archive.tell()
                    archive.seek(0)
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/zip')
                    self.send_header('Content-Disposition', f'attachment; filename="cloudxr-{session_id}.zip"')
                    self.send_header('Content-Length', str(length))
                    self.end_headers()
                    import shutil
                    shutil.copyfileobj(archive, self.wfile)
                return
            require(len(parts) == 6 and parts[4] == 'files' and parts[5] in EXPORT_FILES, 'Unknown file', 404)
            file = directory / parts[5]
            require(file.is_file(), 'Report not finalized yet', 409)
            content_type = ('text/html; charset=utf-8' if file.suffix == '.html' else
                            'text/csv; charset=utf-8' if file.suffix == '.csv' else 'application/json; charset=utf-8')
            data = file.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)
        except RequestError as error:
            self.send_json(error.status, {'error': str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOGGER.exception('Collector read failed')
            self.send_json(500, {'error': 'Collector read failed'})

    def serve_web(self, path):
        """Serve an optional built client on the API's origin, without nginx/Docker."""
        root = self.server.web_root
        file = (root / unquote(path).lstrip('/')).resolve()
        require(file.is_relative_to(root), 'Unknown file', 404)
        if file.is_dir():
            file = (file / 'index.html').resolve()
        require(file.is_relative_to(root) and file.is_file(), 'Unknown file', 404)
        content_type = {'.js': 'application/javascript', '.wasm': 'application/wasm'}.get(file.suffix)
        content_type = content_type or mimetypes.guess_type(str(file))[0] or 'application/octet-stream'
        profile = self.server.store.server_profile
        profile_id = profile.get('id')
        if file == root / 'index.html' and isinstance(profile_id, str) and profile_id in LINUX_DEPLOYMENT_LABELS:
            data = render_linux_index(file.read_text(encoding='utf-8'), profile)
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)
            return
        with file.open('rb') as source:
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            import shutil
            shutil.copyfileobj(source, self.wfile)


class Server(ThreadingHTTPServer):
    """Bind the HTTP service to one durable store."""
    daemon_threads = False
    allow_reuse_port = False
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    def server_bind(self):
        """Prevent multiple Windows listeners while retaining Linux restart support."""
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, address, store):
        self.store = store
        self.stop_event = threading.Event()
        super().__init__(address, Handler)

    def finish_request(self, request, client_address):
        """Run each TLS handshake in its request thread under the HTTP timeout."""
        if isinstance(request, ssl.SSLSocket):
            request.settimeout(self.RequestHandlerClass.timeout)
            try:
                request.do_handshake()
            except OSError as error:
                LOGGER.debug('TLS connection ended before the HTTP request: %s', error)
                return
        super().finish_request(request, client_address)

    def server_close(self):
        """Release optional signaling tunnels before joining HTTP request threads."""
        self.stop_event.set()
        super().server_close()


def open_collector(address, output, profile, warmup_seconds=5, device_profile=None, server_profile=None, *, tls=None):
    """Reserve the port before opening a store whose recovery changes run state."""
    server = Server(address, None)
    try:
        if tls is not None:
            # The accept loop must remain free while request threads negotiate TLS.
            server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        server.store = Store(output, profile, warmup_seconds, device_profile, server_profile)
    except BaseException:
        server.server_close()
        raise
    return server


def main(argv=None):
    """Run the shared collector with Docker, Kubernetes or native host probes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18081)
    parser.add_argument('--output', type=Path, default=Path('measurements'))
    parser.add_argument('--profile', type=Path, default=Path(__file__).with_name('profiles') / 'current-vpn.json')
    parser.add_argument('--device-profile', type=Path, help='Optional headset/phone/desktop identity defaults')
    parser.add_argument('--server-profile', type=Path, help='Collector-owned server/deployment identity')
    parser.add_argument('--web-root', type=Path, help='Serve a built measurement client on the API origin')
    parser.add_argument('--cert', type=Path, help='Optional HTTPS PEM certificate for physical clients')
    parser.add_argument('--key', type=Path, help='HTTPS PEM private key (requires --cert)')
    parser.add_argument('--native-signaling-port', type=int,
                        help='Proxy WSS upgrades to this fixed port on 127.0.0.1 (requires HTTPS)')
    parser.add_argument('--warmup-seconds', type=float, default=5)
    parser.add_argument('--idle-timeout', type=float, default=45)
    parser.add_argument('--sample-seconds', type=float, default=2)
    parser.add_argument('--runtime-container')
    parser.add_argument('--tailscale-container')
    parser.add_argument('--tailscale-peer')
    parser.add_argument('--probe-backend', choices=['docker', 'kubernetes', 'native-windows', 'native-linux'],
                        default='docker')
    parser.add_argument('--runtime-pid', type=int, help='Native LÖVR process ID')
    parser.add_argument('--kubernetes-namespace', default=os.environ.get('POD_NAMESPACE'))
    parser.add_argument('--kubernetes-pod', default=os.environ.get('POD_NAME'))
    parser.add_argument('--kubernetes-pod-uid', default=os.environ.get('POD_UID'))
    parser.add_argument('--no-host-probe', action='store_true')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args(argv)
    if (not all(numeric(value) for value in [args.warmup_seconds, args.idle_timeout, args.sample_seconds])
            or not 0 <= args.warmup_seconds <= 300 or args.idle_timeout < 5 or args.sample_seconds < 1):
        parser.error('Use warmup 0–300 seconds, timeout >= 5 and sample interval >= 1')
    if bool(args.cert) != bool(args.key):
        parser.error('--cert and --key must be provided together')
    if args.native_signaling_port is not None and (not args.cert or not 1 <= args.native_signaling_port <= 65535):
        parser.error('--native-signaling-port requires HTTPS and a port in 1–65535')
    tls = None
    if args.cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.cert, args.key)
    if args.web_root:
        args.web_root = args.web_root.resolve()
        if not (args.web_root / 'index.html').is_file():
            parser.error('--web-root must contain the built client index.html')
    probe = None
    if not args.no_host_probe:
        if args.probe_backend == 'kubernetes':
            from kubernetes_probe import KubernetesProbe
            try:
                probe = KubernetesProbe(args.kubernetes_namespace, args.kubernetes_pod,
                                        args.kubernetes_pod_uid, args.runtime_container or 'runtime',
                                        args.tailscale_container, args.tailscale_peer)
            except ValueError as error:
                parser.error(str(error))
        elif args.probe_backend == 'native-windows':
            if os.name != 'nt':
                parser.error('--probe-backend native-windows requires Windows')
            from windows_probe import WindowsProbe
            try:
                probe = WindowsProbe(args.runtime_pid, args.tailscale_peer)
            except ValueError as error:
                parser.error(str(error))
        elif args.probe_backend == 'native-linux':
            if platform.system() != 'Linux':
                parser.error('--probe-backend native-linux requires Linux')
            from linux_probe import LinuxProbe
            try:
                probe = LinuxProbe(args.runtime_pid)
            except (OSError, ValueError) as error:
                parser.error(str(error))
        else:
            from host_probe import HostProbe
            probe = HostProbe(args.runtime_container, args.tailscale_container, args.tailscale_peer)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    device = json.loads(args.device_profile.read_text(encoding='utf-8-sig')) if args.device_profile else None
    server_profile = (json.loads(args.server_profile.read_text(encoding='utf-8-sig')) if args.server_profile else
                      {'id': args.probe_backend, 'backend': args.probe_backend, 'platform': platform.system()})
    try:
        server = open_collector((args.bind, args.port), args.output,
                                json.loads(args.profile.read_text(encoding='utf-8-sig')), args.warmup_seconds, device,
                                server_profile, tls=tls)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            parser.exit(1, f'Collector address {args.bind}:{args.port} is already in use. '
                        f'Check the existing collector: curl --max-time 5 http://{args.bind}:{args.port}/healthz\n')
        raise
    store = server.store
    server.web_root = args.web_root
    server.signaling_target = ('127.0.0.1', args.native_signaling_port) if args.native_signaling_port else None
    stop = server.stop_event

    def background():
        """Sample outside HTTP request handling and expire missing client heartbeats."""
        while not stop.is_set():
            try:
                store.expire(args.idle_timeout)
                if not args.no_host_probe and store.active():
                    store.server_sample(probe.sample())
                elif probe is not None:
                    probe.reset_interval()
            except Exception:
                LOGGER.exception('Background probe failed; client metrics remain independent')
            stop.wait(args.sample_seconds)

    worker = threading.Thread(target=background, daemon=True, name='host-probe')
    worker.start()

    def shutdown(signum, frame):
        """Schedule shutdown outside the serve_forever thread to avoid deadlock."""
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, shutdown)
    LOGGER.info('Collector ready at %s://%s:%s; data: %s', 'https' if tls else 'http',
                args.bind, server.server_port, store.output)
    try:
        server.serve_forever(poll_interval=.25)
    finally:
        stop.set()
        worker.join(timeout=20)
        server.server_close()
        store.expire(0)
        store.close()


if __name__ == '__main__':
    main()
