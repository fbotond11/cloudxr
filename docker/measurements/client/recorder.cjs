/* SPDX-License-Identifier: MIT */
'use strict';

const finite = value => typeof value === 'number' && Number.isFinite(value);
const clone = value => JSON.parse(JSON.stringify(value));
const STAT_FIELDS = [
  'id', 'type', 'timestamp', 'kind', 'mediaType', 'transportId', 'selectedCandidatePairId',
  'codecId', 'mimeType', 'clockRate', 'ssrc', 'mid', 'trackIdentifier',
  'bytesReceived', 'headerBytesReceived', 'packetsReceived', 'packetsLost', 'jitter',
  'framesReceived', 'framesDecoded', 'framesDropped', 'framesRendered', 'framesPerSecond',
  'frameWidth', 'frameHeight', 'totalDecodeTime', 'totalInterFrameDelay', 'totalSquaredInterFrameDelay',
  'jitterBufferDelay', 'jitterBufferEmittedCount', 'jitterBufferTargetDelay', 'qpSum',
  'freezeCount', 'totalFreezesDuration', 'pauseCount', 'totalPausesDuration',
  'nackCount', 'pliCount', 'firCount', 'retransmittedPacketsReceived', 'retransmittedBytesReceived',
  'decoderImplementation', 'powerEfficientDecoder', 'currentRoundTripTime',
  'availableIncomingBitrate', 'availableOutgoingBitrate', 'state', 'nominated',
  'localCandidateId', 'remoteCandidateId', 'candidateType', 'protocol', 'address', 'port',
];

/** Pick standard scalar stats without serializing browser objects or credentials. */
function selectStats(report, prefix) {
  const result = [];
  report.forEach(stat => {
    if (!['inbound-rtp', 'transport', 'candidate-pair', 'codec', 'local-candidate', 'remote-candidate'].includes(stat.type)) return;
    const value = {};
    for (const key of STAT_FIELDS) {
      const item = stat[key];
      if (typeof item === 'string' || typeof item === 'boolean' || finite(item)) value[key] = item;
    }
    // Stats IDs are scoped to a PeerConnection, not to the entire page.
    for (const key of ['id', 'transportId', 'selectedCandidatePairId', 'codecId', 'localCandidateId', 'remoteCandidateId']) {
      if (typeof value[key] === 'string') value[key] = prefix + ':' + value[key];
    }
    result.push(value);
  });
  return result;
}

/** Retain a session outbox when persistent browser storage is unavailable. */
class MemoryPersistence {
  constructor() { this.runs = new Map(); this.durable = false; }
  async save(run) { this.runs.set(run.sessionId, clone(run)); }
  async remove(id) { this.runs.delete(id); }
  async load() { return [...this.runs.values()].map(clone); }
}

/** Persist unacknowledged batches across reloads in the browser's own origin. */
class IndexedDbPersistence {
  constructor(db) { this.db = db; this.durable = true; }
  static async open(indexedDB) {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open('cloudxr-measurements-v1', 1);
      request.onupgradeneeded = () => request.result.createObjectStore('runs', { keyPath: 'sessionId' });
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error('Measurement database blocked by another page'));
      request.onsuccess = () => resolve(new IndexedDbPersistence(request.result));
    });
  }
  async transaction(mode, action) {
    return new Promise((resolve, reject) => {
      const transaction = this.db.transaction('runs', mode);
      const request = action(transaction.objectStore('runs'));
      transaction.oncomplete = () => resolve(request.result);
      transaction.onerror = () => reject(transaction.error);
      transaction.onabort = () => reject(transaction.error || new Error('Storage transaction aborted'));
    });
  }
  async save(run) { await this.transaction('readwrite', store => store.put(clone(run))); }
  async remove(id) { await this.transaction('readwrite', store => store.delete(id)); }
  async load() { return this.transaction('readonly', store => store.getAll()); }
}

/** Generate capabilities without depending on server addresses or network type. */
function randomIdentity(crypto) {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return { sessionId: crypto.randomUUID(), writeKey: [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('') };
}

/** Capture metrics in render callbacks and deliver them outside the render loop. */
class Recorder {
  constructor(options = {}) {
    this.fetch = options.fetch || globalThis.fetch.bind(globalThis);
    this.now = options.now || (() => performance.now());
    this.wallNow = options.wallNow || (() => new Date().toISOString());
    this.identity = options.identity || (() => randomIdentity(globalThis.crypto));
    this.persistence = options.persistence || new MemoryPersistence();
    this.baseUrl = options.baseUrl || '/measurements/api';
    this.profile = options.profile || { label: '', access: 'unknown', vpn: 'unknown', serverLocation: 'unknown', radio: {} };
    this.deviceProfile = options.deviceProfile || { kind: 'unknown', model: '' };
    this.nativeCapabilities = {};
    this.xrInfo = {};
    this.warmupSeconds = options.warmupSeconds ?? 5;
    this.onStatus = options.onStatus || (() => {});
    this.visibility = options.visibility || (() => globalThis.document?.visibilityState || 'unknown');
    this.maxRecords = options.maxRecords ?? 20000;
    this.runs = new Map();
    this.connections = new Map();
    this.active = null;
    this.status = { pending: 0, active: false, persistentOutbox: this.persistence.durable };
    this.pumping = null;
    this.sampling = false;
    this.timer = null;
    this.connectionNumber = 0;
    this.observations = [];
  }

  /** Recover old clock domains as interrupted runs, then retry their saved outboxes. */
  async restore() {
    for (const saved of await this.persistence.load()) {
      const run = { ...saved, records: [], lastSdk: {}, queuedRecords: saved.batches.reduce((sum, batch) => sum + batch.records.length, 0) };
      if (!run.ended) {
        run.ended = { status: 'interrupted', reason: 'browser_reloaded' };
        const records = [];
        if (run.droppedRecords) records.push({ type: 'event', tMs: run.lastTMs || 0,
          name: 'records_dropped', count: run.droppedRecords });
        records.push({ type: 'event', tMs: run.lastTMs || 0, name: 'stream_stopped', reason: 'browser_reloaded' });
        run.batches.push({ sequence: run.nextSequence++, records: [
          ...records,
        ] });
      }
      this.runs.set(run.sessionId, run);
    }
    this.notify();
    return this.pump();
  }

  /** Start periodic aggregation after storage/configuration initialization. */
  startTimer() {
    if (!this.timer) this.timer = setInterval(() => { this.tick().catch(error => this.notify({ error: String(error) })); }, 1000);
  }

  /** Stop timers in tests or when disposing the measurement integration. */
  stopTimer() { clearInterval(this.timer); this.timer = null; }

  /** Publish compact UI state without exposing session write keys. */
  notify(extra = {}) {
    this.status = { ...this.status, ...extra, active: Boolean(this.active),
      sessionId: this.active?.sessionId || this.status.sessionId,
      pending: [...this.runs.values()].reduce((sum, run) => sum + run.batches.length + (run.records.length ? 1 : 0), 0),
      persistentOutbox: this.persistence.durable };
    try { this.onStatus(this.status); } catch (_) { /* UI errors must not interrupt XR. */ }
  }

  /** Register native PeerConnections before the SDK is imported. */
  captureConnection(connection) {
    this.connections.set(connection, { prefix: 'pc' + ++this.connectionNumber, owner: this.active?.sessionId || null });
  }

  /** Begin a fresh measurement for each connect attempt, including failed attempts. */
  begin(options, build = {}) {
    if (this.active) this.end(this.active, { status: 'interrupted', reason: 'another_connection_started' });
    const identity = this.identity();
    const streamOptions = {};
    for (const key of ['serverAddress', 'serverPort', 'mediaAddress', 'mediaPort', 'codec', 'perEyeWidth',
      'perEyeHeight', 'deviceFrameRate', 'maxStreamingBitrateKbps', 'enablePoseSmoothing', 'posePredictionFactor',
      'enableTexSubImage2D', 'reprojectionGridCols', 'reprojectionGridRows']) {
      if (['string', 'number', 'boolean'].includes(typeof options[key])) streamOptions[key] = options[key];
    }
    const run = { ...identity, origin: this.now(), lastTMs: 0, records: [], batches: [], nextSequence: 0,
      queuedRecords: 0, droppedRecords: 0, registered: false, ended: null, lastSdk: {}, lastFrameT: null,
      trackingAttempts: 0, trackingAccepted: 0, renderCompleted: 0,
      metadata: { schemaVersion: 1, sessionId: identity.sessionId, networkProfile: clone(this.profile),
        deviceProfile: clone(this.deviceProfile),
        settings: { warmupSeconds: this.warmupSeconds }, build, streamOptions,
        capabilities: { sdkOnMetrics: true, peerConnectionCapture: this.peerCaptureAvailable ?? false,
          vendorTelemetryEnabled: options.telemetry?.enabled ?? null,
          nativeXrBeforeEmulation: clone(this.nativeCapabilities), persistentOutbox: this.persistence.durable },
        client: { userAgent: globalThis.navigator?.userAgent || 'unknown',
          startedUtc: this.wallNow(), performanceTimeOrigin: globalThis.performance?.timeOrigin ?? null,
          devicePixelRatio: globalThis.devicePixelRatio || null, hardwareConcurrency: globalThis.navigator?.hardwareConcurrency || null,
          iwerPresent: Boolean(globalThis.window?.xrDevice),
          userAgentData: globalThis.navigator?.userAgentData?.toJSON?.() || null,
          screen: globalThis.screen ? { width: screen.width, height: screen.height,
            orientation: screen.orientation?.type || null } : null,
          xrSession: clone(this.xrInfo),
          clockDomain: 'client performance.now; tMs is relative to connect()' } } };
    this.runs.set(run.sessionId, run);
    this.active = run;
    for (const [pc, info] of this.connections) {
      if (pc.connectionState === 'closed') this.connections.delete(pc);
      else if (!info.owner) info.owner = run.sessionId;
    }
    this.record(run, { type: 'event', name: 'connect_requested' });
    for (const observation of this.observations) this.record(run, { type: 'observation', ...clone(observation) });
    this.heartbeat(run);
    this.notify({ error: null, sessionId: run.sessionId, reportUrl: null, exportUrl: null });
    return run;
  }

  /** Keep append work bounded even during long network outages. */
  record(run, value) {
    if (!run || run.ended) return;
    run.lastTMs = Math.max(0, this.now() - run.origin);
    if (run.queuedRecords >= this.maxRecords) { run.droppedRecords++; return; }
    const tMs = run.lastTMs;
    run.records.push({ ...value, tMs });
    run.lastTMs = tMs;
    run.queuedRecords++;
  }

  /** Store original callback values before UI smoothing or one-second downsampling. */
  metrics(run, metrics, cadence) {
    const selected = {};
    for (const [key, value] of Object.entries(metrics || {})) {
      if (finite(value)) { selected[key] = value; if (run) run.lastSdk[key] = value; }
    }
    if (run && finite(selected['streaming.frame_count']) && selected['streaming.frame_count'] !== run.lastFrameCount) {
      run.lastFrameCount = selected['streaming.frame_count'];
      run.lastFrameT = this.now() - run.origin;
    }
    if (Object.keys(selected).length) this.record(run, { type: 'sdk', cadence, metrics: selected });
  }

  /** Sample counters even when no new valid video frame arrives. */
  heartbeat(run) {
    this.record(run, { type: 'heartbeat',
      validFramesReceived: finite(run.lastSdk['streaming.frame_count']) ? run.lastSdk['streaming.frame_count'] : null,
      renderCompleted: run.renderCompleted, trackingAttempts: run.trackingAttempts, trackingAccepted: run.trackingAccepted,
      lastFrameAgeMs: run.lastFrameT === null ? null : Math.max(0, this.now() - run.origin - run.lastFrameT),
      visibility: this.visibility(), xrVisibility: this.xrInfo.visibilityState || null });
  }

  /** Poll the standard browser API; unavailable fields remain absent. */
  async sampleWebrtc(run) {
    if (!run || run.ended || this.sampling) return;
    this.sampling = true;
    try {
      const reports = [];
      for (const [pc, info] of this.connections) {
        if (info.owner !== run.sessionId || pc.connectionState === 'closed') continue;
        let timer;
        try {
          const report = await Promise.race([pc.getStats(), new Promise((_, reject) => {
            timer = setTimeout(() => reject(new Error('WebRTC stats timeout')), 1500);
          })]);
          reports.push(...selectStats(report, info.prefix));
        } catch (error) {
          this.record(run, { type: 'event', name: 'webrtc_stats_unavailable', message: String(error).slice(0, 500) });
        } finally { clearTimeout(timer); }
      }
      if (reports.length) this.record(run, { type: 'webrtc', stats: reports });
    } finally { this.sampling = false; }
  }

  /** Finalize measurement state without delaying the SDK's own disconnect. */
  end(run, ending = { status: 'completed', reason: 'stream_stopped' }) {
    if (!run || run.ended) return;
    this.heartbeat(run);
    if (run.droppedRecords) {
      run.records.push({ type: 'event', tMs: Math.max(0, this.now() - run.origin),
        name: 'records_dropped', count: run.droppedRecords });
      run.queuedRecords++;
    }
    const endTime = Math.max(0, this.now() - run.origin);
    run.records.push({ type: 'event', tMs: endTime, name: 'stream_stopped', ...ending });
    run.lastTMs = endTime;
    run.queuedRecords++;
    run.ended = ending;
    if (this.active === run) this.active = null;
    this.notify();
    this.tick().catch(error => this.notify({ error: String(error) }));
  }

  /** Persist sequence state and payload together before attempting any upload. */
  snapshot(run) {
    return { sessionId: run.sessionId, writeKey: run.writeKey, metadata: run.metadata,
      batches: run.batches, nextSequence: run.nextSequence, registered: run.registered,
      ended: run.ended, lastTMs: run.lastTMs, droppedRecords: run.droppedRecords };
  }

  /** Degrade explicitly to memory if browser storage becomes unavailable. */
  async save(run) {
    const snapshot = clone(this.snapshot(run));
    try { await this.persistence.save(snapshot); }
    catch (error) {
      this.persistence = new MemoryPersistence();
      await this.persistence.save(snapshot);
      this.notify({ error: 'A helyi tartós puffer nem elérhető: ' + String(error) });
    }
  }

  /** Aggregate outside XR callbacks and schedule bounded background delivery. */
  async tick() {
    if (this.active) {
      this.heartbeat(this.active);
      this.sampleWebrtc(this.active).catch(error => this.notify({ error: String(error) }));
    }
    for (const run of this.runs.values()) {
      while (run.records.length) run.batches.push({ sequence: run.nextSequence++, records: run.records.splice(0, 1000) });
      await this.save(run);
    }
    this.notify();
    return this.pump();
  }

  /** Make JSON requests with a bounded timeout so outages do not stall the queue. */
  async request(path, body, key) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 7000);
    try {
      const response = await this.fetch(this.baseUrl + path, { method: 'POST', signal: controller.signal,
        headers: { 'Content-Type': 'application/json', ...(key ? { 'X-Measurement-Key': key } : {}) },
        body: JSON.stringify(body) });
      if (!response.ok) throw new Error('Mérésgyűjtő HTTP ' + response.status);
      return await response.json();
    } finally { clearTimeout(timer); }
  }

  /** Serialize network writes and preserve batches until the server acknowledges them. */
  async pump() {
    if (this.pumping) return this.pumping;
    this.pumping = (async () => {
      for (const run of [...this.runs.values()]) {
        try {
          if (!run.registered) {
            await this.save(run);
            await this.request('/sessions', { ...run.metadata, sessionId: run.sessionId, writeKey: run.writeKey });
            run.registered = true;
          }
          let sent = 0;
          while (run.batches.length && sent++ < 8) {
            const batch = run.batches[0];
            await this.request('/sessions/' + run.sessionId + '/batches', batch, run.writeKey);
            run.batches.shift();
            run.queuedRecords -= batch.records.length;
            await this.save(run);
          }
          if (run.ended && !run.batches.length && !run.records.length) {
            const response = await this.request('/sessions/' + run.sessionId + '/finish',
              { ...run.ended, nextSequence: run.nextSequence }, run.writeKey);
            await this.persistence.remove(run.sessionId);
            this.runs.delete(run.sessionId);
            this.notify({ reportUrl: response.reportUrl, exportUrl: response.exportUrl, summary: response.summary, error: null });
          }
        } catch (error) { this.notify({ error: String(error) + ' — az adatok pufferelve maradnak.' }); }
      }
      this.notify();
    })();
    try { await this.pumping; } finally { this.pumping = null; }
  }
}

/** Install a public browser-API capture hook, preserving native prototypes/statics. */
function installPeerCapture(root, recorder) {
  const Native = root.RTCPeerConnection;
  if (!Native) return false;
  root.RTCPeerConnection = new Proxy(Native, {
    construct(target, args, newTarget) {
      const connection = Reflect.construct(target, args, newTarget);
      recorder.captureConnection(connection);
      return connection;
    },
  });
  return true;
}

/** Observe requested WebXR modes and display characteristics using public APIs. */
function installXrCapture(xr, recorder) {
  if (!xr || typeof xr.requestSession !== 'function' || recorder.capturedXrSystems?.has(xr)) return false;
  recorder.capturedXrSystems ||= new WeakSet();
  const original = xr.requestSession;
  try {
    xr.requestSession = async function requestMeasuredXrSession(mode, options) {
      const session = await original.call(this, mode, options);
      recorder.xrInfo = { requestedMode: mode, environmentBlendMode: session.environmentBlendMode,
        interactionMode: session.interactionMode, frameRate: session.frameRate ?? null,
        visibilityState: session.visibilityState,
        supportedFrameRates: session.supportedFrameRates ? Array.from(session.supportedFrameRates) : null };
      session.addEventListener('end', () => recorder.record(recorder.active, { type: 'event', name: 'xr_session_ended' }));
      session.addEventListener('visibilitychange', () => {
        recorder.xrInfo.visibilityState = session.visibilityState;
        recorder.record(recorder.active, { type: 'event', name: 'xr_visibility_changed', visibility: session.visibilityState });
      });
      return session;
    };
    recorder.capturedXrSystems.add(xr);
    return true;
  } catch (_) { return false; }
}

/** Instrument the public SDK lifecycle while leaving rendering and input behavior intact. */
function instrumentFactory(factory, recorder, build = {}) {
  return function createMeasuredSession(options, delegates = {}) {
    const context = { run: null, observedXrFrame: false };
    const guarded = action => { try { action(); } catch (error) { recorder.notify({ error: String(error) }); } };
    const session = factory(options, { ...delegates,
      onMetrics: (metrics, cadence) => {
        guarded(() => recorder.metrics(context.run, metrics, cadence));
        delegates.onMetrics?.(metrics, cadence);
      },
      onStreamStarted: () => {
        guarded(() => recorder.record(context.run, { type: 'event', name: 'stream_started' }));
        delegates.onStreamStarted?.();
      },
      onStreamStopped: error => {
        guarded(() => recorder.end(context.run, { status: error ? 'failed' : 'completed',
          reason: error ? String(error.message || error).slice(0, 1000) : 'stream_stopped',
          ...(error?.code !== undefined ? { sdkErrorCode: error.code } : {}),
          ...(error?.reasonCode !== undefined ? { sdkReasonCode: error.reasonCode } : {}) }));
        delegates.onStreamStopped?.(error);
      },
      onLog: entries => {
        for (const entry of (entries || []).slice(0, 20)) guarded(() => recorder.record(context.run,
          { type: 'event', name: 'sdk_log', level: entry.level, message: String(entry.message).slice(0, 2000) }));
        delegates.onLog?.(entries);
      },
    });
    const methods = {
      connect: (...args) => {
        guarded(() => { context.run = recorder.begin(options, build); context.observedXrFrame = false; });
        try { return session.connect(...args); }
        catch (error) {
          guarded(() => recorder.end(context.run, { status: 'failed', reason: String(error).slice(0, 1000) }));
          throw error;
        }
      },
      disconnect: (...args) => {
        const result = session.disconnect(...args);
        // Some integrations dispose without receiving a later delegate callback.
        guarded(() => recorder.end(context.run, { status: 'completed', reason: 'client_disconnect' }));
        return result;
      },
      sendTrackingStateToServer: (...args) => {
        if (context.run && !context.run.ended) context.run.trackingAttempts++;
        const accepted = session.sendTrackingStateToServer(...args);
        if (accepted && context.run && !context.run.ended) context.run.trackingAccepted++;
        if (accepted && !context.observedXrFrame) guarded(() => {
          const frame = args[1];
          const xrSession = frame?.session;
          if (!xrSession) return;
          context.observedXrFrame = true;
          const pose = frame.getViewerPose(options.referenceSpace);
          recorder.record(context.run, { type: 'observation', source: 'actual-xr-runtime',
            viewCount: pose?.views?.length ?? null, frameRate: xrSession.frameRate ?? null,
            environmentBlendMode: xrSession.environmentBlendMode,
            interactionMode: xrSession.interactionMode,
            framebufferWidth: xrSession.renderState?.baseLayer?.framebufferWidth ?? null,
            framebufferHeight: xrSession.renderState?.baseLayer?.framebufferHeight ?? null });
        });
        return accepted;
      },
      render: (...args) => {
        const result = session.render(...args);
        if (context.run && !context.run.ended) context.run.renderCompleted++;
        return result;
      },
    };
    return new Proxy(session, { get(target, key) {
      if (Object.hasOwn(methods, key)) return methods[key];
      const value = Reflect.get(target, key, target);
      return typeof value === 'function' ? value.bind(target) : value;
    } });
  };
}

module.exports = { Recorder, MemoryPersistence, IndexedDbPersistence, selectStats, installPeerCapture, installXrCapture, instrumentFactory };
