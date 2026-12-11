#!/usr/bin/env python3
"""Package the measurement source for a separate directory on the SSH-only host."""
# SPDX-License-Identifier: MIT
import argparse
import hashlib
import io
import json
from pathlib import Path
import tarfile


def main(argv=None):
    """Include only source/configuration and a checksum manifest, never session data."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('build/measurement-release/cloudxr-measurements-source.tar.gz'))
    parser.add_argument('--include-sdk', action='store_true', help='Include the existing local 6.2.0 SDK package for this user\'s server')
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    required = ['LICENSE', '.dockerignore', 'docker/Dockerfile', 'docker/build-web.sh',
                'docker/prepare-sdk.sh', 'docker/data/nginx-http.conf', 'docker/README.md', 'docker/TAILSCALE_HU.md',
                'docker/compose.measurements.yaml', 'docker/compose.measurements.tls.yaml']
    files = [root / filename for filename in required]
    extensions = {'.py', '.md', '.json', '.cjs', '.js', '.ts', '.html', '.template', '.conf', '.sh'}
    files += [file for file in (root / 'docker/measurements').rglob('*')
              if file.is_file() and file.suffix in extensions and '__pycache__' not in file.parts]
    if args.include_sdk:
        files.append(root / 'build/cloudxr/nvidia-cloudxr-6.2.0.tgz')
    files = sorted(set(files))
    manifest = {'schemaVersion': 1, 'description': 'Measurement source; no captured sessions or credentials', 'files': []}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(args.output, 'w:gz') as archive:
        for file in files:
            relative = file.relative_to(root).as_posix()
            data = file.read_bytes()
            manifest['files'].append({'path': relative, 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)})
            info = tarfile.TarInfo(relative)
            info.size = len(data); info.mode = 0o755 if file.suffix == '.sh' else 0o644
            archive.addfile(info, io.BytesIO(data))
        data = (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode()
        info = tarfile.TarInfo('MEASUREMENTS-MANIFEST.json'); info.size = len(data); info.mode = 0o644
        archive.addfile(info, io.BytesIO(data))
    print(args.output.resolve())
    print(str(len(files)) + ' source files; sha256=' + hashlib.sha256(args.output.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()
