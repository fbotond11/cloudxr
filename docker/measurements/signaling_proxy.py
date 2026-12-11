"""Optional same-origin WSS transport to a fixed, local native CloudXR WS endpoint."""
# SPDX-License-Identifier: MIT
import socket
import threading
from urllib.parse import urlsplit


def relay(handler, target, stop):
    """Forward the upgrade and opaque WebSocket bytes; media stays on WebRTC."""
    origin = handler.headers.get('Origin')
    if (origin and urlsplit(origin).netloc != handler.headers.get('Host')):
        handler.send_json(403, {'error': 'Cross-origin signaling is not allowed'})
        return
    if handler.headers.get('Sec-WebSocket-Version') != '13' or not handler.headers.get('Sec-WebSocket-Key'):
        handler.send_json(400, {'error': 'Expected a WebSocket upgrade'})
        return
    try:
        upstream = socket.create_connection(target, timeout=4)
    except OSError:
        handler.send_json(502, {'error': 'The local CloudXR signaling endpoint is unavailable'})
        return
    handler.close_connection = True
    finished = threading.Event()
    client = handler.connection
    with upstream:
        headers = [f'GET {handler.path} HTTP/1.1', f'Host: {target[0]}:{target[1]}']
        headers += [f'{key}: {value}' for key, value in handler.headers.items()
                    if key.lower() not in ['host', 'proxy-connection']]
        try:
            upstream.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode('iso-8859-1'))
        except OSError:
            handler.send_json(502, {'error': 'The local CloudXR signaling handshake failed'})
            return
        client.settimeout(.5)
        upstream.settimeout(.5)

        def copy(source, destination):
            try:
                while not finished.is_set() and not stop.is_set():
                    try:
                        data = source.recv(65536)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    destination.sendall(data)
            except OSError:
                pass
            finally:
                finished.set()

        # A WebSocket client sends frames only after receiving the 101 response;
        # no frame bytes are buffered by BaseHTTPRequestHandler's header reader.
        forward = threading.Thread(target=copy, args=(client, upstream), daemon=True, name='cloudxr-signaling')
        forward.start()
        try:
            copy(upstream, client)
        finally:
            finished.set()
            for connection in [upstream, client]:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            forward.join(timeout=2)
