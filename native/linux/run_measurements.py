#!/usr/bin/env python3
"""Start a native Linux LÖVR/CloudXR renderer and the shared measurement collector."""
# SPDX-License-Identifier: MIT
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from measurement_common import (EXAMPLE, MEASUREMENTS, ROOT, check_port, choose_model, load_json,
                                port_open, scene_sha256, sha256, validate_web_root)

sys.path.insert(0, str(MEASUREMENTS))
import collector
from linux_probe import LinuxProbe

WORK = ROOT / 'build' / 'measurements-linux'
BIN = ROOT / 'build' / 'bin'
SIGNALING_PORT = 49100
MEDIA_PORT = 47998


def wait_runtime(process, log, version, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ValueError(f'LÖVR exited with code {process.returncode}; inspect {log}')
        stdout = log.read_text(encoding='utf-8', errors='replace')
        match = re.search(r'logFile:\s*([^\r\n]+)', stdout)
        sdk_log = Path(match.group(1).strip()) if match else None
        sdk_output = sdk_log.read_text(encoding='utf-8', errors='replace') if sdk_log and sdk_log.is_file() else stdout
        if 'Runtime service has failed to start.' in sdk_output or 'Failed to configure direct WebRTC media' in stdout:
            raise ValueError(f'CloudXR runtime startup failed; inspect {log} and {sdk_log or log.parent}')
        sdk_ready = ('CloudXR(TM) Runtime service has started.' in sdk_output
                     or 'Runtime is now running and accepting connections' in sdk_output)
        if (sdk_ready and f'CloudXR Runtime Version: {version}' in stdout
                and 'CloudXR direct WebRTC media:' in stdout and port_open(SIGNALING_PORT)):
            return
        time.sleep(.2)
    raise ValueError(f'CloudXR did not finish startup on TCP {SIGNALING_PORT} within {timeout}s; inspect {log}')


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def stop(process, timeout):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', help='GLB or OBJ filename in the shared example models directory')
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument('--headless', dest='preview', action='store_false', help='Skip the desktop preview (default)')
    preview.add_argument('--preview', action='store_true', help='Open a desktop preview on the Linux display')
    parser.set_defaults(preview=False)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18082)
    parser.add_argument('--cert', type=Path, default=os.environ.get('CLOUDXR_CERT_PATH'))
    parser.add_argument('--key', type=Path, default=os.environ.get('CLOUDXR_KEY_PATH'))
    parser.add_argument('--web-root', type=Path, default=WORK / 'web', help='The matching prebuilt measured web client')
    parser.add_argument('--profile', type=Path, default=MEASUREMENTS / 'profiles/linux-local.json')
    parser.add_argument('--device-profile', type=Path, default=MEASUREMENTS / 'profiles/client-desktop-iwer.json')
    parser.add_argument('--server-profile', type=Path, default=MEASUREMENTS / 'profiles/server-linux-native.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'measurements/linux-native')
    parser.add_argument('--sample-seconds', type=float, default=2)
    parser.add_argument('--warmup-seconds', type=float, default=5)
    parser.add_argument('--idle-timeout', type=float, default=45)
    parser.add_argument('--no-tls', action='store_true', help='Plain HTTP/WS even if the default certificate exists')
    parser.add_argument('--check', action='store_true', help='Check runtime startup and two host samples without a session')
    args = parser.parse_args(argv)
    if args.no_tls:
        args.cert = args.key = None
    elif args.cert is None and args.key is None:
        # The lab certificate created for this host; lets "--bind IP --port N" work without --cert/--key.
        tls_dir = Path.home() / '.config/cloudxr-lovr-sample/tls'
        if (tls_dir / 'server.pem').is_file() and (tls_dir / 'server-key.pem').is_file():
            args.cert, args.key = tls_dir / 'server.pem', tls_dir / 'server-key.pem'
    if platform.system() != 'Linux' or sys.version_info < (3, 10):
        parser.error('Use Linux with Python 3.10 or newer')
    if not (1 <= args.port <= 65535 and args.port != SIGNALING_PORT):
        parser.error(f'Use a web port in 1–65535 other than runtime signaling port {SIGNALING_PORT}')
    if not (all(collector.numeric(n) for n in [args.sample_seconds, args.warmup_seconds, args.idle_timeout])
            and args.sample_seconds >= 1 and 0 <= args.warmup_seconds <= 300 and args.idle_timeout >= 5):
        parser.error('Use sample interval >=1s, warmup 0–300s and idle timeout >=5s')

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    runtime, web = None, None
    try:
        if bool(args.cert) != bool(args.key):
            raise ValueError('--cert and --key must be provided together')
        if args.cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(args.cert, args.key)
        collector.validate_profile(load_json(args.profile))
        collector.validate_device(load_json(args.device_profile))
        server = load_json(args.server_profile)
        if not isinstance(server, dict) or not isinstance(server.get('id'), str) or not server['id']:
            raise ValueError('The server profile must be a JSON object with a non-empty id')
        web_build = validate_web_root(args.web_root)
        check_port(args.bind, args.port)
        check_port('0.0.0.0', SIGNALING_PORT)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as media:
            media.bind(('0.0.0.0', MEDIA_PORT))

        executable, library = BIN / 'lovr', BIN / 'libcloudxr.so'
        manifest = BIN / 'openxr_cloudxr.json'
        for file in (executable, library, manifest, BIN / 'nvidia.so', BIN / 'VERSION'):
            if not file.is_file():
                raise ValueError(f'Missing native build file {file}; run build.sh Release --without-cloudxrjs')
        versions = set((BIN / 'VERSION').read_text(encoding='utf-8-sig').split())
        if len(versions) != 1 or not re.fullmatch(r'6\.\d+\.\d+', next(iter(versions))):
            raise ValueError(f'Expected a CloudXR 6.x runtime; inspect {BIN / "VERSION"}')
        version = versions.pop()
        model = choose_model(EXAMPLE / 'models', args.model,
                             not args.check and sys.stdin.isatty() and sys.stdout.isatty())
        scene_hash = scene_sha256(EXAMPLE, model)
        runtime_args = ['--device-profile=auto-webrtc', '--direct-media', f'--model={model.name}']
        if not args.preview:
            runtime_args.append('--headless')
        build_config = re.search(r'^CMAKE_BUILD_TYPE:STRING=(.*)$',
                                 (ROOT / 'build/CMakeCache.txt').read_text(encoding='utf-8'), re.MULTILINE)
        cpu_name = re.search(r'^model name\s*:\s*(.+)$', Path('/proc/cpuinfo').read_text(encoding='utf-8'), re.MULTILINE)
        run = WORK / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        run.mkdir(mode=0o700, parents=True)
        log = run / 'lovr.log'

        with tempfile.TemporaryDirectory(prefix='cloudxr-') as socket_dir:
            env = {**os.environ, 'XR_RUNTIME_JSON': str(manifest), 'NV_CXR_OUTPUT_DIR': str(run),
                   'NV_CXR_FILE_LOGGING': 'true', 'NV_CXR_RUNTIME_DIR': socket_dir, 'XDG_RUNTIME_DIR': socket_dir,
                   'XRT_NO_STDIN': 'true', 'LD_LIBRARY_PATH': str(BIN)}
            env.pop('CLOUDXR_CERT_PATH', None)
            env.pop('CLOUDXR_KEY_PATH', None)
            try:
                with log.open('wb') as stream:
                    runtime = subprocess.Popen(['stdbuf', '-oL', '-eL', str(executable), str(EXAMPLE), *runtime_args],
                                               cwd=BIN, env=env, stdin=subprocess.DEVNULL, stdout=stream,
                                               stderr=subprocess.STDOUT, start_new_session=True)
                scheme = 'https' if args.cert else 'http'
                print(f'Scene: {model.name}\nEndpoint: {scheme}://{args.bind}:{args.port}/ (media UDP {MEDIA_PORT})\n'
                      f'Network profile: {args.profile}\nDevice profile: {args.device_profile}\n'
                      f'LÖVR PID: {runtime.pid}\nRuntime log: {log}', flush=True)
                wait_runtime(runtime, log, version)
                probe = LinuxProbe(runtime.pid)
                server.update(backend='native-linux', platform='Linux', osVersion=platform.platform(),
                              distribution=platform.freedesktop_os_release().get('PRETTY_NAME'),
                              hostname=socket.gethostname(), logicalCpuCount=os.cpu_count(),
                              processorName=cpu_name[1] if cpu_name else None,
                              runtimeVersion=version, buildConfig=build_config[1] if build_config else None,
                              runtimeSignalingPort=SIGNALING_PORT, runtimeSignalingTls=False,
                              clientSignalingPort=args.port if args.cert else SIGNALING_PORT,
                              signalingTransport='python-wss-to-local-ws' if args.cert else 'direct-ws',
                              mediaPort=MEDIA_PORT, mediaIceEnabled=False, runtimePid=runtime.pid,
                              runtimeExecutable=str(executable), runtimeArgs=runtime_args,
                              runtimeExeSha256=sha256(executable), cloudxrSoSha256=sha256(library),
                              sceneModel=model.name, sceneSha256=scene_hash, measurementWebBuild=web_build,
                              gpuInventory=probe.gpu())
                profile_path = run / 'server.json'
                write_json(profile_path, server)
                if args.check:
                    samples = [probe.sample()]
                    time.sleep(args.sample_seconds)
                    samples.append(probe.sample())
                    report = WORK / 'last-check.json'
                    write_json(report, {'serverProfile': server, 'samples': samples})
                    last = samples[-1]
                    if (not last['gpu']['available'] or not last['process']['available']
                            or last['process']['metrics']['cpuPercent'] is None):
                        raise ValueError(f'Host diagnostics incomplete; inspect {report}')
                    print(f'Runtime, GPU and process CPU/RAM observations passed. Diagnostics: {report}', flush=True)
                    return 0

                command = [sys.executable, '-B', str(MEASUREMENTS / 'collector.py'), '--probe-backend', 'native-linux',
                           '--runtime-pid', str(runtime.pid), '--bind', args.bind, '--port', str(args.port),
                           '--output', str(args.output), '--profile', str(args.profile),
                           '--device-profile', str(args.device_profile), '--server-profile', str(profile_path),
                           '--web-root', str(args.web_root), '--sample-seconds', str(args.sample_seconds),
                           '--warmup-seconds', str(args.warmup_seconds), '--idle-timeout', str(args.idle_timeout)]
                if args.cert:
                    command += ['--cert', str(args.cert), '--key', str(args.key),
                                '--native-signaling-port', str(SIGNALING_PORT)]
                web = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
                while web.poll() is None:
                    try:
                        code = runtime.wait(timeout=.5)
                    except subprocess.TimeoutExpired:
                        continue
                    raise ValueError(f'LÖVR exited with code {code}; inspect {log}')
                return web.returncode
            finally:
                stop(web, timeout=25)
                stop(runtime, timeout=5)
    except (OSError, ValueError, collector.RequestError) as error:
        parser.exit(1, f'Native Linux measurements failed: {error}\n')
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
