"""Scene selection, provenance and web-build validation for native CloudXR."""
# SPDX-License-Identifier: MIT
import hashlib
import json
from pathlib import Path
import socket

ROOT = Path(__file__).resolve().parent.parent
MEASUREMENTS = ROOT / 'docker' / 'measurements'
SDK_VERSION = '6.2.0'
SAMPLE_REVISION = '29941936e90234a06847ba1c209d70f60b6b59bd'


def client_sha256():
    """Match docker/build-web.sh's fingerprint, including filenames and raw bytes."""
    digest = hashlib.sha256()
    for file in sorted((MEASUREMENTS / 'client').iterdir()):
        if file.is_file():
            digest.update(file.name.encode() + b'\0')
            digest.update(file.read_bytes())
            digest.update(b'\0')
    return digest.hexdigest()


def validate_web_root(directory):
    """Accept only the pinned, fully instrumented sample matching this checkout."""
    directory = Path(directory).resolve()
    metadata = json.loads((directory / 'measurement-build.json').read_text(encoding='utf-8-sig'))
    if (metadata.get('schemaVersion') != 1 or metadata.get('sdkVersion') != SDK_VERSION
            or metadata.get('sampleRevision') != SAMPLE_REVISION or metadata.get('measurementsEnabled') is not True
            or metadata.get('measurementClientSha256') != client_sha256()
            or metadata.get('desktopEmulator', {}).get('startup') != 'before-sample-entry'):
        raise ValueError('Client build does not match the pinned Magnum SDK/sample and measurement sources')
    for filename in ['index.html', 'bundle.js', 'measurements/capabilities.html', 'measurements/capabilities.js',
                     'measurements/vendor/iwer-2.2.1.min.js', 'measurements/vendor/iwer-devui-2.2.0.min.js']:
        if not (directory / filename).is_file():
            raise ValueError('Incomplete client build: missing ' + filename)
    return metadata


EXAMPLE = ROOT / 'plugins/nvidia/examples/cloudxr'
DEFAULT_MODEL = 'concrete_cat_statue.glb'


def sha256(file):
    with Path(file).open('rb') as source:
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
        return digest.hexdigest()


def choose_model(directory, requested_name=None, interactive=False):
    models = sorted((file for file in directory.iterdir()
                     if file.is_file() and file.suffix.lower() in {'.glb', '.obj'}),
                    key=lambda file: (file.name != DEFAULT_MODEL, file.name.casefold()))
    if not models:
        raise ValueError(f'No GLB or OBJ models found in {directory}')
    if requested_name is None and not interactive:
        requested_name = DEFAULT_MODEL
    if requested_name is not None:
        for file in models:
            if file.name.casefold() == requested_name.casefold():
                return file
        available = ', '.join(file.name for file in models)
        raise ValueError(f'Unknown model {requested_name!r}. Available: {available}')
    if len(models) == 1:
        return models[0]

    print('\nSelect the model before starting CloudXR:')
    for index, file in enumerate(models, 1):
        print(f'  {index}. {file.name}')
    while True:
        try:
            index = int(input('Model number [1]: ').strip() or '1')
        except ValueError:
            index = 0
        except EOFError:
            raise KeyboardInterrupt from None
        if 1 <= index <= len(models):
            return models[index - 1]
        print(f'Enter a number from 1 to {len(models)}.')


def model_references(file, directive, model_directory):
    with file.open(encoding='utf-8-sig', errors='replace') as source:
        for line in source:
            line = line.lstrip()
            if line.startswith(directive):
                # LÖVR resolves both MTL and diffuse image paths relative to the OBJ.
                dependency = (model_directory / line[len(directive):].strip()).resolve()
                if not dependency.is_relative_to(model_directory):
                    raise ValueError(f'{file.name} references a file outside the model directory: {dependency}')
                yield dependency


def scene_sha256(directory, model=None):
    """Hash the renderer and the selected model's inputs using relative filenames."""
    directory = directory.resolve()
    model_directory = directory / 'models'
    files = set(directory.glob('*.lua'))
    if model is None:
        # An attached runtime's selection is unknown. Record the checkout's scene files.
        files.update(file for file in model_directory.rglob('*') if file.is_file())
    else:
        model = model.resolve()
        if not model.is_relative_to(model_directory):
            raise ValueError(f'Model is outside the model directory: {model}')
        files.add(model)
        if model.suffix.lower() == '.obj':
            for material in model_references(model, 'mtllib ', model_directory):
                files.add(material)
                files.update(model_references(material, 'map_Kd ', model_directory))
    digest = hashlib.sha256()
    for file in sorted(files, key=lambda file: file.relative_to(directory).as_posix()):
        digest.update(file.relative_to(directory).as_posix().encode() + b'\0')
        with file.open('rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        digest.update(b'\0')
    return digest.hexdigest()


def load_json(file):
    return json.loads(Path(file).read_text(encoding='utf-8-sig'))


def check_port(address, port):
    """Check for a conflicting web listener before starting a runtime or opening a DB."""
    with socket.socket() as listener:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((address, port))


def port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.3):
            return True
    except OSError:
        return False
