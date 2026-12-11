"""CloudXR measurement definitions, offline analysis and portable report exports."""
# SPDX-License-Identifier: MIT
import csv
import html
import json
import math
from pathlib import Path

SCHEMA_VERSION = 1
METRIC_DEFINITIONS = {
    'receivedFps': 'CloudXR valid-frame counter delta / observed seconds; not display FPS.',
    'renderCallsPerSecond': 'Successful CloudXR render() calls / observed seconds; frames may repeat.',
    'poseToRenderMs': 'SDK pose send to rendering of its returned frame; not optical motion-to-photon.',
    'rttMs': 'WebRTC selected candidate-pair RTT, seconds converted to milliseconds.',
    'rtpJitterMs': 'Inbound video RTP interarrival jitter, seconds converted to milliseconds.',
    'videoPayloadMbps': 'Inbound video RTP bytesReceived delta, including retransmissions; no IP/VPN headers.',
    'packetLossPercent': '100 * delta packetsLost / (delta packetsReceived + delta packetsLost). Signed raw counters retained.',
    'framesDropped': 'WebRTC receiver drops; not all server-side or WebXR compositor losses.',
    'decodeMs': '1000 * delta totalDecodeTime / delta framesDecoded.',
    'jitterBufferMs': '1000 * delta jitterBufferDelay / delta jitterBufferEmittedCount.',
    'freezeCount': 'WebRTC receiver freeze counter; custom WebXR display freezes can differ.',
    'qp': 'Codec-dependent quantizer indication; not an objective visual-quality score.',
    'newFrameObservationIntervalMs': 'Time between observations of distinct SDK frame counts; includes client scheduling, not pure network jitter.',
    'serverGpuUtilizationPercent': 'Whole-GPU utilization samples, possibly including other workloads/devices.',
    'serverEncoderUtilizationPercent': 'Whole-GPU video encoder utilization samples; not per-frame encode latency.',
    'serverGpuMemoryMiB': 'GPU memory use in MiB; scope is the entire device.',
    'serverContainerCpuPercent': 'Runtime container CPU utilization, 100% per core; Docker stats or Kubernetes cgroup counter deltas. Includes probe processes executed inside the container.',
    'serverProcessCpuPercent': 'Native LÖVR process CPU time delta / monotonic interval, 100% per core; includes CloudXR runtime libraries.',
    'serverProcessWorkingSetMiB': 'Native LÖVR resident working set in MiB; includes shared pages. Not equivalent to container memory accounting.',
    'serverProcessPrivateMiB': 'Native LÖVR private committed memory in MiB; not necessarily resident RAM.',
    'serverRuntimeCpuPercent': 'Runtime CPU utilization, 100% per core. Scope: native LÖVR process or runtime container; inspect serverProfile and coverage.',
}


def numeric(value):
    """Accept finite numeric measurements, excluding booleans and missing values."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def distribution(values):
    """Describe observed samples using nearest-rank percentiles without filling gaps."""
    values = sorted(value for value in values if numeric(value))
    if not values:
        return {'samples': 0, 'mean': None, 'min': None, 'p50': None,
                'p95': None, 'p99': None, 'max': None}
    result = {'samples': len(values), 'mean': math.fsum(values) / len(values),
              'min': values[0], 'max': values[-1]}
    for label, fraction in [('p50', .5), ('p95', .95), ('p99', .99)]:
        result[label] = values[max(0, math.ceil(len(values) * fraction) - 1)]
    return result


def counter_delta(previous, current, field, issues):
    """Reject absent or reset counters; loss corrections are retained in raw data."""
    a, b = previous.get(field), current.get(field)
    if not numeric(a) or not numeric(b):
        return None
    if b < a:
        issues.add('Counter decreased: ' + field)
        return None
    return b - a


def analyze(metadata, records, server_samples, status, reason):
    """Summarize a session, retaining the distinction between samples and estimates."""
    records = sorted(records, key=lambda record: record['tMs'])
    issues = set()
    events = [record for record in records if record['type'] == 'event']
    started = next((record['tMs'] for record in events if record.get('name') == 'stream_started'), None)
    ended = next((record['tMs'] for record in reversed(events) if record.get('name') == 'stream_stopped'), None)
    last_t = max((record['tMs'] for record in records), default=0)
    end_t = ended if numeric(ended) else last_t
    warmup_ms = metadata.get('settings', {}).get('warmupSeconds', 5) * 1000
    cutoff = (started or 0) + warmup_ms
    samples = [record for record in records if cutoff <= record['tMs'] <= end_t]
    first_frame = next((record['tMs'] for record in records
                        if record['type'] == 'sdk' and
                        record.get('metrics', {}).get('streaming.frame_count', 0) > 0), None)
    heartbeats = [record for record in samples if record['type'] == 'heartbeat']
    counter_heartbeats = [record for record in heartbeats if numeric(record.get('validFramesReceived'))]
    pose = [record['metrics'].get('render.pose_to_render_time') for record in samples
            if record['type'] == 'sdk']
    render_fps = [record['metrics'].get('render.framerate') for record in samples
                  if record['type'] == 'sdk']
    received = render_calls = tracking = duration = None
    if len(heartbeats) >= 2:
        # Initial SDK counters are absent before the first frame; do not turn them into zero.
        window = counter_heartbeats if len(counter_heartbeats) >= 2 else heartbeats
        a, b = window[0], window[-1]
        duration = (b['tMs'] - a['tMs']) / 1000
        received = counter_delta(a, b, 'validFramesReceived', issues)
        render_calls = counter_delta(a, b, 'renderCompleted', issues)
        tracking = counter_delta(a, b, 'trackingAccepted', issues)
        for field in ['validFramesReceived', 'renderCompleted', 'trackingAccepted']:
            for previous, current in zip(window, window[1:]):
                counter_delta(previous, current, field, issues)
        if 'Counter decreased: validFramesReceived' in issues:
            received = None
        if 'Counter decreased: renderCompleted' in issues:
            render_calls = None
        if 'Counter decreased: trackingAccepted' in issues:
            tracking = None
    if started is None:
        issues.add('No stream-start event observed')
    if len(heartbeats) < 2:
        issues.add('Insufficient post-warmup heartbeat samples')
    elif len(counter_heartbeats) < 2:
        issues.add('Insufficient valid SDK frame-counter samples')

    # Preserve stream IDs so replacement tracks never create false byte/count deltas.
    previous_stats = {}
    totals = {key: None for key in ['packetsReceived', 'packetsLost', 'framesReceived',
              'framesDecoded', 'framesDropped', 'freezeCount', 'totalFreezesDuration',
              'nackCount', 'pliCount', 'firCount', 'bytesReceived']}
    network_series = []
    rtt_values, jitter_values, decode_values, buffer_values, qp_values = [], [], [], [], []
    for record in samples:
        if record['type'] != 'webrtc':
            continue
        stats = record.get('stats', [])
        selected = {stat.get('selectedCandidatePairId') for stat in stats if stat.get('type') == 'transport'}
        rtts = [stat.get('currentRoundTripTime') * 1000 for stat in stats
                if stat.get('type') == 'candidate-pair' and stat.get('id') in selected
                and numeric(stat.get('currentRoundTripTime'))]
        rtt = max(rtts) if rtts else None
        if rtt is not None:
            rtt_values.append(rtt)
        point = {'elapsedSeconds': record['tMs'] / 1000, 'rttMs': rtt,
                 'rtpJitterMs': None, 'videoPayloadMbps': None, 'packetLossPercent': None}
        bitrates, jitters = [], []
        interval_received = interval_lost = 0
        loss_available = False
        for stat in stats:
            if stat.get('type') != 'inbound-rtp' or stat.get('kind', stat.get('mediaType')) != 'video':
                continue
            if numeric(stat.get('jitter')):
                jitters.append(stat['jitter'] * 1000)
                jitter_values.append(stat['jitter'] * 1000)
            key = stat.get('id')
            previous = previous_stats.get(key)
            previous_stats[key] = stat
            if not previous:
                continue
            dt_ms = stat.get('timestamp', 0) - previous.get('timestamp', 0)
            if dt_ms <= 0:
                continue
            deltas = {field: counter_delta(previous, stat, field, issues) for field in totals}
            for field, value in deltas.items():
                if value is not None:
                    totals[field] = (totals[field] or 0) + value
            if deltas['bytesReceived'] is not None:
                bitrates.append(8 * deltas['bytesReceived'] / dt_ms / 1000)
            if deltas['packetsReceived'] is not None and deltas['packetsLost'] is not None:
                interval_received += deltas['packetsReceived']
                interval_lost += deltas['packetsLost']
                loss_available = True
            for total_field, count_field, target in [
                ('totalDecodeTime', 'framesDecoded', decode_values),
                ('jitterBufferDelay', 'jitterBufferEmittedCount', buffer_values),
                ('qpSum', 'framesDecoded', qp_values),
            ]:
                numerator = counter_delta(previous, stat, total_field, issues)
                denominator = counter_delta(previous, stat, count_field, issues)
                if numerator is not None and denominator and denominator > 0:
                    target.append(numerator / denominator * (1 if total_field == 'qpSum' else 1000))
        if bitrates:
            point['videoPayloadMbps'] = math.fsum(bitrates)
        if jitters:
            point['rtpJitterMs'] = max(jitters)
        if loss_available and interval_received + interval_lost > 0:
            point['packetLossPercent'] = 100 * interval_lost / (interval_received + interval_lost)
        network_series.append(point)

    # A decreasing packetsLost counter can be a late-packet correction, not an SDK reset.
    loss_valid = not any('packetsLost' in issue or 'packetsReceived' in issue for issue in issues)
    total_packets = ((totals['packetsReceived'] or 0) + (totals['packetsLost'] or 0))
    loss_percent = (100 * totals['packetsLost'] / total_packets
                    if loss_valid and totals['packetsLost'] is not None and
                    totals['packetsReceived'] is not None and total_packets > 0 else None)
    timeline = []
    for previous, current in zip(heartbeats, heartbeats[1:]):
        dt = (current['tMs'] - previous['tMs']) / 1000
        frames = counter_delta(previous, current, 'validFramesReceived', issues)
        timeline.append({'elapsedSeconds': current['tMs'] / 1000,
                         'receivedFps': frames / dt if frames is not None and dt > 0 else None,
                         'lastFrameAgeMs': current.get('lastFrameAgeMs'),
                         'visibility': current.get('visibility')})
    if any(record.get('visibility') == 'hidden' and record.get('xrVisibility') not in ['visible', 'visible-blurred']
           for record in heartbeats):
        issues.add('Browser document was hidden during measurement')
    if any(record['type'] == 'event' and record.get('name') == 'records_dropped' for record in records):
        issues.add('Client measurement records were dropped; inspect events')
    vpn_types = sorted({sample.get('tailscale', {}).get('connectionType') for sample in server_samples
                        if sample.get('tailscale', {}).get('connectionType')})
    if len(vpn_types) > 1:
        issues.add('Tailscale connection type changed; inspect server-metrics.jsonl')
    if metadata.get('client', {}).get('iwerPresent') and metadata.get('deviceProfile', {}).get('kind') in ['phone', 'headset']:
        issues.add('Declared physical client used IWER emulation; do not pool with native-device runs')
    for event in metadata.get('collectorEvents', []):
        issues.add('Collector lifecycle: ' + event['name'])
    frame_observations = []
    previous_count = previous_frame_t = None
    for record in samples:
        count = record.get('metrics', {}).get('streaming.frame_count') if record['type'] == 'sdk' else None
        if numeric(count) and count != previous_count:
            if previous_frame_t is not None and previous_count is not None and count > previous_count:
                frame_observations.append(record['tMs'] - previous_frame_t)
            previous_frame_t, previous_count = record['tMs'], count
    gpu_utilization, encoder_utilization, gpu_memory, cpu_utilization = [], [], [], []
    process_cpu, process_working_set, process_private, runtime_cpu = [], [], [], []
    for sample in server_samples:
        for device in sample.get('gpu', {}).get('devices', []):
            for field, target in [('utilization.gpu', gpu_utilization), ('utilization.encoder', encoder_utilization),
                                  ('memory.used', gpu_memory)]:
                try:
                    value = float(device.get(field, ''))
                    if numeric(value): target.append(value)
                except (TypeError, ValueError):
                    pass
        container = sample.get('container', {})
        cpu = container.get('metrics', {}).get('cpuPercent')
        if numeric(cpu):
            cpu_utilization.append(cpu)
            runtime_cpu.append(cpu)
        else:
            cpu = (container.get('stats') or {}).get('CPUPerc', '')
            try:
                if isinstance(cpu, str) and cpu.endswith('%') and numeric(float(cpu[:-1])):
                    cpu_utilization.append(float(cpu[:-1]))
                    runtime_cpu.append(float(cpu[:-1]))
            except ValueError:
                pass
        process = sample.get('process', {})
        if process.get('available'):
            metrics = process.get('metrics', {})
            if numeric(metrics.get('cpuPercent')):
                process_cpu.append(metrics['cpuPercent'])
                runtime_cpu.append(metrics['cpuPercent'])
            for field, target in [('memoryWorkingSetBytes', process_working_set),
                                  ('memoryPrivateBytes', process_private)]:
                if numeric(metrics.get(field)):
                    target.append(metrics[field] / 1024 ** 2)
    result = {
        'schemaVersion': SCHEMA_VERSION, 'sessionId': metadata['sessionId'],
        'status': status, 'reason': reason, 'networkProfile': metadata.get('networkProfile', {}),
        'deviceProfile': metadata.get('deviceProfile', {}),
        'serverProfile': metadata.get('serverProfile', {}),
        'clientRuntime': next((record for record in records if record['type'] == 'observation'
                               and record.get('source') == 'actual-xr-runtime'), None),
        'stream': {'startedAtElapsedMs': started, 'firstValidFrameElapsedMs': first_frame,
                   'startupMs': first_frame, 'streamDurationSeconds':
                   (end_t - started) / 1000 if started is not None else None,
                   'warmupSeconds': warmup_ms / 1000, 'observedWindowSeconds': duration},
        'metrics': {
            'receivedFps': received / duration if received is not None and duration and duration > 0 else None,
            'validFramesReceived': received,
            'renderCallsPerSecond': render_calls / duration if render_calls is not None and duration and duration > 0 else None,
            'trackingAcceptedPerSecond': tracking / duration if tracking is not None and duration and duration > 0 else None,
            'poseToRenderMs': distribution(pose), 'sdkRenderFps': distribution(render_fps),
            'newFrameObservationIntervalMs': distribution(frame_observations),
            'rttMs': distribution(rtt_values), 'rtpJitterMs': distribution(jitter_values),
            'videoPayloadMbps': distribution(point['videoPayloadMbps'] for point in network_series),
            'packetLossPercent': loss_percent, 'receiverCounters': totals,
            'decodeMs': distribution(decode_values), 'jitterBufferMs': distribution(buffer_values),
            'qp': distribution(qp_values),
            'serverGpuUtilizationPercent': distribution(gpu_utilization),
            'serverEncoderUtilizationPercent': distribution(encoder_utilization),
            'serverGpuMemoryMiB': distribution(gpu_memory),
            'serverContainerCpuPercent': distribution(cpu_utilization),
            'serverProcessCpuPercent': distribution(process_cpu),
            'serverProcessWorkingSetMiB': distribution(process_working_set),
            'serverProcessPrivateMiB': distribution(process_private),
            'serverRuntimeCpuPercent': distribution(runtime_cpu),
            'maxObservedFrameAgeMs': max((h['lastFrameAgeMs'] for h in heartbeats
                                         if numeric(h.get('lastFrameAgeMs'))), default=None),
        },
        'coverage': {'clientRecords': len(records), 'postWarmupHeartbeats': len(heartbeats),
                     'syntheticInput': bool(metadata.get('build', {}).get('smokeSimulation')),
                     'serverSamples': len(server_samples), 'webrtcReports': len(network_series),
                     'serverProbeBackends': sorted({sample.get('probeBackend', 'docker') for sample in server_samples}),
                     'serverContainerBackends': sorted({sample.get('container', {}).get('backend', 'docker')
                                                        for sample in server_samples if sample.get('container', {}).get('available')}),
                     'attachedObservations': sum(record['type'] == 'observation' for record in records),
                     'tailscaleConnectionTypes': vpn_types,
                     'opticalMotionToPhotonMeasured': False, 'referenceImageQualityMeasured': False,
                     'radioMeasurementsVerified': False},
        'issues': sorted(issues), 'definitions': METRIC_DEFINITIONS,
        'percentileMethod': 'Nearest rank over observed samples; no interpolation or gap filling.',
        'samplingNote': 'Decode/buffer/QP distributions contain interval averages; SDK pose latency contains callback samples.',
        'hostSamplingNote': 'Host observations cover the collecting session, including warmup; clocks are not used to derive client/server one-way latency.',
    }
    return result, timeline, network_series


def atomic_text(path, text):
    """Replace a derived file without exposing half-written exports."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8', newline='\n') as output:
        output.write(text)
    temporary.replace(path)


def render_report(metadata, summary):
    """Create a self-contained HTML report with explicit availability and definitions."""
    def display(value):
        if value is None:
            return 'N/A'
        return f'{value:.3f}' if isinstance(value, float) else str(value)

    rows = []
    for key, value in summary['metrics'].items():
        if isinstance(value, dict) and 'samples' in value:
            shown = ', '.join(f'{label}: {display(value[label])}' for label in ['samples', 'mean', 'p50', 'p95', 'p99', 'max'])
        elif isinstance(value, dict):
            shown = ', '.join(f'{name}: {display(number)}' for name, number in value.items())
        else:
            shown = display(value)
        rows.append('<tr><th>' + html.escape(key) + '</th><td>' + html.escape(shown) + '</td></tr>')
    files = ['metadata.json', 'summary.json', 'client-metrics.jsonl', 'server-metrics.jsonl',
             'events.jsonl', 'observations.jsonl', 'frames.csv', 'network.csv']
    links = ' · '.join(f'<a href="{name}">{name}</a>' for name in files)
    profile = html.escape(json.dumps(metadata.get('networkProfile', {}), indent=2, ensure_ascii=False))
    device = html.escape(json.dumps(metadata.get('deviceProfile', {}), indent=2, ensure_ascii=False))
    server = html.escape(json.dumps(metadata.get('serverProfile', {}), indent=2, ensure_ascii=False))
    issues = ''.join('<li>' + html.escape(issue) + '</li>' for issue in summary['issues'])
    definitions = ''.join('<dt>' + html.escape(key) + '</dt><dd>' + html.escape(value) + '</dd>'
                          for key, value in METRIC_DEFINITIONS.items())
    simulation = ('<p class="notice">SZINTETIKUS LOOPBACK-TESZT: ezek az adatok a mérőfolyamat próbái, '
                  'nem CloudXR renderelési teljesítményeredmények.</p>'
                  if metadata.get('build', {}).get('smokeSimulation') else '')
    return f'''<!doctype html>
<html lang="hu"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CloudXR mérés — {html.escape(metadata['sessionId'])}</title>
<style>body{{font:16px system-ui;max-width:1100px;margin:32px auto;padding:0 20px;color:#17212b;background:#f5f7fa}}
table{{border-collapse:collapse;width:100%;background:white}}th,td{{padding:12px;text-align:left;border:1px solid #cdd5df;overflow-wrap:anywhere}}
th{{width:30%}}
pre{{white-space:pre-wrap}}a{{color:#064f96}}dd{{margin-bottom:12px}}.notice{{padding:16px;background:#fff0c2}}</style>
<h1>CloudXR munkamenetmérés</h1><p>{html.escape(metadata['sessionId'])} · {html.escape(summary['status'])}</p>
{simulation}
<p class="notice">A pose-to-render szoftveres késleltetés. Optikai motion-to-photon és referenciaalapú képminőség ebben a futásban nincs mérve.
Az N/A hiányzó adatot jelent. A hálózati profil felhasználói deklaráció; a megfigyelések külön fájlban szerepelnek.</p>
<h2>Szerverprofil</h2><pre>{server}</pre><h2>Klienseszköz</h2><pre>{device}</pre><h2>Hálózati profil</h2><pre>{profile}</pre><h2>Összesítés</h2><table>{''.join(rows)}</table>
<h2>Adatminőségi jelzések</h2><ul>{issues or '<li>Nincs további jelzés.</li>'}</ul>
<p>{html.escape(summary['samplingNote'])}</p><p>{html.escape(summary['percentileMethod'])}</p>
<h2>Letölthető adatok</h2><p>{links}</p><h2>Metrikák jelentése</h2><dl>{definitions}</dl></html>'''


def export_session(directory, metadata, records, server_samples, status, reason):
    """Regenerate human-readable files from the durable session database."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    summary, frames, network = analyze(metadata, records, server_samples, status, reason)
    for filename, value in [('metadata.json', metadata), ('summary.json', summary)]:
        atomic_text(directory / filename, json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n')
    for filename, values in [('client-metrics.jsonl', records), ('server-metrics.jsonl', server_samples),
                             ('events.jsonl', [record for record in records if record['type'] == 'event']),
                             ('observations.jsonl', [record for record in records if record['type'] == 'observation'])]:
        atomic_text(directory / filename, ''.join(json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n' for value in values))
    for filename, values, fields in [
        ('frames.csv', frames, ['elapsedSeconds', 'receivedFps', 'lastFrameAgeMs', 'visibility']),
        ('network.csv', network, ['elapsedSeconds', 'rttMs', 'rtpJitterMs', 'videoPayloadMbps', 'packetLossPercent']),
    ]:
        import io
        buffer = io.StringIO(newline='')
        writer = csv.DictWriter(buffer, fieldnames=fields)
        writer.writeheader()
        writer.writerows(values)
        atomic_text(directory / filename, buffer.getvalue())
    atomic_text(directory / 'report.html', render_report(metadata, summary))
    return summary
