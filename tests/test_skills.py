"""Opt-in MCP skills: loader guards, outer server, and protocol behavior."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.experimental.transforms.code_mode import CodeMode
from fastmcp.server.transforms.search import RegexSearchTransform
from fastmcp.skills import SkillsClientExtension
from fastmcp.skills.models import ListSkillsParams, ListSkillsRequest, ListSkillsResult
from mcp.shared.exceptions import MCPError

import sunrun_mcp.server as server
from sunrun_mcp.auth import (
    ALLOW_UNAUTHENTICATED_BIND_ENV,
    AUTH_TOKEN_ENV,
    SharedTokenVerifier,
)
from sunrun_mcp.profiles import PROFILES
from sunrun_mcp.skill_catalog import (
    MAX_SERVER_BYTES,
    MAX_SKILL_BYTES,
    MAX_SKILL_FILES,
    MAX_SKILLS,
    SKILL_NAMES,
    SkillLoadError,
    load_skill_directory,
    skills_for_profile,
)
from tests.test_http_auth import DISCOVER, HEADERS, TOKEN, _client

ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "src" / "sunrun_mcp" / "skills"
CODE_MODE_MISSING = importlib.util.find_spec("pydantic_monty") is None

# Both skills declare every profile: their tools are in every catalog (writes need
# SUNRUN_READONLY=0 to list). HIDDEN is a name that profile must not expose.
DECLARED: dict[str, set[str]] = {
    name: {
        "skill://export-records/SKILL.md",
        "skill://review-proposal/SKILL.md",
    }
    for name in ("full", "read-only", "sales-ops", "project-ops", "workorder-ops")
}
HIDDEN = {
    "read-only": "not_a_real_tool",
    "full": "not_a_real_tool",
    "sales-ops": "sunrun_quote_submit",
    "project-ops": "sunrun_lead_create",
    "workorder-ops": "sunrun_lead_create",
}
MODES: list[dict[str, bool]] = [
    {"enable_tool_search": False, "enable_code_mode": False},
    {"enable_tool_search": True, "enable_code_mode": False},
    {"enable_tool_search": False, "enable_code_mode": True},
]


def _mode_id(mode: dict[str, bool]) -> str:
    if mode["enable_code_mode"]:
        return "code-mode"
    if mode["enable_tool_search"]:
        return "tool-search"
    return "flat"


def _write_skill(
    folder: Path,
    name: str,
    *,
    body: str = "Call `sunrun_lead_get`.\n",
    profiles: str | None = "full",
    include_metadata: bool = True,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"name: {name}",
        "description: A fixture skill used to test the loader.",
    ]
    if include_metadata:
        lines.append("metadata:")
        if profiles is not None:
            lines.append(f"  mcp-profiles: {profiles}")
        lines.append("  mcp-tools: sunrun_lead_get")
    lines.extend(["---", "", body])
    (folder / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")
    return folder


# ── Loader guards (before FastMCP) ────────────────────────────────────────────


def test_symlink_skill_md_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "linked-skill"
    folder.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    (folder / "SKILL.md").symlink_to(outside)
    monkeypatch.setattr(
        "sunrun_mcp.skill_catalog.Skill.from_directory",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("FastMCP saw the skill")),
    )
    with pytest.raises(SkillLoadError, match="refusing symlink"):
        load_skill_directory(folder)


def test_symlink_supporting_file_pointing_outside_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "note-skill", "note-skill")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (folder / "note.md").symlink_to(outside)
    with pytest.raises(SkillLoadError, match="refusing symlink"):
        load_skill_directory(folder)


def test_symlink_directory_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "dir-skill", "dir-skill")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (folder / "nested").symlink_to(target, target_is_directory=True)
    with pytest.raises(SkillLoadError, match="refusing symlink"):
        load_skill_directory(folder)


def test_symlink_root_is_rejected(tmp_path: Path) -> None:
    real = _write_skill(tmp_path / "real-skill", "real-skill")
    alias = tmp_path / "alias-skill"
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(SkillLoadError, match="refusing symlink"):
        load_skill_directory(alias)


def test_fifo_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "fifo-skill", "fifo-skill")
    os.mkfifo(folder / "queue")
    with pytest.raises(SkillLoadError, match="refusing non-regular file"):
        load_skill_directory(folder)


def test_oversize_skill_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "big-skill", "big-skill")
    (folder / "blob.txt").write_bytes(b"a" * (MAX_SKILL_BYTES + 1))
    with pytest.raises(SkillLoadError, match="64 KiB"):
        load_skill_directory(folder)


def test_too_many_files_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "many-skill", "many-skill")
    for index in range(MAX_SKILL_FILES):
        (folder / f"extra-{index}.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="16 files"):
        load_skill_directory(folder)


@pytest.mark.parametrize(
    "marker",
    ["cost is ${PRICE}", "hello {{name}}", "value %(count)s"],
)
def test_interpolation_marker_is_rejected(tmp_path: Path, marker: str) -> None:
    folder = _write_skill(tmp_path / "marker-skill", "marker-skill", body=marker + "\n")
    with pytest.raises(SkillLoadError, match="interpolation marker"):
        load_skill_directory(folder)


def test_secret_shaped_value_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(
        tmp_path / "secret-skill",
        "secret-skill",
        body="password=hunter2secret\n",
    )
    with pytest.raises(SkillLoadError, match="secret-shaped"):
        load_skill_directory(folder)


def test_env_var_name_is_allowed(tmp_path: Path) -> None:
    folder = _write_skill(
        tmp_path / "env-skill",
        "env-skill",
        body="The server reads SUNRUN_MCP_PROFILE.\n",
    )
    skill = load_skill_directory(folder)
    assert skill.name == "env-skill"
    assert b"SUNRUN_MCP_PROFILE" in skill.files["SKILL.md"]


def test_name_folder_mismatch_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "alpha-skill", "beta-skill")
    with pytest.raises(SkillLoadError, match="must match"):
        load_skill_directory(folder)


def test_invalid_frontmatter_name_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "ok-name", "BadName")
    with pytest.raises(SkillLoadError, match="Agent Skills name rule"):
        load_skill_directory(folder)


def test_invalid_folder_name_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "BadName", "ok-name")
    with pytest.raises(SkillLoadError, match="Agent Skills name rule"):
        load_skill_directory(folder)


def test_missing_skill_md_is_rejected(tmp_path: Path) -> None:
    folder = tmp_path / "empty-skill"
    folder.mkdir()
    (folder / "notes.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="missing SKILL.md"):
        load_skill_directory(folder)


def test_missing_frontmatter_is_rejected(tmp_path: Path) -> None:
    folder = tmp_path / "plain-skill"
    folder.mkdir()
    (folder / "SKILL.md").write_text("no frontmatter\n", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="missing frontmatter"):
        load_skill_directory(folder)


def test_unclosed_frontmatter_is_rejected(tmp_path: Path) -> None:
    folder = tmp_path / "open-skill"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: open-skill\n", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="not closed"):
        load_skill_directory(folder)


def test_missing_name_is_rejected(tmp_path: Path) -> None:
    folder = tmp_path / "noname-skill"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\ndescription: No name here at all.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    with pytest.raises(SkillLoadError, match="missing name"):
        load_skill_directory(folder)


def test_non_utf8_file_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "bin-skill", "bin-skill")
    (folder / "blob.bin").write_bytes(b"\xff\xfe")
    with pytest.raises(SkillLoadError, match="not UTF-8"):
        load_skill_directory(folder)


def test_missing_directory_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(SkillLoadError, match="not readable"):
        load_skill_directory(tmp_path / "absent-skill")


def test_file_root_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "not-a-dir"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="not a directory"):
        load_skill_directory(path)


def test_missing_profiles_metadata_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "meta-skill", "meta-skill", include_metadata=False)
    with pytest.raises(SkillLoadError, match="mcp-profiles"):
        load_skill_directory(folder)


@pytest.mark.parametrize("profiles", ["", "   ", "1"])
def test_empty_or_non_string_profiles_are_rejected(tmp_path: Path, profiles: str) -> None:
    folder = _write_skill(tmp_path / "blank-skill", "blank-skill", profiles=profiles)
    with pytest.raises(SkillLoadError, match="mcp-profiles"):
        load_skill_directory(folder)


def test_unknown_profile_is_rejected(tmp_path: Path) -> None:
    folder = _write_skill(tmp_path / "odd-skill", "odd-skill", profiles="nope")
    with pytest.raises(SkillLoadError, match="unknown profile"):
        load_skill_directory(folder)


def test_server_skill_count_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sunrun_mcp.skill_catalog.MAX_SKILLS", 1)
    assert len(SKILL_NAMES) > 1
    with pytest.raises(SkillLoadError, match="8 skills"):
        skills_for_profile("full")


def test_server_byte_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sunrun_mcp.skill_catalog.MAX_SERVER_BYTES", 1)
    with pytest.raises(SkillLoadError, match="256 KiB"):
        skills_for_profile("full")


def test_missing_packaged_folder_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sunrun_mcp.skill_catalog.SKILL_NAMES", ("missing-skill",))
    with pytest.raises(SkillLoadError, match="missing"):
        skills_for_profile("full")


def test_src_has_no_deprecated_skills_imports() -> None:
    banned = ("fastmcp.server.providers.skills", "fastmcp.utilities.skills")
    texts = [(path, path.read_text(encoding="utf-8")) for path in (ROOT / "src").rglob("*.py")]
    for path, text in texts:
        for item in banned:
            assert item not in text, path
    joined = "\n".join(text for _, text in texts)
    assert "from fastmcp import Skill" in joined
    assert "from fastmcp.skills.provider import SkillCatalogProvider" in joined


def test_readme_states_the_protocol_sentence() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "SUNRUN_MCP_ENABLE_SKILLS" in readme
    assert "--enable-skills" in readme
    assert (
        "Skills need protocol `2026-07-28`; older clients can still read the `skill://` resources."
        in readme
    )


def test_packaged_skills_match_the_registry() -> None:
    """Both skills declare every profile; their tools are in every catalog."""
    assert SKILL_NAMES == ("export-records", "review-proposal")
    export = (SKILL_ROOT / "export-records" / "SKILL.md").read_text(encoding="utf-8")
    review = (SKILL_ROOT / "review-proposal" / "SKILL.md").read_text(encoding="utf-8")
    line = "mcp-profiles: read-only full sales-ops project-ops workorder-ops"
    assert line in export and line in review
    assert "allowed-tools" not in export and "allowed-tools" not in review
    assert "SUNRUN_MCP_PROFILE" in export


# ── Outer server ───────────────────────────────────────────────────────────────


def test_skills_off_is_the_product_server() -> None:
    app = server.create_server(enable_skills=False)
    assert app not in server._SKILLS_PRODUCTS
    assert server.mcp not in server._SKILLS_PRODUCTS


def test_a_profile_with_no_declared_skills_serves_the_product_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no skill declared for the profile, the Skills wrapper is not added."""
    monkeypatch.setattr(server, "skills_for_profile", lambda profile: ())
    app = server.create_server(profile="sales-ops", enable_skills=True)
    assert app not in server._SKILLS_PRODUCTS


def test_skills_on_outer_without_product_auth_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AUTH_TOKEN_ENV, TOKEN)
    product = server.create_server(enable_skills=False)
    assert product.auth is not None
    with pytest.raises(RuntimeError, match="outer server has no auth"):
        server._wrap_for_skills(product, skills_for_profile("full"), copy_auth=False)


def test_skills_on_copies_product_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AUTH_TOKEN_ENV, TOKEN)
    outer = server.create_server(enable_skills=True)
    product = server._SKILLS_PRODUCTS[outer]
    assert outer.auth is product.auth
    assert isinstance(outer.auth, SharedTokenVerifier)
    assert outer.transforms == []


@pytest.mark.parametrize(
    "add",
    [
        lambda app: app.add_transform(RegexSearchTransform()),
        lambda app: app.add_transform(CodeMode()),
        lambda app: app.disable(names={"x"}, components={"tool"}),
    ],
)
def test_outer_with_any_transform_raises(add: Any) -> None:
    outer = server.create_server(enable_skills=True)
    add(outer)
    with pytest.raises(RuntimeError, match="transform"):
        server._check_outer_transform_free(outer)


@pytest.mark.parametrize("profile", sorted(PROFILES))
@pytest.mark.parametrize("mode", MODES, ids=_mode_id)
def test_create_server_outer_has_no_transforms_in_every_mode(
    profile: str, mode: dict[str, bool]
) -> None:
    if mode["enable_code_mode"] and CODE_MODE_MISSING:
        pytest.skip("needs the code-mode extra (fastmcp[code-mode] / pydantic-monty)")
    app = server.create_server(profile=profile, enable_skills=True, **mode)
    if DECLARED[profile]:
        assert app.transforms == []
        assert app in server._SKILLS_PRODUCTS
    else:
        assert app not in server._SKILLS_PRODUCTS


def test_main_refuses_serve_time_token_on_product_only(monkeypatch: pytest.MonkeyPatch) -> None:
    outer = server.create_server(enable_skills=True)
    product = server._SKILLS_PRODUCTS[outer]
    product.auth = SharedTokenVerifier(TOKEN)
    assert outer.auth is None
    monkeypatch.setattr(server, "mcp", outer)
    monkeypatch.setattr(outer, "run", lambda **_kwargs: pytest.fail("run called"))
    monkeypatch.setattr("sys.argv", ["sunrun-mcp", "--transport", "stdio"])
    with pytest.raises(RuntimeError, match="outer server has no auth"):
        server.main()


def test_main_refuses_transform_added_before_run(monkeypatch: pytest.MonkeyPatch) -> None:
    outer = server.create_server(enable_skills=True)
    outer.add_transform(RegexSearchTransform())
    monkeypatch.setattr(server, "mcp", outer)
    monkeypatch.setattr(outer, "run", lambda **_kwargs: pytest.fail("run called"))
    monkeypatch.setattr("sys.argv", ["sunrun-mcp"])
    with pytest.raises(RuntimeError, match="transform"):
        server.main()


def test_main_enable_skills_rebuilds_and_attaches_serve_time_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AUTH_TOKEN_ENV, TOKEN)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(FastMCP, "run", lambda self, **kwargs: captured.update(kwargs))
    monkeypatch.setattr("sys.argv", ["sunrun-mcp", "--enable-skills", "--transport", "stdio"])
    server.main()
    assert server.mcp in server._SKILLS_PRODUCTS
    assert isinstance(server.mcp.auth, SharedTokenVerifier)
    assert captured["transport"] == "stdio"


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["shared_bearer"])
async def test_skills_on_no_token_is_401(auth_mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert auth_mode == "shared_bearer"
    monkeypatch.setenv(AUTH_TOKEN_ENV, TOKEN)
    outer = server.create_server(enable_skills=True)
    assert outer.auth is not None
    app = outer.streamable_http_app(stateless_http=True, json_response=True)
    async for client in _client(app):
        denied = await client.post("/mcp", json=DISCOVER, headers=HEADERS)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"].lower().startswith("bearer")
        allowed = await client.post(
            "/mcp",
            json=DISCOVER,
            headers={**HEADERS, "Authorization": f"Bearer {TOKEN}"},
        )
        assert allowed.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "extra_env"),
    [
        ("127.0.0.1", None),
        ("0.0.0.0", (ALLOW_UNAUTHENTICATED_BIND_ENV, "1")),
    ],
)
async def test_skills_on_no_auth_mode_serves(
    host: str, extra_env: tuple[str, str] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if extra_env is not None:
        monkeypatch.setenv(*extra_env)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(FastMCP, "run", lambda self, **kwargs: captured.update(kwargs))
    argv = ["sunrun-mcp", "--enable-skills", "--transport", "streamable-http", "--host", host]
    if host == "0.0.0.0":
        argv.extend(["--allowed-host", "mcp.internal"])
    monkeypatch.setattr("sys.argv", argv)
    server.main()
    assert server.mcp.auth is None
    assert captured["transport"] == "streamable-http"
    app = server.mcp.streamable_http_app(stateless_http=True, json_response=True)
    async for client in _client(app):
        res = await client.post("/mcp", json=DISCOVER, headers=HEADERS)
        assert res.status_code == 200
    async with Client(server.mcp, extensions=[SkillsClientExtension()]) as client:
        assert client.protocol_version == "2026-07-28"
        listed = await client.list_skills()
        assert {str(item.uri) for item in listed} == DECLARED["full"]


# ── Protocol behavior ──────────────────────────────────────────────────────────


def _skill_bytes(name: str) -> bytes:
    return (SKILL_ROOT / name / "SKILL.md").read_bytes()


@pytest.mark.asyncio
async def test_skills_round_trip_and_digest() -> None:
    outer = server.create_server(profile="full", enable_skills=True)
    async with Client(outer, extensions=[SkillsClientExtension()]) as client:
        assert client.protocol_version == "2026-07-28"
        listed = await client.list_skills()
        uris = {str(item.uri) for item in listed}
        assert uris == DECLARED["full"]
        resource_uris = {str(item.uri) for item in await client.list_skill_resources()}
        assert resource_uris == uris
        for item in listed:
            uri = str(item.uri)
            name = item.frontmatter.name
            fetched = await client.get_skill(uri)
            assert str(fetched.uri) == uri
            assert fetched.frontmatter.name == name
            assert fetched.frontmatter.description == item.frontmatter.description
            skill = await client.read_skill(uri)
            packaged = _skill_bytes(name)
            assert skill.files["SKILL.md"] == packaged
            assert isinstance(fetched.resources, list)
            record = next(resource for resource in fetched.resources if str(resource.uri) == uri)
            assert record.digest == "sha256:" + hashlib.sha256(packaged).hexdigest()
            assert record.size == len(packaged)
        names = {tool.name for tool in await client.list_tools()}
        assert "sunrun_lead_get" in names
        assert "sunrun_export_query" in names


@pytest.mark.asyncio
async def test_skills_disabled_are_not_advertised() -> None:
    app = server.create_server(enable_skills=False)
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert client.protocol_version == "2026-07-28"
        with pytest.raises(RuntimeError, match="does not advertise the Skills extension"):
            await client.list_skills()
        uris = {str(resource.uri) for resource in await client.list_resources()}
        assert not any(uri.startswith("skill://") for uri in uris)
        with pytest.raises((MCPError, RuntimeError, ValueError)):
            await client.read_skill("skill://export-records/SKILL.md")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES, ids=_mode_id)
async def test_skills_are_independent_of_discovery_mode(mode: dict[str, bool]) -> None:
    if mode["enable_code_mode"] and CODE_MODE_MISSING:
        pytest.skip("needs the code-mode extra (fastmcp[code-mode] / pydantic-monty)")
    outer = server.create_server(profile="full", enable_skills=True, **mode)
    async with Client(outer, extensions=[SkillsClientExtension()]) as client:
        assert client.protocol_version == "2026-07-28"
        assert {str(item.uri) for item in await client.list_skills()} == DECLARED["full"]


@pytest.mark.asyncio
async def test_legacy_client_no_skills_but_resources_readable() -> None:
    outer = server.create_server(enable_skills=True)
    async with Client(outer, mode="legacy") as client:
        assert client.protocol_version == "2025-11-25"
        with pytest.raises(MCPError) as exc:
            await client.session.send_request(
                ListSkillsRequest(params=ListSkillsParams()),
                ListSkillsResult,
            )
        assert exc.value.error.code == -32601
        uris = {str(resource.uri) for resource in await client.list_resources()}
        assert "skill://export-records/SKILL.md" in uris
        text = (await client.read_resource("skill://export-records/SKILL.md"))[0].text
        assert text.startswith("---\nname: export-records")


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", sorted(PROFILES))
@pytest.mark.parametrize("mode", MODES, ids=_mode_id)
async def test_skills_listed_in_every_gated_mode(profile: str, mode: dict[str, bool]) -> None:
    if mode["enable_code_mode"] and CODE_MODE_MISSING:
        pytest.skip("needs the code-mode extra (fastmcp[code-mode] / pydantic-monty)")
    outer = server.create_server(profile=profile, enable_skills=True, **mode)
    expected = DECLARED[profile]
    async with Client(outer, extensions=[SkillsClientExtension()]) as client:
        assert client.protocol_version == "2026-07-28"
        if not expected:
            with pytest.raises(RuntimeError, match="does not advertise the Skills extension"):
                await client.list_skills()
            return
        assert {str(item.uri) for item in await client.list_skills()} == expected
        hidden = HIDDEN[profile]
        refused = await client.call_tool(hidden, {"proposal_id": "x"}, raise_on_error=False)
        assert refused.is_error
        assert "Unknown tool" in refused.content[0].text  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_declared_tools_are_visible_and_named_in_the_body() -> None:
    tool_name = re.compile(r"\bsunrun_[a-z0-9_]+\b")
    for name in SKILL_NAMES:
        text = (SKILL_ROOT / name / "SKILL.md").read_text(encoding="utf-8")
        profiles = _meta(text, "mcp-profiles").split()
        tools = _meta(text, "mcp-tools").split()
        body = text.split("---", 2)[-1]
        assert set(tool_name.findall(body)) <= set(tools)
        for profile in profiles:
            visible = {
                tool.name
                for tool in await server.create_server(
                    profile=profile, enable_skills=False
                ).list_tools()
            }
            assert set(tools) <= visible
            if profile == "read-only":
                by_name = {
                    tool.name: tool
                    for tool in await server.create_server(
                        profile=profile, enable_skills=False
                    ).list_tools()
                }
                for tool_name_ in tools:
                    annotations = by_name[tool_name_].annotations
                    assert annotations is not None and annotations.read_only_hint is True


def _meta(text: str, key: str) -> str:
    prefix = f"  {key}: "
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip().strip("\"'")
    raise AssertionError(key)


def test_caps_are_the_documented_limits() -> None:
    assert MAX_SKILL_FILES == 16
    assert MAX_SKILL_BYTES == 64 * 1024
    assert MAX_SKILLS == 8
    assert MAX_SERVER_BYTES == 256 * 1024
