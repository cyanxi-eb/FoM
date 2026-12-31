"""Open Agent Skills & TOML preset loader for FoM v0.5 (Track C).

Scans (in priority order):
1. ``<root>/.fom/skills`` (scope: ``"project"``)
2. ``<global_dir>/skills`` (scope: ``"global"``)
3. repository ``extensions/presets`` (scope: ``"preset"``)
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from fom.protocol.memory import global_home
from fom.protocol.plugins import PluginManager

_CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD_RE = re.compile(r"[a-z0-9_-]+")
_CJK_RUN_RE = re.compile(f"[{_CJK}]+")


def _tokenize(text: str) -> set[str]:
    s = str(text or "").lower()
    out: set[str] = set()
    for m in _WORD_RE.finditer(s):
        word = m.group(0)
        out.add(word)
        for part in re.split(r"[-_]+", word):
            if len(part) >= 2:
                out.add(part)
    for run in _CJK_RUN_RE.findall(s):
        if len(run) == 1:
            out.add(run)
        else:
            for i in range(len(run) - 1):
                out.add(run[i : i + 2])
    return out


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse minimal YAML frontmatter (``--- ... ---``) without external deps."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for raw in lines[1:end_idx]:
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        meta[key.strip().lower()] = val
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\r\n")
    return meta, body


def _parse_toml_meta(path: Path, raw: str) -> tuple[dict[str, Any], str]:
    data = tomllib.loads(raw)
    name = path.stem
    desc = ""
    # Extract optional metadata comments from header (keeps TOML policy-clean).
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("#"):
            break
        comment = stripped[1:].strip()
        if comment.lower().startswith("name:"):
            name = comment.split(":", 1)[1].strip() or name
        elif comment.lower().startswith("description:"):
            desc = comment.split(":", 1)[1].strip()
        elif not desc and comment:
            desc = comment
    if isinstance(data.get("preset"), dict):
        preset = data["preset"]
        name = str(preset.get("name") or name)
        desc = str(preset.get("description") or desc)
    return {"name": name, "description": desc, "data": data}, raw


class SkillsLoader:
    """Discovers and lazily loads ``SKILL.md`` and ``.toml`` preset assets."""

    def __init__(self, root: str | Path, global_dir: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_dir = (
            Path(global_dir).expanduser().resolve() if global_dir is not None else global_home()
        )
        repo_root = Path(__file__).resolve().parents[2]
        self._preset_dir = repo_root / "extensions" / "presets"

    def _scan_dirs(self) -> list[tuple[str, Path]]:
        # Ordered from lowest to highest priority so later entries override earlier ones.
        dirs: list[tuple[str, Path]] = []
        if self._preset_dir.is_dir():
            dirs.append(("preset", self._preset_dir))
        plugin_dirs = PluginManager(self.root, global_home=self.global_dir).collect_skill_dirs()
        for label, p_dir in plugin_dirs:
            if label.startswith("plugin:global:") and p_dir.is_dir():
                dirs.append((label, p_dir))
        g_skills = self.global_dir / "skills"
        if g_skills.is_dir():
            dirs.append(("global", g_skills))
        for label, p_dir in plugin_dirs:
            if label.startswith("plugin:workspace:") and p_dir.is_dir():
                dirs.append((label, p_dir))
        p_skills = self.root / ".fom" / "skills"
        if p_skills.is_dir():
            dirs.append(("project", p_skills))
        return dirs

    def _iter_entries(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for scope, base in self._scan_dirs():
            # Collect SKILL.md directly inside base or in immediate/nested subdirectories
            for md_path in sorted(base.rglob("SKILL.md")):
                try:
                    raw = md_path.read_text(encoding="utf-8-sig")
                except OSError:
                    continue
                meta, body = _parse_frontmatter(raw)
                default_name = md_path.parent.name if md_path.parent != base else md_path.stem
                name = str(meta.get("name") or default_name).strip()
                desc = str(meta.get("description") or "").strip()
                if not desc:
                    for line in body.splitlines():
                        s = line.strip().lstrip("#").strip()
                        if s:
                            desc = s[:160]
                            break
                found[name] = {
                    "name": name,
                    "description": desc,
                    "path": str(md_path),
                    "scope": scope,
                    "format": "skill_md",
                    "metadata": meta,
                    "content": body,
                }

            for toml_path in sorted(base.glob("*.toml")):
                try:
                    raw = toml_path.read_text(encoding="utf-8-sig")
                    meta, content = _parse_toml_meta(toml_path, raw)
                except (OSError, tomllib.TOMLDecodeError):
                    continue
                name = str(meta["name"]).strip()
                found[name] = {
                    "name": name,
                    "description": str(meta["description"]).strip(),
                    "path": str(toml_path),
                    "scope": scope,
                    "format": "toml",
                    "metadata": meta["data"],
                    "content": content,
                }
        return found

    def list_skills(self) -> list[dict[str, str]]:
        """Return compact summaries (``name``, ``description``, ``path``, ``scope``)."""
        entries = self._iter_entries()
        return [
            {
                "name": e["name"],
                "description": e["description"],
                "path": e["path"],
                "scope": e["scope"],
            }
            for e in sorted(entries.values(), key=lambda x: (x["scope"], x["name"]))
        ]

    def search_skills(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Search skills and presets by name and description."""
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be a positive integer")
        q = str(query or "").strip().lower()
        entries = self._iter_entries()
        if not q:
            return [
                {
                    "name": e["name"],
                    "description": e["description"],
                    "path": e["path"],
                    "scope": e["scope"],
                    "score": 0.0,
                }
                for e in sorted(entries.values(), key=lambda x: (x["scope"], x["name"]))[:lim]
            ]

        qt = _tokenize(q)
        scored: list[dict[str, Any]] = []
        for e in entries.values():
            nt = _tokenize(e["name"])
            dt = _tokenize(e["description"])
            st = _tokenize(e["scope"])
            score = 0.0
            for tok in qt:
                if tok in nt:
                    score += 3.0
                if tok in dt:
                    score += 1.5
                if tok in st:
                    score += 0.5
            if q in e["name"].lower():
                score += 4.0
            elif q in e["description"].lower():
                score += 2.0
            if score > 0:
                scored.append(
                    {
                        "name": e["name"],
                        "description": e["description"],
                        "path": e["path"],
                        "scope": e["scope"],
                        "score": round(score, 3),
                    }
                )
        scored.sort(key=lambda x: (-x["score"], x["name"]))
        return scored[:lim]

    def load_skill(self, name: str) -> dict[str, Any]:
        """Load and return the full body and metadata for ``name``."""
        key = str(name or "").strip()
        entries = self._iter_entries()
        if key not in entries:
            raise KeyError(f"Unknown skill: {name!r}")
        return dict(entries[key])
