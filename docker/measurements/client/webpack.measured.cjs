/* SPDX-License-Identifier: MIT */
'use strict';
const path = require('path');
const webpack = require('webpack');
const original = require('../webpack.prod.js');

// The supported 6.2 sample has one entry; fail explicitly if its contract changes.
if (typeof original.entry !== 'string') {
  throw new Error('Measured startup requires a single sample entry path');
}

module.exports = {
  ...original,
  entry: path.resolve(__dirname, 'start-client.js'),
  cache: false,
  resolve: { ...original.resolve, alias: {
    ...original.resolve?.alias,
    '@nvidia/cloudxr$': path.resolve(__dirname, 'sdk-wrapper.js'),
    'cloudxr-sample-entry$': path.resolve(__dirname, '..', original.entry),
  } },
  plugins: [...(original.plugins || []), new webpack.DefinePlugin({
    CXR_MEASUREMENT_SDK_VERSION: JSON.stringify(process.env.CXR_JS_VERSION || 'unknown'),
    CXR_MEASUREMENT_SAMPLE_REVISION: JSON.stringify(process.env.CXR_MEASUREMENT_SAMPLE_REVISION || 'unknown'),
    CXR_MEASUREMENT_CLIENT_SHA256: JSON.stringify(process.env.CXR_MEASUREMENT_CLIENT_SHA256 || 'unknown'),
  })],
};
