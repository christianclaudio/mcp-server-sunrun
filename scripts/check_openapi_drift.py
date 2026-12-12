#!/usr/bin/env python3
"""OpenAPI route and parameter drift check.

Compares the HTTP calls the server's client code makes against the vendor's OpenAPI 3.x
(or Swagger 2.0) JSON document. Every finding is reported; nothing is skipped silently.

Failures (exit 1):
1. PHANTOM ROUTE: a client call whose method and path are not in the spec.
2. UNRESOLVED CALL: a call on a recognized HTTP client whose method or path cannot be read
   from the source, so it cannot be checked. Mark a deliberate one (for example a transport
   wrapper whose endpoints are checked at the call sites) with ``# drift-ignore: <reason>`` on
   any line of the call; ignored calls are listed in the report.
3. UNSCANNABLE SOURCE: a Python file under the source directory that does not parse.
4. NO CLIENT CALLS: nothing under the source directory was recognized as a client call.

Warnings (exit 1 only with ``--strict``):
- DEPRECATED ROUTE or DEPRECATED PARAMETER: the spec marks the route or a query parameter the
  client passes as deprecated (``deprecated: true`` or a deprecation note in its description).
- UNDOCUMENTED PARAMETER: the client passes a query parameter the spec does not declare.

Spec endpoints no client call covers are listed for information.

A vendor spec is required (``--spec-file`` or ``--spec-url``). The check exits 2 without one,
or when the document cannot be read or has no ``paths``.

Usage:
    python scripts/check_openapi_drift.py (--spec-file PATH | --spec-url URL)
        [--path-prefix PREFIX] [--source-dir DIR] [--strict]
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from sunrun_mcp.client import SSRFSafeAsyncTransport
from sunrun_mcp.errors import SunrunError
from sunrun_mcp.ssrf import SSRFValidationError, validate_outbound_url

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

# Receiver names treated as HTTP clients. ``self.request(...)`` is also inspected.
CLIENT_NAMES = frozenset(
    {
        "client",
        "_client",
        "http_client",
        "_custom_client",
        "httpx",
        "custom_client",
        "session",
    }
)

IGNORE_PRAGMA = re.compile(r"#\s*drift-ignore\b(?P<colon>:?)(?P<reason>.*)$")


class SpecError(ValueError):
    """The vendor spec is missing, unreadable, or not an OpenAPI document."""


@dataclass
class ClientCall:
    method: str
    raw_path: str
    normalized_path: str
    query_params: set[str] = field(default_factory=set)
    body_keys: set[str] = field(default_factory=set)
    source_file: str = ""
    line_number: int = 0


@dataclass
class UnresolvedCall:
    source_file: str
    line_number: int
    detail: str


@dataclass
class IgnoredCall:
    source_file: str
    line_number: int
    reason: str


@dataclass
class ScanResult:
    calls: list[ClientCall] = field(default_factory=list)
    unresolved: list[UnresolvedCall] = field(default_factory=list)
    ignored: list[IgnoredCall] = field(default_factory=list)
    unscannable: list[str] = field(default_factory=list)


@dataclass
class SpecEndpoint:
    method: str
    path: str
    normalized_path: str
    query_params: dict[str, dict[str, Any]] = field(default_factory=dict)
    path_params: dict[str, dict[str, Any]] = field(default_factory=dict)
    deprecated_params: set[str] = field(default_factory=set)
    required_params: set[str] = field(default_factory=set)
    is_deprecated_route: bool = False


def normalize_path(path: str) -> str:
    """Normalize path by stripping query, leading/trailing slashes, and standardizing params."""
    path = path.split("?")[0].strip()
    if not path.startswith("/"):
        path = "/" + path
    path = path.rstrip("/")
    return re.sub(r"\{[^}]*\}", "{}", path)


def is_parameter_deprecated(param_def: dict[str, Any]) -> bool:
    """Detect if a parameter is deprecated via boolean flag or description warning."""
    if param_def.get("deprecated") is True:
        return True
    desc = str(param_def.get("description", "")).lower()
    title = str(param_def.get("title", "")).lower()
    if "[deprecated]" in desc or "deprecated" in title or "end of support" in desc:
        return True
    return False


def validate_spec(raw_spec: Any) -> dict[str, Any]:
    """Fail closed on anything that is not an OpenAPI or Swagger document with paths."""
    if not isinstance(raw_spec, dict):
        raise SpecError("spec is not a JSON object")
    if "openapi" not in raw_spec and "swagger" not in raw_spec:
        raise SpecError("spec has no 'openapi' or 'swagger' version field")
    paths = raw_spec.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise SpecError("spec has no 'paths', so no client call could be checked against it")
    return raw_spec


def parse_spec(raw_spec: dict[str, Any]) -> dict[tuple[str, str], SpecEndpoint]:
    """Index OpenAPI specification endpoints, parameters, and deprecation markers."""
    endpoints: dict[tuple[str, str], SpecEndpoint] = {}
    paths = raw_spec.get("paths", {})
    if not isinstance(paths, dict):
        return endpoints

    for path_str, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        norm_path = normalize_path(path_str)
        path_level_params = methods.get("parameters", [])
        if not isinstance(path_level_params, list):
            path_level_params = []

        for method_name, op in methods.items():
            if method_name.lower() not in HTTP_METHODS or not isinstance(op, dict):
                continue

            method = method_name.upper()
            op_params = op.get("parameters", [])
            if not isinstance(op_params, list):
                op_params = []

            endpoint = SpecEndpoint(
                method=method,
                path=path_str,
                normalized_path=norm_path,
                is_deprecated_route=op.get("deprecated") is True,
            )

            for param in list(path_level_params) + op_params:
                if not isinstance(param, dict):
                    continue
                p_name = param.get("name")
                p_in = param.get("in", "query")
                if not p_name:
                    continue

                if p_in == "query":
                    endpoint.query_params[p_name] = param
                elif p_in == "path":
                    endpoint.path_params[p_name] = param

                if is_parameter_deprecated(param):
                    endpoint.deprecated_params.add(p_name)

                if param.get("required") is True:
                    endpoint.required_params.add(p_name)

            endpoints[(method, norm_path)] = endpoint

    return endpoints


def _ignore_reason(lines: list[str], node: ast.Call) -> str | None:
    """Return the ``# drift-ignore`` reason on any line of the call, or None."""
    end = getattr(node, "end_lineno", None) or node.lineno
    for line in lines[node.lineno - 1 : end]:
        match = IGNORE_PRAGMA.search(line)
        if match:
            # Without the colon the marker is malformed and counts as having no reason.
            return match.group("reason").strip() if match.group("colon") else ""
    return None


class ClientAstVisitor(ast.NodeVisitor):
    """Find HTTP client calls and record method, path, and literal query and body keys."""

    def __init__(self, filename: str, source: str = "", path_prefix: str = "") -> None:
        self.filename = filename
        self.lines = source.splitlines()
        self.path_prefix = path_prefix.strip("/")
        self.calls: list[ClientCall] = []
        self.unresolved: list[UnresolvedCall] = []
        self.ignored: list[IgnoredCall] = []

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        self._inspect(node)
        self.generic_visit(node)

    def _inspect(self, node: ast.Call) -> None:
        func = node.func
        if not isinstance(func, ast.Attribute):
            return
        method_name = func.attr.lower()
        if isinstance(func.value, ast.Name):
            caller_name = func.value.id
        elif isinstance(func.value, ast.Attribute):
            caller_name = func.value.attr
        else:
            return

        if caller_name == "self":
            if method_name != "request":
                return
        elif caller_name not in CLIENT_NAMES:
            return
        if method_name != "request" and method_name not in HTTP_METHODS:
            return

        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        args = list(node.args)
        method_node: ast.AST | None
        if method_name == "request":
            method_node = args.pop(0) if args else keywords.get("method")
        else:
            method_node = ast.Constant(value=method_name)
        path_node = args.pop(0) if args else keywords.get("url", keywords.get("path"))

        reason = _ignore_reason(self.lines, node)
        if reason is not None:
            if reason:
                self.ignored.append(IgnoredCall(self.filename, node.lineno, reason))
            else:
                self.unresolved.append(
                    UnresolvedCall(
                        self.filename, node.lineno, "'# drift-ignore' needs a reason after ':'"
                    )
                )
            return

        method = ""
        if isinstance(method_node, ast.Constant) and isinstance(method_node.value, str):
            method = method_node.value.upper()
        raw_path = self._extract_path(path_node)

        problems = []
        if method.lower() not in HTTP_METHODS:
            problems.append("HTTP method is not a string literal")
        if raw_path is None:
            problems.append("path is not a string literal or f-string with a literal segment")
        if problems:
            self.unresolved.append(
                UnresolvedCall(self.filename, node.lineno, "; ".join(problems) + ".")
            )
            return
        assert raw_path is not None

        query_params: set[str] = set()
        body_keys: set[str] = set()
        for name in ("params", "query_params"):
            if name in keywords:
                query_params.update(self._extract_dict_keys(keywords[name]))
        for name in ("json", "json_data", "body"):
            if name in keywords:
                body_keys.update(self._extract_dict_keys(keywords[name]))
        if args and method_name in HTTP_METHODS:
            if method_name == "get":
                query_params.update(self._extract_dict_keys(args[0]))
            else:
                body_keys.update(self._extract_dict_keys(args[0]))

        full_path = f"{self.path_prefix}/{raw_path.lstrip('/')}" if self.path_prefix else raw_path
        self.calls.append(
            ClientCall(
                method=method,
                raw_path=raw_path,
                normalized_path=normalize_path(full_path),
                query_params=query_params,
                body_keys=body_keys,
                source_file=self.filename,
                line_number=node.lineno,
            )
        )

    @staticmethod
    def _extract_path(node: ast.AST | None) -> str | None:
        """Return the path template, or None when it cannot be read from the source."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            path = node.value
        elif isinstance(node, ast.JoinedStr):
            parts = []
            for part in node.values:
                if isinstance(part, ast.Constant):
                    parts.append(str(part.value))
                else:
                    parts.append("{}")
            path = "".join(parts)
        else:
            return None
        # A path made only of placeholders (for example f"{base}/{path}") names no endpoint.
        if not re.sub(r"\{[^}]*\}|/", "", path.split("?")[0]).strip():
            return None
        return path

    @staticmethod
    def _extract_dict_keys(node: ast.AST) -> set[str]:
        keys = set()
        if isinstance(node, ast.Dict):
            for k in node.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    keys.add(k.value)
        return keys


def scan_source(source_dir: Path, path_prefix: str = "") -> ScanResult:
    """Scan every Python file under ``source_dir`` for client calls."""
    result = ScanResult()
    for py_file in sorted(source_dir.rglob("*.py")):
        rel = str(py_file.relative_to(source_dir.parent))
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            result.unscannable.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        visitor = ClientAstVisitor(rel, source, path_prefix)
        visitor.visit(tree)
        result.calls.extend(visitor.calls)
        result.unresolved.extend(visitor.unresolved)
        result.ignored.extend(visitor.ignored)
    return result


def extract_client_calls(source_dir: Path) -> list[ClientCall]:
    """Return only the resolved client calls under ``source_dir``."""
    return scan_source(source_dir).calls


def run_drift_check(
    spec: dict[str, Any],
    source_dir: Path,
    strict: bool = False,
    path_prefix: str = "",
) -> tuple[int, list[str]]:
    """Compare client calls with the spec. Returns (exit code, report lines)."""
    spec_endpoints = parse_spec(spec)
    scan = scan_source(source_dir, path_prefix)

    issues: list[str] = []
    warnings: list[str] = []

    print(f"[*] Spec endpoints indexed: {len(spec_endpoints)}")
    print(f"[*] Client calls detected:  {len(scan.calls)}")
    print(f"[*] Ignored client calls:   {len(scan.ignored)}")

    for entry in scan.unscannable:
        issues.append(f"❌ UNSCANNABLE SOURCE: {entry}")
    for unresolved in scan.unresolved:
        issues.append(
            f"❌ UNRESOLVED CALL: {unresolved.source_file}:{unresolved.line_number}: "
            f"{unresolved.detail} Make it checkable or mark it '# drift-ignore: <reason>'."
        )
    if not scan.calls:
        issues.append(
            f"❌ NO CLIENT CALLS: nothing under {source_dir} was recognized as a client call, "
            "so nothing was checked against the spec."
        )

    methods_by_path: dict[str, set[str]] = {}
    for method, norm in spec_endpoints:
        methods_by_path.setdefault(norm, set()).add(method)

    covered_keys: set[tuple[str, str]] = set()

    for call in scan.calls:
        where = f"{call.source_file}:{call.line_number}"
        key = (call.method, call.normalized_path)
        spec_op = spec_endpoints.get(key)

        if not spec_op:
            other = sorted(methods_by_path.get(call.normalized_path, set()))
            hint = f" The spec has {', '.join(other)} on that path." if other else ""
            issues.append(
                f"❌ PHANTOM ROUTE: Client calls '{call.method} {call.raw_path}' "
                f"({where}) which does not exist in OpenAPI spec.{hint}"
            )
            continue

        covered_keys.add(key)

        if spec_op.is_deprecated_route:
            warnings.append(
                f"⚠️ DEPRECATED ROUTE: Client calls deprecated route '{call.method} {spec_op.path}' "
                f"({where})."
            )

        for qp in sorted(call.query_params):
            if qp in spec_op.deprecated_params:
                warnings.append(
                    f"⚠️ DEPRECATED PARAMETER IN USE: '{qp}' on '{call.method} {spec_op.path}' "
                    f"is deprecated in OpenAPI spec! ({where})"
                )
            elif qp not in spec_op.query_params:
                warnings.append(
                    f"⚠️ UNDOCUMENTED PARAMETER: '{qp}' on '{call.method} {spec_op.path}' "
                    f"is not a query parameter in OpenAPI spec. ({where})"
                )

    uncovered = sorted(set(spec_endpoints) - covered_keys)
    print(f"[*] Covered endpoints:      {len(covered_keys)}")
    print(f"[*] Uncovered endpoints:    {len(uncovered)}")

    output_lines: list[str] = []

    if scan.ignored:
        output_lines.append("\nℹ️ IGNORED CLIENT CALLS (# drift-ignore):")
        for ignored in scan.ignored:
            output_lines.append(f"  {ignored.source_file}:{ignored.line_number}: {ignored.reason}")

    if uncovered:
        output_lines.append("\nℹ️ SPEC ENDPOINTS NO CLIENT CALL COVERS:")
        for method, _norm in uncovered:
            output_lines.append(f"  {method} {spec_endpoints[(method, _norm)].path}")

    if warnings:
        heading = "❌ WARNINGS (failing under --strict):" if strict else "⚠️ WARNINGS:"
        output_lines.append(f"\n{heading}")
        for w in warnings:
            output_lines.append(f"  {w}")

    if issues:
        output_lines.append("\n❌ BREAKING DRIFT DETECTED:")
        for err in issues:
            output_lines.append(f"  {err}")
        return 1, output_lines

    if warnings and strict:
        return 1, output_lines

    output_lines.append("\n[✓] No breaking drift or path mismatches detected.")
    return 0, output_lines


SPEC_FETCH_TIMEOUT_SECONDS = 30.0


async def fetch_spec_json(url: str) -> Any:
    """Fetch the spec through the client's SSRF transport and decode it as JSON.

    The transport checks every address the host resolves to and connects only to a
    checked one, keeping the hostname for the Host header, TLS SNI and certificate
    verification. Redirects are not followed: a 3xx target would skip the check.
    httpx ignores ``HTTP(S)_PROXY`` / ``ALL_PROXY`` whenever a transport is passed in,
    so the fetch always connects directly, through the pin, and an environment proxy is
    never used. ``trust_env=False`` is belt-and-braces.
    """
    async with httpx.AsyncClient(
        transport=SSRFSafeAsyncTransport(verify=True),
        timeout=SPEC_FETCH_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.json()


def load_spec(spec_file: str | None, spec_url: str | None) -> dict[str, Any]:
    """Load and validate the vendor spec from a file or an HTTPS URL."""
    if spec_file:
        file_path = Path(spec_file)
        if not file_path.is_file():
            raise SpecError(f"spec file not found at {file_path}")
        try:
            raw = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise SpecError(f"cannot read spec file as JSON: {exc}") from exc
        return validate_spec(raw)

    if not spec_url:
        raise SpecError(
            "no vendor spec given. Pass --spec-file or --spec-url; the check never runs "
            "without the vendor's OpenAPI document."
        )
    print(f"[*] Fetching OpenAPI spec from: {spec_url}")
    try:
        safe_url = validate_outbound_url(spec_url)
    except SSRFValidationError as exc:
        raise SpecError(f"refused to fetch spec URL: {exc}") from exc
    try:
        raw = asyncio.run(fetch_spec_json(safe_url))
    except SunrunError as exc:
        # The transport refused a host that is, or resolves to, a non-global address.
        raise SpecError(f"refused to fetch spec URL: {exc}") from exc
    except Exception as exc:
        raise SpecError(f"cannot fetch spec from URL: {exc}") from exc
    return validate_spec(raw)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenAPI route and parameter drift check")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--spec-url", help="Vendor OpenAPI JSON URL (HTTPS, public host)")
    source.add_argument("--spec-file", help="Path to a vendor OpenAPI JSON file")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Also fail on deprecated routes, deprecated parameters, and undocumented parameters",
    )
    parser.add_argument(
        "--path-prefix",
        default="",
        help="Prefix the spec puts on every path that client paths omit (for example /v2)",
    )
    parser.add_argument(
        "--source-dir",
        default=str(Path(__file__).parent.parent / "src"),
        help="Root source directory to inspect",
    )
    args = parser.parse_args(argv)

    try:
        raw_spec = load_spec(args.spec_file, args.spec_url)
    except SpecError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    source_path = Path(args.source_dir)
    if not source_path.is_dir():
        print(f"Error: source directory not found at {source_path}", file=sys.stderr)
        return 2

    print("=" * 70)
    print("🔍 OPENAPI ROUTE & PARAMETER DRIFT CHECK")
    print("=" * 70)

    exit_code, report_lines = run_drift_check(
        raw_spec, source_path, strict=args.strict, path_prefix=args.path_prefix
    )
    for line in report_lines:
        print(line)

    print("=" * 70)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
