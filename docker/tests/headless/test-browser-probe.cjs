// SPDX-License-Identifier: MIT
// Offline contract checks: evaluate exactly the function body sent to WebDriver.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(__dirname + '/browser-probe.js', 'utf8');
const fields = new Map();
class Select {
  constructor(value = '') { this.value = value; this.options = [{ value }]; }
  add(option) { this.options.push(option); }
  dispatchEvent() {}
}
for (const id of ['deviceProfile', 'serverType', 'serverIpInput', 'portInput', 'proxyUrl',
  'mediaAddress', 'mediaPort', 'immersive', 'codec', 'perEyeWidth', 'perEyeHeight',
  'deviceFrameRate', 'maxStreamingBitrateMbps', 'referenceSpace']) fields.set(id, new Select());
let timer, notified = 0, cleared = false;
const device = { controlMode: 'manual', position: { x: 1.2, y: 1.6, z: -0.5 },
  notifyStateChange() { notified++; } };
const context = vm.createContext({
  window: { xrDevice: device },
  document: { getElementById: id => fields.get(id), querySelectorAll: () => [] },
  HTMLSelectElement: Select,
  Option: class { constructor(text, value) { this.text = text; this.value = value; } },
  Event: class {}, performance: { now: () => notified * 100 },
  setInterval: (callback, interval) => { assert.equal(interval, 100); timer = callback; return 1; },
  clearInterval: () => { cleared = true; }
});
const execute = vm.runInContext('(function() {' + source + '\n})', context);
execute('configure', { server: '127.0.0.1', port: 49100, width: 512, height: 512, fps: 72, bitrateMbps: 10 });
assert.equal(fields.get('codec').value, 'h264');
assert.equal(fields.get('maxStreamingBitrateMbps').value, '10');
assert(fields.get('maxStreamingBitrateMbps').options.some(option => option.value === '10'));
execute('motion', {});
assert.equal(device.controlMode, 'programmatic');
assert.equal(device.position.x, 1.2, 'No initial position jump');
for (let i = 0; i < 100; i++) timer();
assert.equal(notified, 100);
assert.equal(device.position.y, 1.6);
assert.equal(device.position.z, -0.5);
assert(context.window.cloudxrProbeMotion.maxDisplacementM < 0.056);
const snapshot = execute('sample', {});
assert.equal(snapshot.motion.steps, 100);
execute('stop', {});
assert(cleared);
assert.equal(device.controlMode, 'manual');
assert.throws(() => execute('invalid', {}), /Unknown probe operation/);
console.log('Browser probe contract checks passed');
