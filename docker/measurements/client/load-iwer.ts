/* SPDX-License-Identifier: MIT */
import type { XRDevice } from 'iwer';

declare global {
  interface Window {
    xrDevice?: XRDevice | null;
    IWER?: Pick<typeof import('iwer'), 'XRDevice' | 'metaQuest3'>;
    IWER_DevUI?: Pick<typeof import('@iwer/devui'), 'DevUI'>;
  }
}

/** Native XR support and explicitly desktop-only emulation availability. */
export interface IWERLoadResult {
  supportsImmersive: boolean;
  iwerLoaded: boolean;
}

let availability: Promise<IWERLoadResult> | undefined;

/** Reuse one preflight/install result across startup and the sample's React effects. */
export function loadIWERIfNeeded(): Promise<IWERLoadResult> {
  return availability ||= detectAndInstallIwer();
}

/** Load an exact, locally served vendor build without merging its Three.js graph. */
async function loadVendorScript(src: string, integrity: string): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    const script = document.createElement('script');
    script.src = src;
    script.async = true;
    script.integrity = integrity;
    script.onload = () => resolve();
    script.onerror = () => reject(new Error(`Cannot load desktop emulator: ${src}`));
    document.head.appendChild(script);
  });
}

/**
 * Use native XR on real clients and local standalone IWER on development desktops.
 * @returns Native/emulated availability without fetching scripts from a CDN.
 */
async function detectAndInstallIwer(): Promise<IWERLoadResult> {
  let supportsImmersive = false;

  // Query both native modes so an AR-only phone never becomes a fake VR headset.
  if (navigator.xr) {
    try {
      const vr = await navigator.xr.isSessionSupported('immersive-vr');
      const ar = await navigator.xr.isSessionSupported('immersive-ar');
      supportsImmersive = Boolean(vr || ar);
    } catch (_) { /* The standalone capability page records the native failure. */ }
  }

  // Preserve real-device failures for capability diagnosis and exclude mobile emulation.
  if (supportsImmersive || /Android|iPhone|iPad|Mobile/i.test(navigator.userAgent)) {
    return { supportsImmersive, iwerLoaded: false };
  }

  // Use the sample's published UMD builds: compiling DevUI's module entry merges
  // incompatible Three.js materials into its older renderer and breaks XR frames.
  try {
    await loadVendorScript('/measurements/vendor/iwer-2.2.1.min.js',
      'sha384-3G2UIBh0RX9Imd3PFwcHyXbqRYAeQo9FDMgQTOLcflo9H6LDHaxADB24vKC3b+OY');
    await loadVendorScript('/measurements/vendor/iwer-devui-2.2.0.min.js',
      'sha384-gPhqycVT+bNyiNIH8kMEWFjaysw6xH9NGYwuduRzK71Ro0Tp3hXByxqAI9sWrc9T');
    if (!window.IWER?.XRDevice || !window.IWER_DevUI?.DevUI) {
      throw new Error('Standalone IWER globals are missing');
    }
    const device = new window.IWER.XRDevice(window.IWER.metaQuest3);

    // Match the original sample's desktop controls and public runtime installation.
    device.installDevUI(window.IWER_DevUI.DevUI);
    await device.installRuntime();
    window.xrDevice = device;
    return { supportsImmersive: true, iwerLoaded: true };
  } catch (error) {
    // Keep failure explicit instead of mislabelling a physical-client measurement.
    console.warn('Bundled desktop IWER initialization failed:', error);
    return { supportsImmersive: false, iwerLoaded: false };
  }
}
