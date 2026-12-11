#!/usr/bin/env python3
"""Run native Windows CloudXR with the shared Magnum Python measurement collector."""
# SPDX-License-Identifier: MIT
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import socket
import ssl
import subprocess
import sys
import time

from prepare_client import WORK, prepare
from measurement_common import (DEFAULT_MODEL, EXAMPLE, MEASUREMENTS, ROOT, SDK_VERSION, check_port,
                                choose_model, load_json, port_open, scene_sha256, sha256, validate_web_root)

sys.path.insert(0, str(MEASUREMENTS))
import collector
from windows_probe import WindowsProbe, read_process

def wait_runtime(process, port, log_path, timeout=30):
    """Require completed SDK startup, not the temporary listener opened during init."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ValueError(f'LÖVR exited with code {process.returncode}; inspect {log_path}')
        text = log_path.read_text(encoding='utf-8', errors='replace')
        match = re.search(r'logFile:\s*([^\r\n]+)', text)
        if match:
            engine_log = Path(match.group(1).strip())
            if engine_log.is_file():
                engine = engine_log.read_text(encoding='utf-8', errors='replace')
                if 'Runtime service has failed to start.' in engine:
                    raise ValueError(f'CloudXR runtime startup failed; inspect {engine_log}')
                if 'Runtime is now running and accepting connections' in engine and port_open(port):
                    return engine_log
        time.sleep(.2)
    raise ValueError(f'CloudXR did not listen on port {port} within {timeout}s; inspect {log_path}')


def make_server_profile(args, pid, executable, runtime_args, model, scene_hash):
    """Keep deployment/hardware identity collector-owned and separate from the network."""
    profile = load_json(args.server_profile)
    if not isinstance(profile, dict) or not isinstance(profile.get('id'), str) or not profile['id']:
        raise ValueError('The server profile must be a JSON object with a non-empty id')
    profile.update({'backend': 'native-windows', 'platform': 'Windows', 'osVersion': platform.platform(),
                    'hostname': socket.gethostname(), 'logicalCpuCount': os.cpu_count(),
                    'runtimeVersion': args.runtime_version, 'clientSdkVersion': SDK_VERSION,
                    'buildConfig': args.build_config,
                    'runtimeSignalingPort': 49100, 'runtimeSignalingTls': False,
                    'clientSignalingPort': args.port if args.cert else 49100,
                    'signalingTransport': 'python-wss-to-local-ws' if args.cert else 'direct-ws',
                    'runtimePid': pid, 'runtimeExecutable': str(executable), 'runtimeArgs': runtime_args,
                    'runtimeExeSha256': sha256(executable),
                    'cloudxrDllSha256': sha256(executable.with_name('cloudxr.dll')),
                    'sceneModel': model.name if model else None, 'sceneSha256': scene_hash,
                    'measurementWebBuild': validate_web_root(args.web_root)})
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
            profile['processorName'] = winreg.QueryValueEx(key, 'ProcessorNameString')[0].strip()
    except (OSError, ImportError):
        profile['processorName'] = None
    profile['gpuInventory'] = WindowsProbe(pid).gpu()
    return profile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--measurements', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--build-config', choices=['Release', 'Debug', 'RelWithDebInfo', 'MinSizeRel'], default='Release')
    parser.add_argument('--runtime-pid', type=int, help='Attach to an already running LÖVR process instead of starting one')
    parser.add_argument('--headless', action='store_true', help='Run the native renderer without the desktop preview window')
    parser.add_argument('--model', help='GLB or OBJ filename from the example models directory')
    parser.add_argument('--runtime-arg', action='append', default=[], help='Extra LÖVR argument, e.g. --runtime-arg=--mic-demo')
    parser.add_argument('--profile', type=Path, default=MEASUREMENTS / 'profiles/windows-local.json')
    parser.add_argument('--device-profile', type=Path, default=MEASUREMENTS / 'profiles/client-desktop-iwer.json')
    parser.add_argument('--server-profile', type=Path, default=MEASUREMENTS / 'profiles/server-windows-native.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'measurements/windows-native')
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18082)
    parser.add_argument('--sample-seconds', type=float, default=2)
    parser.add_argument('--warmup-seconds', type=float, default=5)
    parser.add_argument('--idle-timeout', type=float, default=45)
    parser.add_argument('--tailscale-peer', help='Optional client IP for the native Tailscale status probe')
    parser.add_argument('--cert', type=Path, default=os.environ.get('CLOUDXR_CERT_PATH'), help='PEM certificate for the Python HTTPS/WSS endpoint')
    parser.add_argument('--key', type=Path, default=os.environ.get('CLOUDXR_KEY_PATH'), help='Matching PEM private key')
    parser.add_argument('--web-root', type=Path, help='Use a matching, already built measurement web client')
    parser.add_argument('--prepare-only', action='store_true', help='Prepare/import the measured client without starting CloudXR')
    parser.add_argument('--check', action='store_true', help='Check native startup and two host samples; no measurement sessions')
    args = parser.parse_args(argv)
    if sys.version_info < (3, 10) or os.name != 'nt':
        parser.error('Use Windows with Python 3.10 or newer')
    if not (all(collector.numeric(value) for value in [args.sample_seconds, args.idle_timeout, args.warmup_seconds])
            and 1 <= args.port <= 65535 and args.sample_seconds >= 1 and args.idle_timeout >= 5
            and 0 <= args.warmup_seconds <= 300):
        parser.error('Use port 1–65535, sample interval >=1s, idle timeout >=5s and warmup 0–300s')
    if args.runtime_pid is not None and args.runtime_pid <= 0:
        parser.error('--runtime-pid must be positive')
    if args.runtime_pid is not None and args.model is not None:
        parser.error('--model can only be used when starting a new runtime')
    if any(value == '--model' or value.startswith('--model=') for value in args.runtime_arg):
        parser.error('Use --model to choose the scene model')
    owned_process, runtime_log = None, None
    try:
        collector.validate_profile(load_json(args.profile))
        collector.validate_device(load_json(args.device_profile))
        if bool(args.cert) != bool(args.key):
            raise ValueError('--cert and --key must be provided together')
        if args.cert:
            args.cert, args.key = args.cert.resolve(), args.key.resolve()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.cert, args.key)
        if args.web_root:
            args.web_root = args.web_root.resolve()
            validate_web_root(args.web_root)
        else:
            args.web_root = prepare()
        if args.prepare_only:
            return 0
        check_port(args.bind, args.port)
        executable = ROOT / 'build' / args.build_config / 'lovr.exe'
        for filename in ['lovr.exe', 'cloudxr.dll', 'openxr_cloudxr.json']:
            if not executable.with_name(filename).is_file():
                raise ValueError(f'Missing native build file {executable.with_name(filename)}; run build.bat {args.build_config} first')
        version_file = executable.with_name('VERSION')
        versions = version_file.read_text(encoding='utf-8-sig').split() if version_file.is_file() else []
        # The runtime (6.2.x) and the measured CloudXR.js client (SDK_VERSION) are versioned
        # separately, as in native/linux/run_measurements.py; the actual runtime version is recorded.
        if len(set(versions)) != 1 or not re.fullmatch(r'6\.\d+\.\d+', versions[0]):
            raise ValueError(f'Expected a CloudXR 6.x runtime; inspect {version_file}')
        args.runtime_version = versions[0]
        runtime_args = ['--device-profile=auto-webrtc'] + (['--headless'] if args.headless else []) + args.runtime_arg
        run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        WORK.mkdir(parents=True, exist_ok=True)
        # Native TLS changes the transport on auto-webrtc's existing port.
        # 48322 is the web sample's HTTPS default, not this runtime's WSS port.
        runtime_port = 49100
        model = None
        if args.runtime_pid:
            snapshot = read_process(args.runtime_pid)
            if Path(snapshot['executable']).resolve() != executable.resolve():
                raise ValueError('--runtime-pid must identify this checkout\'s selected LÖVR build')
            if not port_open(runtime_port):
                raise ValueError(f'The existing CloudXR runtime is not listening on {runtime_port}')
            pid = args.runtime_pid
            runtime_args = None  # The launcher cannot prove an attached process's flags.
            scene_hash = scene_sha256(EXAMPLE)
        else:
            interactive = not args.check and sys.stdin.isatty() and sys.stdout.isatty()
            model = choose_model(EXAMPLE / 'models', args.model, interactive)
            scene_hash = scene_sha256(EXAMPLE, model)
            print(f'Scene model: {model.name}', flush=True)
            runtime_args.append(f'--model={model.name}')
            if port_open(runtime_port):
                raise ValueError('CloudXR signaling port is already occupied; stop your runtime or use --runtime-pid <LOVR_PID>')
            log_path = WORK / f'runtime-{run_id}.log'
            runtime_log = log_path.open('wb')
            environment = {**os.environ, 'XR_RUNTIME_JSON': str(executable.with_name('openxr_cloudxr.json'))}
            # Python terminates HTTPS/WSS; the fixed local backend uses plain WS.
            environment.pop('CLOUDXR_CERT_PATH', None)
            environment.pop('CLOUDXR_KEY_PATH', None)
            owned_process = subprocess.Popen([str(executable), str(EXAMPLE), *runtime_args],
                cwd=executable.parent, env=environment, stdin=subprocess.DEVNULL, stdout=runtime_log,
                stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
            pid = owned_process.pid
            print(f'Native LÖVR PID: {pid}\nRuntime log: {log_path}', flush=True)
            wait_runtime(owned_process, runtime_port, log_path)
        profile = make_server_profile(args, pid, executable, runtime_args, model, scene_hash)
        profile_path = WORK / f'server-{run_id}.json'
        profile_path.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        if args.check:
            probe = WindowsProbe(pid, args.tailscale_peer)
            samples = [probe.sample()]
            time.sleep(args.sample_seconds)
            samples.append(probe.sample())
            report = WORK / 'last-check.json'
            report.write_text(json.dumps({'serverProfile': profile, 'samples': samples}, indent=2,
                                        ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')
            print(f'Native diagnostics: {report}', flush=True)
            last = samples[-1]
            if (not last['process']['available'] or last['process'].get('metrics', {}).get('cpuPercent') is None
                    or not last['gpu']['available'] or (args.tailscale_peer and not last['tailscale']['available'])):
                raise ValueError('Host diagnostics incomplete; inspect last-check.json')
            print('Native runtime, process CPU/RAM and GPU observations passed. No stream performance was measured.', flush=True)
            return 0
        collector_args = ['--bind', args.bind, '--port', str(args.port), '--output', str(args.output.resolve()),
                          '--profile', str(args.profile.resolve()), '--device-profile', str(args.device_profile.resolve()),
                          '--server-profile', str(profile_path), '--web-root', str(args.web_root),
                          '--probe-backend', 'native-windows', '--runtime-pid', str(pid),
                          '--sample-seconds', str(args.sample_seconds), '--warmup-seconds', str(args.warmup_seconds),
                          '--idle-timeout', str(args.idle_timeout)]
        if args.tailscale_peer:
            collector_args += ['--tailscale-peer', args.tailscale_peer]
        if args.cert:
            collector_args += ['--cert', str(args.cert), '--key', str(args.key), '--native-signaling-port', '49100']
        scheme = 'https' if args.cert else 'http'
        print(f'Measurement page: {scheme}://localhost:{args.port}/\nServer profile: {profile["id"]}\n'
              f'Data: {args.output.resolve()}\nDisconnect the client before stopping with Ctrl+C.', flush=True)
        collector.main(collector_args)
        return 0
    except (OSError, ValueError, collector.RequestError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Native measurements failed: {error}\n')
    except KeyboardInterrupt:
        return 130
    finally:
        # Only terminate a process created here; attached runtime ownership stays with the user.
        if owned_process is not None and owned_process.poll() is None:
            owned_process.terminate()
            try:
                owned_process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                owned_process.kill()
                owned_process.wait(timeout=5)
        if runtime_log is not None:
            runtime_log.close()


if __name__ == '__main__':
    sys.exit(main())
