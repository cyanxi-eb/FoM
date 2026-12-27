"""Unified native and opt-in cross-agent session history hub (FoM v0.9 Spine).

Indexes, lists, summarizes daily token/cost spend, searches by word-prefix/CJK
match, and reads conversations across:
- FoM native workspace sessions (``<root>/.fom/sessions.sqlite3``, always permitted)
- External local coding agents (``claude``, ``codex``, ``gemini``, ``opencode``,
  ``dsh``, ``freehand``), strictly gated behind explicit user opt-in permissions
  stored in ``<global_home>/session_permissions.json`` (all default ``False``).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from fom.runtime import db
from fom.runtime import redact as redact_mod

EXTERNAL_SESSION_AGENTS = ("claude", "codex", "gemini", "opencode", "dsh", "freehand")
SUPPORTED_SESSION_AGENTS = ("fom", *EXTERNAL_SESSION_AGENTS)
_AGENT_ALIASES = {
    "cc": "claude",
    "claude-code": "claude",
    "oc": "opencode",
    "gemini-cli": "gemini",
}
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_WORD_RE = re.compile(r"[A-Za-z0-9_./:-]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def _resolve_global_home(global_dir: Path | str | None = None) -> Path:
    if global_dir is not None:
        p = Path(global_dir).resolve()
    elif os.environ.get("FOM_GLOBAL_HOME"):
        p = Path(os.environ["FOM_GLOBAL_HOME"]).resolve()
    else:
        p = (Path.home() / ".config" / "fom").resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _normalize_agent_name(raw: str) -> str:
    key = str(raw or "").strip().lower()
    key = _AGENT_ALIASES.get(key, key)
    if key not in SUPPORTED_SESSION_AGENTS:
        raise ValueError(
            f"Unknown session agent {raw!r}; expected one of {', '.join(SUPPORTED_SESSION_AGENTS)}"
        )
    return key


def _parse_iso_or_epoch(val: Any, fallback: float = 0.0) -> tuple[float, str]:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if f > 1e12:
            f = f / 1000.0
        if f > 0:
            iso = dt.datetime.fromtimestamp(f, tz=dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            return f, iso
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            norm = s[:-1] + "+00:00" if s.endswith("Z") else s
            parsed = dt.datetime.fromisoformat(norm)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.timestamp(), parsed.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        except ValueError:
            pass
    if fallback > 0:
        iso = dt.datetime.fromtimestamp(fallback, tz=dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        return fallback, iso
    return 0.0, ""


def _cutoff_epoch(days: float | int | str | None, *, now: float | None = None) -> float | None:
    if days is None:
        return None
    cur = time.time() if now is None else float(now)
    if isinstance(days, str):
        low = days.strip().lower()
        if not low or low == "all":
            return None
        if low == "today":
            local_now = dt.datetime.fromtimestamp(cur).astimezone()
            midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
            return midnight.timestamp()
        val = float(low)
    else:
        val = float(days)
    if val <= 0:
        return None
    return cur - val * 86400.0


def _flatten_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                btype = str(item.get("type") or "")
                if btype in ("text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif btype == "tool_use":
                    parts.append(f"[tool_use {item.get('name', '')}: {json.dumps(item.get('input') or {}, ensure_ascii=False)[:300]}]")
                elif btype == "tool_result":
                    parts.append(_flatten_content(item.get("content")))
                elif "text" in item:
                    parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "")
        if "content" in content:
            return _flatten_content(content.get("content"))
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _opt_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and val >= 0:
        return int(val)
    return None


def _opt_nonneg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and val >= 0:
        return float(val)
    return None


def _token_matches_text(token_low: str, text_low: str, words_in_text: list[str]) -> bool:
    if _CJK_RE.search(token_low) or not _WORD_RE.fullmatch(token_low):
        return token_low in text_low
    return any(w.startswith(token_low) for w in words_in_text)


def _find_match_span(token_low: str, text: str) -> tuple[int, int] | None:
    low = text.lower()
    if _CJK_RE.search(token_low) or not _WORD_RE.fullmatch(token_low):
        idx = low.find(token_low)
        if idx >= 0:
            return idx, idx + len(token_low)
        return None
    for m in _WORD_RE.finditer(text):
        w = m.group(0)
        if w.lower().startswith(token_low):
            return m.start(), m.end()
    return None


class SessionsHub:
    """Unified session indexer and opt-in cross-agent conversation reader."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        global_dir: Path | str | None = None,
        extra_roots: list[Path | str] | None = None,
        agent_homes: dict[str, Path | str] | None = None,
        include_known_roots: bool = True,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else None
        self.global_dir = _resolve_global_home(global_dir)
        self.extra_roots = [Path(p).resolve() for p in (extra_roots or [])]
        self.include_known_roots = bool(include_known_roots)
        home = Path.home()
        default_homes: dict[str, Path] = {
            "claude": home / ".claude" / "projects",
            "codex": home / ".codex" / "sessions",
            "gemini": home / ".gemini" / "tmp",
            "opencode": home / ".local" / "share" / "opencode",
            "dsh": home / ".dsh" / "sessions",
            "freehand": home / ".freehand" / "sessions",
        }
        if agent_homes:
            for k, v in agent_homes.items():
                nk = _normalize_agent_name(k)
                if nk != "fom":
                    default_homes[nk] = Path(v).resolve()
        self.agent_homes = default_homes
        self.permissions_path = self.global_dir / "session_permissions.json"

    # ------------------------------------------------------------------
    # Permissions (FoM always True; external agents strictly default False)
    # ------------------------------------------------------------------

    def get_permissions(self) -> dict[str, bool]:
        raw = db.read_json(self.permissions_path)
        saved = raw.get("agents", {}) if isinstance(raw, dict) and isinstance(raw.get("agents"), dict) else {}
        out: dict[str, bool] = {"fom": True}
        for ag in EXTERNAL_SESSION_AGENTS:
            out[ag] = bool(saved.get(ag) is True)
        return out

    def set_permissions(self, agents: list[str] | tuple[str, ...] | str, enabled: bool) -> dict[str, bool]:
        if isinstance(agents, str):
            items = [a for a in re.split(r"[\s,]+", agents.strip()) if a]
        else:
            items = [str(a).strip() for a in agents if str(a).strip()]
        if not items:
            raise ValueError("Specify at least one agent name or 'all'")
        current = self.get_permissions()
        if len(items) == 1 and items[0].lower() == "all":
            targets = list(EXTERNAL_SESSION_AGENTS)
        else:
            targets = [_normalize_agent_name(a) for a in items]
        for t in targets:
            if t == "fom":
                current["fom"] = True
            else:
                current[t] = bool(enabled)
        payload = {
            "updated_at": db.now_iso(),
            "agents": {ag: current[ag] for ag in EXTERNAL_SESSION_AGENTS},
        }
        db.atomic_write_json(self.permissions_path, payload, indent=2)
        try:
            os.chmod(self.permissions_path, 0o600)
        except OSError:
            pass
        return current

    def _apply_redaction(self, text: str, *, redact: bool | None = None) -> str:
        if not text:
            return ""
        if redact is False:
            return text
        loader = getattr(redact_mod, "load_redaction_settings", None)
        sess_cls = getattr(redact_mod, "RedactionSession", None)
        cfg_cls = getattr(redact_mod, "RedactionConfig", None)
        if callable(loader) and sess_cls is not None and cfg_cls is not None:
            try:
                info = loader(root=self.root, global_dir=self.global_dir)
                eff = info.get("effective") or {}
                if redact is None and (eff.get("mode") == "off" or not eff.get("redact_storage", True)):
                    return text
                cfg_dict = dict(eff)
                if redact is True and cfg_dict.get("mode") == "off":
                    cfg_dict["mode"] = "secrets"
                cfg_dict["reversible"] = False
                return sess_cls(cfg_cls.from_dict(cfg_dict)).redact_str(text)
            except Exception:
                pass
        return redact_mod.redact_text(text)

    # ------------------------------------------------------------------
    # Discovery & Parsing per Agent
    # ------------------------------------------------------------------

    def _discover_fom_roots(self) -> list[Path]:
        seen: dict[str, Path] = {}

        def _add(p: Path | None) -> None:
            if p is None:
                return
            try:
                rp = p.resolve()
            except OSError:
                return
            key = str(rp).casefold()
            if key not in seen and (rp / ".fom" / "sessions.sqlite3").is_file():
                seen[key] = rp

        _add(self.root)
        for er in self.extra_roots:
            _add(er)
        if self.include_known_roots:
            prefs_candidates: list[Path] = []
            if os.environ.get("FOM_DESKTOP_HOME"):
                prefs_candidates.append(Path(os.environ["FOM_DESKTOP_HOME"]) / "preferences.json")
            elif os.environ.get("LOCALAPPDATA") and not os.environ.get("FOM_GLOBAL_HOME"):
                prefs_candidates.append(Path(os.environ["LOCALAPPDATA"]) / "FoM" / "Desktop" / "preferences.json")
            for pp in prefs_candidates:
                data = db.read_json(pp)
                if isinstance(data, dict) and isinstance(data.get("roots"), list):
                    for item in data["roots"][:20]:
                        if isinstance(item, str) and item:
                            _add(Path(item))
        return list(seen.values())

    def _iter_fom_sessions(self, *, load_messages: bool = False) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for ws in self._discover_fom_roots():
            db_file = ws / ".fom" / "sessions.sqlite3"
            if not db_file.is_file():
                continue
            try:
                with contextlib.closing(
                    sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=5.0)
                ) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        "SELECT * FROM sessions ORDER BY updated_at DESC, id DESC LIMIT 300"
                    ).fetchall()
                    for r in rows:
                        d = dict(r)
                        sid = str(d.get("id") or "")
                        if not sid:
                            continue
                        ep, iso = _parse_iso_or_epoch(d.get("updated_at") or d.get("created_at"))
                        _, c_iso = _parse_iso_or_epoch(d.get("created_at"))
                        msgs: list[dict[str, Any]] = []
                        if load_messages:
                            mrows = conn.execute(
                                "SELECT seq, role, content_json, tool_name, created_at "
                                "FROM messages WHERE session_id = ? ORDER BY seq ASC",
                                (sid,),
                            ).fetchall()
                            for mr in mrows:
                                raw_cj = mr["content_json"]
                                text = ""
                                tcs = None
                                try:
                                    parsed = json.loads(raw_cj)
                                    if isinstance(parsed, dict) and parsed.get("_fom_envelope"):
                                        text = _flatten_content(parsed.get("content"))
                                        tcs = parsed.get("tool_calls")
                                    else:
                                        text = _flatten_content(parsed)
                                except Exception:
                                    text = str(raw_cj or "")
                                if tcs and isinstance(tcs, list):
                                    tc_summary = ", ".join(
                                        f"{tc.get('name', '?')}({str(tc.get('arguments_json') or '')[:160]})"
                                        for tc in tcs if isinstance(tc, dict)
                                    )
                                    text = (text + ("\n" if text else "") + f"[calls: {tc_summary}]").strip()
                                msgs.append({
                                    "seq": int(mr["seq"]),
                                    "role": str(mr["role"] or "user"),
                                    "tool_name": mr["tool_name"],
                                    "text": text,
                                    "created_at": str(mr["created_at"] or ""),
                                })
                        results.append({
                            "ref": f"fom:{sid}",
                            "agent": "fom",
                            "id": sid,
                            "title": str(d.get("title") or sid)[:160],
                            "cwd": str(ws),
                            "model": d.get("model") or None,
                            "status": d.get("status") or "active",
                            "created_at": c_iso,
                            "updated_at": iso,
                            "updated_epoch": ep,
                            "input_tokens": _opt_nonneg_int(d.get("total_input_tokens")),
                            "cached_tokens": _opt_nonneg_int(d.get("total_cached_tokens")),
                            "output_tokens": _opt_nonneg_int(d.get("total_output_tokens")),
                            "cost_usd": _opt_nonneg_float(d.get("total_cost_usd")),
                            "messages": msgs,
                        })
            except sqlite3.Error:
                continue
        return results

    def _safe_read_lines_or_json(self, path: Path) -> tuple[str, Any]:
        try:
            with path.open("rb") as fp:
                head = fp.read(4)
                if head == _ZSTD_MAGIC or b"\x00" in head:
                    return "binary", None
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return "error", None
        if not raw:
            return "empty", None
        if path.suffix.lower() == ".jsonl" or ("\n{" in raw and not raw.startswith("[")):
            objs = []
            for line in raw.splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        objs.append(obj)
                except ValueError:
                    continue
            return "jsonl", objs
        try:
            return "json", json.loads(raw)
        except ValueError:
            return "error", None

    def _parse_external_file(
        self, agent: str, path: Path, *, load_messages: bool = False
    ) -> dict[str, Any] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        if st.st_size > 25 * 1024 * 1024:
            return None
        kind, data = self._safe_read_lines_or_json(path)
        if kind in ("binary", "error", "empty") or data is None:
            return None

        sid = path.stem
        title = ""
        cwd = str(path.parent)
        model: str | None = None
        inp_tok: int | None = None
        cac_tok: int | None = None
        out_tok: int | None = None
        cost_usd: float | None = None
        last_ts: Any = None
        first_ts: Any = None
        msgs: list[dict[str, Any]] = []

        def _acc_tok(i: int | None, c: int | None, o: int | None, usd: float | None = None) -> None:
            nonlocal inp_tok, cac_tok, out_tok, cost_usd
            if i is not None:
                inp_tok = (inp_tok or 0) + i
            if c is not None:
                cac_tok = (cac_tok or 0) + c
            if o is not None:
                out_tok = (out_tok or 0) + o
            if usd is not None:
                cost_usd = (cost_usd or 0.0) + usd

        if kind == "jsonl" and isinstance(data, list):
            seq = 0
            for entry in data:
                ts = entry.get("timestamp") or entry.get("created_at") or entry.get("time")
                if ts and first_ts is None:
                    first_ts = ts
                if ts:
                    last_ts = ts
                if entry.get("sessionId") and isinstance(entry["sessionId"], str):
                    sid = entry["sessionId"]
                if entry.get("cwd") and isinstance(entry["cwd"], str):
                    cwd = entry["cwd"]
                etype = str(entry.get("type") or "")

                # Codex session_meta / response_item / event_msg
                if etype == "session_meta" and isinstance(entry.get("payload"), dict):
                    pl = entry["payload"]
                    sid = str(pl.get("id") or sid)
                    cwd = str(pl.get("cwd") or cwd)
                    model = str(pl.get("model") or model or "") or None
                    continue
                if etype == "event_msg" and isinstance(entry.get("payload"), dict):
                    pl = entry["payload"]
                    if pl.get("type") == "token_count" and isinstance(pl.get("info"), dict):
                        tot = pl["info"].get("total_token_usage") or pl["info"].get("last_token_usage") or {}
                        if isinstance(tot, dict):
                            inp_tok = _opt_nonneg_int(tot.get("input_tokens"))
                            cac_tok = _opt_nonneg_int(tot.get("cached_input_tokens") or tot.get("cached_tokens"))
                            out_tok = _opt_nonneg_int(tot.get("output_tokens"))
                    continue
                if etype == "response_item" and isinstance(entry.get("payload"), dict):
                    pl = entry["payload"]
                    role = str(pl.get("role") or pl.get("type") or "assistant")
                    txt = _flatten_content(pl.get("content") or pl.get("output") or pl.get("arguments"))
                    if txt:
                        seq += 1
                        if not title and role == "user":
                            title = txt.splitlines()[0][:120]
                        if load_messages:
                            msgs.append({"seq": seq, "role": role, "text": txt, "created_at": str(ts or "")})
                    continue

                # Claude Code / generic JSONL
                if etype == "summary" and entry.get("summary"):
                    title = str(entry["summary"])[:120]
                    continue
                msg_obj = entry.get("message") if isinstance(entry.get("message"), dict) else entry
                role = str(msg_obj.get("role") or etype or "user")
                if role not in ("user", "assistant", "system", "tool", "model", "gemini"):
                    continue
                if msg_obj.get("model") and isinstance(msg_obj["model"], str):
                    model = msg_obj["model"]
                u = msg_obj.get("usage") or entry.get("usage")
                if isinstance(u, dict):
                    _acc_tok(
                        _opt_nonneg_int(u.get("input_tokens") or u.get("prompt_tokens")),
                        _opt_nonneg_int(u.get("cache_read_input_tokens") or u.get("cached_tokens")),
                        _opt_nonneg_int(u.get("output_tokens") or u.get("completion_tokens")),
                        _opt_nonneg_float(u.get("cost_usd") or u.get("cost")),
                    )
                txt = _flatten_content(msg_obj.get("content") if "content" in msg_obj else msg_obj.get("text"))
                if txt:
                    seq += 1
                    if not title and role == "user":
                        title = txt.splitlines()[0][:120]
                    if load_messages:
                        msgs.append({"seq": seq, "role": role, "text": txt, "created_at": str(ts or "")})

        elif kind == "json" and isinstance(data, dict):
            sid = str(data.get("sessionId") or data.get("id") or sid)
            title = str(data.get("title") or data.get("summary") or "")[:120]
            cwd = str(data.get("cwd") or data.get("directory") or data.get("projectRoot") or cwd)
            model = str(data.get("model") or "") or None
            first_ts = data.get("startTime") or data.get("created_at") or (data.get("time") or {}).get("created")
            last_ts = data.get("lastUpdated") or data.get("updated_at") or (data.get("time") or {}).get("updated") or first_ts
            raw_msgs = data.get("messages") if isinstance(data.get("messages"), list) else []
            for idx, m in enumerate(raw_msgs, 1):
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or m.get("type") or "user")
                if role == "gemini":
                    role = "assistant"
                if m.get("model") and isinstance(m["model"], str):
                    model = m["model"]
                toks = m.get("tokens") or m.get("usage")
                if isinstance(toks, dict):
                    _acc_tok(
                        _opt_nonneg_int(toks.get("input") or toks.get("input_tokens")),
                        _opt_nonneg_int(toks.get("cached") or toks.get("cached_tokens")),
                        _opt_nonneg_int(toks.get("output") or toks.get("output_tokens")),
                        _opt_nonneg_float(toks.get("cost_usd") or toks.get("cost")),
                    )
                txt = _flatten_content(m.get("content") if "content" in m else m.get("text"))
                if txt:
                    if not title and role == "user":
                        title = txt.splitlines()[0][:120]
                    if load_messages:
                        msgs.append({
                            "seq": idx,
                            "role": role,
                            "text": txt,
                            "created_at": str(m.get("timestamp") or m.get("created_at") or ""),
                        })
        else:
            return None

        ep, u_iso = _parse_iso_or_epoch(last_ts, fallback=st.st_mtime)
        _, c_iso = _parse_iso_or_epoch(first_ts, fallback=st.st_ctime)
        return {
            "ref": f"{agent}:{sid}",
            "agent": agent,
            "id": sid,
            "title": title or sid,
            "cwd": cwd,
            "model": model,
            "status": "archived",
            "created_at": c_iso,
            "updated_at": u_iso,
            "updated_epoch": ep,
            "input_tokens": inp_tok,
            "cached_tokens": cac_tok,
            "output_tokens": out_tok,
            "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
            "messages": msgs,
        }

    def _iter_external_sessions(
        self, agent: str, *, load_messages: bool = False
    ) -> list[dict[str, Any]]:
        base = self.agent_homes.get(agent)
        if base is None or not base.is_dir():
            return []
        candidates: list[tuple[float, Path]] = []
        for root_dir, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "cache")]
            for fn in files:
                low = fn.lower()
                if not low.endswith((".jsonl", ".json")):
                    continue
                if agent == "gemini" and "chats" not in Path(root_dir).parts and not low.startswith("session"):
                    continue
                p = Path(root_dir) / fn
                try:
                    candidates.append((p.stat().st_mtime, p))
                except OSError:
                    continue
        candidates.sort(key=lambda item: item[0], reverse=True)
        out: list[dict[str, Any]] = []
        for _, p in candidates[:250]:
            parsed = self._parse_external_file(agent, p, load_messages=load_messages)
            if parsed is not None:
                out.append(parsed)
        return out

    def _collect_sessions(
        self,
        *,
        agent: str | None = None,
        load_messages: bool = False,
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        perms = self.get_permissions()
        if agent is not None:
            norm = _normalize_agent_name(agent)
            if not perms.get(norm, False):
                raise PermissionError(
                    f"Not allowed to read {norm!r} sessions until explicitly enabled "
                    f"(enable via `fom sessions read on {norm}` or Desktop 模型中枢)."
                )
            active_agents = [norm]
            unpermitted = [a for a in EXTERNAL_SESSION_AGENTS if not perms.get(a, False)]
        else:
            active_agents = [a for a in SUPPORTED_SESSION_AGENTS if perms.get(a, False)]
            unpermitted = [a for a in EXTERNAL_SESSION_AGENTS if not perms.get(a, False)]

        all_sessions: list[dict[str, Any]] = []
        for ag in active_agents:
            if ag == "fom":
                all_sessions.extend(self._iter_fom_sessions(load_messages=load_messages))
            else:
                all_sessions.extend(self._iter_external_sessions(ag, load_messages=load_messages))
        all_sessions.sort(key=lambda s: (float(s.get("updated_epoch") or 0.0), str(s.get("id") or "")), reverse=True)
        return all_sessions, active_agents, unpermitted

    # ------------------------------------------------------------------
    # Public Query API
    # ------------------------------------------------------------------

    def list_sessions(
        self,
        *,
        agent: str | None = None,
        days: float | int | str | None = None,
        model: str | None = None,
        folder: str | None = None,
        limit: int = 50,
        redact: bool | None = None,
    ) -> dict[str, Any]:
        lim = max(1, min(500, int(limit)))
        cutoff = _cutoff_epoch(days)
        model_q = str(model).strip().lower() if model else ""
        folder_q = str(folder).strip().lower() if folder else ""

        sessions, permitted, unpermitted = self._collect_sessions(agent=agent, load_messages=False)
        filtered: list[dict[str, Any]] = []
        for s in sessions:
            if cutoff is not None and float(s.get("updated_epoch") or 0.0) < cutoff:
                continue
            if model_q and model_q not in str(s.get("model") or "").lower():
                continue
            if folder_q and folder_q not in str(s.get("cwd") or "").lower():
                continue
            item = {k: v for k, v in s.items() if k not in ("messages", "updated_epoch")}
            item["title"] = self._apply_redaction(str(item.get("title") or ""), redact=redact)
            item["cwd"] = self._apply_redaction(str(item.get("cwd") or ""), redact=redact)
            filtered.append(item)

        return {
            "total_found": len(filtered),
            "returned": len(filtered[:lim]),
            "sessions": filtered[:lim],
            "permitted_agents": permitted,
            "unpermitted_agents": unpermitted,
        }

    def usage_by_day(
        self,
        *,
        days: float | int | str | None = 7,
        agent: str | None = None,
        model: str | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        cutoff = _cutoff_epoch(days)
        model_q = str(model).strip().lower() if model else ""
        folder_q = str(folder).strip().lower() if folder else ""

        sessions, permitted, unpermitted = self._collect_sessions(agent=agent, load_messages=False)
        by_day: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        by_folder: dict[str, dict[str, Any]] = {}

        for s in sessions:
            ep = float(s.get("updated_epoch") or 0.0)
            if cutoff is not None and ep < cutoff:
                continue
            if model_q and model_q not in str(s.get("model") or "").lower():
                continue
            if folder_q and folder_q not in str(s.get("cwd") or "").lower():
                continue
            day_key = (str(s.get("updated_at") or "")[:10]) or "unknown"
            d_slot = by_day.setdefault(day_key, {
                "day": day_key, "sessions": 0, "input_tokens": 0,
                "cached_tokens": 0, "output_tokens": 0, "cost_usd": None,
            })
            d_slot["sessions"] += 1
            for tk in ("input_tokens", "cached_tokens", "output_tokens"):
                if s.get(tk) is not None:
                    d_slot[tk] += int(s[tk])
            if s.get("cost_usd") is not None:
                d_slot["cost_usd"] = round((d_slot["cost_usd"] or 0.0) + float(s["cost_usd"]), 6)

            m_key = str(s.get("model") or "unknown")
            m_slot = by_model.setdefault(m_key, {"model": m_key, "sessions": 0, "cost_usd": None})
            m_slot["sessions"] += 1
            if s.get("cost_usd") is not None:
                m_slot["cost_usd"] = round((m_slot["cost_usd"] or 0.0) + float(s["cost_usd"]), 6)

            f_key = self._apply_redaction(str(s.get("cwd") or ""))
            f_slot = by_folder.setdefault(f_key, {"folder": f_key, "sessions": 0, "cost_usd": None})
            f_slot["sessions"] += 1
            if s.get("cost_usd") is not None:
                f_slot["cost_usd"] = round((f_slot["cost_usd"] or 0.0) + float(s["cost_usd"]), 6)

        return {
            "days": sorted(by_day.values(), key=lambda x: x["day"], reverse=True),
            "top_models": sorted(by_model.values(), key=lambda x: (x["cost_usd"] or 0.0, x["sessions"]), reverse=True)[:10],
            "top_folders": sorted(by_folder.values(), key=lambda x: (x["cost_usd"] or 0.0, x["sessions"]), reverse=True)[:10],
            "permitted_agents": permitted,
            "unpermitted_agents": unpermitted,
        }

    def search(
        self,
        words: list[str] | tuple[str, ...] | str,
        *,
        agent: str | None = None,
        days: float | int | str | None = None,
        limit: int = 20,
        redact: bool | None = None,
    ) -> dict[str, Any]:
        if isinstance(words, str):
            tokens = [t.lower() for t in words.strip().split() if t.strip()]
        else:
            tokens = [t.lower() for part in words for t in str(part).strip().split() if t.strip()]
        if not tokens:
            raise ValueError("search requires at least one query word")

        lim = max(1, min(200, int(limit)))
        cutoff = _cutoff_epoch(days)
        sessions, permitted, unpermitted = self._collect_sessions(agent=agent, load_messages=True)

        hits: list[dict[str, Any]] = []
        indexed = 0
        cut = False
        for s in sessions:
            if cutoff is not None and float(s.get("updated_epoch") or 0.0) < cutoff:
                continue
            indexed += 1
            msgs = s.get("messages") or []
            full_blob = "\n".join([str(s.get("title") or ""), *(str(m.get("text") or "") for m in msgs)])
            blob_low = full_blob.lower()
            blob_words = [m.group(0).lower() for m in _WORD_RE.finditer(full_blob)]
            if not all(_token_matches_text(tok, blob_low, blob_words) for tok in tokens):
                continue

            if len(hits) >= lim:
                cut = True
                continue

            best_hit: dict[str, Any] | None = None
            for m in msgs:
                txt = str(m.get("text") or "")
                span = _find_match_span(tokens[0], txt)
                if span is not None:
                    st_i, en_i = span
                    before = txt[max(0, st_i - 80):st_i].replace("\n", " ")
                    match_s = txt[st_i:en_i]
                    after = txt[en_i:min(len(txt), en_i + 120)].replace("\n", " ")
                    best_hit = {
                        "seq": m.get("seq", 0),
                        "role": m.get("role", "user"),
                        "before": self._apply_redaction(before, redact=redact),
                        "match": self._apply_redaction(match_s, redact=redact),
                        "after": self._apply_redaction(after, redact=redact),
                    }
                    break
            if best_hit is None:
                best_hit = {
                    "seq": 0,
                    "role": "title",
                    "before": "",
                    "match": self._apply_redaction(str(s.get("title") or ""), redact=redact),
                    "after": "",
                }

            sess_meta = {
                "agent": s["agent"],
                "id": s["id"],
                "title": self._apply_redaction(str(s.get("title") or ""), redact=redact),
                "cwd": self._apply_redaction(str(s.get("cwd") or ""), redact=redact),
                "model": s.get("model"),
                "updated_at": s.get("updated_at"),
                "cost_usd": s.get("cost_usd"),
            }
            hits.append({"ref": s["ref"], "session": sess_meta, "hit": best_hit})

        return {
            "hits": hits,
            "indexed": indexed,
            "cut": cut,
            "permitted_agents": permitted,
            "unpermitted_agents": unpermitted,
        }

    def show(
        self,
        ref: str,
        *,
        find: str | None = None,
        from_index: int = 0,
        max_chars: int = 20000,
        full: bool = False,
        redact: bool | None = None,
    ) -> dict[str, Any]:
        raw_ref = str(ref or "").strip()
        if not raw_ref:
            raise ValueError("Session reference is required (e.g. 'fom:sess-...' or 'codex:<id>')")
        cap_chars = max(500, min(100000, int(max_chars)))
        per_msg_cap = None if full else 8000

        target_agent: str | None = None
        target_id = raw_ref
        if ":" in raw_ref:
            ag_part, id_part = raw_ref.split(":", 1)
            target_agent = _normalize_agent_name(ag_part)
            target_id = id_part.strip()

        sessions, _, _ = self._collect_sessions(agent=target_agent, load_messages=True)
        matches = [s for s in sessions if s["id"] == target_id or s["ref"] == raw_ref]
        if not matches:
            matches = [s for s in sessions if s["id"].startswith(target_id)]
        if not matches:
            raise LookupError(f"Session not found: {raw_ref!r}")
        if len(matches) > 1 and target_agent is None:
            refs = ", ".join(m["ref"] for m in matches[:5])
            raise ValueError(f"Ambiguous session id {raw_ref!r}; specify one of: {refs}")

        chosen = matches[0]
        msgs = list(chosen.get("messages") or [])
        start_idx = max(0, int(from_index))
        if find and find.strip():
            ftoks = [t.lower() for t in find.strip().split() if t.strip()]
            for idx, m in enumerate(msgs):
                txt = str(m.get("text") or "")
                low = txt.lower()
                words_in = [w.group(0).lower() for w in _WORD_RE.finditer(txt)]
                if all(_token_matches_text(ft, low, words_in) for ft in ftoks):
                    start_idx = max(0, idx - 2)
                    break

        out_msgs: list[dict[str, Any]] = []
        lines: list[str] = []
        used_chars = 0
        next_from: int | None = None
        for idx in range(start_idx, len(msgs)):
            m = msgs[idx]
            txt = self._apply_redaction(str(m.get("text") or ""), redact=redact)
            truncated = False
            if per_msg_cap is not None and len(txt) > per_msg_cap:
                txt = txt[:per_msg_cap] + f" … [truncated {len(txt) - per_msg_cap} chars; pass --full]"
                truncated = True
            line = f"[{idx}] {m.get('role', 'user')}: {txt}"
            if out_msgs and used_chars + len(line) > cap_chars:
                next_from = idx
                break
            used_chars += len(line) + 1
            out_msgs.append({
                "index": idx,
                "seq": m.get("seq", idx + 1),
                "role": m.get("role", "user"),
                "text": txt,
                "truncated": truncated,
                "created_at": m.get("created_at", ""),
            })
            lines.append(line)

        sess_info = {
            k: v for k, v in chosen.items() if k not in ("messages", "updated_epoch")
        }
        sess_info["title"] = self._apply_redaction(str(sess_info.get("title") or ""), redact=redact)
        sess_info["cwd"] = self._apply_redaction(str(sess_info.get("cwd") or ""), redact=redact)

        return {
            "ref": chosen["ref"],
            "session": sess_info,
            "total_messages": len(msgs),
            "start_index": start_idx,
            "returned_messages": len(out_msgs),
            "next_from": next_from,
            "messages": out_msgs,
            "formatted": "\n\n".join(lines),
        }
