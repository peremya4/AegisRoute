"""Read-only diagnostics for local configuration, optional external proxy, and explicit probes."""
import ipaddress
import os
import time
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from aegis.config.loader import LoadedPolicy
from aegis.config.models import Action
from aegis.diagnostics import transport, windows
from aegis.proxy.client import check_proxy_reachable
from aegis.routing.engine import explain


class Check(BaseModel):
    name: str
    status: Literal["ok", "warning", "error", "unknown", "not_checked"]
    detail: str
    data: dict[str, Any] = Field(default_factory=dict)


class DoctorReport(BaseModel):
    online: bool
    checks: list[Check] = Field(default_factory=list)
    limitations: str = (
        "Checked local observable indicators only. External proxy TCP reachability does not prove "
        "upstream connectivity or system-wide application routing."
    )

    @property
    def exit_code(self) -> int:
        statuses = {item.status for item in self.checks}
        if "error" in statuses:
            return 2
        if statuses & {"warning", "unknown"}:
            return 1
        return 0

    def add(self, name, status, detail, **data):
        self.checks.append(Check(name=name, status=status, detail=detail, data=data))


def route_candidates(peer: str, state: dict) -> list[dict]:
    """OS route candidates, not a guarantee about an application's final egress."""
    if not isinstance(peer, str):
        return []
    try:
        address = ipaddress.ip_address(peer.split("%")[0])
    except ValueError:
        return []
    candidates = []
    for route in state.get("routes", []):
        try:
            network = ipaddress.ip_network(route.get("destination", ""), strict=False)
        except ValueError:
            continue
        if network.version != address.version or address not in network:
            continue
        interfaces = [
            i for i in state.get("interfaces", [])
            if i.get("index") == route.get("index") and i.get("family") == f"IPv{address.version}"
        ]
        if interfaces and all(i.get("state") == "Disconnected" for i in interfaces):
            continue
        metric, interface_metric = route.get("route_metric"), route.get("interface_metric")
        total = metric + interface_metric if isinstance(metric, int) and isinstance(interface_metric, int) else None
        candidates.append({
            "interface": route.get("interface"),
            "prefix": str(network),
            "prefix_length": network.prefixlen,
            "combined_metric": total,
        })
    if not candidates:
        return []
    longest = max(c["prefix_length"] for c in candidates)
    candidates = [c for c in candidates if c["prefix_length"] == longest]
    if all(c["combined_metric"] is not None for c in candidates):
        best = min(c["combined_metric"] for c in candidates)
        candidates = [c for c in candidates if c["combined_metric"] == best]
    return candidates


def doctor(config: LoadedPolicy | None, *, online=False, provider_id=None, config_error=None) -> DoctorReport:
    report = DoctorReport(online=online)
    if config is None and config_error is None:
        config_error = "No configuration loaded"
    report.add("configuration", "error" if config_error else "ok", config_error or "Configuration valid")

    os_state: dict[str, Any] = {}
    if os.name == "nt":
        os_state = windows.collect()
        errors = os_state.pop("errors", [])
        report.add(
            "host network",
            "unknown" if errors else "ok",
            "; ".join(errors) if errors else "Local interfaces, routes, and DNS settings observed",
            **os_state,
        )
    else:
        report.add("host network", "not_checked", "Detailed OS interface inspection is Windows-only")

    proxy_url: str | None = None
    proxy_reachable = False
    if config:
        proxy_url = config.policy.proxy.url or config.policy.diagnostics.http_proxy_url
        report.add(
            "policy expectations",
            "ok",
            "Expected routing policy; not a runtime guarantee",
            require_proxy_profiles=[p.id for p in config.providers.values() if p.require_proxy],
            default_action=config.policy.default_action.value,
            explicit_proxy_configured=proxy_url is not None,
        )
        if proxy_url is not None:
            pcheck = check_proxy_reachable(proxy_url, timeout=min(2.0, config.policy.diagnostics.timeout))
            proxy_reachable = pcheck.reachable
            pdata = {k: v for k, v in pcheck.to_dict().items() if k not in {"status", "detail"}}
            report.add(
                "external proxy",
                "ok" if pcheck.reachable else "warning",
                pcheck.detail,
                proxy_status=pcheck.status,
                **pdata,
            )
        else:
            report.add("external proxy", "not_checked", "No external proxy configured; direct mode active")

    if not online:
        report.add("external IPv4", "not_checked", "Requires --online")
        report.add("external IPv6", "not_checked", "Requires --online")
        report.add("provider availability", "not_checked", "Requires --online --provider")
        return report

    if not config or config_error:
        report.add("online probes", "not_checked", "Skipped: valid configuration required")
        return report

    if provider_id is not None and provider_id not in config.providers:
        report.add("provider availability", "error", "Unknown provider ID; no online requests made")
        return report

    settings = config.policy.diagnostics
    deadline = time.monotonic() + settings.online_deadline
    probe_proxy_scheme = urlsplit(proxy_url).scheme.lower() if proxy_url else ""
    supported_probe_proxy = (
        proxy_url
        if proxy_url and probe_proxy_scheme in {"http", "socks5", "socks5h"} and proxy_reachable
        else None
    )

    def _transport_label(via_proxy: str | None) -> str:
        if not via_proxy:
            return "OS route (direct)"
        scheme = urlsplit(via_proxy).scheme.lower()
        if scheme == "socks5h":
            return "explicit SOCKS5H proxy (remote DNS)"
        if scheme == "socks5":
            return "explicit SOCKS5 proxy (local DNS)"
        return "explicit HTTP CONNECT proxy"

    def probe(name, endpoint, via_proxy, expected, family=None):
        remaining = deadline - time.monotonic()
        context = {
            "purpose": name,
            "endpoint": endpoint,
            "expected_action": expected,
            "transport": _transport_label(via_proxy),
            "actual_outbound": "unknown",
        }
        if remaining <= 0:
            report.add(name, "not_checked", "Online deadline exhausted", **context)
            return
        result = transport.run_probe(endpoint, via_proxy, min(settings.timeout, remaining), family)
        if result.get("peer") and via_proxy is None and os_state:
            result["os_route_candidates"] = route_candidates(result["peer"], os_state)
        report.add(name, result.pop("status"), result.pop("detail"), **(context | result))

    for family, endpoint in ((4, settings.ipv4_endpoint), (6, settings.ipv6_endpoint)):
        decision = explain(config, urlsplit(endpoint).hostname)
        if decision.action == Action.BLOCK or (decision.action == Action.PROXY and not supported_probe_proxy):
            report.add(
                f"external IPv{family}",
                "not_checked",
                "Blocked or proxy prerequisites unverified",
                endpoint=endpoint,
                purpose=f"external IPv{family}",
                expected_action=decision.action.value,
                transport="not used",
                actual_outbound="unknown",
            )
        else:
            via = supported_probe_proxy if decision.action == Action.PROXY else None
            probe(f"external IPv{family}", endpoint, via, decision.action.value, family)

    if provider_id is None:
        report.add("provider availability", "not_checked", "No --provider selected")
        return report

    provider = config.providers[provider_id]
    for domain in provider.probe_domains:
        decision = explain(config, domain)
        needs_proxy = provider.require_proxy or decision.action == Action.PROXY
        if decision.action == Action.BLOCK or (needs_proxy and not supported_probe_proxy):
            report.add(
                "provider " + domain,
                "not_checked",
                "Blocked or proxy prerequisites unverified; no request made",
                purpose="Endpoint TLS/HTTP reachability",
                endpoint="https://" + domain + "/",
                expected_action=decision.action.value,
                transport="not used",
                actual_outbound="unknown",
            )
            continue
        via = supported_probe_proxy if needs_proxy else None
        probe("provider " + domain, "https://" + domain + "/", via, decision.action.value)

    if not provider.probe_domains:
        report.add("provider availability", "not_checked", "Provider has no explicit probe domains")
    return report
