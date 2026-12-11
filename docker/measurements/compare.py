#!/usr/bin/env python3
"""Export one comparison CSV row per real session, without pooling unlike setups."""
# SPDX-License-Identifier: MIT
import argparse
import csv
import json
from pathlib import Path


def main(argv=None):
    """Keep configurations and sample counts beside every reported result."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='Directory containing session directories')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--recursive', action='store_true', help='Include nested native/imported server-profile directories')
    args = parser.parse_args(argv)
    rows = []
    for path in sorted(args.root.glob('**/summary.json' if args.recursive else '*/summary.json')):
        summary = json.loads(path.read_text(encoding='utf-8'))
        metadata = json.loads(path.with_name('metadata.json').read_text(encoding='utf-8'))
        profile, stream, metrics = summary['networkProfile'], metadata.get('streamOptions', {}), summary['metrics']
        device = metadata.get('deviceProfile', {})
        server = metadata.get('serverProfile', {})
        backends = summary.get('coverage', {}).get('serverProbeBackends',
                    summary.get('coverage', {}).get('serverContainerBackends', []))
        runtime_cpu = metrics.get('serverRuntimeCpuPercent', metrics.get('serverContainerCpuPercent', {}))
        row = {'sessionId': summary['sessionId'], 'status': summary['status'],
               'syntheticInput': bool(metadata.get('build', {}).get('smokeSimulation')),
               'sdkVersion': metadata.get('build', {}).get('sdkVersion'),
               'sampleRevision': metadata.get('build', {}).get('sampleRevision'),
               'measurementClientSha256': metadata.get('build', {}).get('measurementClientSha256'),
               'serverProfileId': server.get('id'), 'serverProfileLabel': server.get('label'),
               'serverBackend': server.get('backend') or ';'.join(backends),
               'serverPlatform': server.get('platform'), 'runtimeVersion': server.get('runtimeVersion'),
               'serverProcessorName': server.get('processorName'),
               'signalingTransport': server.get('signalingTransport'),
               'runtimeBuildConfig': server.get('buildConfig'), 'sceneModel': server.get('sceneModel'),
               'sceneSha256': server.get('sceneSha256'),
               'label': profile.get('label'), 'access': profile.get('access'), 'vpn': profile.get('vpn'),
               'serverLocation': profile.get('serverLocation'), 'clientLabel': profile.get('clientLabel'),
               'pathDescription': profile.get('pathDescription'),
               'deviceKind': device.get('kind'), 'deviceModel': device.get('model'),
               'osVersion': device.get('osVersion'), 'browserLabel': device.get('browserLabel'),
               'iwerPresent': metadata.get('client', {}).get('iwerPresent'),
               'observedXrMode': metadata.get('client', {}).get('xrSession', {}).get('requestedMode'),
               'codec': stream.get('codec'), 'perEyeWidth': stream.get('perEyeWidth'),
               'perEyeHeight': stream.get('perEyeHeight'), 'requestedFps': stream.get('deviceFrameRate'),
               'maxBitrateKbps': stream.get('maxStreamingBitrateKbps'),
               'observedSeconds': summary['stream']['observedWindowSeconds'],
               'receivedFps': metrics['receivedFps'], 'packetLossPercent': metrics['packetLossPercent'],
               'poseToRenderMsP95': metrics['poseToRenderMs']['p95'],
               'poseSamples': metrics['poseToRenderMs']['samples'],
               'rttMsP95': metrics['rttMs']['p95'], 'jitterMsP95': metrics['rtpJitterMs']['p95'],
               'meanVideoPayloadMbps': metrics['videoPayloadMbps']['mean'],
               'serverRuntimeCpuPercentMean': runtime_cpu.get('mean'),
               'serverRuntimeCpuPercentP95': runtime_cpu.get('p95'),
               'serverGpuUtilizationPercentMean': metrics.get('serverGpuUtilizationPercent', {}).get('mean'),
               'serverEncoderUtilizationPercentMean': metrics.get('serverEncoderUtilizationPercent', {}).get('mean'),
               'serverProcessWorkingSetMiBMean': metrics.get('serverProcessWorkingSetMiB', {}).get('mean'),
               'serverSamples': summary.get('coverage', {}).get('serverSamples'),
               'issues': '; '.join(summary['issues'])}
        rows.append(row)
    if not rows:
        parser.error('No exported session summaries found')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader(); writer.writerows(rows)
    print(args.output.resolve())


if __name__ == '__main__':
    main()
