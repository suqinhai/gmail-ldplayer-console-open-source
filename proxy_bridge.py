# -*- coding: utf-8 -*-
"""Local HTTP CONNECT proxy backed by an authenticated SOCKS5 upstream.

Android's global proxy setting accepts an HTTP proxy. LDPlayer runs on the same
host, so the bridge listens on all local interfaces and forwards every HTTPS
CONNECT through the configured SOCKS5 pool.
"""

from __future__ import annotations

import socket
import struct
import threading
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class SocksBridgeError(RuntimeError):
    pass


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise SocksBridgeError("upstream SOCKS5 closed the connection")
        chunks.extend(chunk)
    return bytes(chunks)


def open_socks_connection(
    proxy_url: str,
    target_host: str,
    target_port: int,
    timeout: float = 20,
) -> socket.socket:
    """Open a TCP stream through SOCKS5, resolving the target on the proxy side."""
    parsed = urllib.parse.urlsplit(proxy_url)
    if parsed.scheme not in {"socks5", "socks5h"}:
        raise SocksBridgeError(f"unsupported proxy scheme: {parsed.scheme or 'empty'}")
    if not parsed.hostname:
        raise SocksBridgeError("SOCKS5 proxy URL has no host")

    sock = socket.create_connection((parsed.hostname, parsed.port or 1080), timeout=timeout)
    sock.settimeout(timeout)
    try:
        methods = b"\x02\x00\x02" if (parsed.username or parsed.password) else b"\x01\x00"
        sock.sendall(b"\x05" + methods)
        chosen = _read_exact(sock, 2)
        if chosen[0] != 0x05:
            raise SocksBridgeError("invalid SOCKS5 version")
        method = chosen[1]
        if method == 0xFF:
            raise SocksBridgeError("SOCKS5 server rejected all auth methods")
        if method == 0x02:
            user = urllib.parse.unquote(parsed.username or "").encode("utf-8")
            password = urllib.parse.unquote(parsed.password or "").encode("utf-8")
            if len(user) > 255 or len(password) > 255:
                raise SocksBridgeError("SOCKS5 credentials are too long")
            sock.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password)
            auth = _read_exact(sock, 2)
            if auth[1] != 0x00:
                raise SocksBridgeError("SOCKS5 authentication failed")
        elif method != 0x00:
            raise SocksBridgeError(f"SOCKS5 server selected unsupported method {method}")

        raw_host = target_host.encode("idna")
        if len(raw_host) > 255:
            raise SocksBridgeError("target hostname is too long")
        try:
            packed = socket.inet_pton(socket.AF_INET, target_host)
            atyp = b"\x01"
            address = packed
        except OSError:
            try:
                packed = socket.inet_pton(socket.AF_INET6, target_host)
                atyp = b"\x04"
                address = packed
            except OSError:
                atyp = b"\x03"
                address = bytes([len(raw_host)]) + raw_host

        request = b"\x05\x01\x00" + atyp + address + struct.pack(">H", int(target_port))
        sock.sendall(request)
        reply = _read_exact(sock, 4)
        if reply[0] != 0x05 or reply[1] != 0x00:
            raise SocksBridgeError(f"SOCKS5 CONNECT failed with code {reply[1]}")
        if reply[3] == 0x01:
            _read_exact(sock, 4 + 2)
        elif reply[3] == 0x03:
            _read_exact(sock, _read_exact(sock, 1)[0] + 2)
        elif reply[3] == 0x04:
            _read_exact(sock, 16 + 2)
        return sock
    except Exception:
        sock.close()
        raise


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    finally:
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _read_http_response(reader: Any) -> tuple[bytes, list[bytes], bytes]:
    status = reader.readline()
    if not status:
        raise SocksBridgeError("upstream closed before an HTTP response")
    headers: list[bytes] = []
    while True:
        line = reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        headers.append(line)

    headers_text = b"".join(headers).lower()
    content_length = 0
    for line in headers:
        if line.lower().startswith(b"content-length:"):
            try:
                content_length = int(line.split(b":", 1)[1].strip())
            except ValueError:
                content_length = 0
    chunked = b"transfer-encoding: chunked" in headers_text

    body = b""
    if chunked:
        while True:
            size_line = reader.readline().strip()
            if not size_line:
                break
            try:
                size = int(size_line.split(b";", 1)[0], 16)
            except ValueError:
                break
            if size == 0:
                while True:
                    trailer = reader.readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            body += reader.read(size)
            reader.read(2)
    elif content_length:
        remaining = content_length
        while remaining > 0:
            chunk = reader.read(min(remaining, 65536))
            if not chunk:
                break
            body += chunk
            remaining -= len(chunk)
    return status, headers, body


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_CONNECT(self) -> None:
        bridge = self.server.bridge
        print(f"[bridge] CONNECT from={self.client_address} path={self.path!r}", flush=True)
        authority = self.path.rsplit("/", 1)[-1]
        host, _, raw_port = authority.partition(":")
        try:
            port = int(raw_port) if raw_port else 443
        except ValueError as exc:
            self.send_error(400, "invalid CONNECT port")
            return
        try:
            upstream = open_socks_connection(bridge.proxy_url, host, port)
        except Exception as exc:
            print(f"[bridge] CONNECT upstream failed: {exc!r}", flush=True)
            try:
                self.send_error(502, str(exc)[:200])
            except OSError:
                pass
            return
        try:
            self.send_response(200, "Connection established")
            self.send_header("Proxy-Agent", "Gmail-LD-SocksBridge/1.0")
            self.end_headers()
            first = threading.Thread(target=_pipe, args=(self.connection, upstream), daemon=True)
            second = threading.Thread(target=_pipe, args=(upstream, self.connection), daemon=True)
            first.start()
            second.start()
            first.join()
            second.join()
        except OSError as exc:
            print(f"[bridge] CONNECT pipe failed: {exc!r}", flush=True)
        finally:
            upstream.close()

    def _forward_http(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.hostname:
            target_host = parsed.hostname
            target_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        else:
            host_header = self.headers.get("Host", "")
            target_host = host_header.rsplit(":", 1)[0].strip() or "127.0.0.1"
            try:
                target_port = int(host_header.rsplit(":", 1)[1]) if ":" in host_header else 80
            except ValueError:
                target_port = 80

        content_length = 0
        try:
            content_length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            content_length = 0
        body = self.rfile.read(content_length) if content_length else b""

        try:
            bridge = self.server.bridge
            upstream = open_socks_connection(bridge.proxy_url, target_host, target_port)
            request_line = f"{self.command} {self.path} HTTP/1.1\r\n".encode("latin-1")
            header_lines = [request_line]
            has_host = False
            for key, value in self.headers.items():
                lower = key.lower()
                if lower in {"proxy-connection", "connection", "keep-alive", "proxy-authenticate"}:
                    continue
                if lower == "host":
                    has_host = True
                header_lines.append(f"{key}: {value}\r\n".encode("latin-1"))
            if not has_host:
                header_lines.append(f"Host: {target_host}:{target_port}\r\n".encode("latin-1"))
            header_lines.append(b"Connection: close\r\n\r\n")
            upstream.sendall(b"".join(header_lines) + body)

            reader = upstream.makefile("rb")
            status, headers, response_body = _read_http_response(reader)
            self.send_response_only(int(status.split(b" ", 1)[1].split(b" ", 1)[0]))
            for line in headers:
                key, _, value = line.partition(b":")
                if key.lower() not in {b"connection", b"keep-alive", b"proxy-connection"}:
                    self.send_header(key.decode("latin-1"), value.strip().decode("latin-1"))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(response_body)
            self.close_connection = True
        except Exception as exc:
            try:
                self.send_error(502, str(exc)[:200])
            except OSError:
                pass

    do_GET = _forward_http
    do_POST = _forward_http
    do_PUT = _forward_http
    do_DELETE = _forward_http
    do_HEAD = _forward_http
    do_OPTIONS = _forward_http


@dataclass
class ProxyBridge:
    proxy_url: str
    host: str
    port: int
    server: ThreadingHTTPServer
    thread: threading.Thread

    @classmethod
    def start(cls, proxy_url: str, host: str = "0.0.0.0", port: int = 0) -> "ProxyBridge":
        server = ThreadingHTTPServer((host, port), _Handler)
        server.daemon_threads = True
        bridge = cls(
            proxy_url=proxy_url,
            host=host,
            port=int(server.server_address[1]),
            server=server,
            thread=threading.Thread(target=server.serve_forever, daemon=True, name="socks5-bridge"),
        )
        server.bridge = bridge
        bridge.thread.start()
        return bridge

    def stop(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()

    @property
    def android_address(self) -> str:
        host = __import__("os").environ.get("ANDROID_PROXY_HOST", "198.18.0.1").strip()
        return f"{host or '10.0.2.2'}:{self.port}"


def configured_proxy_url() -> str:
    """Return the SOCKS5 pool URL from environment, preferring the explicit field."""
    return (
        __import__("os").environ.get("SOCKS5_PROXY_URL", "")
        or __import__("os").environ.get("PROXY_URL", "")
    ).strip()
