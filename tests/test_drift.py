"""Unit tests for the OpenAPI route and parameter drift check."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.fake_network import FakeNetwork, answer

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_openapi_drift import (  # noqa: E402
    SpecError,
    extract_client_calls,
    is_parameter_deprecated,
    load_spec,
    main,
    normalize_path,
    parse_spec,
    run_drift_check,
    scan_source,
    validate_spec,
)

SPEC_FILE = ROOT / "tests" / "fixtures" / "drift-reference-openapi.json"
UPSTREAM_SPEC_FILE = ROOT / "upstream-openapi.json"
UPSTREAM_SPEC: dict[str, Any] = json.loads(UPSTREAM_SPEC_FILE.read_text(encoding="utf-8"))
SPEC: dict[str, Any] = json.loads(SPEC_FILE.read_text(encoding="utf-8"))


def _src(tmp_path: Path, code: str) -> Path:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "mock_client.py").write_text(code, encoding="utf-8")
    return src


def test_normalize_path() -> None:
    assert normalize_path("items") == "/items"
    assert normalize_path("/items/") == "/items"
    assert normalize_path("/items/{id}") == "/items/{}"
    assert normalize_path("/v2/members/{memberId}/files") == "/v2/members/{}/files"
    assert normalize_path("/items?limit=50") == "/items"


def test_is_parameter_deprecated() -> None:
    assert is_parameter_deprecated({"name": "search", "deprecated": True}) is True
    assert (
        is_parameter_deprecated(
            {"name": "search", "description": "**[Deprecated]** Use email instead"}
        )
        is True
    )
    assert (
        is_parameter_deprecated(
            {"name": "search", "description": "This reaches end of support soon"}
        )
        is True
    )
    assert (
        is_parameter_deprecated({"name": "email", "description": "Filter by user email"}) is False
    )


def test_parse_spec() -> None:
    spec = {
        "paths": {
            "/v2/members": {
                "parameters": [{"name": "org", "in": "query"}],
                "get": {
                    "parameters": [
                        {"name": "search", "in": "query", "deprecated": True},
                        {"name": "email", "in": "query", "required": True},
                        {"name": "memberId", "in": "path"},
                        "not-a-dict",
                        {"in": "query"},
                    ]
                },
                "summary": "not an operation",
            }
        }
    }
    endpoints = parse_spec(spec)
    key = ("GET", "/v2/members")
    assert list(endpoints) == [key]
    ep = endpoints[key]
    assert "search" in ep.deprecated_params
    assert "email" in ep.required_params
    assert set(ep.query_params) == {"org", "search", "email"}
    assert set(ep.path_params) == {"memberId"}


def test_parse_spec_tolerates_malformed_entries() -> None:
    spec = {
        "paths": {
            "/a": "not-a-dict",
            "/b": {"parameters": "bad", "get": "bad", "post": {"parameters": "bad"}},
        }
    }
    assert list(parse_spec(spec)) == [("POST", "/b")]
    assert parse_spec({"paths": []}) == {}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "not a JSON object"),
        ({"paths": {"/a": {}}}, "no 'openapi' or 'swagger'"),
        ({"openapi": "3.1.0"}, "no 'paths'"),
        ({"openapi": "3.1.0", "paths": {}}, "no 'paths'"),
    ],
)
def test_validate_spec_fails_closed(raw: Any, message: str) -> None:
    with pytest.raises(SpecError, match=message):
        validate_spec(raw)


def test_validate_spec_accepts_swagger() -> None:
    spec = {"swagger": "2.0", "paths": {"/a": {"get": {}}}}
    assert validate_spec(spec) is spec


def test_source_is_clean_against_the_upstream_route_digest() -> None:
    """Every client call is a documented Sunrun route; only the vendor q quirk warns."""
    upstream = UPSTREAM_SPEC
    code, lines = run_drift_check(upstream, ROOT / "src", strict=False)
    assert code == 0
    assert any("No breaking drift" in line for line in lines)
    # The client's transport wrapper and the query locator are listed, not skipped silently.
    assert any("client.py" in line and "transport wrapper" in line for line in lines)
    assert any("client.py" in line and "query locator" in line for line in lines)
    # The Sunrun document declares q as a path parameter; the client sends it as a query.
    assert any("UNDOCUMENTED" in line and "q" in line for line in lines)
    # Strict mode fails on that one warning only.
    strict_code, _ = run_drift_check(upstream, ROOT / "src", strict=True)
    assert strict_code == 1


def test_detects_deprecated_param(tmp_path: Path) -> None:
    src = _src(tmp_path, 'client.request("GET", "items", params={"search": "q", "limit": 10})\n')
    code, lines = run_drift_check(SPEC, src, strict=False)
    assert code == 0  # Warning in non-strict
    assert any("DEPRECATED PARAMETER IN USE: 'search'" in line for line in lines)

    code_strict, lines_strict = run_drift_check(SPEC, src, strict=True)
    assert code_strict == 1
    assert any("DEPRECATED PARAMETER IN USE: 'search'" in line for line in lines_strict)


def test_flags_undocumented_query_param(tmp_path: Path) -> None:
    src = _src(tmp_path, 'client.get("items", params={"limit": 1, "cursor": "x"})\n')
    code, lines = run_drift_check(SPEC, src, strict=False)
    assert code == 0
    assert any("UNDOCUMENTED PARAMETER: 'cursor'" in line for line in lines)
    assert not any("'limit'" in line for line in lines)
    assert run_drift_check(SPEC, src, strict=True)[0] == 1

    positional = _src(tmp_path, 'client.get("items", {"cursor": "x"})\n')
    assert any(
        "UNDOCUMENTED PARAMETER: 'cursor'" in line for line in run_drift_check(SPEC, positional)[1]
    )


def test_flags_deprecated_route(tmp_path: Path) -> None:
    spec = {"openapi": "3.1.0", "paths": {"/old": {"get": {"deprecated": True}}}}
    src = _src(tmp_path, 'client.get("old")\n')
    code, lines = run_drift_check(spec, src, strict=False)
    assert code == 0
    assert any("DEPRECATED ROUTE" in line for line in lines)
    assert run_drift_check(spec, src, strict=True)[0] == 1


def test_detects_phantom_route(tmp_path: Path) -> None:
    src = _src(tmp_path, 'client.request("GET", "unknown_route")\n')
    code, lines = run_drift_check(SPEC, src, strict=False)
    assert code == 1
    assert any("PHANTOM ROUTE" in line and "unknown_route" in line for line in lines)


def test_phantom_route_names_methods_the_spec_has(tmp_path: Path) -> None:
    src = _src(tmp_path, 'client.patch("items", {"name": "x"})\n')
    code, lines = run_drift_check(SPEC, src)
    assert code == 1
    assert any("PHANTOM ROUTE" in line and "The spec has GET, POST" in line for line in lines)


def test_unresolved_calls_fail_instead_of_being_skipped(tmp_path: Path) -> None:
    src = _src(
        tmp_path,
        "client.request(method, 'items')\n"
        "client.request('GET', path)\n"
        "client.request(method=verb, url=f'{base}/{path}')\n"
        "self.request('BREW', 'items')\n"
        "client.get()\n"
        "client.get('items')\n",
    )
    code, lines = run_drift_check(SPEC, src)
    assert code == 1
    unresolved = [line for line in lines if "UNRESOLVED CALL" in line]
    assert [line.split("mock_client.py:")[1].split(":")[0] for line in unresolved] == [
        "1",
        "2",
        "3",
        "4",
        "5",
    ]
    assert "HTTP method is not a string literal" in unresolved[0]
    assert "path is not a string literal" in unresolved[1]


def test_keyword_method_and_url_are_resolved(tmp_path: Path) -> None:
    src = _src(
        tmp_path,
        "client.request(method='DELETE', url=f'items/{item_id}')\n"
        "client.request('GET', path='health')\n",
    )
    calls = extract_client_calls(src)
    assert [(c.method, c.normalized_path) for c in calls] == [
        ("DELETE", "/items/{}"),
        ("GET", "/health"),
    ]
    assert run_drift_check(SPEC, src)[0] == 0


def test_drift_ignore_needs_a_reason(tmp_path: Path) -> None:
    src = _src(
        tmp_path,
        "client.request(  # drift-ignore: generic transport\n    method=m,\n    url=u,\n)\n"
        "client.request(m, u)  # drift-ignore\n"
        "client.get('health')\n",
    )
    scan = scan_source(src)
    assert [(i.line_number, i.reason) for i in scan.ignored] == [(1, "generic transport")]
    assert [u.line_number for u in scan.unresolved] == [5]
    code, lines = run_drift_check(SPEC, src)
    assert code == 1
    assert any("needs a reason" in line for line in lines)
    assert any("mock_client.py:1: generic transport" in line for line in lines)


def test_drift_ignore_needs_the_colon(tmp_path: Path) -> None:
    src = _src(
        tmp_path,
        "client.request(m, u)  # drift-ignore generic transport\n"
        "client.request(m, u)  # drift-ignore: generic transport\n",
    )
    scan = scan_source(src)
    assert [(i.line_number, i.reason) for i in scan.ignored] == [(2, "generic transport")]
    assert [u.line_number for u in scan.unresolved] == [1]
    code, lines = run_drift_check(SPEC, src)
    assert code == 1
    assert any("needs a reason" in line for line in lines)


def test_unscannable_source_fails(tmp_path: Path) -> None:
    src = _src(tmp_path, 'client.get("health")\n')
    (src / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    code, lines = run_drift_check(SPEC, src)
    assert code == 1
    assert any("UNSCANNABLE SOURCE: src/broken.py" in line for line in lines)


def test_no_client_calls_fails(tmp_path: Path) -> None:
    src = _src(tmp_path, "print('no http here')\nother.get('items')\nclient.close()\n")
    code, lines = run_drift_check(SPEC, src)
    assert code == 1
    assert any("NO CLIENT CALLS" in line for line in lines)


def test_lists_uncovered_spec_endpoints(tmp_path: Path) -> None:
    src = _src(tmp_path, 'client.get("health")\n')
    code, lines = run_drift_check(SPEC, src)
    assert code == 0
    start = lines.index("\nℹ️ SPEC ENDPOINTS NO CLIENT CALL COVERS:")
    assert lines[start + 1 : start + 5] == [
        "  DELETE /items/{itemId}",
        "  GET /items",
        "  GET /items/{itemId}",
        "  POST /items",
    ]


def test_path_prefix(tmp_path: Path) -> None:
    spec = {"openapi": "3.1.0", "paths": {"/v2/items": {"get": {}}}}
    src = _src(tmp_path, 'client.get("/items")\n')
    assert run_drift_check(spec, src)[0] == 1
    assert run_drift_check(spec, src, path_prefix="/v2/")[0] == 0


def test_main_requires_a_spec(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "no vendor spec given" in capsys.readouterr().err


def test_main_spec_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--spec-file", str(UPSTREAM_SPEC_FILE)]) == 0

    assert main(["--spec-file", str(tmp_path / "missing.json")]) == 2
    assert "spec file not found" in capsys.readouterr().err

    bad = tmp_path / "spec.yaml"
    bad.write_text("openapi: 3.1.0\n", encoding="utf-8")
    assert main(["--spec-file", str(bad)]) == 2
    assert "cannot read spec file as JSON" in capsys.readouterr().err

    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"openapi": "3.1.0", "paths": {}}), encoding="utf-8")
    assert main(["--spec-file", str(empty)]) == 2
    assert "no 'paths'" in capsys.readouterr().err


def test_main_rejects_missing_source_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--spec-file", str(SPEC_FILE), "--source-dir", str(tmp_path / "nope")]
    assert main(args) == 2
    assert "source directory not found" in capsys.readouterr().err


def test_main_spec_file_and_url_are_exclusive() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--spec-file", str(SPEC_FILE), "--spec-url", "https://api.example.com/o.json"])
    assert exc.value.code == 2


SPEC_HOST = "specs.vendor.test"
PUBLIC_ANSWER = answer("93.184.215.14")


def _spec_network(**kwargs: Any) -> FakeNetwork:
    return FakeNetwork(body=kwargs.pop("body", UPSTREAM_SPEC), **kwargs)


def test_spec_fetch_resolves_once_and_connects_to_the_checked_ip() -> None:
    """The fetch connects to the address the SSRF check saw; it never looks the host up again.

    The hostname still goes in the Host header and is the TLS server name, so SNI and
    certificate verification use it.
    """
    net = _spec_network()
    with (
        net.patches(),
        patch("socket.getaddrinfo", return_value=PUBLIC_ANSWER) as dns,
    ):
        assert main(["--spec-url", f"https://{SPEC_HOST}/openapi.json"]) == 0
    assert dns.call_count == 1
    assert dns.call_args.args[0] == SPEC_HOST
    assert net.connects == [("93.184.215.14", 443)]
    assert net.tls_server_names == [SPEC_HOST]
    assert f"\r\nHost: {SPEC_HOST}\r\n".encode() in net.sent
    assert net.sent.startswith(b"GET /openapi.json HTTP/1.1\r\n")


def test_spec_fetch_ignores_environment_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """httpx ignores env proxies when a transport is passed: the fetch connects directly."""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.vendor.test:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.vendor.test:3128")
    net = _spec_network()
    with net.patches(), patch("socket.getaddrinfo", return_value=PUBLIC_ANSWER) as dns:
        assert main(["--spec-url", f"https://{SPEC_HOST}/openapi.json"]) == 0
    assert dns.call_count == 1
    assert net.connects == [("93.184.215.14", 443)]
    assert b"CONNECT " not in net.sent


def test_main_spec_url_refuses_placeholder_host_without_connecting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An example.com placeholder skips DNS, so it has no checked address and is refused."""
    net = _spec_network()
    with net.patches(), patch("socket.getaddrinfo", return_value=PUBLIC_ANSWER) as dns:
        assert main(["--spec-url", "https://api.example.com/openapi.json"]) == 2
    dns.assert_not_called()
    assert net.attempts == []
    err = capsys.readouterr().err
    assert "refused to fetch spec URL" in err
    assert "no checked address" in err


def test_main_spec_url_errors_are_visible(capsys: pytest.CaptureFixture[str]) -> None:
    url = f"https://{SPEC_HOST}/openapi.json"
    with patch(
        "check_openapi_drift.SSRFSafeAsyncTransport.handle_async_request",
        side_effect=RuntimeError("boom"),
    ):
        assert main(["--spec-url", url]) == 2
    assert "cannot fetch spec from URL: boom" in capsys.readouterr().err

    with (
        _spec_network(status=503).patches(),
        patch("socket.getaddrinfo", return_value=PUBLIC_ANSWER),
    ):
        assert main(["--spec-url", url]) == 2
    assert "cannot fetch spec from URL: Server error '503 Error'" in capsys.readouterr().err

    with (
        _spec_network(body={"openapi": "3.1.0", "paths": {}}).patches(),
        patch("socket.getaddrinfo", return_value=PUBLIC_ANSWER),
    ):
        assert main(["--spec-url", url]) == 2
    assert "no 'paths'" in capsys.readouterr().err


def test_main_spec_url_does_not_follow_redirects(capsys: pytest.CaptureFixture[str]) -> None:
    """A 3xx is an error, not a hop to a target the SSRF check never saw."""
    net = _spec_network(status=302)
    with net.patches(), patch("socket.getaddrinfo", return_value=PUBLIC_ANSWER):
        assert main(["--spec-url", f"https://{SPEC_HOST}/openapi.json"]) == 2
    assert len(net.connects) == 1
    assert "cannot fetch spec from URL: Redirect response '302" in capsys.readouterr().err


def test_main_spec_url_rejects_metadata_target(capsys: pytest.CaptureFixture[str]) -> None:
    """Caller-controlled spec URLs must fail closed before any HTTP fetch."""
    net = _spec_network()
    with net.patches():
        assert main(["--spec-url", "http://169.254.169.254/latest/meta-data"]) == 2
    assert net.attempts == []
    assert "refused to fetch spec URL" in capsys.readouterr().err


def test_main_spec_url_rejects_name_resolving_to_private_address(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A public-looking name that resolves to a private address is refused before connecting."""
    net = _spec_network()
    with (
        net.patches(),
        patch("socket.getaddrinfo", return_value=answer("10.0.0.5")) as dns,
    ):
        assert main(["--spec-url", f"https://{SPEC_HOST}/openapi.json"]) == 2
        dns.assert_called_once()
    assert net.attempts == []
    err = capsys.readouterr().err
    assert "refused to fetch spec URL" in err
    assert "10.0.0.5" in err


def test_load_spec_requires_a_source() -> None:
    with pytest.raises(SpecError, match="no vendor spec given"):
        load_spec(None, None)
