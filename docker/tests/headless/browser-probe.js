// SPDX-License-Identifier: MIT
// Executed inside the existing React sample by WebDriver. No production edits.
return (() => {
  const [operation, config] = arguments;
  if (operation === 'graphics') {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 32;
    const gl = canvas.getContext('webgl2', { antialias: false });
    if (!gl) return { webgl2: false, renderer: null };
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    const result = {
      webgl2: true,
      renderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
      vendor: ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR),
      maxTextureSize: gl.getParameter(gl.MAX_TEXTURE_SIZE),
      userAgent: navigator.userAgent
    };
    gl.getExtension('WEBGL_lose_context')?.loseContext();
    return result;
  }
  if (operation === 'ready') {
    const button = document.getElementById('startButton');
    return {
      ready: Boolean(window.xrDevice && window.cloudxrDebug && button && !button.disabled),
      button: button?.textContent,
      error: document.getElementById('errorMessageText')?.textContent,
      status: document.getElementById('statusMessage')?.textContent
    };
  }
  if (operation === 'configure') {
    function set(id, value) {
      const element = document.getElementById(id);
      if (!element) throw new Error('Missing sample field: ' + id);
      if (element instanceof HTMLSelectElement &&
          !Array.from(element.options).some(option => option.value === String(value))) {
        element.add(new Option(String(value), String(value)));
      }
      element.value = String(value);
      element.dispatchEvent(new Event('input', { bubbles: true }));
      element.dispatchEvent(new Event('change', { bubbles: true }));
    }
    set('deviceProfile', 'custom');
    set('serverType', 'manual');
    set('serverIpInput', config.server);
    set('portInput', config.port);
    set('proxyUrl', '');
    set('mediaAddress', '');
    set('mediaPort', 0);
    set('immersive', 'vr');
    set('codec', 'h264');
    set('perEyeWidth', config.width);
    set('perEyeHeight', config.height);
    set('deviceFrameRate', config.fps);
    set('maxStreamingBitrateMbps', config.bitrateMbps);
    set('referenceSpace', 'local-floor');
    // Keep the reference-space origin consistent with the unmodified sample.
    return { configured: true };
  }
  if (operation === 'motion') {
    const device = window.xrDevice;
    if (!device || typeof device.notifyStateChange !== 'function' ||
        !('controlMode' in device)) {
      throw new Error('IWER programmatic motion API unavailable');
    }
    const previousMode = device.controlMode;
    device.controlMode = 'programmatic';
    const originX = device.position.x;
    const originY = device.position.y;
    const originZ = device.position.z;
    const motion = window.cloudxrProbeMotion = {
      steps: 0, maxDisplacementM: 0, originX, originY, originZ, previousMode,
      minStepIntervalMs: null, maxStepIntervalMs: null, lastStepAt: null,
      errors: []
    };
    let direction = 1;
    window.cloudxrProbeMotionTimer = setInterval(() => {
      try {
        const now = performance.now();
        if (motion.lastStepAt !== null) {
          const interval = now - motion.lastStepAt;
          motion.minStepIntervalMs = Math.min(motion.minStepIntervalMs ?? interval, interval);
          motion.maxStepIntervalMs = Math.max(motion.maxStepIntervalMs ?? interval, interval);
        }
        motion.lastStepAt = now;
        // Relative 5 mm steps at 100 ms intervals, within 5 cm of the start.
        if (device.position.x - originX >= 0.05) direction = -1;
        if (device.position.x - originX <= -0.05) direction = 1;
        device.position.x += direction * 0.005;
        device.notifyStateChange();
        motion.steps++;
        motion.maxDisplacementM = Math.max(motion.maxDisplacementM, Math.abs(device.position.x - originX));
      } catch (error) {
        if (motion.errors.length < 5) motion.errors.push(String(error));
      }
    }, 100);
    return { started: true, origin: [originX, originY, originZ] };
  }
  if (operation === 'sample') {
    const snapshot = window.cloudxrDebug?.snapshot();
    return {
      browserTimeMs: performance.now(),
      snapshot: snapshot ?? null,
      motion: window.cloudxrProbeMotion ?? null,
      canvases: Array.from(document.querySelectorAll('canvas')).map(canvas => ({
        width: canvas.width, height: canvas.height
      })),
      error: document.getElementById('errorMessageText')?.textContent ?? ''
    };
  }
  if (operation === 'stop') {
    clearInterval(window.cloudxrProbeMotionTimer);
    const motion = window.cloudxrProbeMotion;
    if (motion && window.xrDevice) window.xrDevice.controlMode = motion.previousMode;
    return true;
  }
  throw new Error('Unknown probe operation: ' + operation);
})();
