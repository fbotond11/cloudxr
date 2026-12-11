/* SPDX-License-Identifier: MIT */
'use strict';
(async () => {
  const result = { schemaVersion: 1, source: 'native-browser-preflight', createdUtc: new Date().toISOString(),
    userAgent: navigator.userAgent, userAgentData: navigator.userAgentData?.toJSON?.() || null,
    secureContext: isSecureContext, webxrPresent: Boolean(navigator.xr), emulationLoaded: false,
    screen: { width: screen.width, height: screen.height, devicePixelRatio }, modes: {} };
  for (const mode of ['inline', 'immersive-vr', 'immersive-ar']) {
    try { result.modes[mode] = navigator.xr ? await navigator.xr.isSessionSupported(mode) : null; }
    catch (error) { result.modes[mode] = { error: String(error) }; }
  }
  const canvas = document.createElement('canvas');
  const gl = canvas.getContext('webgl2');
  result.webgl2 = Boolean(gl);
  if (gl) {
    const extension = gl.getExtension('WEBGL_debug_renderer_info');
    result.webglRenderer = extension ? gl.getParameter(extension.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
    gl.getExtension('WEBGL_lose_context')?.loseContext();
  }
  const data = JSON.stringify(result, null, 2);
  document.getElementById('result').textContent = data;
  const button = document.getElementById('download'); button.disabled = false;
  button.onclick = () => {
    const url = URL.createObjectURL(new Blob([data], { type: 'application/json' }));
    const link = document.createElement('a'); link.href = url; link.download = 'cloudxr-native-client-capabilities.json'; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
})().catch(error => { document.getElementById('result').textContent = String(error); });
