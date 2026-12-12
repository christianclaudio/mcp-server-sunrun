# Security Policy

## Supported Versions

Only the latest release receives security fixes. Upgrade to the newest version on [Releases](https://github.com/christianclaudio/mcp-server-sunrun/releases) or [PyPI](https://pypi.org/project/mcp-server-sunrun/).

## Known Limitations

httpx ignores `HTTP(S)_PROXY` / `ALL_PROXY` whenever a transport is passed in (httpx `AsyncClient`: `allow_env_proxies = trust_env and transport is None`), so the client and the drift fetch always connect directly, through the checked-address pin; an environment proxy is never used. Deployments that require an egress proxy need a proxy-aware transport, which this server does not provide. `trust_env=False` on the drift fetch is belt-and-braces.

## Reporting a Vulnerability

If you discover a security vulnerability, please do NOT open a public GitHub issue.

Please report vulnerabilities directly to the maintainer:
* **Email**: `christianclaudio@mail.com`

All reports will be acknowledged within 24 hours, and patches will be published with high priority.
