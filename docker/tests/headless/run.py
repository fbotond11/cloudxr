#!/usr/bin/env python3
"""Local CloudXR.js probe. Python stdlib + the existing Selenium container image."""
# SPDX-License-Identifier: MIT
import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

IMAGE = 'selenium/standalone-chromium:4.51.0-20261010'
ELEMENT = 'element-6066-11e4-a52e-4f735466cecf'
SCRIPT = Path(__file__).with_name('browser-probe.js')


class ProbeError(RuntimeError):
    pass


def command(args, timeout=30):
    try:
        return subprocess.run(args, text=True, encoding='utf-8', errors='replace',
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(args, 127, stdout='', stderr=str(error))


def checked(args, timeout=30):
    result = command(args, timeout)
    if result.returncode:
        raise ProbeError((result.stderr or result.stdout).strip())
    return result.stdout.strip()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


class Driver:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.session = None
        # Do not send localhost WebDriver control traffic through HTTP_PROXY.
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method, path, data=None, timeout=45):
        payload = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(self.endpoint + path, payload, method=method,
                                     headers={'Content-Type': 'application/json'})
        try:
            with self.http.open(req, timeout=timeout) as response:
                decoded = json.load(response)
        except urllib.error.HTTPError as error:
            body = error.read().decode('utf-8', errors='replace')
            raise ProbeError('WebDriver HTTP %s: %s' % (error.code, body[:4000])) from error
        # Successful script results are application data and may contain an
        # "error" field. WebDriver failures use the HTTP error status above.
        return decoded.get('value')

    def call(self, method, suffix, data=None):
        return self.request(method, '/session/' + self.session + suffix, data)

    def execute(self, script, *args):
        return self.call('POST', '/execute/sync', {'script': script, 'args': list(args)})

    def navigate(self, url):
        return self.call('POST', '/url', {'url': url})

    def close(self):
        if self.session:
            self.call('DELETE', '')
            self.session = None


def wait_until(function, timeout, label):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            result = function()
            if result:
                return result
        except (OSError, ProbeError, ValueError) as error:
            last_error = error
        time.sleep(0.5)
    raise ProbeError(label + ' timeout' + (': ' + str(last_error) if last_error else ''))


def numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def is_nvidia(graphics):
    renderer = str(graphics.get('renderer', '')).lower()
    return bool(graphics.get('webgl2') and 'nvidia' in renderer and
                not any(name in renderer for name in ('swiftshader', 'llvmpipe', 'software')))


def percentile(values, fraction):
    values = sorted(value for value in values if numeric(value))
    if not values:
        return None
    return values[min(len(values) - 1, math.ceil(fraction * len(values)) - 1)]


def assess(samples, graphics, target_fps, max_gap, min_frames):
    """Fail on absent/stalled frames; never convert missing metrics into zeros."""
    reasons = []
    if len(samples) < 2:
        return {'passed': False, 'reasons': ['Insufficient measured samples']}
    snapshots = [sample.get('snapshot') or {} for sample in samples]
    first, last = snapshots[0], snapshots[-1]
    elapsed = samples[-1]['elapsedSeconds'] - samples[0]['elapsedSeconds']
    counts = [snapshot.get('validFramesReceived') for snapshot in snapshots]
    valid_counts = all(numeric(value) for value in counts)
    monotonic_counts = valid_counts and all(b >= a for a, b in zip(counts, counts[1:]))
    received = counts[-1] - counts[0] if monotonic_counts else None
    if not valid_counts:
        reasons.append('SDK valid-frame counter unavailable')
    elif not monotonic_counts:
        reasons.append('SDK frame counter reset during measurement')
    elif received < min_frames:
        reasons.append('Too few valid frames received during measurement')
    for key in ('trackingAccepted', 'renderCompleted'):
        if not numeric(first.get(key)) or not numeric(last.get(key)) or last[key] <= first[key]:
            reasons.append(key + ' did not advance')
    if any(not snapshot.get('streamReady') for snapshot in snapshots):
        reasons.append('Stream stopped during measurement')
    if any(not snapshot.get('xrPresenting') or not snapshot.get('xrFrameAvailable') for snapshot in snapshots):
        reasons.append('XR session/frame unavailable during measurement')
    max_stall = 0.0
    if valid_counts:
        last_progress = samples[0]['elapsedSeconds']
        for previous, sample, count in zip(counts, samples[1:], counts[1:]):
            if count > previous:
                last_progress = sample['elapsedSeconds']
            else:
                max_stall = max(max_stall, sample['elapsedSeconds'] - last_progress)
        if max_stall > max_gap:
            reasons.append('No observed frame progress within allowed interval')
    motion_first, motion_last = samples[0].get('motion') or {}, samples[-1].get('motion') or {}
    if motion_last.get('steps', 0) <= motion_first.get('steps', 0) or motion_last.get('maxDisplacementM', 0) < 0.005:
        reasons.append('Programmatic head movement did not advance')
    if any((sample.get('motion') or {}).get('errors') for sample in samples):
        reasons.append('Programmatic head movement raised an error')
    received_fps = received / elapsed if received is not None and elapsed > 0 else None
    tracking_hz = ((last.get('trackingAccepted', 0) - first.get('trackingAccepted', 0)) / elapsed
                   if numeric(first.get('trackingAccepted')) and numeric(last.get('trackingAccepted')) and elapsed > 0 else None)
    accelerated = is_nvidia(graphics)
    return {
        'passed': not reasons, 'reasons': reasons,
        'measurementSeconds': elapsed, 'validFrameDelta': received,
        'receivedFramesPerSecond': received_fps, 'acceptedTrackingCallsPerSecond': tracking_hz,
        'renderCallDelta': last.get('renderCompleted', 0) - first.get('renderCompleted', 0)
            if numeric(first.get('renderCompleted')) and numeric(last.get('renderCompleted')) else None,
        'maxObservedProgressGapSeconds': max_stall if valid_counts else None,
        'sampledPoseToRenderMsP50': percentile([s.get('poseToRenderMs') for s in snapshots], 0.5),
        'sampledPoseToRenderMsP95': percentile([s.get('poseToRenderMs') for s in snapshots], 0.95),
        'sampleCount': len(samples),
        'performance': {
            'clientNvidiaWebGLVerified': accelerated,
            'classification': 'measured_on_gpu' if accelerated else 'software_client_functional_only',
            'requestedFps': target_fps,
            'receivedFractionOfRequestedFps': received_fps / target_fps if received_fps is not None else None,
            'trackingFractionOfRequestedFps': tracking_hz / target_fps if tracking_hz is not None else None,
            'remoteNetworkTested': False, 'visualCorrectnessTested': False,
            'note': 'Shared GPU and host; no claim of a supported GPU or headset performance.'
        }
    }


def inspect_container(name):
    return json.loads(checked(['docker', 'inspect', '--format',
        '{"id":{{json .Id}},"running":{{json .State.Running}},"autoRemove":{{json .HostConfig.AutoRemove}}}', name]))


def resources(runtime, browser):
    result = command(['docker', 'stats', '--no-stream', '--format', '{{json .}}', runtime, browser], 15)
    gpu = command(['nvidia-smi', '--query-gpu=name,utilization.gpu,memory.used,memory.total',
                   '--format=csv,noheader,nounits'], 10) if shutil.which('nvidia-smi') else None
    return {'dockerStats': result.stdout.splitlines(), 'dockerStatsError': result.stderr.strip(),
            'gpuCsv': gpu.stdout.splitlines() if gpu else [],
            'gpuError': gpu.stderr.strip() if gpu else 'Host nvidia-smi unavailable'}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:18080/')
    parser.add_argument('--server', default='127.0.0.1')
    parser.add_argument('--server-port', type=int, default=49100)
    parser.add_argument('--runtime', default='cloudxr-linux-test')
    parser.add_argument('--image', default=IMAGE)
    parser.add_argument('--webdriver-port', type=int, default=14444)
    parser.add_argument('--renderer', choices=('gpu', 'software'), default='gpu')
    parser.add_argument('--gpu-only', action='store_true')
    parser.add_argument('--restart-server', action='store_true')
    parser.add_argument('--width', type=int, default=512)
    parser.add_argument('--height', type=int, default=512)
    parser.add_argument('--fps', type=int, default=72)
    parser.add_argument('--bitrate-mbps', type=int, default=10)
    parser.add_argument('--duration', type=int, default=45)
    parser.add_argument('--warmup', type=int, default=10)
    parser.add_argument('--max-frame-gap', type=float, default=6)
    parser.add_argument('--min-frames', type=int, default=10)
    parser.add_argument('--output', type=Path, default=Path('build/headless-results'))
    parser.add_argument('--keep-browser', action='store_true')
    args = parser.parse_args(argv)
    if args.width < 256 or args.width % 16 or args.height < 256 or args.height % 64:
        parser.error('Width must be >=256 and divisible by 16; height >=256 and divisible by 64')
    if not (15 <= args.duration <= 600 and 0 <= args.warmup <= 60 and 1 <= args.fps <= 120):
        parser.error('duration: 15..600, warmup: 0..60, fps: 1..120')
    if not (1 <= args.bitrate_mbps <= 100 and 1 <= args.webdriver_port <= 65535 and 1 <= args.server_port <= 65535):
        parser.error('Invalid bitrate or port')
    if not (args.max_frame_gap >= 4 and args.min_frames > 0):
        parser.error('max-frame-gap must be >=4; min-frames must be positive')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', args.runtime):
        parser.error('Invalid runtime container name')
    return args


def run(args):
    started = datetime.now(timezone.utc)
    stamp = started.strftime('%Y%m%dT%H%M%S.%fZ')
    output = args.output.resolve() / stamp
    output.mkdir(parents=True, exist_ok=False)
    print('Eredmenyek:', output, flush=True)
    report = {'schemaVersion': 1, 'startedUtc': started.isoformat(), 'status': 'INCONCLUSIVE',
              'configuration': {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()},
              'limitations': ['Same-host test, not an Internet/VPN benchmark',
                              'No visual scene comparison', 'GTX 1660 Ti is not on the runtime supported-GPU list']}
    driver = Driver('http://127.0.0.1:' + str(args.webdriver_port))
    browser_id = None
    code = 2
    stage = 'preflight'
    script = SCRIPT.read_text(encoding='utf-8')
    logs = output / 'browser-console.ndjson'
    samples = []
    try:
        if sys.platform != 'linux':
            raise ProbeError('Run this script on the Ubuntu GPU server, not on Windows')
        report['dockerSecurityOptions'] = checked(['docker', 'info', '--format', '{{json .SecurityOptions}}'])
        # An old SwiftShader/VNC client would invalidate the resource comparison.
        old_browser = command(['docker', 'inspect', '--format', '{{.State.Running}}', 'cloudxr-browser-test'])
        if old_browser.returncode == 0 and old_browser.stdout.strip() == 'true':
            raise ProbeError('Stop the old browser first: docker stop cloudxr-browser-test')
        with socket.socket() as control_socket:
            control_socket.bind(('127.0.0.1', args.webdriver_port))
        if not args.gpu_only:
            report['runtimeBefore'] = inspect_container(args.runtime)
            if args.restart_server:
                checked(['docker', 'restart', args.runtime], 60)
            elif not report['runtimeBefore']['running']:
                raise ProbeError('CloudXR runtime is stopped; use --restart-server')
            def server_ready():
                with socket.create_connection((args.server, args.server_port), timeout=1):
                    return True
            wait_until(server_ready, 45, 'CloudXR signaling')
        stage = 'browser_start'
        container_args = ['docker', 'run', '-d', '--name', 'cloudxr-headless-' + stamp.lower().replace('.', '-'),
            '--network', 'host', '--shm-size=2g', '--label', 'cloudxr.probe=true',
            '-e', 'SE_START_XVFB=false', '-e', 'SE_START_VNC=false', '-e', 'SE_START_NO_VNC=false',
            '-e', 'SE_ENABLE_TRACING=false', '-e', 'SE_NODE_MAX_SESSIONS=1',
            '-e', 'SE_BIND_HOST=true', '-e', 'SE_NODE_HOST=127.0.0.1',
            '-e', 'SE_NODE_PORT=' + str(args.webdriver_port),
            '-e', 'SE_NODE_GRID_URL=' + driver.endpoint,
            '-e', 'SE_OPTS=--host 127.0.0.1 --port ' + str(args.webdriver_port)]
        if args.renderer == 'gpu':
            container_args += ['--runtime=nvidia', '-e', 'NVIDIA_VISIBLE_DEVICES=all',
                               '-e', 'NVIDIA_DRIVER_CAPABILITIES=all']
        browser_id = checked(container_args + [args.image], 300)
        report['browserContainerId'] = browser_id
        report['browserImageId'] = checked(['docker', 'inspect', '--format', '{{.Image}}', browser_id])
        wait_until(lambda: (driver.request('GET', '/status', timeout=5) or {}).get('ready'), 75, 'WebDriver')
        chrome_args = ['--headless=new', '--no-first-run', '--window-size=640,480',
                       '--autoplay-policy=no-user-gesture-required',
                       '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
                       '--disable-backgrounding-occluded-windows', '--use-gl=angle']
        if args.renderer == 'gpu':
            chrome_args += ['--enable-gpu', '--use-angle=vulkan', '--enable-features=Vulkan',
                            '--disable-vulkan-surface']
        else:
            chrome_args += ['--use-angle=swiftshader', '--enable-unsafe-swiftshader']
        created = driver.request('POST', '/session', {'capabilities': {'alwaysMatch': {
            'browserName': 'chrome', 'goog:chromeOptions': {'args': chrome_args},
            'goog:loggingPrefs': {'browser': 'ALL'}}}}, timeout=90)
        driver.session = created['sessionId']
        report['browserVersion'] = created.get('capabilities', {}).get('browserVersion')
        driver.call('POST', '/timeouts', {'script': 15000, 'pageLoad': 45000, 'implicit': 0})
        stage = 'graphics'
        driver.navigate('about:blank')
        graphics = driver.execute(script, 'graphics', {})
        report['graphics'] = graphics
        print('WebGL renderer:', graphics.get('renderer'), flush=True)
        if not graphics.get('webgl2'):
            raise ProbeError('WebGL2 unavailable; test client cannot run')
        if args.renderer == 'gpu' and not is_nvidia(graphics):
            raise ProbeError('NVIDIA WebGL was not verified. No CloudXR performance claim can be made.')
        if args.gpu_only:
            report['status'] = 'GPU_VERIFIED' if is_nvidia(graphics) else 'SOFTWARE_ONLY'
            code = 0
            return code, output
        stage = 'client_bootstrap'
        driver.navigate(args.url)
        wait_until(lambda: driver.execute(script, 'ready', {}).get('ready'), 60, 'CloudXR sample/IWER')
        config = {'server': args.server, 'port': args.server_port, 'width': args.width,
                  'height': args.height, 'fps': args.fps, 'bitrateMbps': args.bitrate_mbps}
        driver.execute(script, 'configure', config)
        button = driver.call('POST', '/element', {'using': 'css selector', 'value': '#startButton'})
        stage = 'connect'
        # A real WebDriver click supplies the user activation required for XR.
        driver.call('POST', '/element/' + button[ELEMENT] + '/click', {})
        def stream_ready():
            sample = driver.execute(script, 'sample', {})
            snapshot = sample.get('snapshot') or {}
            return sample if snapshot.get('streamReady') and (snapshot.get('validFramesReceived') or 0) > 0 else None
        initial = wait_until(stream_ready, 60, 'Valid CloudXR frames')
        report['initialSample'] = initial
        actual = initial['snapshot'].get('configuration', {})
        for key, expected in [('codec', 'h264'), ('perEyeWidth', args.width), ('perEyeHeight', args.height),
                              ('targetFPS', args.fps), ('bitrateKbps', args.bitrate_mbps * 1000)]:
            if actual.get(key) != expected:
                raise ProbeError('Sample configuration mismatch: ' + key + ', actual=' + str(actual.get(key)))
        driver.execute(script, 'motion', {})
        stage = 'measurement'
        baseline = time.monotonic()
        end = baseline + args.warmup + args.duration
        next_resources = 0.0
        while time.monotonic() < end:
            sample = driver.execute(script, 'sample', {})
            sample['elapsedSeconds'] = time.monotonic() - baseline
            sample['phase'] = 'warmup' if sample['elapsedSeconds'] < args.warmup else 'measurement'
            with (output / 'samples.ndjson').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(sample, ensure_ascii=False, allow_nan=False) + '\n')
            if sample['phase'] == 'measurement':
                samples.append(sample)
            if sample['elapsedSeconds'] >= next_resources:
                resource = resources(args.runtime, browser_id)
                resource['elapsedSeconds'] = time.monotonic() - baseline
                with (output / 'resources.ndjson').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(resource, ensure_ascii=False) + '\n')
                next_resources = resource['elapsedSeconds'] + 5
                print('Meres: %.0fs, ervenyes frame: %s, kliens FPS: %s' %
                      (sample['elapsedSeconds'], (sample.get('snapshot') or {}).get('validFramesReceived'),
                       (sample.get('snapshot') or {}).get('renderFPS')), flush=True)
            entries = driver.call('POST', '/log', {'type': 'browser'})
            with logs.open('a', encoding='utf-8') as stream:
                for entry in entries or []:
                    stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
            time.sleep(1)
        report['assessment'] = assess(samples, graphics, args.fps, args.max_frame_gap, args.min_frames)
        report['status'] = 'FUNCTIONAL_PASS' if report['assessment']['passed'] else 'FUNCTIONAL_FAIL'
        code = 0 if report['assessment']['passed'] else 1
    except KeyboardInterrupt:
        report['error'] = 'Interrupted by operator'
        code = 130
    except Exception as error:
        report['error'] = str(error)
        code = 1 if stage == 'measurement' else 2
        report['status'] = 'FUNCTIONAL_FAIL' if stage == 'measurement' else 'INCONCLUSIVE'
    finally:
        report['lastStage'] = stage
        report['finishedUtc'] = datetime.now(timezone.utc).isoformat()
        if driver.session:
            for name, operation in [('finalSample', 'sample'), ('clientStop', 'stop')]:
                try:
                    report[name] = driver.execute(script, operation, {})
                except Exception as error:
                    report[name + 'Error'] = str(error)
            try:
                entries = driver.call('POST', '/log', {'type': 'browser'})
                with logs.open('a', encoding='utf-8') as stream:
                    for entry in entries or []:
                        stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
            except Exception as error:
                report['browserLogError'] = str(error)
            try:
                driver.close()
            except Exception as error:
                report['driverCloseError'] = str(error)
        if browser_id:
            log = command(['docker', 'logs', '--tail', '1000', browser_id], 15)
            (output / 'webdriver.log').write_text(log.stdout + log.stderr, encoding='utf-8')
            if not args.keep_browser:
                # Only remove the exact new container ID created by this run.
                result = command(['docker', 'rm', '-f', browser_id], 30)
                report['browserCleanupSucceeded'] = result.returncode == 0
        runtime_log = command(['docker', 'logs', '--since', started.isoformat(), '--timestamps', args.runtime], 20)
        (output / 'server.log').write_text(runtime_log.stdout + runtime_log.stderr, encoding='utf-8')
        report['serverLogCollected'] = runtime_log.returncode == 0
        report['runtimeUnsupportedGpuWarning'] = 'Unsupported GPU detected' in (runtime_log.stdout + runtime_log.stderr)
        report['exitCode'] = code
        write_json(output / 'summary.json', report)
        (output / 'summary.txt').write_text(
            'Eredmeny: ' + report['status'] + '\nSzakasz: ' + stage + '\n' +
            ('Hiba: ' + report['error'] + '\n' if report.get('error') else '') +
            json.dumps(report.get('assessment', report.get('graphics', {})), indent=2, ensure_ascii=False) + '\n',
            encoding='utf-8')
        print('Eredmeny:', report['status'], '|', output / 'summary.json', flush=True)
        if report.get('error'):
            print(report['error'], file=sys.stderr)
    return code, output


if __name__ == '__main__':
    sys.exit(run(parse_args())[0])
