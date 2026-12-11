/* SPDX-License-Identifier: MIT */
'use strict';
// Real Chrome + native loopback WebRTC + actual HTTP collector. No CloudXR GPU claim.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const crypto = require('node:crypto');
const { spawn } = require('node:child_process');
const { once } = require('node:events');

const workspace = path.resolve(__dirname, '../../..');
const output = path.resolve(workspace, 'tmp/measurement-browser-smoke-' + Date.now());
const webRoot = path.resolve(process.argv[2] || path.join(workspace, 'tmp/measurement-web-dist'));
const chromePath = process.argv[3] || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
fs.mkdirSync(output, { recursive: true });

/** Wait for a bounded condition without assuming browser/storage startup timing. */
async function until(action, timeout = 20000) {
  const deadline = Date.now() + timeout;
  let lastError;
  while (Date.now() < deadline) {
    try { const value = await action(); if (value) return value; } catch (error) { lastError = error; }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error('Timed out: ' + (lastError || action.toString().slice(0, 100)));
}

/** Minimal DevTools client using Node's built-in WebSocket implementation. */
class Devtools {
  constructor(socket) {
    this.socket = socket; this.number = 0; this.pending = new Map();
    this.exceptions = [];
    this.pauses = [];
    socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      if (!message.id) {
        if (message.method === 'Runtime.exceptionThrown' && this.exceptions.length < 1000) this.exceptions.push(message.params.exceptionDetails);
        if (message.method === 'Debugger.paused') {
          if (this.pauses.length < 100) this.pauses.push(message.params);
          this.send('Debugger.resume').catch(() => {});
        }
        return;
      }
      const request = this.pending.get(message.id); this.pending.delete(message.id);
      if (message.error) request.reject(new Error(JSON.stringify(message.error)));
      else request.resolve(message.result);
    });
  }
  static async open(url) {
    const socket = new WebSocket(url);
    await new Promise((resolve, reject) => { socket.addEventListener('open', resolve, { once: true }); socket.addEventListener('error', reject, { once: true }); });
    return new Devtools(socket);
  }
  send(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = ++this.number; this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }
  async evaluate(expression, options = {}) {
    const result = await this.send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true, ...options });
    if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
}

/** Serve extracted, production-built assets with a same-origin collector proxy. */
function serveAssets(collectorPort) {
  const server = http.createServer((request, response) => {
    if (request.url.startsWith('/measurements/api/')) {
      const proxy = http.request({ hostname: '127.0.0.1', port: collectorPort, path: request.url,
        method: request.method, headers: request.headers }, upstream => {
        response.writeHead(upstream.statusCode, upstream.headers); upstream.pipe(response);
      });
      proxy.on('error', error => { response.writeHead(502); response.end(String(error)); });
      request.pipe(proxy); return;
    }
    const requested = decodeURIComponent(new URL(request.url, 'http://localhost').pathname);
    let file = path.resolve(webRoot, '.' + requested);
    if (file !== webRoot && !file.startsWith(webRoot + path.sep)) { response.writeHead(403); response.end(); return; }
    if (fs.existsSync(file) && fs.statSync(file).isDirectory()) file = path.join(file, 'index.html');
    if (!fs.existsSync(file)) { response.writeHead(404); response.end(); return; }
    const types = { '.html': 'text/html', '.js': 'application/javascript', '.json': 'application/json', '.svg': 'image/svg+xml', '.css': 'text/css' };
    response.writeHead(200, { 'Content-Type': types[path.extname(file)] || 'application/octet-stream' });
    fs.createReadStream(file).pipe(response);
  });
  // Accept the SDK's real WebSocket handshake without simulating a CloudXR server.
  server.signaling = { connections: 0, bytes: 0, sockets: new Set() };
  server.on('upgrade', (request, socket) => {
    const accept = crypto.createHash('sha1').update(request.headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + '\r\n\r\n');
    server.signaling.connections++;
    server.signaling.sockets.add(socket);
    socket.on('data', data => { server.signaling.bytes += data.length; });
    socket.on('close', () => server.signaling.sockets.delete(socket));
    socket.on('error', () => {});
  });
  return server;
}

/** Click the sample's actual CONNECT control and reach real SDK signaling. */
async function exerciseConnect(cdp, server, output) {
  await cdp.send('Debugger.enable');
  await cdp.send('Debugger.setPauseOnExceptions', { state: 'all' });
  await cdp.evaluate(`(() => {
    window.__connectSmoke = { frames: 0, views: 0, session: null };
    const originalRequest = navigator.xr.requestSession;
    navigator.xr.requestSession = async function(...args) {
      const session = await originalRequest.apply(this, args);
      window.__connectSmoke.session = session;
      const originalFrame = session.requestAnimationFrame;
      session.requestAnimationFrame = function(callback) {
        return originalFrame.call(this, (time, frame) => {
          window.__connectSmoke.frames++;
          callback(time, frame);
        });
      };
      return session;
    };
    const recorder = window.cloudxrMeasurements;
    const originalBegin = recorder.begin;
    recorder.begin = function(options, build) { return originalBegin.call(this, options, { ...build, smokeSimulation: true, connectControlTest: true }); };
    window.__connectSmoke.restore = () => { navigator.xr.requestSession = originalRequest; recorder.begin = originalBegin; };
    for (const [id, value] of Object.entries({ serverType: 'manual', serverIpInput: '127.0.0.1', portInput: '${server.address().port}', immersive: 'vr', perEyeWidth: '256', perEyeHeight: '256', proxyUrl: '' })) {
      const input = document.getElementById(id); input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true })); input.dispatchEvent(new Event('change', { bubbles: true }));
    }
    document.getElementById('startButton').click();
  })()`, { userGesture: true });
  await until(async () => {
    const state = await cdp.evaluate('({ frames: window.__connectSmoke.frames, run: Boolean(window.cloudxrMeasurements.active), text: document.body.innerText })');
    if (/Failed to start XR session/.test(state.text)) throw new Error(state.text.match(/Failed to start XR session[^\n]*/)?.[0]);
    return state.frames >= 4 && state.run && server.signaling.connections > 0;
  }, 25000);
  const state = await cdp.evaluate('({ frames: window.__connectSmoke.frames, build: window.cloudxrMeasurements.active.metadata.build, xrBinding: typeof XRWebGLBinding, selectedMode: document.getElementById("immersive").value, requestedMode: window.cloudxrMeasurements.active.metadata.client.xrSession.requestedMode })');
  const result = { ...state, signalingConnections: server.signaling.connections, signalingBytes: server.signaling.bytes,
    exceptions: cdp.exceptions, pauses: cdp.pauses };
  fs.writeFileSync(path.join(output, 'connect-regression.json'), JSON.stringify(result, null, 2));
  assert.equal(cdp.exceptions.length, 0, 'CONNECT must not cause unhandled browser errors');
  assert(!cdp.pauses.some(item => /reading 'prototype'|onBuild is not a function/.test(item.data?.description || '')), 'CONNECT must not throw either XR regression');
  assert.equal(state.build.sdkVersion, '6.2.0');
  assert.equal(state.selectedMode, 'vr');
  assert.equal(state.requestedMode, 'immersive-vr', 'The selected VR mode must be the actual requested XR mode');
  await cdp.send('Debugger.disable');
  await cdp.evaluate('(async () => { await window.__connectSmoke.session.end(); window.__connectSmoke.restore(); })()');
  await until(() => cdp.evaluate('!window.cloudxrMeasurements.active'));
  return { frames: state.frames, requestedMode: state.requestedMode, signalingConnections: result.signalingConnections, signalingBytes: result.signalingBytes };
}

/** Exercise live XR frames, native RTP counters and persistent outbox recovery. */
async function main() {
  let python, browser, server, cdp;
  try {
    assert(fs.existsSync(path.join(webRoot, 'measurement-build.json')), 'Extract the measured image assets first');
    python = spawn('python', ['-B', path.join(__dirname, '../collector.py'), '--port', '0', '--no-host-probe',
      '--warmup-seconds', '0', '--profile', path.join(__dirname, '../profiles/lab-wifi.json'),
      '--device-profile', path.join(__dirname, '../profiles/client-desktop-iwer.json'), '--output', path.join(output, 'sessions')],
      { cwd: workspace, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    let collectorLog = '';
    python.stderr.on('data', data => { collectorLog += data; });
    const collectorPort = await until(() => collectorLog.match(/Collector ready at http:\/\/127\.0\.0\.1:(\d+)/)?.[1]);
    server = serveAssets(Number(collectorPort)); server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const url = 'http://127.0.0.1:' + server.address().port + '/';
    const userData = path.join(output, 'chrome-profile');
    browser = spawn(chromePath, ['--headless=new', '--no-first-run', '--no-default-browser-check',
      '--remote-debugging-port=0', '--user-data-dir=' + userData, '--window-size=1280,900',
      '--autoplay-policy=no-user-gesture-required', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', 'about:blank'],
      { windowsHide: true, stdio: 'ignore' });
    const portFile = path.join(userData, 'DevToolsActivePort');
    const debugPort = await until(() => fs.existsSync(portFile) && fs.readFileSync(portFile, 'utf8').split('\n')[0]);
    const tab = await (await fetch('http://127.0.0.1:' + debugPort + '/json/new?about:blank', { method: 'PUT' })).json();
    cdp = await Devtools.open(tab.webSocketDebuggerUrl);
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Page.navigate', { url });
    await until(() => cdp.evaluate('Boolean(window.cloudxrMeasurements?.status.collectorAvailable && window.cloudxrMeasurements?.persistence.durable && document.getElementById("cxr-measurements"))'));
    await until(() => cdp.evaluate('Boolean(window.xrDevice && document.getElementById("startButton") && !document.getElementById("startButton").disabled)'));
    const connect = await exerciseConnect(cdp, server, output);
    if (process.env.CXR_CONNECT_ONLY === '1') {
      console.log(JSON.stringify({ passed: true, connect, output }, null, 2));
      return;
    }
    const exceptionStart = cdp.exceptions.length;
    const xr = await cdp.evaluate(`(async () => {
      const canvas = document.createElement('canvas'); canvas.width = 320; canvas.height = 240;
      const gl = canvas.getContext('webgl2', { xrCompatible: true });
      if (!gl) throw new Error('XR regression requires WebGL2');
      await gl.makeXRCompatible();
      const session = await navigator.xr.requestSession('immersive-vr', { optionalFeatures: ['local-floor'] });
      session.updateRenderState({ baseLayer: new XRWebGLLayer(session, gl) });
      const referenceSpace = await session.requestReferenceSpace('local-floor');
      let frames = 0; let views = 0;
      function render(time, frame) {
        frames++; views = frame.getViewerPose(referenceSpace)?.views.length || 0;
        gl.bindFramebuffer(gl.FRAMEBUFFER, session.renderState.baseLayer.framebuffer);
        gl.clearColor(.1, .2, .3, 1); gl.clear(gl.COLOR_BUFFER_BIT);
        session.requestAnimationFrame(render);
      }
      session.requestAnimationFrame(render);
      // SwiftShader shader compilation can exceed a short wall-clock window.
      // Require actual frame progress, with a bounded deadline for a stalled loop.
      const deadline = performance.now() + 15000;
      while (frames < 8 && performance.now() < deadline) await new Promise(resolve => setTimeout(resolve, 100));
      await session.end();
      return { frames, views };
    })()`, { userGesture: true });
    const xrExceptions = cdp.exceptions.slice(exceptionStart);
    fs.writeFileSync(path.join(output, 'xr-regression.json'), JSON.stringify({ ...xr, exceptions: xrExceptions }, null, 2));
    assert.equal(xrExceptions.length, 0, 'XR session must not throw: ' + xrExceptions.slice(0, 2).map(item => item.exception?.description || item.text).join('\n'));
    assert(xr.frames > 3 && xr.views > 0, 'XR frame callbacks and viewer poses must advance');
    const build = await cdp.evaluate('fetch("/measurement-build.json").then(response => response.json())');
    assert.equal(build.desktopEmulator?.loader, 'local-umd');
    assert.equal(build.desktopEmulator?.startup, 'before-sample-entry');
    assert.match(build.measurementClientSha256, /^[a-f0-9]{64}$/);
    assert.equal(await cdp.evaluate('Boolean(window.IWER && window.IWER_DevUI)'), true);
    if (process.env.CXR_XR_ONLY === '1') {
      console.log(JSON.stringify({ passed: true, xrFrames: xr.frames, views: xr.views, output }, null, 2));
      return;
    }
    await cdp.evaluate('document.getElementById("cxr-measurements").open = true');
    const screenshot = await cdp.send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(path.join(output, 'panel.png'), Buffer.from(screenshot.data, 'base64'));
    const first = await cdp.evaluate(`(async () => {
      const recorder = window.cloudxrMeasurements;
      const run = recorder.begin({ codec: 'h264', deviceFrameRate: 30 }, { smokeSimulation: true });
      recorder.record(run, { type: 'event', name: 'stream_started' });
      const canvas = document.createElement('canvas'); canvas.width = 160; canvas.height = 120;
      const context = canvas.getContext('2d'); let count = 0;
      const timer = setInterval(() => { context.fillStyle = count++ % 2 ? '#fa3' : '#36c'; context.fillRect(0, 0, 160, 120); }, 30);
      const stream = canvas.captureStream(30);
      const sender = new RTCPeerConnection(); const receiver = new RTCPeerConnection();
      const video = document.createElement('video'); video.muted = true; video.autoplay = true;
      video.style.cssText = 'position:fixed;left:0;bottom:0;width:160px;z-index:9999'; document.body.appendChild(video);
      receiver.ontrack = event => { video.srcObject = event.streams[0]; video.play(); };
      sender.addTrack(stream.getTracks()[0], stream);
      async function gathered(pc) {
        if (pc.iceGatheringState === 'complete') return;
        await new Promise(resolve => { pc.addEventListener('icegatheringstatechange', () => { if (pc.iceGatheringState === 'complete') resolve(); }); setTimeout(resolve, 1500); });
      }
      await sender.setLocalDescription(await sender.createOffer()); await gathered(sender);
      await receiver.setRemoteDescription(sender.localDescription);
      await receiver.setLocalDescription(await receiver.createAnswer()); await gathered(receiver);
      await sender.setRemoteDescription(receiver.localDescription);
      let frames = 0;
      function frame() {
        if (run.ended) return;
        recorder.metrics(run, { 'streaming.frame_count': ++frames }, 'frame');
        run.renderCompleted++; run.trackingAccepted++;
        video.requestVideoFrameCallback(frame);
      }
      video.requestVideoFrameCallback(frame);
      await new Promise(resolve => setTimeout(resolve, 4000));
      await recorder.sampleWebrtc(run);
      recorder.end(run, { status: 'completed', reason: 'synthetic_loopback_test' });
      clearInterval(timer); stream.getTracks().forEach(track => track.stop()); sender.close(); receiver.close(); video.remove();
      await recorder.tick();
      return { sessionId: run.sessionId, frames };
    })()`);
    assert(first.frames > 5, 'Real native video frames must arrive');
    const firstResult = await until(() => cdp.evaluate('window.cloudxrMeasurements.status.summary || null'));
    assert(firstResult.coverage.webrtcReports > 0, 'Native getStats reports must be persisted');
    assert(firstResult.metrics.rtpJitterMs.samples > 0, 'Actual RTP stats must reach analysis');
    assert(firstResult.metrics.receivedFps > 0, 'Valid frame-counter windows must produce measured FPS');
    assert.equal(firstResult.networkProfile.vpn, 'none');
    assert.equal(firstResult.deviceProfile.kind, 'desktop-emulated');
    assert.equal(firstResult.coverage.opticalMotionToPhotonMeasured, false);
    const secondId = await cdp.evaluate(`(async () => {
      const recorder = window.cloudxrMeasurements;
      recorder.fetch = async () => { throw new Error('simulated collector outage'); };
      const run = recorder.begin({}, { smokeSimulation: true });
      recorder.record(run, { type: 'event', name: 'stream_started' });
      recorder.metrics(run, { 'streaming.frame_count': 1 }, 'frame');
      await recorder.tick();
      return run.sessionId;
    })()`);
    await cdp.send('Page.reload');
    const recovered = await until(() => cdp.evaluate('window.cloudxrMeasurements?.status.summary || null'));
    assert.equal(recovered.sessionId, secondId);
    assert.equal(recovered.status, 'interrupted');
    assert.equal(recovered.reason, 'browser_reloaded');
    const reportUrl = url.replace(/\/$/, '') + '/measurements/api/sessions/' + first.sessionId + '/files/report.html';
    await cdp.send('Page.navigate', { url: reportUrl });
    await until(() => cdp.evaluate('document.title.startsWith("CloudXR mérés")'));
    fs.writeFileSync(path.join(output, 'report.png'), Buffer.from((await cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true })).data, 'base64'));
    await cdp.send('Page.navigate', { url: url + 'measurements/capabilities.html' });
    const capabilities = await until(() => cdp.evaluate('(() => { try { return JSON.parse(document.getElementById("result")?.textContent); } catch (_) { return null; } })()'));
    assert.equal(capabilities.emulationLoaded, false);
    assert.equal(await cdp.evaluate('Boolean(window.xrDevice)'), false);
    console.log(JSON.stringify({ passed: true, actualCloudxrStreamTested: false, connect, xrFrames: xr.frames,
      nativeWebrtcReports: firstResult.coverage.webrtcReports,
      recoveredSession: secondId, output }, null, 2));
  } finally {
    if (cdp) { cdp.send('Browser.close').catch(() => {}); cdp.socket.close(); }
    if (browser) browser.kill();
    if (python) python.kill();
    if (server) { for (const socket of server.signaling.sockets) socket.destroy(); server.closeAllConnections(); server.close(); }
  }
}

main().catch(error => { console.error(error); console.error('Browser test artifacts: ' + output); process.exitCode = 1; });
