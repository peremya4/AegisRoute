import http.client
import socket
import struct
import threading

import pytest

from aegis.diagnostics import transport
from aegis.diagnostics.transport import https_probe, socks5_connect
from aegis.proxy.client import ExternalProxyError


@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:8080"])
def test_https_explicit_transport_and_redirect_refusal(monkeypatch, proxy):
    seen = []

    class Connection:
        sock = None

        def __init__(self, host, port, **kwargs):
            seen.append(("connect", host, port))

        def set_tunnel(self, host, port):
            seen.append(("tunnel", host, port))

        def request(self, method, path, **kwargs):
            seen.append((method, path))

        def getresponse(self):
            class Response:
                status = 302

            return Response()

        def close(self):
            seen.append(("closed",))

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    monkeypatch.setenv("HTTPS_PROXY", "http://unwanted.invalid")
    result = https_probe("https://api.example.com/", proxy, 1, None)
    assert result["status"] == "warning" and result["actual_outbound"] == "unknown"
    assert len([s for s in seen if s[0] == "GET"]) == 1
    if proxy:
        assert seen[:2] == [("connect", "127.0.0.1", 8080), ("tunnel", "api.example.com", 443)]
    else:
        assert seen[0] == ("connect", "api.example.com", 443)


def test_ip_endpoint_must_return_expected_family(monkeypatch):
    class Connection:
        sock = None

        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pass

        def close(self):
            pass

        def getresponse(self):
            class Response:
                status = 200

                def read(self, size):
                    return b"203.0.113.1"

            return Response()

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    with pytest.raises(ValueError):
        https_probe("https://api.example.com/", None, 1, 6)


def _start_mock_socks5_server(handler):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    captured: dict = {}

    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(3.0)
                handler(conn, captured)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, thread, captured


def test_socks5h_connect_sends_atyp_domain_without_local_target_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host == "api.example.com":
            raise AssertionError("socks5h must not resolve target hostname locally")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)

    def handler(conn, captured):
        captured["greeting"] = conn.recv(3)
        conn.sendall(b"\x05\x00")
        hdr = conn.recv(4)
        length = conn.recv(1)[0]
        domain = conn.recv(length)
        port_bytes = conn.recv(2)
        captured["hdr"] = hdr
        captured["domain"] = domain
        captured["port"] = struct.unpack("!H", port_bytes)[0]
        # Reply: VER=5, REP=0 (succeeded), RSV=0, ATYP=1 (IPv4 127.0.0.1:0)
        conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
        captured["after_handshake"] = conn.recv(4)

    port, thread, captured = _start_mock_socks5_server(handler)
    sock = socks5_connect("127.0.0.1", port, "api.example.com", 443, remote_dns=True, timeout=2.0)
    try:
        sock.sendall(b"PING")
    finally:
        sock.close()
    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert captured["greeting"] == b"\x05\x01\x00"
    assert captured["hdr"] == b"\x05\x01\x00\x03"
    assert captured["domain"] == b"api.example.com"
    assert captured["port"] == 443
    assert captured["after_handshake"] == b"PING"


def test_socks5_connect_resolves_locally_and_sends_ipv4_atyp(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "api.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.10", port))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    def handler(conn, captured):
        captured["greeting"] = conn.recv(3)
        conn.sendall(b"\x05\x00")
        captured["request"] = conn.recv(10)
        conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")

    port, thread, captured = _start_mock_socks5_server(handler)
    sock = socks5_connect("127.0.0.1", port, "api.example.com", 443, remote_dns=False, timeout=2.0)
    sock.close()
    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert captured["greeting"] == b"\x05\x01\x00"
    assert captured["request"] == b"\x05\x01\x00\x01" + socket.inet_aton("203.0.113.10") + struct.pack("!H", 443)


def test_socks5_connect_rejects_auth_required_and_error_reply():
    def auth_required(conn, _captured):
        conn.recv(3)
        conn.sendall(b"\x05\x02")  # Username/password auth required

    port1, thread1, _ = _start_mock_socks5_server(auth_required)
    with pytest.raises(OSError, match="authentication method"):
        socks5_connect("127.0.0.1", port1, "api.example.com", 443, remote_dns=True, timeout=2.0)
    thread1.join(timeout=3.0)

    def refused_connect(conn, _captured):
        conn.recv(3)
        conn.sendall(b"\x05\x00")
        conn.recv(64)
        conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")  # REP=0x05 Connection refused

    port2, thread2, _ = _start_mock_socks5_server(refused_connect)
    with pytest.raises(OSError, match="0x05"):
        socks5_connect("127.0.0.1", port2, "api.example.com", 443, remote_dns=True, timeout=2.0)
    thread2.join(timeout=3.0)


def test_https_probe_via_socks5h_and_credential_rejection(monkeypatch):
    with pytest.raises(ExternalProxyError, match="Embedded credentials"):
        https_probe("https://api.example.com/", "socks5h://user:secret@127.0.0.1:1080", 1, None)

    seen = []

    class FakeSocks5Conn:
        sock = None

        def __init__(self, host, port, *, proxy_host, proxy_port, remote_dns, timeout, context):
            seen.append((host, port, proxy_host, proxy_port, remote_dns))

        def request(self, method, path, **kwargs):
            seen.append((method, path))

        def getresponse(self):
            class Response:
                status = 200

            return Response()

        def close(self):
            seen.append(("closed",))

    monkeypatch.setattr(transport, "_Socks5HTTPSConnection", FakeSocks5Conn)
    result = https_probe("https://api.example.com/", "socks5h://127.0.0.1:1080", 1, None)
    assert result["status"] == "ok" and result["http_status"] == 200
    assert seen[0] == ("api.example.com", 443, "127.0.0.1", 1080, True)

