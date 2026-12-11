#!/bin/sh
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
set -eu

: "${CXR_JS_VERSION:=6.2.0}"
: "${CXR_JS_SAMPLES_COMMIT:=29941936e90234a06847ba1c209d70f60b6b59bd}"
: "${CXR_JS_SOURCE:=auto}"
: "${CXR_MEASUREMENTS:=0}"

context_dir=/context
work_dir=/work/cloudxr-web
samples_dir="$work_dir/cloudxr-js-samples"
local_samples="$context_dir/build/cloudxr/cloudxr-js-samples"
sdk_name="nvidia-cloudxr-${CXR_JS_VERSION}.tgz"
sdk_file="$work_dir/$sdk_name"

case "$CXR_JS_SOURCE" in
    auto|local|upstream) ;;
    *) echo 'CXR_JS_SOURCE must be auto, local, or upstream.' >&2; exit 1 ;;
esac
case "$CXR_MEASUREMENTS" in
    0|1) ;;
    *) echo 'CXR_MEASUREMENTS must be 0 or 1.' >&2; exit 1 ;;
esac

if [ "$CXR_MEASUREMENTS" = 1 ]; then
    # Validate the transferred build inputs before downloading or compiling dependencies.
    for measurement_input in bootstrap.cjs recorder.cjs sdk-wrapper.js webpack.measured.cjs \
        start-client.js load-iwer.ts capabilities.html capabilities.js; do
        if [ ! -f "$context_dir/docker/measurements/client/$measurement_input" ]; then
            echo "Missing measurement build input: docker/measurements/client/$measurement_input. Refresh the measurement source package." >&2
            exit 1
        fi
    done
fi

mkdir -p "$work_dir"
if [ "$CXR_JS_SOURCE" != upstream ] && [ -f "$local_samples/react/package.json" ]; then
    echo 'Building the staged local CloudXR.js client, including local source changes.'
    mkdir -p "$samples_dir"
    cp -a "$local_samples/react" "$samples_dir/react"
    if [ ! -f "$local_samples/webpack-nvidia-cloudxr-alias.cjs" ]; then
        echo 'The local client requires webpack-nvidia-cloudxr-alias.cjs next to react/.' >&2
        exit 1
    fi
    cp "$local_samples/webpack-nvidia-cloudxr-alias.cjs" "$samples_dir/"
elif [ "$CXR_JS_SOURCE" = local ]; then
    echo 'CXR_JS_SOURCE=local requires build/cloudxr/cloudxr-js-samples/react/package.json.' >&2
    exit 1
else
    case "$CXR_JS_SAMPLES_COMMIT" in
        ''|*[!0-9a-fA-F]*) echo 'CXR_JS_SAMPLES_COMMIT must be a full Git commit SHA.' >&2; exit 1 ;;
    esac
    if [ "${#CXR_JS_SAMPLES_COMMIT}" -ne 40 ]; then
        echo 'CXR_JS_SAMPLES_COMMIT must be a full 40-character Git commit SHA.' >&2
        exit 1
    fi
    echo "Building upstream CloudXR.js samples at $CXR_JS_SAMPLES_COMMIT."
    git init "$samples_dir"
    git -C "$samples_dir" remote add origin https://github.com/NVIDIA/cloudxr-js-samples.git
    git -C "$samples_dir" fetch --depth 1 origin "$CXR_JS_SAMPLES_COMMIT"
    git -C "$samples_dir" checkout --detach FETCH_HEAD
fi

if [ -f "$context_dir/build/cloudxr/$sdk_name" ]; then
    cp "$context_dir/build/cloudxr/$sdk_name" "$sdk_file"
else
    echo "Downloading CloudXR.js SDK $CXR_JS_VERSION from NGC."
    curl --fail --location --retry 3 --output "$sdk_file" \
        "https://api.ngc.nvidia.com/v2/resources/org/nvidia/cloudxr-js/${CXR_JS_VERSION}/files?redirect=true&path=${sdk_name}"
fi

# Verify that a cached archive actually contains the requested SDK version.
tar -xOzf "$sdk_file" package/package.json > "$work_dir/sdk-package.json"
node - "$work_dir/sdk-package.json" "$CXR_JS_VERSION" <<'NODE'
const fs = require('node:fs');
const metadata = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
if (metadata.name !== '@nvidia/cloudxr' || metadata.version !== process.argv[3]) {
  throw new Error(`Expected @nvidia/cloudxr ${process.argv[3]}, got ${metadata.name} ${metadata.version}`);
}
NODE

cd "$samples_dir/react"
if [ "$CXR_MEASUREMENTS" = 1 ]; then
    node - "$CXR_JS_VERSION" <<'NODE'
const fs = require('node:fs');
const version = JSON.parse(fs.readFileSync('package.json', 'utf8')).version;
if (version !== process.argv[2]) {
  throw new Error(`Measured build requires matching sample/SDK versions; got sample ${version}, SDK ${process.argv[2]}. Use CXR_JS_SOURCE=upstream.`);
}
NODE
fi
sdk_dependency="file:../../$sdk_name"
if node - "$sdk_dependency" <<'NODE'
const fs = require('node:fs');
if (!fs.existsSync('package-lock.json')) process.exit(1);
const pkg = JSON.parse(fs.readFileSync('package.json', 'utf8'));
const lock = JSON.parse(fs.readFileSync('package-lock.json', 'utf8'));
const expected = process.argv[2];
const rootDependency = lock.packages?.['']?.dependencies?.['@nvidia/cloudxr'];
const sdkDependency = lock.packages?.['node_modules/@nvidia/cloudxr']?.resolved;
if (pkg.dependencies?.['@nvidia/cloudxr'] !== expected ||
    rootDependency !== expected || sdkDependency !== expected) process.exit(1);
NODE
then
    npm ci --no-audit --no-fund
else
    # Upstream samples do not ship a lockfile. A requested SDK version change
    # also needs a new dependency resolution, isolated to this build stage.
    echo 'Resolving dependencies: no matching lockfile for the requested CloudXR.js SDK.'
    npm install --no-audit --no-fund "../../$sdk_name"
fi
if [ "$CXR_MEASUREMENTS" = 1 ]; then
    # Keep instrumentation versioned outside the ignored SDK/sample staging tree.
    cp -a "$context_dir/docker/measurements/client" ./measurement
    if [ -f helpers/LoadIWER.ts ]; then
        npm install --no-audit --no-fund --save-exact iwer@2.2.1 @iwer/devui@2.2.0
        cp ./measurement/load-iwer.ts ./helpers/LoadIWER.ts
    fi
    CXR_MEASUREMENT_SAMPLE_REVISION=$(git -C "$samples_dir" rev-parse HEAD 2>/dev/null || printf '%s' local-source)
    CXR_MEASUREMENT_CLIENT_SHA256=$(node <<'NODE'
const fs = require('node:fs');
const crypto = require('node:crypto');
const hash = crypto.createHash('sha256');
for (const file of fs.readdirSync('measurement').sort()) {
  if (fs.statSync(`measurement/${file}`).isFile()) hash.update(file + '\0').update(fs.readFileSync(`measurement/${file}`)).update('\0');
}
process.stdout.write(hash.digest('hex'));
NODE
    )
    export CXR_MEASUREMENT_SAMPLE_REVISION CXR_MEASUREMENT_CLIENT_SHA256 CXR_JS_VERSION
    npx --no-install webpack --config ./measurement/webpack.measured.cjs
    mkdir -p build/measurements/vendor
    # Preserve the original sample's isolated, published IWER runtime and DevUI.
    # These files stay on our own server, so desktop labs need no CDN access.
    cp node_modules/iwer/build/iwer.min.js build/measurements/vendor/iwer-2.2.1.min.js
    cp node_modules/@iwer/devui/build/iwer-devui.min.js build/measurements/vendor/iwer-devui-2.2.0.min.js
    cp node_modules/iwer/LICENSE build/measurements/vendor/IWER-LICENSE.txt
    cp ./measurement/capabilities.html ./measurement/capabilities.js build/measurements/
    node - "$CXR_JS_VERSION" "$CXR_MEASUREMENT_SAMPLE_REVISION" <<'NODE'
const fs = require('node:fs');
const crypto = require('node:crypto');
const lock = fs.readFileSync('package-lock.json');
fs.writeFileSync('build/measurement-build.json', JSON.stringify({
  schemaVersion: 1, sdkVersion: process.argv[2], sampleRevision: process.argv[3],
  packageLockSha256: crypto.createHash('sha256').update(lock).digest('hex'),
  measurementClientSha256: process.env.CXR_MEASUREMENT_CLIENT_SHA256,
  desktopEmulator: { loader: 'local-umd', startup: 'before-sample-entry', iwerVersion: '2.2.1', devuiVersion: '2.2.0' },
  measurementsEnabled: true
}, null, 2) + '\n');
NODE
else
    npm run build
fi
mkdir -p /web-dist
cp -a build/. /web-dist/
