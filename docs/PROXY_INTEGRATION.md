# Optional External Proxy & Routing Policy

AegisRoute runs **completely direct by default** with zero proxy requirements. For developers working behind a corporate proxy, SSH dynamic tunnel (`ssh -D 1080`), or local proxy server, AegisRoute provides optional validation, TCP reachability preflight, and standard environment variable injection.

## Design Principle

- AegisRoute does **not** include VPN clients, TUN drivers, OS firewall rules, or browser fingerprint/timezone tooling.
- Proxy URLs with embedded credentials (`user:pass@host:port`) are rejected at validation time so secrets cannot leak into YAML files, CLI previews, or child process arguments.

## Supported Proxy Schemes

- `http://host:port` (supported for env injection, TCP reachability, and `--online` HTTPS CONNECT probes)
- `https://host:port` (supported for env injection and TCP reachability)
- `socks5://host:port` (supported for env injection, TCP reachability, and `--online` RFC 1928 probes with local DNS resolution)
- `socks5h://host:port` (supported for env injection, TCP reachability, and `--online` RFC 1928 probes with remote hostname resolution via ATYP `0x03`)

Online diagnostic probes (`aegis doctor --online`) use a minimal Python stdlib implementation with no-auth (`0x00`) SOCKS5 handshakes, strict per-probe timeouts, no ambient proxy discovery, and no redirect following.

## Configuring an Optional External Proxy

Copy `config/policies.example.yaml` to `config/policies.yaml` (gitignored) and set `proxy.url`:

```yaml
schema_version: 1
default_action: SYSTEM
provider_files:
  - providers/example-api.yaml
  - providers/internal-docs.yaml

proxy:
  url: http://127.0.0.1:8080
  no_proxy:
    - localhost
    - 127.0.0.1
    - "::1"
  require_reachable: true
```

## Common Commands

```bash
# Validate policy YAML and overlap invariants (offline, zero DNS)
aegis --config config/policies.yaml config validate

# Deterministically explain which rule matches a domain
aegis --config config/policies.yaml route explain v1.api.example.com

# Check local TCP reachability of an external proxy (zero outbound internet traffic)
aegis proxy check --url http://127.0.0.1:8080

# Run read-only local diagnostics (pass --online only when you explicitly want probes)
aegis --config config/policies.yaml doctor
```
