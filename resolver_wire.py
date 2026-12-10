"""Sınırlı, uzunluk önekli Unix soketi iletisi. HTTP veya TCP uç noktası açmaz."""
import json
from pathlib import Path
import socket
import socketserver
import stat
import struct


FRAME_LIMIT = 3 * 1024 * 1024
REQUEST_LIMIT = 24 * 1024


def receive_exact(connection, size):
    buffer = bytearray()
    while len(buffer) < size:
        block = connection.recv(min(65536, size - len(buffer)))
        if not block:
            raise ValueError("Çözümleyici iletisi kesildi.")
        buffer.extend(block)
    return buffer


def read_frame(connection, limit=FRAME_LIMIT):
    size, = struct.unpack("!I", receive_exact(connection, 4))
    if not 1 <= size <= limit:
        raise ValueError("Çözümleyici ileti boyutu geçersiz.")
    value = json.loads(receive_exact(connection, size))
    if not isinstance(value, dict):
        raise ValueError("Çözümleyici iletisi nesne olmalı.")
    return value


def write_frame(connection, value, limit=FRAME_LIMIT):
    data = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > limit:
        raise ValueError("Çözümleyici ileti boyutu sınırı aşıldı.")
    connection.sendall(struct.pack("!I", len(data)))
    connection.sendall(data)


def exchange(path, value, timeout):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        write_frame(connection, value, REQUEST_LIMIT)
        return read_frame(connection)


class UnixService(socketserver.TCPServer):
    address_family = getattr(socket, "AF_UNIX", None)
    request_queue_size = 4

    def __init__(self, path, handle, *, timeout=5):
        if self.address_family is None:
            raise ValueError("Bu işletim sistemi Unix soketi sunmuyor.")
        self.path = Path(path)
        self.handler = handle
        self.timeout = timeout
        try:
            mode = self.path.lstat().st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(mode):
                raise ValueError("Çözümleyici soket yolu başka bir dosya tarafından kullanılıyor.")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as check:
                check.settimeout(.15)
                try:
                    check.connect(str(self.path))
                except ConnectionRefusedError:
                    self.path.unlink()
                else:
                    raise ValueError("Bu çözümleyici soketinde başka bir hizmet çalışıyor.")
        super().__init__(str(self.path), _Handler)
        self.path.chmod(0o660)

    def server_close(self):
        super().server_close()
        self.path.unlink(missing_ok=True)

    def handle_error(self, request, client_address):
        # İstekler uzak URL içerebilir. İstisna ayrıntısı ya da yığın izi basılmaz.
        return


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(self.server.timeout)
        message = read_frame(self.request, REQUEST_LIMIT)
        write_frame(self.request, self.server.handler(message))
