/* SPDX-License-Identifier: MIT */
import recorder from './bootstrap.cjs';
import { installXrCapture } from './recorder.cjs';
import { loadIWERIfNeeded } from '../helpers/LoadIWER';

/** Finish XR installation before Three.js caches browser capabilities at construction. */
async function startClient() {
  // IWER changes XR globals; the sample's renderers must see their final values.
  await loadIWERIfNeeded();
  installXrCapture(navigator.xr, recorder);

  // Keep the pinned sample's entry intact and defer its evaluation until XR is ready.
  await import('cloudxr-sample-entry');
}

startClient().catch(error => {
  console.error('CloudXR measured client startup failed:', error);
  recorder.notify({ error: String(error) });
});
