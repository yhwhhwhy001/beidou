from __future__ import annotations

import socket
import ssl
import threading
import time

import pytest
from click.testing import CliRunner

from beidou_cli import main
from beidou_live.network_probe import probe_network


@pytest.mark.parametrize(
    "url",
    ["http://fapi.binance.com", "https://example.com", "https://key@fapi.binance.com", "https://fapi.binance.com:444"],
)
def test_probe_refuses_non_official_or_credentialed_hosts(url):
    with pytest.raises(ValueError):
        probe_network(url)


def test_dns_timeout_returns_without_waiting_for_resolver_thread(monkeypatch):
    released = threading.Event()

    def resolve(*args, **kwargs):
        released.wait(1)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    started = time.monotonic()
    try:
        result = probe_network("https://demo-fapi.binance.com", timeout_seconds=0.02)
        assert time.monotonic() - started < 0.2
        assert result["ok"] is False
        assert result["stages"]["dns"]["error_class"] == "TimeoutError"
        assert result["stages"]["tcp"] == {"status": "not_observed"}
    finally:
        released.set()


def test_probe_tries_next_address_and_keeps_original_tls_hostname(monkeypatch):
    from beidou_live import network_probe

    addresses = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
    ]
    monkeypatch.setattr(network_probe, "_resolve", lambda host, seconds: addresses)
    made = []

    class Stream:
        def __init__(self, family, *args):
            self.family, self.closed = family, False
            made.append(self)

        def settimeout(self, seconds):
            assert 0 < seconds <= 1

        def connect(self, address):
            if self.family == socket.AF_INET6:
                raise ConnectionRefusedError()

        def close(self):
            self.closed = True

        def version(self):
            return "TLSv1.3"

    class Context:
        def wrap_socket(self, stream, *, server_hostname):
            assert server_hostname == "demo-fapi.binance.com"
            return stream

    monkeypatch.setattr(socket, "socket", Stream)
    monkeypatch.setattr(ssl, "create_default_context", Context)
    result = probe_network("https://demo-fapi.binance.com", timeout_seconds=1)
    assert result["ok"] is True and result["address_family"] == "IPv4"
    assert all(row["status"] == "ok" and row["elapsed_ms"] >= 0 for row in result["stages"].values())
    assert len(made) == 2 and all(stream.closed for stream in made)


def test_cli_network_check_uses_public_probe_only(monkeypatch):
    monkeypatch.setattr("beidou_live.network_probe.probe_network", lambda url, seconds: {"ok": False})
    result = CliRunner().invoke(main, ["live", "network", "--check"])
    assert result.exit_code == 1
    assert '"configured_http_trust_env": false' in result.output


def test_verification_probe_keeps_public_host_and_omits_exception_details(monkeypatch):
    from beidou_live.network_probe import verification_probe

    seen = []

    def probe(url, timeout_seconds):
        seen.append((url, timeout_seconds))
        raise OSError("private details")

    monkeypatch.setattr("beidou_live.network_probe.probe_network", probe)
    result = verification_probe("https://fapi.binance.com")
    assert seen == [("https://fapi.binance.com", 5.0)]
    assert "OSError" in result and "private details" not in result
