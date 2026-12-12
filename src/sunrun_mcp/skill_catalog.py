"""Load packaged MCP skills and reject unsafe skill folders before FastMCP reads them.

Only skill folders registered in ``SKILL_NAMES`` are served. The repo-root operator
guide is not part of this catalog. Each skill is an Agent Skills folder: ``SKILL.md``
plus optional supporting files, gated by ``metadata.mcp-profiles``.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from fastmcp import Skill

from sunrun_mcp.errors import redact_secrets
from sunrun_mcp.profiles import PROFILES

# Constant registry. Folder name, frontmatter ``name``, and this entry are the same string.
SKILL_NAMES: tuple[str, ...] = ("export-records", "review-proposal")

_PACKAGE = "sunrun_mcp"
# Agent Skills name rule: 1-64 chars, lowercase letters, digits, hyphens; no edge hyphen
# and no consecutive hyphens.
_NAME_RE = re.compile(r"^(?!-)(?!.*--)[a-z0-9-]{1,64}(?<!-)$")
# Reject only real interpolation. A skill may name an env var such as SUNRUN_MCP_PROFILE.
_INTERPOLATION_RE = re.compile(r"\$\{|\{\{|%\([^)]*\)s")

MAX_SKILL_FILES = 16
MAX_SKILL_BYTES = 64 * 1024
MAX_SKILLS = 8
MAX_SERVER_BYTES = 256 * 1024


class SkillLoadError(ValueError):
    """A skill folder failed a load-time guard. The build must not continue."""


def packaged_skill_directory(name: str) -> Path:
    """Return the on-disk folder for a skill shipped as package data."""
    from importlib.resources import files

    path = Path(str(files(_PACKAGE).joinpath("skills", name)))
    if not path.is_dir():
        raise SkillLoadError(f"packaged skill folder is missing: skills/{name}")
    return path


def _check_name(name: str) -> None:
    if _NAME_RE.fullmatch(name) is None:
        raise SkillLoadError(f"skill name {name!r} does not match the Agent Skills name rule")


def _iter_files(root: Path) -> list[Path]:
    """Regular files under ``root``. Symlinks and other non-regular files raise."""
    try:
        root_mode = root.lstat().st_mode
    except OSError as exc:
        raise SkillLoadError(f"skill folder is not readable: {root}") from exc
    if stat.S_ISLNK(root_mode):
        raise SkillLoadError(f"refusing symlink: {root}")
    if not stat.S_ISDIR(root_mode):
        raise SkillLoadError(f"skill folder is not a directory: {root}")

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for dirname in dirnames:
            child = current / dirname
            if stat.S_ISLNK(child.lstat().st_mode):
                raise SkillLoadError(f"refusing symlink: {child}")
        for filename in filenames:
            child = current / filename
            mode = child.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise SkillLoadError(f"refusing symlink: {child}")
            if not stat.S_ISREG(mode):
                raise SkillLoadError(f"refusing non-regular file: {child}")
            files.append(child)
    return files


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise SkillLoadError(f"skill file is not UTF-8: {path.name}") from None


def _frontmatter_block(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillLoadError("SKILL.md is missing frontmatter")
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[1:index])
    raise SkillLoadError("SKILL.md frontmatter is not closed")


def _frontmatter_name(block: str) -> str:
    for line in block.splitlines():
        if line.startswith("name:"):
            return line.split(":", 1)[1].strip().strip("\"'")
    raise SkillLoadError("SKILL.md frontmatter is missing name")


def validate_skill_tree(root: Path) -> None:
    """Reject an unsafe skill folder before FastMCP reads it.

    Caps: at most 16 files and 64 KiB per skill. Symlinks and non-regular files
    (including a FIFO) are refused. Interpolation markers and any text
    ``redact_secrets`` would change are refused. The folder name must be the
    frontmatter ``name`` and must follow the Agent Skills name rule.
    """
    files = _iter_files(root)
    if len(files) > MAX_SKILL_FILES:
        raise SkillLoadError(f"skill {root.name!r} exceeds 16 files")
    total = sum(path.lstat().st_size for path in files)
    if total > MAX_SKILL_BYTES:
        raise SkillLoadError(f"skill {root.name!r} exceeds the 64 KiB cap")

    texts = {path.relative_to(root).as_posix(): _read_text(path) for path in files}
    if "SKILL.md" not in texts:
        raise SkillLoadError(f"skill {root.name!r} is missing SKILL.md")
    for relative, text in texts.items():
        if _INTERPOLATION_RE.search(text) is not None:
            raise SkillLoadError(f"skill file {relative!r} contains an interpolation marker")
        if redact_secrets(text) != text:
            raise SkillLoadError(f"skill file {relative!r} contains a secret-shaped value")

    name = _frontmatter_name(_frontmatter_block(texts["SKILL.md"]))
    _check_name(name)
    _check_name(root.name)
    if name != root.name:
        raise SkillLoadError(f"skill folder {root.name!r} must match its SKILL.md name {name!r}")


def declared_profiles(skill: Skill) -> frozenset[str]:
    """Return the profiles in ``metadata.mcp-profiles``.

    Missing, empty, or unknown profile names fail the build.
    """
    metadata = skill.frontmatter.metadata
    if not isinstance(metadata, dict):
        raise SkillLoadError(f"skill {skill.name!r} is missing mcp-profiles metadata")
    raw = metadata.get("mcp-profiles")
    if not isinstance(raw, str) or not raw.split():
        raise SkillLoadError(f"skill {skill.name!r} has an empty mcp-profiles value")
    names = raw.split()
    unknown = [name for name in names if name not in PROFILES]
    if unknown:
        raise SkillLoadError(f"skill {skill.name!r} declares unknown profile {unknown[0]!r}")
    return frozenset(names)


def load_skill_directory(root: Path) -> Skill:
    """Validate ``root`` and snapshot it. Used for fixtures and for the package path."""
    validate_skill_tree(root)
    skill = Skill.from_directory(root)
    declared_profiles(skill)
    return skill


def load_registered_skills() -> list[Skill]:
    """Load every registered packaged skill, enforcing the per-server caps."""
    if len(SKILL_NAMES) > MAX_SKILLS:
        raise SkillLoadError("skill catalog exceeds 8 skills")
    loaded: list[Skill] = []
    total = 0
    for name in SKILL_NAMES:
        _check_name(name)
        directory = packaged_skill_directory(name)
        validate_skill_tree(directory)
        skill = Skill.from_package(_PACKAGE, f"skills/{name}")
        declared_profiles(skill)
        size = sum(len(blob) for blob in skill.files.values())
        total += size
        if total > MAX_SERVER_BYTES:
            raise SkillLoadError("skill catalog exceeds the 256 KiB cap")
        loaded.append(skill)
    return loaded


def skills_for_profile(profile: str) -> list[Skill]:
    """Skills whose ``mcp-profiles`` include ``profile``. An empty list serves nothing."""
    selected: list[Skill] = []
    for skill in load_registered_skills():
        if profile in declared_profiles(skill):
            selected.append(skill)
    return selected
