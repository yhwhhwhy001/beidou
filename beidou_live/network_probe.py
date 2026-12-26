"""Read-only direct DNS, TCP and verified TLS measurements against official Binance hosts."""

from __future__ import annotations

import json
import queue
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any
from urllib.parse import urlsplit

HOSTS = {"demo-fapi.binance.com", "testnet.binancefuture.com", "fapi.binance.com"}


def _resolve(host: str, seconds: float) -> list[Any]:
    # A DNS call cannot be cancelled by socket.settimeout. A daemon resolver lets this diagnostic
    # return within its budget even when the host resolver stalls. It carries no trading state.
    result: queue.Queue[Any] = queue.Queue(maxsize=1)

    def lookup() -> None:
        try:
            result.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError as error:
            result.put(error)

    threading.Thread(target=lookup, daemon=True).start()
    try:
        value = result.get(timeout=seconds)
    except queue.Empty:
        raise TimeoutError("DNS probe exhausted its budget") from None
    if isinstance(value, OSError):
        raise value
    return list(value)


@contextmanager
def _measure(stages: dict[str, Any], name: str) -> Iterator[None]:
    start = time.monotonic()
    row: dict[str, Any] = {"status": "ok"}
    stages[name] = row
    try:
        yield
    except Exception as error:
        row.update(status="error", error_class=type(error).__name__)
        raise
    finally:
        row["elapsed_ms"] = max(0.0, (time.monotonic() - start) * 1000)


def probe_network(rest_url: str, timeout_seconds: float = 10.0) -> dict[str, Any]:
    """Independent measurement at this time, with one budget covering resolution and all addresses.

    It uses resolved addresses for TCP and the original hostname for TLS SNI/certificate validation.
    It sends no HTTP requests or credentials and changes neither the application resolver nor its pool.
    """
    url = urlsplit(rest_url)
    if (
        url.scheme != "https"
        or url.hostname not in HOSTS
        or url.port not in (None, 443)
        or url.username is not None
        or url.password is not None
    ):
        raise ValueError("network probe requires an official Binance HTTPS host on port 443")
    if not 0 < timeout_seconds <= 60:
        raise ValueError("network probe timeout must be in (0, 60] seconds")
    start, wall = time.monotonic(), time.time()
    deadline = start + timeout_seconds
    result: dict[str, Any] = {
        "host": url.hostname,
        "route": "direct_socket_probe",
        "started_ms": round(wall * 1000),
        "budget_seconds": timeout_seconds,
        "ok": False,
        "stages": {name: {"status": "not_observed"} for name in ("dns", "tcp", "tls")},
    }
    connected: socket.socket | None = None
    secured: ssl.SSLSocket | None = None

    def remaining() -> float:
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError("network probe exhausted its budget")
        return value

    try:
        with _measure(result["stages"], "dns"):
            assert url.hostname is not None
            addresses = list(dict.fromkeys(_resolve(url.hostname, remaining())))
            if not addresses:
                raise OSError("DNS probe returned no addresses")
        result["address_count"] = len(addresses)
        with _measure(result["stages"], "tcp"):
            for index, (family, kind, protocol, _name, address) in enumerate(addresses):
                candidate = socket.socket(family, kind, protocol)
                try:
                    candidate.settimeout(remaining() / (len(addresses) - index))
                    candidate.connect(address)
                except OSError:
                    candidate.close()
                    if index == len(addresses) - 1:
                        raise
                else:
                    connected = candidate
                    result["address_family"] = "IPv6" if family == socket.AF_INET6 else "IPv4"
                    break
        with _measure(result["stages"], "tls"):
            assert connected is not None
            context = ssl.create_default_context()
            connected.settimeout(remaining())
            secured = context.wrap_socket(connected, server_hostname=url.hostname)
            result["tls_version"] = secured.version()
        result["ok"] = True
    except (OSError, TimeoutError):
        result["ok"] = False
    finally:
        if secured is not None:
            with suppress(OSError):
                secured.close()
        if connected is not None:
            with suppress(OSError):
                connected.close()
    result.update(
        completed_ms=round(time.time() * 1000),
        elapsed_ms=(time.monotonic() - start) * 1000,
        wall_elapsed_ms=(time.time() - wall) * 1000,
    )
    return result


def verification_probe(rest_url: str) -> str:
    """A separate, bounded probe of the public feed preserves the original CLI retry signal."""
    try:
        return "复算网络独立探测 " + json.dumps(probe_network(rest_url, timeout_seconds=5.0), sort_keys=True)
    except Exception as error:
        return f"复算网络独立探测不可用（{type(error).__name__}）"
