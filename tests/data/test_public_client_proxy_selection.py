"""The synchronous Binance bootstrap honors the profile's proxy opt-in."""

from __future__ import annotations

import json
import socketserver
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from beidou_data.binance_public import PublicClient


class LocalServer(HTTPServer):
    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = int(self.server_address[1])


@contextmanager
def server_time_endpoint(server_time: int) -> Iterator[tuple[str, list[str]]]:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            paths.append(self.path)
            payload = json.dumps({"serverTime": server_time}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: Any) -> None:
            pass

    server = LocalServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", paths
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


@pytest.mark.parametrize("trust_env", [None, True, False])
def test_sync_public_client_selects_the_requested_proxy_path(
    monkeypatch: pytest.MonkeyPatch, trust_env: bool | None
) -> None:
    for name in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    with server_time_endpoint(111) as (proxy, proxy_paths), server_time_endpoint(222) as (origin, origin_paths):
        monkeypatch.setenv("HTTP_PROXY", proxy)
        options = {} if trust_env is None else {"trust_env": trust_env}
        with PublicClient(origin, timeout=2, max_retries=0, **options) as client:
            result = client.server_time_ms()

    assert result == (222 if trust_env is False else 111)
    assert origin_paths == (["/fapi/v1/time"] if trust_env is False else [])
    assert proxy_paths == ([] if trust_env is False else [origin + "/fapi/v1/time"])
