import os
import socket

import pytest

from aegis.diagnostics import transport, windows
from aegis.diagnostics.doctor import doctor, route_candidates
from conftest import provider


@pytest.fixture
def local_state(monkeypatch):
    state = {
        "errors": [],
        "adapters": [{"name": "Ethernet", "status": "Up"}],
        "addresses": [{"interface": "Ethernet", "address": "192.0.2.10"}],
        "routes": [{"destination": "0.0.0.0/0", "interface": "Ethernet", "route_metric": 0, "interface_metric": 5}],
        "dns": [],
    }
    monkeypatch.setattr(windows, "collect", lambda: dict(state))
    return state


def test_local_mode_never_probes_network(monkeypatch, policy_factory, local_state):
    def forbidden(*args, **kwargs):
        raise AssertionError("external work attempted in local doctor")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(transport, "run_probe", forbidden)
    config = policy_factory(providers=[provider()])
    report = doctor(config, provider_id="example-api")
    assert all(item.status == "not_checked" for item in report.checks if item.name.startswith("external IP"))
    assert report.exit_code == 0


def test_external_proxy_check_reports_reachable_and_unreachable(policy_factory, local_state):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        config = policy_factory(providers=[provider()], proxy={"url": f"http://127.0.0.1:{port}"})
        report = doctor(config)
        check = next(c for c in report.checks if c.name == "external proxy")
        assert check.status == "ok" and check.data["reachable"] is True
        assert report.exit_code == 0
    finally:
        sock.close()

    closed_cfg = policy_factory(providers=[provider()], proxy={"url": f"http://127.0.0.1:{port}"})
    closed_report = doctor(closed_cfg)
    closed_check = next(c for c in closed_report.checks if c.name == "external proxy")
    assert closed_check.status == "warning" and closed_check.data["reachable"] is False
    assert closed_report.exit_code == 1


def test_online_probe_uses_verified_http_proxy_or_skips_protected(monkeypatch, policy_factory, local_state):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    calls = []

    def fake_probe(endpoint, proxy_url, timeout, family):
        calls.append((endpoint, proxy_url, family))
        return {"status": "ok", "detail": "Synthetic probe", "actual_outbound": "unknown"}

    monkeypatch.setattr(transport, "run_probe", fake_probe)
    try:
        cfg = policy_factory(providers=[provider()], proxy={"url": f"http://127.0.0.1:{port}"})
        report = doctor(cfg, online=True, provider_id="example-api")
        assert calls[-1] == ("https://v1.api.example.com/", f"http://127.0.0.1:{port}", None)
        assert report.exit_code == 0
    finally:
        sock.close()

    # With proxy closed, require_proxy provider must skip rather than falling back direct.
    calls.clear()
    cfg_closed = policy_factory(providers=[provider()], proxy={"url": f"http://127.0.0.1:{port}"})
    report_closed = doctor(cfg_closed, online=True, provider_id="example-api")
    assert all("v1.api.example.com" not in c[0] for c in calls)
    skipped = next(c for c in report_closed.checks if c.name == "provider v1.api.example.com")
    assert skipped.status == "not_checked"


def test_nonprotected_online_probe_runs_direct(monkeypatch, policy_factory, local_state):
    cfg = policy_factory(
        providers=[
            provider(
                "public",
                domains=[".example.com"],
                require_proxy=False,
                action="SYSTEM",
                probe_domains=["docs.example.com"],
            )
        ]
    )
    calls = []
    monkeypatch.setattr(
        transport,
        "run_probe",
        lambda endpoint, proxy_url, timeout, family: calls.append((endpoint, proxy_url)) or {
            "status": "ok",
            "detail": "HTTP response",
            "http_status": 200,
            "actual_outbound": "unknown",
        },
    )
    report = doctor(cfg, online=True, provider_id="public")
    assert calls[-1] == ("https://docs.example.com/", None)
    assert report.exit_code == 0


def test_invalid_config_and_unknown_provider(monkeypatch, policy_factory, local_state):
    monkeypatch.setattr(transport, "run_probe", lambda *a: pytest.fail("unexpected probe"))
    bad = doctor(None, online=True, config_error="configuration unreadable")
    assert bad.exit_code == 2

    cfg = policy_factory(providers=[provider()])
    unknown = doctor(cfg, online=True, provider_id="does-not-exist")
    assert unknown.exit_code == 2


def test_route_candidates_prefers_longest_prefix_and_lowest_metric():
    state = {
        "interfaces": [{"index": 1, "family": "IPv4", "state": "Connected"}, {"index": 2, "family": "IPv4", "state": "Connected"}],
        "routes": [
            {"destination": "0.0.0.0/0", "index": 1, "interface": "Default", "route_metric": 10, "interface_metric": 10},
            {"destination": "203.0.113.0/24", "index": 2, "interface": "Specific", "route_metric": 5, "interface_metric": 5},
        ],
    }
    chosen = route_candidates("203.0.113.42", state)
    assert len(chosen) == 1 and chosen[0]["interface"] == "Specific"


def test_online_probe_supports_verified_socks5h_proxy(monkeypatch, policy_factory, local_state):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    calls = []

    def fake_probe(endpoint, proxy_url, timeout, family):
        calls.append((endpoint, proxy_url, family))
        return {"status": "ok", "detail": "Synthetic SOCKS5H probe", "actual_outbound": "unknown"}

    monkeypatch.setattr(transport, "run_probe", fake_probe)
    try:
        cfg = policy_factory(providers=[provider()], proxy={"url": f"socks5h://127.0.0.1:{port}"})
        report = doctor(cfg, online=True, provider_id="example-api")
        assert calls[-1] == ("https://v1.api.example.com/", f"socks5h://127.0.0.1:{port}", None)
        check = next(c for c in report.checks if c.name == "provider v1.api.example.com")
        assert check.status == "ok"
        assert check.data["transport"] == "explicit SOCKS5H proxy (remote DNS)"
        assert report.exit_code == 0
    finally:
        sock.close()

