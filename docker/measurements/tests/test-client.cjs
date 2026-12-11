/* SPDX-License-Identifier: MIT */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { Recorder, MemoryPersistence, selectStats, installPeerCapture, installXrCapture, instrumentFactory } = require('../client/recorder.cjs');

function harness(options = {}) {
  let clock = 0;
  let identity = 0;
  const uploads = [];
  const recorder = new Recorder({
    now: () => clock,
    identity: () => ({ sessionId: '12345678-1234-4234-8234-' + String(++identity).padStart(12, '0'), writeKey: 'f'.repeat(64) }),
    persistence: options.persistence || new MemoryPersistence(),
    fetch: options.fetch || (async (path, request) => {
      uploads.push({ path, body: JSON.parse(request.body) });
      return { ok: true, json: async () => ({ nextSequence: 0, reportUrl: '/report', exportUrl: '/export' }) };
    }),
    ...options,
  });
  return { recorder, uploads, at: value => { clock = value; } };
}

test('public SDK delegates and return values survive instrumentation', async () => {
  const h = harness(); let callbacks; let forwarded = 0;
  const factory = instrumentFactory((options, delegates) => {
    callbacks = delegates;
    return { state: 'connected', connect() { delegates.onStreamStarted(); },
      disconnect() { delegates.onStreamStopped(); }, render() { return 42; },
      sendTrackingStateToServer() { return true; } };
  }, h.recorder);
  const session = factory({ deviceFrameRate: 72 }, { onMetrics() { forwarded++; } });
  session.connect();
  h.at(100);
  callbacks.onMetrics({ 'streaming.frame_count': 1, 'render.pose_to_render_time': 20 }, 'frame');
  assert.equal(session.render(), 42);
  assert.equal(session.sendTrackingStateToServer(), true);
  assert.equal(session.state, 'connected');
  assert.equal(h.recorder.active.renderCompleted, 1);
  assert.equal(h.recorder.active.trackingAccepted, 1);
  assert.equal(forwarded, 1);
  await h.recorder.tick();
  session.disconnect();
  await h.recorder.tick();
  assert.equal(h.recorder.active, null);
  assert(h.uploads.some(upload => upload.path.endsWith('/finish')));
});

test('partial SDK metrics never fabricate absent values or smooth latency', () => {
  const { recorder } = harness();
  const run = recorder.begin({});
  recorder.metrics(run, { 'render.framerate': 60 }, 'render');
  recorder.metrics(run, { 'render.pose_to_render_time': 200 }, 'frame');
  const records = run.records.filter(record => record.type === 'sdk');
  assert.deepEqual(records[0].metrics, { 'render.framerate': 60 });
  assert.equal(records[1].metrics['render.pose_to_render_time'], 200);
});

test('stats IDs from different native connections cannot collide', () => {
  const report = new Map([['t', { id: 'transport', type: 'transport', timestamp: 1, selectedCandidatePairId: 'pair' }]]);
  const a = selectStats(report, 'pc1')[0];
  const b = selectStats(report, 'pc2')[0];
  assert.notEqual(a.id, b.id);
  assert.equal(a.selectedCandidatePairId, 'pc1:pair');
});

test('native constructor capture preserves instanceof and static members', () => {
  class Native { static marker = 42; constructor(value) { this.value = value; } }
  const root = { RTCPeerConnection: Native };
  const { recorder } = harness();
  assert.equal(installPeerCapture(root, recorder), true);
  const pc = new root.RTCPeerConnection('test');
  assert(pc instanceof Native);
  assert.equal(root.RTCPeerConnection.marker, 42);
  assert.equal(recorder.connections.size, 1);
});

test('a failed upload leaves the same sequence available for retry', async () => {
  let unavailable = true; const sequences = [];
  const h = harness({ fetch: async (path, request) => {
    if (unavailable) throw new Error('offline');
    if (path.endsWith('/batches')) sequences.push(JSON.parse(request.body).sequence);
    return { ok: true, json: async () => ({}) };
  } });
  const run = h.recorder.begin({});
  await h.recorder.tick();
  assert.equal(run.batches.length, 1);
  assert.equal(run.batches[0].sequence, 0);
  unavailable = false;
  await h.recorder.pump();
  assert.deepEqual(sequences, [0]);
  assert.equal(run.batches.length, 0);
});

test('a saved run resumes as interrupted without using the new page clock', async () => {
  const persistence = new MemoryPersistence();
  const old = harness({ persistence, fetch: async () => { throw new Error('offline'); } });
  old.recorder.begin({}); old.at(2000); await old.recorder.tick();
  const restored = harness({ persistence });
  await restored.recorder.restore();
  const finish = restored.uploads.find(upload => upload.path.endsWith('/finish'));
  assert.equal(finish.body.reason, 'browser_reloaded');
  assert.equal(finish.body.status, 'interrupted');
  const recovered = restored.uploads.filter(upload => upload.path.endsWith('/batches')).flatMap(upload => upload.body.records);
  assert.equal(Math.max(...recovered.map(record => record.tMs)), 2000);
});

test('a reconnect gets a new ID and snapshots the newly selected network profile', async () => {
  const h = harness();
  h.recorder.profile = { access: 'wifi' };
  const a = h.recorder.begin({});
  h.recorder.profile = { access: 'private-5g' };
  const b = h.recorder.begin({});
  assert.notEqual(a.sessionId, b.sessionId);
  assert.equal(a.metadata.networkProfile.access, 'wifi');
  assert.equal(b.metadata.networkProfile.access, 'private-5g');
  assert.equal(a.ended.status, 'interrupted');
  await h.recorder.tick();
});

test('buffer limits report lost measurement records and preserve stop event', async () => {
  const h = harness({ maxRecords: 2, fetch: async () => { throw new Error('offline'); } });
  const run = h.recorder.begin({});
  for (let i = 0; i < 10; i++) h.recorder.metrics(run, { 'render.framerate': i }, 'render');
  h.at(1000); h.recorder.end(run); await h.recorder.tick();
  const records = run.batches.flatMap(batch => batch.records);
  assert(records.some(record => record.name === 'records_dropped'));
  assert(records.some(record => record.name === 'stream_stopped'));
  assert(run.droppedRecords >= 10);
});

test('long callback accumulation is split into HTTP-sized batches', async () => {
  const h = harness({ fetch: async () => { throw new Error('offline'); } });
  const run = h.recorder.begin({});
  for (let i = 0; i < 2300; i++) h.recorder.metrics(run, { 'render.framerate': 60 }, 'render');
  await h.recorder.tick();
  assert.equal(run.batches.length, 3);
  assert(run.batches.every(batch => batch.records.length <= 1000));
});

test('missing WebRTC fields are retained as unavailable, not zero', async () => {
  const h = harness(); const run = h.recorder.begin({});
  h.recorder.captureConnection({ connectionState: 'connected', getStats: async () =>
    new Map([['v', { id: 'video', type: 'inbound-rtp', kind: 'video', timestamp: 123, bytesReceived: 100 }]]) });
  await h.recorder.sampleWebrtc(run);
  const stats = run.records.find(record => record.type === 'webrtc').stats[0];
  assert.equal(stats.bytesReceived, 100);
  assert(!('packetsLost' in stats));
});

test('measurement failures do not prevent connect or swallow SDK exceptions', () => {
  const { recorder } = harness();
  recorder.begin = () => { throw new Error('storage failed'); };
  const factory = instrumentFactory(() => ({ connect() { throw new Error('SDK connection error'); } }), recorder);
  assert.throws(() => factory({}).connect(), /SDK connection error/);
});

test('device and network profiles are independent immutable snapshots', () => {
  const h = harness();
  h.recorder.deviceProfile = { kind: 'headset', model: 'Quest 3' };
  h.recorder.profile = { access: 'wifi', vpn: 'none' };
  const run = h.recorder.begin({});
  h.recorder.deviceProfile.model = 'Galaxy S23';
  h.recorder.profile.access = 'private-5g';
  assert.equal(run.metadata.deviceProfile.model, 'Quest 3');
  assert.equal(run.metadata.networkProfile.access, 'wifi');
});

test('public XR capture records AR separately from VR without requesting extra features', async () => {
  const { recorder } = harness();
  const session = { environmentBlendMode: 'alpha-blend', interactionMode: 'screen-space', frameRate: 60,
    visibilityState: 'visible', addEventListener() {} };
  let supplied;
  const xr = { async requestSession(mode, options) { supplied = { mode, options }; return session; } };
  assert.equal(installXrCapture(xr, recorder), true);
  const result = await xr.requestSession('immersive-ar', { optionalFeatures: ['local-floor'] });
  assert.equal(result, session);
  assert.equal(recorder.xrInfo.requestedMode, 'immersive-ar');
  assert.deepEqual(supplied.options, { optionalFeatures: ['local-floor'] });
  assert.equal(installXrCapture(xr, recorder), false);
});
