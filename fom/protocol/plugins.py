"""Namespaced Plugins, Secret-Safe External Agent Migration & Workflow Migration for FoM v1.0.

Plugin bundles live at:
- Global: ``<global_home>/plugins/<name>/``
- Workspace: ``<workspace>/.fom/plugins/<name>/``

Each bundle contains ``plugin.json`` plus optional:
- ``mcp_config.json``
- ``skills/<slug>/SKILL.md``
- ``rules/*.md``
- ``reflexes.json``

Pure Python 3.11+ standard library only. Never prints or writes raw secrets.
"""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fom.protocol.vectors import resolve_global_home
from fom.runtime.db import atomic_write_json, now_iso, read_json
from fom.runtime.redact import redact_text

_PLUGIN_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_SLUG_BAD_RE = re.compile(r"[^a-z0-9-]+")
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_SECRET_KEY_HINT_RE = re.compile(
    r"(?i)(?:key|token|secret|pass|pwd|auth|credential|private|cookie|bearer|pat|session|jwt|cert|sig|oauth)"
)
_SAFE_NONSECRET_VAL_RE = re.compile(
    r"^(?:true|false|yes|no|on|off|0|1|[0-9]{1,6}|utf-?8|json|text|debug|info|warn|warning|error|development|production|staging|test|stdio|http|https|sse)$",
    re.IGNORECASE,
)
_KNOWN_SECRET_VAL_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|"
    r"github_pat_[A-Za-z0-9_]{10,}|AIza[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|Bearer\s+\S+)",
    re.IGNORECASE,
)
_ARG_SECRET_FLAG_RE = re.compile(
    r"(?i)^(--?(?:api[-_]?key|token|secret|password|passwd|auth|bearer|pat))(?:=(.+))?$"
)

EXTERNAL_SOURCES: tuple[str, ...] = ("claude", "codex", "cursor", "gemini")


def _validate_plugin_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or "\x00" in clean:
        raise ValueError(f"Invalid plugin name: {name!r}")
    if not _PLUGIN_NAME_RE.fullmatch(clean):
        raise ValueError(f"Invalid plugin name: {name!r}")
    return clean


def _slugify(raw: str, fallback: str = "item") -> str:
    s = str(raw or "").strip().lower().replace("_", "-").replace(" ", "-")
    s = _SLUG_BAD_RE.sub("-", s).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return s[:64] or fallback


def _env_var_name(raw: str, fallback: str = "SECRET") -> str:
    up = re.sub(r"[^A-Za-z0-9_]+", "_", str(raw or "").strip()).strip("_").upper()
    if not up or up[0].isdigit():
        up = f"{fallback}_{up}" if up else fallback
    return up[:64]


def _looks_like_secret_value(key: str, value: str) -> bool:
    v = str(value or "").strip()
    if not v:
        return False
    if _ENV_PLACEHOLDER_RE.fullmatch(v):
        return False
    if _KNOWN_SECRET_VAL_RE.search(v):
        return True
    if redact_text(v) != v:
        return True
    if _SECRET_KEY_HINT_RE.search(key):
        return not _SAFE_NONSECRET_VAL_RE.fullmatch(v)
    return False


def _sanitize_url(url: str, server_name: str, redacted_vars: list[str]) -> str:
    raw = str(url or "").strip()
    if not raw:
        return raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return redact_text(raw)
    changed = False
    netloc = parsed.netloc
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_part = f":{parsed.port}" if parsed.port else ""
        netloc = f"{host}{port_part}"
        redacted_vars.append(f"{_env_var_name(server_name)}_URL_AUTH")
        changed = True
    query = parsed.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        new_pairs: list[tuple[str, str]] = []
        for qk, qv in pairs:
            if _looks_like_secret_value(qk, qv):
                ph_name = _env_var_name(f"{server_name}_{qk}")
                new_pairs.append((qk, f"${{{ph_name}}}"))
                redacted_vars.append(ph_name)
                changed = True
            else:
                new_pairs.append((qk, qv))
        if changed:
            query = urlencode(new_pairs, safe="${}")
    if not changed:
        return raw
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, query, parsed.fragment))


def _sanitize_mcp_server_config(
    server_name: str,
    cfg: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Return ``(sanitized_config, list_of_redacted_placeholder_names)``."""
    out: dict[str, Any] = {}
    redacted_vars: list[str] = []

    if cfg.get("command"):
        out["command"] = str(cfg["command"])
    if isinstance(cfg.get("args"), list):
        clean_args: list[str] = []
        expect_secret_next = False
        pending_flag = ""
        for item in cfg["args"]:
            s = str(item)
            if expect_secret_next:
                if _ENV_PLACEHOLDER_RE.fullmatch(s.strip()):
                    clean_args.append(s)
                else:
                    var_name = _env_var_name(f"{server_name}_{pending_flag or 'TOKEN'}")
                    clean_args.append(f"${{{var_name}}}")
                    redacted_vars.append(var_name)
                expect_secret_next = False
                pending_flag = ""
                continue
            m = _ARG_SECRET_FLAG_RE.match(s)
            if m:
                flag = m.group(1)
                val = m.group(2)
                if val is not None:
                    if _ENV_PLACEHOLDER_RE.fullmatch(val.strip()):
                        clean_args.append(s)
                    else:
                        var_name = _env_var_name(f"{server_name}_{flag.lstrip('-')}")
                        clean_args.append(f"{flag}=${{{var_name}}}")
                        redacted_vars.append(var_name)
                else:
                    clean_args.append(flag)
                    expect_secret_next = True
                    pending_flag = flag.lstrip("-")
                continue
            if _KNOWN_SECRET_VAL_RE.search(s) or redact_text(s) != s:
                var_name = _env_var_name(f"{server_name}_ARG_SECRET")
                clean_args.append(f"${{{var_name}}}")
                redacted_vars.append(var_name)
            else:
                clean_args.append(s)
        out["args"] = clean_args

    if cfg.get("url"):
        out["url"] = _sanitize_url(str(cfg["url"]), server_name, redacted_vars)
    if cfg.get("cwd"):
        out["cwd"] = str(cfg["cwd"])

    if isinstance(cfg.get("env"), dict):
        clean_env: dict[str, str] = {}
        for k, v in cfg["env"].items():
            ks = str(k).strip()
            vs = "" if v is None else str(v)
            if not ks:
                continue
            if _ENV_PLACEHOLDER_RE.fullmatch(vs.strip()):
                clean_env[ks] = vs.strip()
            elif _looks_like_secret_value(ks, vs):
                ph_name = _env_var_name(ks)
                clean_env[ks] = f"${{{ph_name}}}"
                redacted_vars.append(ph_name)
            elif not _SAFE_NONSECRET_VAL_RE.fullmatch(vs.strip()) and len(vs.strip()) >= 12 and not vs.strip().startswith(("/", "\\", "./", "../", "http://", "https://")) and not re.match(r"^[A-Za-z]:[\\/]", vs.strip()):
                # Conservative: placeholder opaque long env strings too.
                ph_name = _env_var_name(ks)
                clean_env[ks] = f"${{{ph_name}}}"
                redacted_vars.append(ph_name)
            else:
                clean_env[ks] = vs
        if clean_env:
            out["env"] = clean_env

    if isinstance(cfg.get("headers"), dict):
        clean_headers: dict[str, str] = {}
        for hk, hv in cfg["headers"].items():
            ks = str(hk).strip()
            vs = "" if hv is None else str(hv)
            if not ks:
                continue
            if _ENV_PLACEHOLDER_RE.fullmatch(vs.strip()):
                clean_headers[ks] = vs.strip()
            elif _looks_like_secret_value(ks, vs):
                ph_name = _env_var_name(f"{server_name}_{ks}")
                if vs.strip().lower().startswith("bearer "):
                    clean_headers[ks] = f"Bearer ${{{ph_name}}}"
                else:
                    clean_headers[ks] = f"${{{ph_name}}}"
                redacted_vars.append(ph_name)
            else:
                clean_headers[ks] = vs
        if clean_headers:
            out["headers"] = clean_headers

    return out, list(dict.fromkeys(redacted_vars))


def _ensure_frontmatter(slug: str, raw_text: str, *, description: str = "", migrated_from: str = "") -> str:
    """Return SKILL.md text guaranteed to have YAML frontmatter with ``name`` and ``description``."""
    text = redact_text(str(raw_text or "")).lstrip("\ufeff")
    has_fm = False
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        lines = text.splitlines()
        if lines and lines[0].strip() == "---":
            end_idx = None
            for i in range(1, len(lines)):
                if lines[i].strip() == "---":
                    end_idx = i
                    break
            if end_idx is not None:
                has_fm = True
                for raw_line in lines[1:end_idx]:
                    s = raw_line.strip()
                    if not s or s.startswith("#") or ":" not in s:
                        continue
                    k, v = s.split(":", 1)
                    val = v.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1]
                    meta[k.strip().lower()] = val
                body = "\n".join(lines[end_idx + 1 :]).lstrip("\r\n")

    eff_name = meta.get("name") or slug
    eff_desc = meta.get("description") or description
    if not eff_desc:
        for line in body.splitlines():
            s = line.strip().lstrip("#").strip()
            if s:
                eff_desc = s[:160]
                break
    if not eff_desc:
        eff_desc = f"Migrated skill {eff_name}"

    esc_desc = eff_desc.replace("\\", "\\\\").replace('"', '\\"')
    fm_lines = [
        "---",
        f"name: {eff_name}",
        f'description: "{esc_desc}"',
    ]
    if migrated_from:
        esc_src = migrated_from.replace("\\", "\\\\").replace('"', '\\"')
        fm_lines.append(f'migrated_from: "{esc_src}"')
    for k, v in meta.items():
        if k not in ("name", "description", "migrated_from") and v:
            esc_v = v.replace("\\", "\\\\").replace('"', '\\"')
            fm_lines.append(f'{k}: "{esc_v}"')
    fm_lines.append("---")
    if has_fm and not body:
        body = f"# {eff_name}\n"
    return "\n".join(fm_lines) + "\n\n" + body.rstrip() + "\n"


def _strip_mdc_frontmatter(raw_text: str) -> str:
    text = redact_text(str(raw_text or "")).lstrip("\ufeff")
    if text.startswith("---"):
        lines = text.splitlines()
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[i + 1 :]).lstrip("\r\n")
    return text


class PluginManager:
    """Manages namespaced plugin bundles across global and workspace tiers."""

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        global_home: str | Path | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self.global_home = resolve_global_home(global_home)
        self.global_plugins_dir = self.global_home / "plugins"
        self.workspace_plugins_dir = (
            self.workspace_root / ".fom" / "plugins" if self.workspace_root is not None else None
        )

    def _scope_dir(self, scope: str) -> Path:
        sc = str(scope or "workspace").strip().lower()
        if sc == "global":
            return self.global_plugins_dir
        if sc == "workspace":
            if self.workspace_plugins_dir is None:
                raise ValueError("workspace_root is required for scope='workspace'")
            return self.workspace_plugins_dir
        raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")

    def _read_plugin_record(self, scope: str, plugin_dir: Path) -> dict[str, Any] | None:
        manifest_path = plugin_dir / "plugin.json"
        if not manifest_path.is_file():
            return None
        data = read_json(manifest_path, default=None)
        if not isinstance(data, dict):
            return None
        name = str(data.get("name") or plugin_dir.name).strip()
        try:
            _validate_plugin_name(name)
        except ValueError:
            return None
        skills_dir = plugin_dir / "skills"
        rules_dir = plugin_dir / "rules"
        mcp_path = plugin_dir / "mcp_config.json"
        reflexes_path = plugin_dir / "reflexes.json"
        skill_files = sorted(skills_dir.rglob("SKILL.md")) if skills_dir.is_dir() else []
        rule_files = sorted(rules_dir.glob("*.md")) if rules_dir.is_dir() else []
        return {
            "name": name,
            "displayName": str(data.get("displayName") or name),
            "version": str(data.get("version") or "0.1.0"),
            "description": str(data.get("description") or ""),
            "enabled": bool(data.get("enabled", True)),
            "source": str(data.get("source") or "local"),
            "created_at": str(data.get("created_at") or ""),
            "scope": scope,
            "path": str(plugin_dir),
            "manifest_path": str(manifest_path),
            "has_mcp": mcp_path.is_file(),
            "has_reflexes": reflexes_path.is_file(),
            "skills_count": len(skill_files),
            "rules_count": len(rule_files),
        }

    def list_plugins(
        self,
        *,
        scope: str = "both",
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List installed plugins across global and/or workspace tiers."""
        sc = str(scope or "both").strip().lower()
        if sc not in ("global", "workspace", "both"):
            raise ValueError(f"scope must be 'global', 'workspace', or 'both', got {scope!r}")

        targets: list[tuple[str, Path]] = []
        if sc in ("global", "both") and self.global_plugins_dir.is_dir():
            targets.append(("global", self.global_plugins_dir))
        if sc in ("workspace", "both") and self.workspace_plugins_dir is not None and self.workspace_plugins_dir.is_dir():
            targets.append(("workspace", self.workspace_plugins_dir))

        out: list[dict[str, Any]] = []
        for s_name, base in targets:
            for child in sorted(base.iterdir(), key=lambda p: p.name):
                if not child.is_dir():
                    continue
                rec = self._read_plugin_record(s_name, child)
                if rec is None:
                    continue
                if enabled_only and not rec["enabled"]:
                    continue
                out.append(rec)
        return out

    def get_plugin(self, name: str, *, scope: str | None = None) -> dict[str, Any] | None:
        """Fetch metadata for plugin *name* (workspace takes precedence when *scope* is None)."""
        pid = _validate_plugin_name(name)
        scopes = [str(scope).strip().lower()] if scope is not None else ["workspace", "global"]
        for sc in scopes:
            if sc == "workspace" and self.workspace_plugins_dir is None:
                continue
            base = self._scope_dir(sc)
            pdir = base / pid
            if pdir.is_dir():
                rec = self._read_plugin_record(sc, pdir)
                if rec is not None:
                    return rec
        return None

    def create_plugin(
        self,
        name: str,
        *,
        scope: str = "workspace",
        display_name: str | None = None,
        version: str = "0.1.0",
        description: str = "",
        enabled: bool = True,
        source: str = "local",
        mcp_config: dict[str, Any] | None = None,
        skills: dict[str, str] | None = None,
        rules: dict[str, str] | None = None,
        reflexes: list[dict[str, Any]] | dict[str, Any] | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Create a new plugin bundle with ``plugin.json`` and optional assets."""
        pid = _validate_plugin_name(name)
        base = self._scope_dir(scope)
        pdir = (base / pid).resolve()
        if not pdir.is_relative_to(base.resolve()):
            raise PermissionError(f"Plugin path escapes plugins directory: {name!r}")
        if pdir.exists():
            if not overwrite:
                raise FileExistsError(f"Plugin already exists: {pid!r} ({scope})")
            shutil.rmtree(pdir)
        pdir.mkdir(parents=True, exist_ok=True)

        manifest = {
            "name": pid,
            "displayName": str(display_name or pid),
            "version": str(version or "0.1.0"),
            "description": str(description or ""),
            "enabled": bool(enabled),
            "source": str(source or "local"),
            "created_at": now_iso(),
        }
        atomic_write_json(pdir / "plugin.json", manifest, indent=2)

        if mcp_config is not None:
            payload = mcp_config if "mcpServers" in mcp_config else {"mcpServers": mcp_config}
            atomic_write_json(pdir / "mcp_config.json", payload, indent=2)

        if skills:
            for slug_raw, content in skills.items():
                slug = _slugify(slug_raw)
                s_dir = pdir / "skills" / slug
                s_dir.mkdir(parents=True, exist_ok=True)
                (s_dir / "SKILL.md").write_text(
                    _ensure_frontmatter(slug, content),
                    encoding="utf-8",
                )

        if rules:
            r_dir = pdir / "rules"
            r_dir.mkdir(parents=True, exist_ok=True)
            for fname_raw, content in rules.items():
                stem = _slugify(Path(str(fname_raw)).stem, fallback="rule")
                (r_dir / f"{stem}.md").write_text(
                    redact_text(str(content or "")),
                    encoding="utf-8",
                )

        if reflexes is not None:
            if isinstance(reflexes, list):
                rfx_payload: dict[str, Any] = {"schema": 1, "reflexes": reflexes}
            else:
                rfx_payload = dict(reflexes)
            atomic_write_json(pdir / "reflexes.json", rfx_payload, indent=2)

        rec = self._read_plugin_record(str(scope).strip().lower(), pdir)
        assert rec is not None
        return rec

    def set_enabled(
        self,
        name: str,
        enabled: bool,
        *,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Enable or disable a plugin by updating its ``plugin.json``."""
        rec = self.get_plugin(name, scope=scope)
        if rec is None:
            raise KeyError(f"Plugin not found: {name!r}")
        mpath = Path(rec["manifest_path"])
        data = read_json(mpath, default={})
        if not isinstance(data, dict):
            data = {}
        data["name"] = rec["name"]
        data["enabled"] = bool(enabled)
        atomic_write_json(mpath, data, indent=2)
        updated = self._read_plugin_record(rec["scope"], Path(rec["path"]))
        assert updated is not None
        return updated

    def install_from_dir(
        self,
        source_dir: str | Path,
        *,
        scope: str = "workspace",
        name: str | None = None,
        enabled: bool = True,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Install a plugin bundle by copying *source_dir* into the plugin store."""
        src = Path(source_dir).expanduser().resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"Plugin source directory not found: {src}")
        src_manifest = read_json(src / "plugin.json", default=None)
        raw_name = name or (
            str(src_manifest.get("name")) if isinstance(src_manifest, dict) and src_manifest.get("name") else src.name
        )
        pid = _validate_plugin_name(raw_name)
        base = self._scope_dir(scope)
        dest = (base / pid).resolve()
        if not dest.is_relative_to(base.resolve()):
            raise PermissionError(f"Plugin target escapes plugins directory: {pid!r}")
        if dest == src:
            raise ValueError("Cannot install a plugin directory onto itself")
        if dest.exists():
            if not overwrite:
                raise FileExistsError(f"Plugin already installed: {pid!r} ({scope})")
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)

        manifest = dict(src_manifest) if isinstance(src_manifest, dict) else {}
        manifest["name"] = pid
        manifest.setdefault("displayName", pid)
        manifest.setdefault("version", "0.1.0")
        manifest.setdefault("description", "")
        manifest["enabled"] = bool(enabled)
        manifest.setdefault("source", f"installed:{src.name}")
        manifest.setdefault("created_at", now_iso())
        atomic_write_json(dest / "plugin.json", manifest, indent=2)

        rec = self._read_plugin_record(str(scope).strip().lower(), dest)
        assert rec is not None
        return rec

    def uninstall(self, name: str, *, scope: str | None = None) -> dict[str, Any]:
        """Remove an installed plugin bundle directory."""
        rec = self.get_plugin(name, scope=scope)
        if rec is None:
            raise KeyError(f"Plugin not found: {name!r}")
        pdir = Path(rec["path"]).resolve()
        base = self._scope_dir(rec["scope"]).resolve()
        if not pdir.is_relative_to(base) or pdir == base:
            raise PermissionError(f"Refusing to remove path outside plugins directory: {pdir}")
        shutil.rmtree(pdir)
        return {"uninstalled": True, "name": rec["name"], "scope": rec["scope"], "path": str(pdir)}

    def collect_skill_dirs(self) -> list[tuple[str, Path]]:
        """Return ``[(scope_label, skills_dir), ...]`` for all enabled plugins."""
        out: list[tuple[str, Path]] = []
        for p in self.list_plugins(scope="both", enabled_only=True):
            sdir = Path(p["path"]) / "skills"
            if sdir.is_dir():
                out.append((f"plugin:{p['scope']}:{p['name']}", sdir))
        return out

    def collect_mcp_configs(self) -> list[tuple[str, Path]]:
        """Return ``[(scope_label, mcp_config_path), ...]`` for all enabled plugins."""
        out: list[tuple[str, Path]] = []
        for p in self.list_plugins(scope="both", enabled_only=True):
            mpath = Path(p["path"]) / "mcp_config.json"
            if mpath.is_file():
                out.append((f"plugin:{p['scope']}:{p['name']}", mpath))
        return out

    def collect_rules(self) -> list[dict[str, Any]]:
        """Return rule documents from all enabled plugins."""
        out: list[dict[str, Any]] = []
        for p in self.list_plugins(scope="both", enabled_only=True):
            rdir = Path(p["path"]) / "rules"
            if not rdir.is_dir():
                continue
            for md in sorted(rdir.glob("*.md")):
                try:
                    content = md.read_text(encoding="utf-8-sig")
                except OSError:
                    continue
                out.append(
                    {
                        "plugin": p["name"],
                        "scope": p["scope"],
                        "name": md.stem,
                        "path": str(md),
                        "content": content,
                    }
                )
        return out

    def collect_reflex_files(self) -> list[tuple[str, Path]]:
        """Return ``[(scope_label, reflexes_json_path), ...]`` for all enabled plugins."""
        out: list[tuple[str, Path]] = []
        for p in self.list_plugins(scope="both", enabled_only=True):
            rfx = Path(p["path"]) / "reflexes.json"
            if rfx.is_file():
                out.append((f"plugin:{p['scope']}:{p['name']}", rfx))
        return out


def _read_json_mcp_servers(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    data = read_json(path, default=None)
    if not isinstance(data, dict):
        return {}
    found: dict[str, dict[str, Any]] = {}
    top = data.get("mcpServers")
    if isinstance(top, dict):
        for k, v in top.items():
            if isinstance(v, dict):
                found[str(k)] = v
    # Claude ~/.claude.json may also nest mcpServers under projects.<path>.mcpServers
    projects = data.get("projects")
    if isinstance(projects, dict):
        for proj_val in projects.values():
            if isinstance(proj_val, dict) and isinstance(proj_val.get("mcpServers"), dict):
                for k, v in proj_val["mcpServers"].items():
                    if isinstance(v, dict) and str(k) not in found:
                        found[str(k)] = v
    return found


def _read_codex_toml_mcp_servers(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    found: dict[str, dict[str, Any]] = {}
    for key in ("mcp_servers", "mcpServers"):
        section = data.get(key)
        if isinstance(section, dict):
            for sname, cfg in section.items():
                if isinstance(cfg, dict):
                    found[str(sname)] = cfg
    return found


def _scan_external_assets(
    workspace_root: Path | None,
    home_dir: Path,
    selected_sources: set[str],
) -> dict[str, Any]:
    """Read-only scan of external coding agent settings with secret sanitization."""
    mcp_servers: dict[str, dict[str, Any]] = {}
    mcp_sources: dict[str, str] = {}
    skills: dict[str, dict[str, str]] = {}
    rules: dict[str, dict[str, str]] = {}
    redacted_vars: list[str] = []
    source_summaries: dict[str, dict[str, Any]] = {}

    def _add_mcp(src_label: str, raw_servers: dict[str, dict[str, Any]], file_ref: Path) -> int:
        added = 0
        for sname, scfg in raw_servers.items():
            if not (scfg.get("command") or scfg.get("url")):
                continue
            sanitized, rvars = _sanitize_mcp_server_config(sname, scfg)
            redacted_vars.extend(rvars)
            target_name = sname if sname not in mcp_servers else f"{src_label}-{sname}"
            mcp_servers[target_name] = sanitized
            mcp_sources[target_name] = f"{src_label}:{file_ref.name}"
            added += 1
        return added

    def _add_skill_dir(src_label: str, base_dir: Path, *, kind: str = "skill") -> int:
        if not base_dir.is_dir():
            return 0
        added = 0
        for smd in sorted(base_dir.rglob("SKILL.md")):
            try:
                raw = smd.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            slug = _slugify(smd.parent.name if smd.parent != base_dir else smd.stem)
            key = slug if slug not in skills else f"{src_label}-{slug}"
            skills[key] = {
                "slug": key,
                "source": src_label,
                "kind": kind,
                "origin_path": str(smd),
                "content": _ensure_frontmatter(key, raw, migrated_from=f"{src_label}:{smd.name}"),
            }
            added += 1
        # Also pick up standalone *.md files directly in commands/agents/skills dir (excluding SKILL.md)
        for md in sorted(base_dir.glob("*.md")):
            if md.name.upper() == "SKILL.MD":
                continue
            try:
                raw = md.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            slug = _slugify(md.stem)
            key = slug if slug not in skills else f"{src_label}-{slug}"
            skills[key] = {
                "slug": key,
                "source": src_label,
                "kind": kind,
                "origin_path": str(md),
                "content": _ensure_frontmatter(
                    key,
                    raw,
                    description=f"Migrated {src_label} {kind}: {md.stem}",
                    migrated_from=f"{src_label}:{md.name}",
                ),
            }
            added += 1
        return added

    def _add_rule_file(src_label: str, rule_name: str, path: Path, *, strip_mdc: bool = False) -> bool:
        if not path.is_file():
            return False
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError:
            return False
        body = _strip_mdc_frontmatter(raw) if strip_mdc else redact_text(raw)
        if not body.strip():
            return False
        slug = _slugify(rule_name)
        key = slug if slug not in rules else f"{src_label}-{slug}"
        rules[key] = {
            "name": key,
            "source": src_label,
            "origin_path": str(path),
            "content": body.rstrip() + "\n",
        }
        return True

    # 1. Claude Code
    if "claude" in selected_sources:
        c_mcp = 0
        c_skills = 0
        c_rules = 0
        c_files: list[str] = []
        for p in [home_dir / ".claude.json"] + ([workspace_root / ".mcp.json"] if workspace_root else []):
            srvs = _read_json_mcp_servers(p)
            if srvs:
                c_mcp += _add_mcp("claude", srvs, p)
                c_files.append(str(p))
        for sub, kind in (("skills", "skill"), ("commands", "command"), ("agents", "agent")):
            d = home_dir / ".claude" / sub
            n = _add_skill_dir("claude", d, kind=kind)
            if n:
                c_skills += n
                c_files.append(str(d))
        claude_md = home_dir / ".claude" / "CLAUDE.md"
        if _add_rule_file("claude", "claude-instructions", claude_md):
            c_rules += 1
            c_files.append(str(claude_md))
        source_summaries["claude"] = {
            "detected": bool(c_files),
            "mcp_servers": c_mcp,
            "skills": c_skills,
            "rules": c_rules,
            "paths": c_files,
        }

    # 2. Codex
    if "codex" in selected_sources:
        x_mcp = 0
        x_skills = 0
        x_rules = 0
        x_files: list[str] = []
        codex_cfg = home_dir / ".codex" / "config.toml"
        srvs = _read_codex_toml_mcp_servers(codex_cfg)
        if srvs:
            x_mcp += _add_mcp("codex", srvs, codex_cfg)
            x_files.append(str(codex_cfg))
        codex_skills = home_dir / ".codex" / "skills"
        n = _add_skill_dir("codex", codex_skills, kind="skill")
        if n:
            x_skills += n
            x_files.append(str(codex_skills))
        codex_md = home_dir / ".codex" / "AGENTS.md"
        if _add_rule_file("codex", "codex-agents", codex_md):
            x_rules += 1
            x_files.append(str(codex_md))
        source_summaries["codex"] = {
            "detected": bool(x_files),
            "mcp_servers": x_mcp,
            "skills": x_skills,
            "rules": x_rules,
            "paths": x_files,
        }

    # 3. Cursor
    if "cursor" in selected_sources:
        u_mcp = 0
        u_rules = 0
        u_files: list[str] = []
        cursor_mcp = home_dir / ".cursor" / "mcp.json"
        srvs = _read_json_mcp_servers(cursor_mcp)
        if srvs:
            u_mcp += _add_mcp("cursor", srvs, cursor_mcp)
            u_files.append(str(cursor_mcp))
        rule_dirs: list[Path] = []
        if workspace_root is not None:
            rule_dirs.append(workspace_root / ".cursor" / "rules")
        rule_dirs.append(home_dir / ".cursor" / "rules")
        for rdir in rule_dirs:
            if not rdir.is_dir():
                continue
            for mdc in sorted(rdir.glob("*.mdc")):
                if _add_rule_file("cursor", f"cursor-{mdc.stem}", mdc, strip_mdc=True):
                    u_rules += 1
                    u_files.append(str(mdc))
        source_summaries["cursor"] = {
            "detected": bool(u_files),
            "mcp_servers": u_mcp,
            "skills": 0,
            "rules": u_rules,
            "paths": u_files,
        }

    # 4. Gemini CLI
    if "gemini" in selected_sources:
        g_mcp = 0
        g_rules = 0
        g_files: list[str] = []
        gem_cfg = home_dir / ".gemini" / "settings.json"
        srvs = _read_json_mcp_servers(gem_cfg)
        if srvs:
            g_mcp += _add_mcp("gemini", srvs, gem_cfg)
            g_files.append(str(gem_cfg))
        gem_md = home_dir / ".gemini" / "GEMINI.md"
        if _add_rule_file("gemini", "gemini-instructions", gem_md):
            g_rules += 1
            g_files.append(str(gem_md))
        source_summaries["gemini"] = {
            "detected": bool(g_files),
            "mcp_servers": g_mcp,
            "skills": 0,
            "rules": g_rules,
            "paths": g_files,
        }

    return {
        "sources": source_summaries,
        "mcp_servers": mcp_servers,
        "mcp_sources": mcp_sources,
        "skills": skills,
        "rules": rules,
        "redacted_env_vars": sorted(set(redacted_vars)),
    }


def discover_external_agent_settings(
    workspace_root: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only discovery of external agent settings (Claude, Codex, Cursor, Gemini CLI).

    All secret env/header/arg values are replaced with ``${VAR}`` placeholders;
    raw credentials are never returned or printed.
    """
    ws = Path(workspace_root).resolve() if workspace_root is not None else None
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    scanned = _scan_external_assets(ws, home, set(EXTERNAL_SOURCES))
    return {
        "home_dir": str(home),
        "workspace_root": str(ws) if ws is not None else None,
        "sources": scanned["sources"],
        "mcp_servers": scanned["mcp_servers"],
        "skills": [
            {"slug": s["slug"], "source": s["source"], "kind": s["kind"], "origin_path": s["origin_path"]}
            for s in scanned["skills"].values()
        ],
        "rules": [
            {"name": r["name"], "source": r["source"], "origin_path": r["origin_path"]}
            for r in scanned["rules"].values()
        ],
        "redacted_env_vars": scanned["redacted_env_vars"],
        "counts": {
            "mcp_servers": len(scanned["mcp_servers"]),
            "skills": len(scanned["skills"]),
            "rules": len(scanned["rules"]),
            "redacted_secrets": len(scanned["redacted_env_vars"]),
        },
    }


def migrate_external_agent_settings(
    workspace_root: str | Path | None = None,
    *,
    home_dir: str | Path | None = None,
    plugin_name: str = "migrated-settings",
    sources: list[str] | tuple[str, ...] | None = None,
    apply: bool = False,
    global_home: str | Path | None = None,
    scope: str = "global",
) -> dict[str, Any]:
    """Migrate discovered external agent settings into a reversible FoM plugin bundle.

    Never modifies any source tool files. Never writes or returns raw secrets.
    Writes the plugin bundle only when ``apply=True``.
    """
    pid = _validate_plugin_name(plugin_name)
    ws = Path(workspace_root).resolve() if workspace_root is not None else None
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    if sources is None:
        selected = set(EXTERNAL_SOURCES)
    else:
        selected = {str(s).strip().lower() for s in sources if str(s).strip()}
        invalid = sorted(selected - set(EXTERNAL_SOURCES))
        if invalid:
            raise ValueError(f"Unsupported external sources: {invalid}; valid: {EXTERNAL_SOURCES}")

    scanned = _scan_external_assets(ws, home, selected)
    target_scope = str(scope or "global").strip().lower()
    if target_scope == "workspace" and ws is None:
        target_scope = "global"

    mgr = PluginManager(workspace_root=ws, global_home=global_home)
    target_dir = mgr._scope_dir(target_scope) / pid

    plan_summary = {
        "applied": False,
        "plugin_name": pid,
        "scope": target_scope,
        "target_dir": str(target_dir),
        "sources": scanned["sources"],
        "mcp_servers": scanned["mcp_servers"],
        "skills": sorted(scanned["skills"].keys()),
        "rules": sorted(scanned["rules"].keys()),
        "redacted_env_vars": scanned["redacted_env_vars"],
        "counts": {
            "mcp_servers": len(scanned["mcp_servers"]),
            "skills": len(scanned["skills"]),
            "rules": len(scanned["rules"]),
            "redacted_secrets": len(scanned["redacted_env_vars"]),
        },
    }

    if not apply:
        return plan_summary

    mcp_payload = {"mcpServers": scanned["mcp_servers"]} if scanned["mcp_servers"] else None
    skills_payload = {k: v["content"] for k, v in scanned["skills"].items()} if scanned["skills"] else None
    rules_payload = {k: v["content"] for k, v in scanned["rules"].items()} if scanned["rules"] else None

    detected_list = sorted(k for k, v in scanned["sources"].items() if v.get("detected"))
    desc = (
        f"Migrated settings from {', '.join(detected_list)}"
        if detected_list
        else "Migrated external agent settings"
    )
    plugin_rec = mgr.create_plugin(
        pid,
        scope=target_scope,
        display_name=f"Migrated Settings ({pid})",
        version="1.0.0",
        description=desc,
        enabled=True,
        source="migrated:" + ",".join(detected_list) if detected_list else "migrated",
        mcp_config=mcp_payload,
        skills=skills_payload,
        rules=rules_payload,
        overwrite=True,
    )
    plan_summary["applied"] = True
    plan_summary["plugin"] = plugin_rec
    return plan_summary


def migrate_legacy_workflows(
    workspace_root: str | Path,
    *,
    home_dir: str | Path | None = None,
    apply: bool = False,
    global_home: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently migrate legacy workflow markdown files into ``skills/<slug>/SKILL.md``.

    Scans:
    - Workspace: ``{.agents,_agents,.agent,_agent,.fom}/workflows/*.md``
    - Global: ``~/.gemini/config/{global_workflows,workflows}/*.md``

    Never overwrites an existing ``SKILL.md``. Archives migrated originals into
    ``_archived_workflows/`` when ``apply=True``.
    """
    ws = Path(workspace_root).resolve()
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()
    g_home = resolve_global_home(global_home)

    scan_targets: list[tuple[str, Path, Path]] = []
    for folder in (".agents", "_agents", ".agent", "_agent", ".fom"):
        wf_dir = ws / folder / "workflows"
        if wf_dir.is_dir():
            scan_targets.append(("workspace", wf_dir, ws / ".fom" / "skills"))

    for g_sub in ("global_workflows", "workflows"):
        g_wf_dir = home / ".gemini" / "config" / g_sub
        if g_wf_dir.is_dir():
            scan_targets.append(("global", g_wf_dir, g_home / "skills"))

    items: list[dict[str, Any]] = []
    seen_targets: set[Path] = set()
    migrated_count = 0
    skipped_count = 0

    for scope_name, wf_dir, skills_root in scan_targets:
        archive_dir = wf_dir.parent / "_archived_workflows"
        for md_path in sorted(wf_dir.glob("*.md")):
            if not md_path.is_file():
                continue
            slug = _slugify(md_path.stem, fallback="workflow")
            target_skill = (skills_root / slug / "SKILL.md").resolve()
            archive_path = archive_dir / md_path.name

            if target_skill.exists() or target_skill in seen_targets:
                skipped_count += 1
                items.append(
                    {
                        "scope": scope_name,
                        "slug": slug,
                        "source_path": str(md_path),
                        "target_path": str(target_skill),
                        "archive_path": str(archive_path),
                        "status": "skipped_exists",
                    }
                )
                continue

            seen_targets.add(target_skill)
            if not apply:
                items.append(
                    {
                        "scope": scope_name,
                        "slug": slug,
                        "source_path": str(md_path),
                        "target_path": str(target_skill),
                        "archive_path": str(archive_path),
                        "status": "would_migrate",
                    }
                )
                continue

            raw = md_path.read_text(encoding="utf-8-sig")
            skill_text = _ensure_frontmatter(slug, raw, migrated_from=md_path.name)
            target_skill.parent.mkdir(parents=True, exist_ok=True)
            target_skill.write_text(skill_text, encoding="utf-8")

            archive_dir.mkdir(parents=True, exist_ok=True)
            final_archive = archive_path
            if final_archive.exists():
                stem = md_path.stem
                idx = 1
                while (archive_dir / f"{stem}_{idx}.md").exists():
                    idx += 1
                final_archive = archive_dir / f"{stem}_{idx}.md"
            shutil.move(str(md_path), str(final_archive))

            migrated_count += 1
            items.append(
                {
                    "scope": scope_name,
                    "slug": slug,
                    "source_path": str(md_path),
                    "target_path": str(target_skill),
                    "archive_path": str(final_archive),
                    "status": "migrated",
                }
            )

    return {
        "applied": bool(apply),
        "workspace_root": str(ws),
        "home_dir": str(home),
        "total_discovered": len(items),
        "migrated_count": migrated_count,
        "skipped_count": skipped_count,
        "items": items,
    }


__all__ = [
    "EXTERNAL_SOURCES",
    "PluginManager",
    "discover_external_agent_settings",
    "migrate_external_agent_settings",
    "migrate_legacy_workflows",
]
