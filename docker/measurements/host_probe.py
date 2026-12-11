"""Best-effort host observations using existing user-level Docker/GPU access."""
# SPDX-License-Identifier: MIT
import csv
from datetime import datetime, timezone
import json
import platform
import re
import shutil
import subprocess
import time


def command(arguments, timeout=4):
    """Run a bounded read-only command without a shell or elevated privileges."""
    try:
        result = subprocess.run(arguments, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=timeout,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return {'ok': result.returncode == 0, 'stdout': result.stdout[:64000],
                'error': result.stderr.strip()[:1000] if result.returncode else None}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'ok': False, 'stdout': '', 'error': str(error)[:1000]}


def tailscale_peer(status, text, peer_ip):
    """Identify the measured peer; a configured DERP region alone is not a relay."""
    if not isinstance(status, dict):
        return {'available': False, 'reason': 'Invalid Tailscale status object', 'peerIp': peer_ip}
    backend = status.get('BackendState')
    own_ips = status.get('TailscaleIPs')
    details = {'peerIp': peer_ip, 'backendState': backend,
               'selfIps': own_ips if isinstance(own_ips, list) else []}
    if backend and backend != 'Running':
        return {**details, 'available': False, 'reason': 'Tailscale backend is not running: ' + str(backend)}
    peers = status.get('Peer')
    if peers is None:
        return {**details, 'available': False, 'reason': 'Tailscale peer map is not available'}
    if not isinstance(peers, dict):
        return {**details, 'available': False, 'reason': 'Invalid Tailscale peer map'}
    peer = next((value for value in peers.values()
                 if isinstance(value, dict) and isinstance(value.get('TailscaleIPs'), list)
                 and peer_ip in value['TailscaleIPs']), None)
    if peer is None:
        return {**details, 'available': False, 'reason': 'Configured peer not found', 'peerCount': len(peers)}
    line = next((line for line in (text or '').splitlines() if line.split() and line.split()[0] == peer_ip), '')
    connection = None
    if 'peer-relay' in line:
        connection = 'peer-relay'
    elif re.search(r'\bdirect\b', line):
        connection = 'direct'
    elif re.search(r'\brelay\b', line):
        connection = 'derp'
    elif peer.get('Active') and peer.get('CurAddr'):
        connection = 'direct'
    return {**details, 'available': True, 'online': peer.get('Online'),
            'active': peer.get('Active'), 'connectionType': connection or 'unknown',
            'currentEndpoint': peer.get('CurAddr'), 'configuredDerpRegion': peer.get('Relay'),
            'txBytes': peer.get('TxBytes'), 'rxBytes': peer.get('RxBytes')}


def wait_tailscale_ready(prefix, peer_ip, timeout=60, interval=2, on_status=None):
    """Wait for the authenticated backend and selected peer, with bounded reads."""
    if timeout <= 0 or interval <= 0:
        raise ValueError('Tailscale wait timeout and interval must be positive')
    deadline = time.monotonic() + timeout
    previous = None
    observation = {'available': False, 'reason': 'Tailscale status has not been read'}
    while time.monotonic() < deadline:
        result = command(prefix + ['status', '--json'], timeout=max(.1, min(4, deadline - time.monotonic())))
        try:
            observation = tailscale_peer(json.loads(result['stdout']), '', peer_ip) if result['ok'] else {
                'available': False, 'reason': result['error'] or result['stdout'][:500]}
        except ValueError:
            observation = {'available': False, 'reason': 'Invalid Tailscale status JSON'}
        summary = {key: observation.get(key) for key in ['available', 'backendState', 'selfIps', 'peerIp', 'reason']}
        if on_status is not None and summary != previous:
            on_status(summary)
            previous = summary
        if observation.get('available') and observation.get('backendState') == 'Running' and observation.get('selfIps'):
            return observation
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(interval, remaining))
    raise TimeoutError('Tailscale did not become ready: ' + str(observation.get('reason', 'backend or addresses not ready')))


class HostProbe:
    """Keep global GPU/container observations distinct from client frame timings."""
    def __init__(self, runtime_container=None, vpn_container=None, vpn_peer=None):
        self.runtime = runtime_container
        self.vpn = vpn_container
        self.peer = vpn_peer
        self.origin = time.monotonic()

    def gpu_command(self):
        """Select the command transport without changing NVIDIA counter parsing."""
        return ['nvidia-smi'] if shutil.which('nvidia-smi') else (
            ['docker', 'exec', self.runtime, 'nvidia-smi'] if self.runtime else None)

    def reset_interval(self):
        """Stateless Docker stats need no baseline reset between sessions."""

    def tailscale_command(self):
        """Keep the Docker transport separate from native Windows VPN access."""
        if self.vpn and self.peer:
            return ['docker', 'exec', self.vpn, 'tailscale', '--socket=/tmp/tailscaled.sock']
        return None

    def gpu(self):
        """Query GPU counters on the host, falling back to the existing runtime."""
        prefix = self.gpu_command()
        if not prefix:
            return {'available': False, 'reason': 'nvidia-smi unavailable'}
        fields = ['index', 'uuid', 'name', 'utilization.gpu', 'memory.used', 'memory.total', 'temperature.gpu', 'driver_version']
        result = command(prefix + ['--query-gpu=' + ','.join(fields), '--format=csv,noheader,nounits'])
        if not result['ok']:
            return {'available': False, 'reason': result['error'] or result['stdout'][:500]}
        devices = []
        for row in csv.reader(result['stdout'].splitlines()):
            if len(row) == len(fields):
                devices.append(dict(zip(fields, (value.strip() for value in row))))
        encoder = command(prefix + ['--query-gpu=index,utilization.encoder,utilization.decoder',
                                    '--format=csv,noheader,nounits'])
        if encoder['ok']:
            extra = {row[0].strip(): row for row in csv.reader(encoder['stdout'].splitlines()) if len(row) == 3}
            for device in devices:
                if device['index'] in extra:
                    device['utilization.encoder'] = extra[device['index']][1].strip()
                    device['utilization.decoder'] = extra[device['index']][2].strip()
        return {'available': bool(devices), 'scope': 'whole GPU, including other applications',
                'devices': devices, 'encoderQueryAvailable': encoder['ok']}

    def sample(self):
        """Collect timestamped host data independently of browser/stream liveness."""
        begin = time.monotonic()
        result = {'serverUtc': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                  'serverMonotonicMs': (begin - self.origin) * 1000,
                  'clockDomain': 'server-probe; do not subtract client timestamps',
                  'platform': platform.system(), 'probeBackend': 'docker', 'gpu': self.gpu()}
        if self.runtime:
            stats = command(['docker', 'stats', '--no-stream', '--format', '{{json .}}', self.runtime])
            try:
                result['container'] = {'available': stats['ok'], 'stats': json.loads(stats['stdout']) if stats['ok'] else None,
                                       'reason': stats['error']}
            except ValueError:
                result['container'] = {'available': False, 'reason': 'Invalid docker stats JSON'}
        prefix = self.tailscale_command()
        if prefix:
            status = command(prefix + ['status', '--json'])
            text = command(prefix + ['status'])
            try:
                result['tailscale'] = tailscale_peer(json.loads(status['stdout']), text['stdout'], self.peer) if status['ok'] else {
                    'available': False, 'reason': status['error']}
            except ValueError:
                result['tailscale'] = {'available': False, 'reason': 'Invalid tailscale status JSON'}
        else:
            result['tailscale'] = {'available': False, 'reason': 'VPN peer probe not configured'}
        result['probeDurationMs'] = (time.monotonic() - begin) * 1000
        return result
