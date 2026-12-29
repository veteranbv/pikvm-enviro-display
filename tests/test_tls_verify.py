"""The request leaves the board only after the server's certificate was checked."""

import binascii
import importlib
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Only what MicroPython has and Python does not. Another test file may have added them already.
for name, attributes in {
    "machine": {},
    "network": {"STA_IF": 0, "WLAN": lambda _mode: None},
    "ntptime": {},
    "ubinascii": {"b2a_base64": binascii.b2a_base64, "hexlify": binascii.hexlify},
}.items():
    if name not in sys.modules:
        sys.modules[name] = types.ModuleType(name)
        sys.modules[name].__dict__.update(attributes)

pikvm_client = importlib.import_module("pikvm_client")


def _der_ca(directory):
    pem = directory / "ca.pem"
    key = directory / "ca.key"
    der = directory / "ca.der"
    subprocess.check_call(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(pem),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=pikvm-test",
            "-addext",
            "subjectAltName=DNS:pikvm.test",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.check_call(
        ["openssl", "x509", "-in", str(pem), "-outform", "DER", "-out", str(der)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return der


class _MicroTls:
    """Python's TLS socket with MicroPython's manners: None instead of an exception while nothing is ready."""

    def __init__(self, sock):
        self.sock = sock
        self.fileno, self.close = sock.fileno, sock.close

    def _call(self, method, argument):
        try:
            return method(argument)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return None

    def write(self, data):
        return self._call(self.sock.write, data)

    def read(self, size):
        return self._call(self.sock.read, size)


class TlsVerifyTest(unittest.TestCase):
    def _request(self, host, cert, trusted):
        """Ask a real TLS server. Returns the answer and what the server received."""
        received = []
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert / "ca.pem", cert / "ca.key")

        def serve():
            conn = server.accept()[0]
            conn.settimeout(5)
            try:
                with server_ctx.wrap_socket(conn, server_side=True) as tls:
                    received.append(tls.recv(1000))
                    tls.sendall(b"HTTP/1.0 200 OK\r\n\r\nhello")
                    tls.unwrap()
            except OSError:
                conn.close()

        real_context, opened = pikvm_client._load_ssl_context, []

        def context(verify, ca_file):
            def wrap_socket(*args, **kwargs):
                opened.append(_MicroTls(ctx.wrap_socket(*args, **kwargs)))
                return opened[-1]

            ctx = real_context(verify, ca_file)
            return types.SimpleNamespace(wrap_socket=wrap_socket)

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            address = server.getsockname()
            thread = threading.Thread(target=serve)
            thread.start()
            with (
                mock.patch.object(pikvm_client, "_load_ssl_context", context),
                mock.patch.object(pikvm_client.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", address)]),
                mock.patch.object(time, "ticks_ms", lambda: int(time.monotonic() * 1000), create=True),
                mock.patch.object(time, "ticks_diff", lambda a, b: a - b, create=True),
            ):
                client = pikvm_client.PiKVMClient(types.SimpleNamespace(), "1.0")
                answer = client.http_request("GET", "https://%s/secret" % host, ca_file=str(trusted / "ca.der"))
            thread.join(10)
        self.assertEqual([tls.fileno() for tls in opened], [-1], "a socket was left open")
        return answer, b"".join(received)

    def test_the_request_goes_only_to_a_verified_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            pikvm, stranger = Path(tmp, "pikvm"), Path(tmp, "stranger")
            for folder in (pikvm, stranger):
                folder.mkdir()
                _der_ca(folder)
            answer, received = self._request("pikvm.test", pikvm, trusted=pikvm)
            self.assertEqual(answer, (200, b"hello"))
            self.assertTrue(received.startswith(b"GET /secret HTTP/1.0\r\n"))
            for name, host, cert in (("wrong CA", "pikvm.test", stranger), ("wrong name", "other.test", pikvm)):
                with self.subTest(name):
                    self.assertEqual(self._request(host, cert, trusted=pikvm), ((None, None), b""))

    def test_verify_true_fails_closed_without_ca(self):
        with self.assertRaises(OSError):
            pikvm_client._load_ssl_context(True, "missing-ca.der")

    def test_verify_true_fails_closed_on_empty_ca(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp, "empty.der")
            empty.write_bytes(b"")
            with self.assertRaises(OSError):
                pikvm_client._load_ssl_context(True, str(empty))

    def test_basic_auth_never_sent_without_verified_tls(self):
        with tempfile.TemporaryDirectory() as tmp:
            pikvm, stranger = Path(tmp, "pikvm"), Path(tmp, "stranger")
            for folder in (pikvm, stranger):
                folder.mkdir()
                _der_ca(folder)
            received = []
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(stranger / "ca.pem", stranger / "ca.key")

            def serve(srv):
                conn = srv.accept()[0]
                conn.settimeout(5)
                try:
                    with server_ctx.wrap_socket(conn, server_side=True) as tls:
                        received.append(tls.recv(1000))
                        tls.sendall(b'HTTP/1.0 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}')
                        tls.unwrap()
                except OSError:
                    conn.close()

            real_context = pikvm_client._load_ssl_context

            def context(verify, ca_file):
                ctx = real_context(verify, ca_file)
                return types.SimpleNamespace(
                    wrap_socket=lambda *a, **k: _MicroTls(ctx.wrap_socket(*a, **k))
                )

            with socket.socket() as server:
                server.bind(("127.0.0.1", 0))
                server.listen(1)
                address = server.getsockname()
                thread = threading.Thread(target=serve, args=(server,))
                thread.start()
                wlan = types.SimpleNamespace(isconnected=lambda: True)
                cfg = types.SimpleNamespace(
                    PIKVM_HOST="pikvm.test",
                    PIKVM_USER="admin",
                    PIKVM_PASS="supersecret",
                    PIKVM_TLS_VERIFY=True,
                    PIKVM_CA_FILE=str(pikvm / "ca.der"),
                )
                with (
                    mock.patch.object(sys.modules["network"], "WLAN", lambda _m: wlan, create=True),
                    mock.patch.object(pikvm_client, "_load_ssl_context", context),
                    mock.patch.object(pikvm_client.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", address)]),
                    mock.patch.object(time, "ticks_ms", lambda: int(time.monotonic() * 1000), create=True),
                    mock.patch.object(time, "ticks_diff", lambda a, b: a - b, create=True),
                ):
                    client = pikvm_client.PiKVMClient(cfg, "1.0")
                    port, _, _, _ = client.poll_pikvm()
                thread.join(10)
            self.assertIsNone(port)
            self.assertEqual(b"".join(received), b"", "Basic Auth left the board to an untrusted server")


if __name__ == "__main__":
    unittest.main()
