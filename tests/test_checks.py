from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from uptimer.checks import CheckRunner
from uptimer.checks.dns import DnsLookupError, check_dns, evaluate_dns, system_resolver
from uptimer.checks.http import evaluate_http
from uptimer.checks.tls import (
    certificate_not_after,
    check_tls,
    evaluate_tls,
    fetch_peer_certificate,
    parse_certificate,
)
from uptimer.config import DnsOptions, HttpOptions, TlsOptions
from uptimer.demo.certs import generate_self_signed
from uptimer.domain import Outcome

URL = "https://api.example.test/health"


async def no_sleep(_seconds: float) -> None:
    return None


# ---------------------------------------------------------------------- HTTP
def test_evaluate_http_rules():
    opts = HttpOptions(url=URL, keyword="ok")
    assert evaluate_http(200, "all ok", 50, opts, None).outcome is Outcome.UP
    assert evaluate_http(500, "ok", 50, opts, None).reason == "unexpected status 500"
    assert "missing" in evaluate_http(200, "nope", 50, opts, None).reason
    slow = evaluate_http(200, "ok", 900, opts, 500)
    assert slow.outcome is Outcome.DEGRADED
    assert "900 ms" in slow.reason
    absent = HttpOptions(url=URL, keyword="Exception", keyword_absent=True)
    assert evaluate_http(200, "Traceback Exception", 5, absent, None).outcome is Outcome.DOWN
    assert evaluate_http(200, "fine", 5, absent, None).outcome is Outcome.UP


@respx.mock
async def test_http_up_with_keyword(make_spec):
    respx.get(URL).respond(200, text='{"status":"ok"}')
    spec = make_spec(http={"url": URL, "keyword": '"status":"ok"'})
    async with CheckRunner() as runner:
        result = await runner.run(spec)
    assert result.outcome is Outcome.UP
    assert result.latency_ms is not None
    assert result.attempts == 1


@respx.mock
async def test_http_wrong_status_is_down(make_spec):
    respx.get(URL).respond(503)
    async with CheckRunner() as runner:
        result = await runner.run(make_spec())
    assert result.outcome is Outcome.DOWN
    assert result.reason == "unexpected status 503"


@respx.mock
async def test_http_follows_redirects_only_when_enabled(make_spec):
    respx.get(URL).respond(301, headers={"Location": "https://api.example.test/new"})
    respx.get("https://api.example.test/new").respond(200)
    async with CheckRunner() as runner:
        followed = await runner.run(make_spec())
        not_followed = await runner.run(
            make_spec(http={"url": URL, "follow_redirects": False, "expected_status": [200]})
        )
    assert followed.outcome is Outcome.UP
    assert not_followed.reason == "unexpected status 301"


@respx.mock
async def test_http_timeout_and_connection_errors(make_spec):
    route = respx.get(URL)
    route.side_effect = httpx.ConnectTimeout("slow")
    async with CheckRunner() as runner:
        timeout = await runner.run(make_spec())
        route.side_effect = httpx.ConnectError("refused")
        refused = await runner.run(make_spec())
        route.side_effect = httpx.TooManyRedirects("loop")
        loop = await runner.run(make_spec())
    assert timeout.reason == "timeout after 5s"
    assert refused.reason.startswith("ConnectError")
    assert loop.reason == "too many redirects"


@respx.mock
async def test_retries_recover_from_a_single_blip(make_spec):
    route = respx.get(URL)
    route.side_effect = [httpx.Response(502), httpx.Response(200)]
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    async with CheckRunner(sleep=fake_sleep) as runner:
        result = await runner.run(make_spec(retries=2, retry_delay_s=2))
    assert result.outcome is Outcome.UP
    assert result.attempts == 2
    assert sleeps == [2]


@respx.mock
async def test_retries_exhausted_reports_last_failure(make_spec):
    respx.get(URL).respond(500)
    async with CheckRunner(sleep=no_sleep) as runner:
        result = await runner.run(make_spec(retries=2))
    assert result.outcome is Outcome.DOWN
    assert result.attempts == 3


@respx.mock
async def test_latency_threshold_marks_degraded(make_spec):
    async def slow(_request):
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    respx.get(URL).mock(side_effect=slow)
    async with CheckRunner() as runner:
        result = await runner.run(make_spec(latency_threshold_ms=10))
    assert result.outcome is Outcome.DEGRADED


async def test_probe_enforces_overall_timeout(make_spec, monkeypatch):
    spec = make_spec(timeout_s=0.05, interval_s=1)

    async def hang(*_a, **_k):
        await asyncio.sleep(5)

    async with CheckRunner() as runner:
        monkeypatch.setattr(runner, "_dispatch", hang)
        result = await asyncio.wait_for(runner.probe(spec), timeout=3)
    assert result.outcome is Outcome.DOWN
    assert "timeout" in result.reason


# ----------------------------------------------------------------------- TCP
async def test_tcp_open_and_closed_ports(make_spec):
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, CheckRunner() as runner:
        up = await runner.run(
            make_spec(type="tcp", http=None, tcp={"host": "127.0.0.1", "port": port})
        )
    # Grab a free port and close it so nothing listens there.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
    async with CheckRunner() as runner:
        down = await runner.run(
            make_spec(type="tcp", http=None, tcp={"host": "127.0.0.1", "port": closed_port})
        )
    assert up.outcome is Outcome.UP
    assert up.reason == f"port {port} open"
    assert down.outcome is Outcome.DOWN
    assert "connection failed" in down.reason


async def test_tcp_slow_connect_is_degraded(make_spec):
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, CheckRunner() as runner:
        result = await runner.run(
            make_spec(
                type="tcp",
                http=None,
                latency_threshold_ms=1e-6,
                tcp={"host": "127.0.0.1", "port": port},
            )
        )
    assert result.outcome is Outcome.DEGRADED


# ----------------------------------------------------------------------- DNS
def test_evaluate_dns_normalizes_and_requires_expected():
    opts = DnsOptions(name="example.test", record_type="CNAME", expected=["LB.Example.test."])
    assert evaluate_dns(["lb.example.test."], opts, 1).outcome is Outcome.UP
    missing = evaluate_dns(["other.example.test."], opts, 1)
    assert missing.outcome is Outcome.DOWN
    assert "expected lb.example.test" in missing.reason
    assert evaluate_dns([], opts, 1).reason == "no CNAME records"
    txt = DnsOptions(name="x", record_type="TXT", expected=["v=spf1 -all"])
    assert evaluate_dns(['"v=spf1 -all"'], txt, 1).outcome is Outcome.UP


async def test_dns_with_fake_resolver(make_spec):
    async def resolver(opts, _timeout):
        if opts.name == "nx.example.test":
            raise DnsLookupError("NXDOMAIN")
        if opts.name == "hang.example.test":
            await asyncio.sleep(5)
        return ["10.0.0.5"]

    async with CheckRunner(resolver=resolver) as runner:
        ok = await runner.run(
            make_spec(
                type="dns",
                http=None,
                timeout_s=0.2,
                dns={"name": "db.example.test", "expected": ["10.0.0.5"]},
            )
        )
        nx = await runner.run(make_spec(type="dns", http=None, dns={"name": "nx.example.test"}))
    slow = await check_dns(DnsOptions(name="hang.example.test"), 0.05, resolver)
    assert ok.outcome is Outcome.UP
    assert ok.reason == "A 10.0.0.5"
    assert nx.reason == "NXDOMAIN"
    assert slow.reason == "timeout after 0.05s"


async def test_system_resolver_reads_localhost():
    answers = await system_resolver(DnsOptions(name="localhost", record_type="A"), 2)
    assert "127.0.0.1" in answers
    with pytest.raises(DnsLookupError):
        await system_resolver(DnsOptions(name="does-not-exist.invalid"), 2)


async def test_dnspython_path_reports_errors():
    # Nothing answers DNS here: the query is refused or times out inside dnspython.
    opts = DnsOptions(name="example.test", record_type="TXT", nameserver="127.0.0.1")
    probe = await check_dns(opts, 0.3)
    assert probe.outcome is Outcome.DOWN
    assert probe.reason


# ----------------------------------------------------------------------- TLS
NOW = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("days", "outcome", "fragment"),
    [
        (90, Outcome.UP, "valid for 90 days"),
        (21, Outcome.DEGRADED, "warn <= 21"),
        (8, Outcome.DEGRADED, "expires in 8 days"),
        (7, Outcome.DOWN, "critical <= 7"),
        (1, Outcome.DOWN, "expires in 1 days"),
        (-2, Outcome.DOWN, "expired"),
    ],
)
def test_evaluate_tls_thresholds(days, outcome, fragment):
    probe = evaluate_tls(NOW + timedelta(days=days), NOW, TlsOptions(host="h"))
    assert probe.outcome is outcome
    assert fragment in probe.reason


def test_parse_generated_certificate():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    cert = generate_self_signed("svc.example.test", valid_days=30, not_before=start)
    assert certificate_not_after(cert.der) == start + timedelta(days=30)
    assert parse_certificate(cert.der).subject.rfc4514_string() == "CN=svc.example.test"
    with pytest.raises(ValueError, match="could not parse"):
        parse_certificate(b"not a cert")


async def test_check_tls_with_fake_fetcher_and_errors():
    cert = generate_self_signed(valid_days=10)

    async def fetch(_opts, _timeout):
        return cert.der

    async def broken(_opts, _timeout):
        raise ssl.SSLError("handshake failure")

    async def garbage(_opts, _timeout):
        return b"junk"

    opts = TlsOptions(host="h")
    assert (await check_tls(opts, 5, datetime.now(UTC), fetch)).outcome is Outcome.DEGRADED
    assert "handshake failed" in (await check_tls(opts, 5, None, broken)).reason
    assert "could not parse" in (await check_tls(opts, 5, None, garbage)).reason


@contextlib.asynccontextmanager
async def tls_server(cert, tmp_path):
    cert_file, key_file = tmp_path / "c.pem", tmp_path / "k.pem"
    cert_file.write_bytes(cert.cert_pem)
    key_file.write_bytes(cert.key_pem)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert_file, key_file)

    async def handle(_reader, writer):
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
    async with server:
        yield server.sockets[0].getsockname()[1]


async def test_tls_against_real_handshake(tmp_path, make_spec):
    cert = generate_self_signed("localhost", valid_days=5)
    async with tls_server(cert, tmp_path) as port:
        der = await fetch_peer_certificate(
            TlsOptions(host="127.0.0.1", port=port, server_name="localhost", verify=False), 5
        )
        assert der == cert.der
        async with CheckRunner() as runner:
            unverified = await runner.run(
                make_spec(
                    type="tls",
                    http=None,
                    tls={
                        "host": "127.0.0.1",
                        "port": port,
                        "server_name": "localhost",
                        "verify": False,
                    },
                )
            )
            verified = await runner.run(
                make_spec(
                    type="tls",
                    http=None,
                    tls={"host": "127.0.0.1", "port": port, "server_name": "localhost"},
                )
            )
    assert unverified.outcome is Outcome.DOWN
    assert "critical" in unverified.reason
    assert verified.outcome is Outcome.DOWN
    assert "verification failed" in verified.reason
