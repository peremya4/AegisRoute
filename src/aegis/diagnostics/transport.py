"""Explicit HTTP/HTTPS and RFC 1928 SOCKS5/SOCKS5H probe transports.

No ambient proxy discovery, redirects, or credential logging.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
from urllib.parse import urlsplit

from aegis.config.models import public_endpoint
from aegis.proxy.client import validate_proxy_url


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < count:
        chunk = sock.recv(count - len(chunks))
        if not chunk:
            raise OSError("Unexpected EOF during SOCKS5 handshake")
        chunks.extend(chunk)
    return bytes(chunks)


def socks5_connect(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    *,
    remote_dns: bool,
    timeout: float,
) -> socket.socket:
    """Establish a tunnelled TCP socket through a no-auth RFC 1928 SOCKS5/SOCKS5H proxy."""
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        # RFC 1928 greeting: VER=5, NMETHODS=1, METHOD=0x00 (NO AUTHENTICATION REQUIRED)
        sock.sendall(b"\x05\x01\x00")
        ver, method = _recv_exact(sock, 2)
        if ver != 0x05:
            raise OSError("Proxy did not speak SOCKS5")
        if method != 0x00:
            raise OSError(f"SOCKS5 proxy requires unsupported authentication method 0x{method:02x}")

        if remote_dns:
            host_bytes = target_host.encode("ascii")
            if not 1 <= len(host_bytes) <= 255:
                raise ValueError("Target hostname length invalid for SOCKS5H")
            addr_payload = b"\x03" + bytes([len(host_bytes)]) + host_bytes
        else:
            infos = socket.getaddrinfo(target_host, target_port, type=socket.SOCK_STREAM)
            if not infos:
                raise OSError("Local DNS resolution returned no addresses for SOCKS5 target")
            resolved_ip = ipaddress.ip_address(infos[0][4][0].split("%")[0])
            atyp = b"\x01" if resolved_ip.version == 4 else b"\x04"
            addr_payload = atyp + resolved_ip.packed

        request = b"\x05\x01\x00" + addr_payload + struct.pack("!H", target_port)
        sock.sendall(request)

        rep_ver, rep_code, _rsv, rep_atyp = _recv_exact(sock, 4)
        if rep_ver != 0x05:
            raise OSError("Invalid SOCKS5 reply version")
        if rep_atyp == 0x01:
            _recv_exact(sock, 6)  # 4-byte IPv4 + 2-byte port
        elif rep_atyp == 0x03:
            domain_len = _recv_exact(sock, 1)[0]
            _recv_exact(sock, domain_len + 2)
        elif rep_atyp == 0x04:
            _recv_exact(sock, 18)  # 16-byte IPv6 + 2-byte port
        else:
            raise OSError(f"Unsupported SOCKS5 reply address type 0x{rep_atyp:02x}")

        if rep_code != 0x00:
            raise OSError(f"SOCKS5 CONNECT rejected (reply code 0x{rep_code:02x})")
        return sock
    except Exception:
        sock.close()
        raise


class _Socks5HTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        proxy_host: str,
        proxy_port: int,
        remote_dns: bool,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy_host = proxy_host
        self._proxy_port = proxy_port
        self._remote_dns = remote_dns

    def connect(self) -> None:
        raw_sock = socks5_connect(
            self._proxy_host,
            self._proxy_port,
            self.host,
            self.port,
            remote_dns=self._remote_dns,
            timeout=float(self.timeout),
        )
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


def https_probe(endpoint: str, proxy_url: str | None, timeout: float, family: int | None) -> dict:
    """Called in a disposable child process so DNS is covered by a hard deadline."""
    parsed = urlsplit(public_endpoint(endpoint))
    if proxy_url:
        proxy = validate_proxy_url(proxy_url)
        if proxy.scheme == "http":
            conn: http.client.HTTPSConnection = http.client.HTTPSConnection(
                proxy.host,
                proxy.port,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
            conn.set_tunnel(parsed.hostname, 443)
        elif proxy.scheme in {"socks5", "socks5h"}:
            conn = _Socks5HTTPSConnection(
                parsed.hostname,
                443,
                proxy_host=proxy.host,
                proxy_port=proxy.port,
                remote_dns=(proxy.scheme == "socks5h"),
                timeout=timeout,
                context=ssl.create_default_context(),
            )
        else:
            raise ValueError(
                f"Unsupported proxy scheme {proxy.scheme!r} for online HTTPS probe; use http, socks5, or socks5h"
            )
    else:
        conn = http.client.HTTPSConnection(
            parsed.hostname,
            443,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
    try:
        conn.request("GET", parsed.path or "/", headers={"User-Agent": "AegisRoute/0.2 diagnostic"})
        peer = conn.sock.getpeername()[0] if conn.sock else None
        response = conn.getresponse()
        result = {"http_status": response.status, "peer": peer, "actual_outbound": "unknown"}
        if 300 <= response.status < 400:
            return {**result, "status": "warning", "detail": "redirect not followed"}
        if family is not None:
            raw = response.read(4097)
            if response.status != 200 or len(raw) > 4096:
                raise ValueError("IP endpoint did not return an IP")
            address = ipaddress.ip_address(raw.decode("ascii").strip())
            if address.version != family:
                raise ValueError("IP endpoint returned unexpected address family")
            result["external_ip"] = str(address)
        return {**result, "status": "ok", "detail": "TLS/HTTP response observed"}
    finally:
        conn.close()


def run_probe(endpoint: str, proxy_url: str | None, timeout: float, family: int | None) -> dict:
    payload = {"endpoint": endpoint, "proxy_url": proxy_url, "timeout": timeout, "family": family}
    try:
        environment = {
            key: value
            for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "VIRTUAL_ENV"}
        }
        result = subprocess.run(
            [sys.executable, "-m", "aegis.diagnostics.worker"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=environment,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            return {"status": "warning", "detail": "probe worker failed", "actual_outbound": "unknown"}
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {"status": "warning", "detail": "probe timeout (including DNS)", "actual_outbound": "unknown"}
    except (OSError, ValueError):
        return {"status": "warning", "detail": "probe unavailable", "actual_outbound": "unknown"}
