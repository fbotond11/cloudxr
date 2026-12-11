#!/usr/bin/env python3
"""Prepare the Magnum measurement client without changing the normal Windows web UI."""
# SPDX-License-Identifier: MIT
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from measurement_common import MEASUREMENTS, ROOT, SAMPLE_REVISION, SDK_VERSION, client_sha256, validate_web_root

WORK = ROOT / 'build' / 'measurements-windows'
WEB_ROOT = WORK / 'web'


def run(arguments, cwd=None, env=None):
    """Execute explicit build commands without a shell or helper console window."""
    print('Build:', subprocess.list2cmdline([str(arg) for arg in arguments]), flush=True)
    subprocess.run([str(arg) for arg in arguments], cwd=cwd, env=env, check=True,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def build_client():
    """Rebuild from a separate pinned source tree; no Docker or renderer rebuild."""
    git, node = shutil.which('git'), shutil.which('node')
    if not git or not node:
        raise ValueError('Rebuilding the client requires Git and Node.js (20.19+); an existing measured web build can also be imported')
    npm_cli = Path(node).parent / 'node_modules' / 'npm' / 'bin' / 'npm-cli.js'
    if not npm_cli.is_file():
        raise ValueError('Cannot find npm-cli.js beside Node.js: ' + str(npm_cli))
    sdk = ROOT / 'build' / 'cloudxr' / f'nvidia-cloudxr-{SDK_VERSION}.tgz'
    if not sdk.is_file():
        raise ValueError('Missing SDK archive; run build.bat first: ' + str(sdk))
    with tarfile.open(sdk, 'r:gz') as archive:
        package = json.load(archive.extractfile('package/package.json'))
        if package.get('name') != '@nvidia/cloudxr' or package.get('version') != SDK_VERSION:
            raise ValueError('The SDK archive must contain @nvidia/cloudxr ' + SDK_VERSION)
    WORK.mkdir(parents=True, exist_ok=True)
    repository = ROOT / 'build' / 'cloudxr' / 'cloudxr-js-samples'
    found = subprocess.run([git, '-C', str(repository), 'cat-file', '-e', SAMPLE_REVISION + '^{commit}'],
                           capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if found.returncode:
        repository = WORK / 'sample-repository'
        if not (repository / '.git').is_dir():
            run([git, 'init', repository])
        run([git, '-C', repository, 'fetch', '--depth=1', 'https://github.com/NVIDIA/cloudxr-js-samples.git', SAMPLE_REVISION])
    source = WORK / 'client-source'
    source.mkdir(exist_ok=True)
    sample_tar = WORK / 'pinned-sample.tar'
    run([git, '-C', repository, 'archive', '--format=tar', '--output', sample_tar, SAMPLE_REVISION,
         'react', 'webpack-nvidia-cloudxr-alias.cjs'])
    # Git archive contains regular source files/directories; reject links and escaping paths.
    with tarfile.open(sample_tar) as archive:
        for member in archive:
            target = (source / member.name).resolve()
            if not target.is_relative_to(source) or not (member.isfile() or member.isdir()):
                raise ValueError('Unexpected sample archive member: ' + member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as stream, target.open('wb') as output:
                    shutil.copyfileobj(stream, output)
    shutil.copy2(sdk, WORK / sdk.name)
    react = source / 'react'
    package_file = react / 'package.json'
    package = json.loads(package_file.read_text(encoding='utf-8'))
    if package.get('version') != SDK_VERSION:
        raise ValueError('Sample and SDK versions must match')
    package['dependencies']['@nvidia/cloudxr'] = 'file:../../' + sdk.name
    package['devDependencies'].update({'iwer': '2.2.1', '@iwer/devui': '2.2.0'})
    package_file.write_text(json.dumps(package, indent=2) + '\n', encoding='utf-8')
    env = {**os.environ, 'npm_config_cache': str(WORK / 'npm-cache'),
           'CXR_JS_VERSION': SDK_VERSION, 'CXR_MEASUREMENT_SAMPLE_REVISION': SAMPLE_REVISION,
           'CXR_MEASUREMENT_CLIENT_SHA256': client_sha256()}
    env.pop('OVERRIDE_CLOUDXR_FILENAME', None)
    # Retain the resolved dependency lock on later rebuilds, as in the Docker builder.
    operation = 'ci' if (react / 'package-lock.json').is_file() else 'install'
    run([node, npm_cli, operation, '--no-audit', '--no-fund', '--prefer-offline'], cwd=react, env=env)
    shutil.copytree(MEASUREMENTS / 'client', react / 'measurement', dirs_exist_ok=True)
    shutil.copy2(react / 'measurement' / 'load-iwer.ts', react / 'helpers' / 'LoadIWER.ts')
    run([node, react / 'node_modules' / 'webpack-cli' / 'bin' / 'cli.js', '--config',
         './measurement/webpack.measured.cjs'], cwd=react, env=env)
    output = react / 'build'
    vendor = output / 'measurements' / 'vendor'
    vendor.mkdir(parents=True, exist_ok=True)
    for name, filename in [('iwer', 'iwer-2.2.1.min.js'), ('@iwer/devui', 'iwer-devui-2.2.0.min.js')]:
        original = 'iwer.min.js' if name == 'iwer' else 'iwer-devui.min.js'
        shutil.copy2(react / 'node_modules' / name / 'build' / original, vendor / filename)
    shutil.copy2(react / 'node_modules' / 'iwer' / 'LICENSE', vendor / 'IWER-LICENSE.txt')
    for filename in ['capabilities.html', 'capabilities.js']:
        shutil.copy2(MEASUREMENTS / 'client' / filename, output / 'measurements' / filename)
    metadata = {'schemaVersion': 1, 'sdkVersion': SDK_VERSION, 'sampleRevision': SAMPLE_REVISION,
                'packageLockSha256': hashlib.sha256((react / 'package-lock.json').read_bytes()).hexdigest(),
                'measurementClientSha256': client_sha256(), 'measurementsEnabled': True,
                'desktopEmulator': {'loader': 'local-umd', 'startup': 'before-sample-entry',
                                    'iwerVersion': '2.2.1', 'devuiVersion': '2.2.0'}}
    (output / 'measurement-build.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    return output


def prepare(from_web_root=None, rebuild=False):
    """Prefer the exact previously built Magnum assets when available locally."""
    if from_web_root is not None:
        source = Path(from_web_root).resolve()
        validate_web_root(source)
    else:
        if not rebuild:
            for source in [WEB_ROOT, ROOT / 'tmp' / 'measurement-web-startup-fixed']:
                try:
                    validate_web_root(source)
                except (OSError, ValueError):
                    continue
                break
            else:
                source = build_client()
        else:
            source = build_client()
    if source.resolve() != WEB_ROOT.resolve():
        shutil.copytree(source, WEB_ROOT, dirs_exist_ok=True)
    metadata = validate_web_root(WEB_ROOT)
    print(f'Measured client ready: {WEB_ROOT}\nSDK {metadata["sdkVersion"]}; client SHA-256 {metadata["measurementClientSha256"]}', flush=True)
    return WEB_ROOT


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--from-web-root', type=Path, help='Import a complete, matching Magnum measurement-web build')
    parser.add_argument('--rebuild', action='store_true', help='Rebuild from the pinned sample using npm')
    args = parser.parse_args(argv)
    try:
        prepare(args.from_web_root, args.rebuild)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Client preparation failed: {error}\n')


if __name__ == '__main__':
    main()
