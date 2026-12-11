/* SPDX-License-Identifier: MIT */
export * from '@nvidia/cloudxr/build/cloudxr.js';
import * as sdk from '@nvidia/cloudxr/build/cloudxr.js';
import recorder from './bootstrap.cjs';
import { instrumentFactory } from './recorder.cjs';

// Only the top-level package import is replaced. The SDK implementation remains intact.
const measuredFactory = instrumentFactory(sdk.createSession, recorder, {
  sdkVersion: typeof CXR_MEASUREMENT_SDK_VERSION === 'undefined' ? 'unknown' : CXR_MEASUREMENT_SDK_VERSION,
  sampleRevision: typeof CXR_MEASUREMENT_SAMPLE_REVISION === 'undefined' ? 'unknown' : CXR_MEASUREMENT_SAMPLE_REVISION,
  measurementClientSha256: typeof CXR_MEASUREMENT_CLIENT_SHA256 === 'undefined' ? 'unknown' : CXR_MEASUREMENT_CLIENT_SHA256,
  measurementSchema: 1,
});

/** Keep the laboratory measurement independent of NVIDIA's optional usage telemetry. */
export function createSession(options, delegates) {
  return measuredFactory({ ...options, telemetry: { ...options.telemetry, enabled: false } }, delegates);
}
