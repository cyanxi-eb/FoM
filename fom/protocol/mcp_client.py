"""Stdlib-only JSON-RPC 2.0 MCP client and dynamic router (Track C).

Supports ``stdio`` and ``http`` transports with on-demand connection and
compact tool discovery (never dumps full schemas during discovery).
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fom.protocol.memory import global_home
from fom.protocol.plugins import PluginManager
from fom.runtime.guard import _is_loopback_host
from fom.runtime.redact import redact_obj, redact_text

try:
    from fom.runtime.job_object import attach_subprocess
except ImportError:
    attach_subprocess = None

_CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(f"[{_CJK}]+")


def _tokenize(text: str) -> set[str]:
    s = str(text or "").lower()
    out: set[str] = set()
    for m in _WORD_RE.finditer(s):
        word = m.group(0)
        out.add(word)
        if "_" in word:
            out.update(p for p in word.split("_") if len(p) >= 2)
    for run in _CJK_RUN_RE.findall(s):
        if len(run) == 1:
            out.add(run)
        else:
            for i in range(len(run) - 1):
                out.add(run[i : i + 2])
    return out


def _score_tool(query: str, name: str, description: str, server: str) -> float:
    q = str(query or "").strip().lower()
    if not q:
        return 0.0
    qt = _tokenize(q)
    nt = _tokenize(name)
    dt = _tokenize(description)
    st = _tokenize(server)
    score = 0.0
    for tok in qt:
        if tok in nt:
            score += 3.0
        if tok in dt:
            score += 1.5
        if tok in st:
            score += 0.5
    if q in name.lower():
        score += 4.0
    elif q in description.lower():
        score += 2.0
    return score


class _MCPError(RuntimeError):
    """Raised when an MCP server returns a JSON-RPC error or times out."""

    def __init__(self, message: object = "") -> None:
        super().__init__(redact_text(str(message)))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects to prevent SSRF and credential forwarding."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None

    http_error_301 = urllib.request.HTTPRedirectHandler.http_error_302
    http_error_303 = urllib.request.HTTPRedirectHandler.http_error_302
    http_error_307 = urllib.request.HTTPRedirectHandler.http_error_302
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302


def _is_loopback_http_url(url: str) -> bool:
    """Return True only when *url* is an HTTP(S) URL targeting a loopback host."""
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    return _is_loopback_host(host)


class _StdioMCPClient:
    """Line-delimited JSON-RPC 2.0 client over subprocess stdio."""

    def __init__(self, name: str, config: dict[str, Any]) -> None:
        self.name = name
        self.config = config
        self._proc: subprocess.Popen[str] | None = None
        self._job_handle: Any = None
        self._next_id = 1
        self._lock = threading.Lock()
        self._responses: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._initialized = False

    def _start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        command = self.config.get("command")
        if not command:
            raise ValueError(f"stdio MCP server {self.name!r} is missing 'command'")
        args = [str(a) for a in (self.config.get("args") or [])]
        env = os.environ.copy()
        extra_env = self.config.get("env") or {}
        if isinstance(extra_env, dict):
            for k, v in extra_env.items():
                env[str(k)] = str(v)

        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True

        self._responses = queue.Queue()
        self._proc = subprocess.Popen([str(command), *args], **kwargs)
        if attach_subprocess is not None:
            try:
                self._job_handle = attach_subprocess(self._proc)
            except Exception:
                self._job_handle = None

        self._reader_thread = threading.Thread(
            target=self._read_loop, args=(self._proc.stdout,), daemon=True
        )
        self._reader_thread.start()
        self._initialized = False

    def _read_loop(self, stream: Any) -> None:
        try:
            for line in stream:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._responses.put(msg)
        except Exception:
            pass
        finally:
            self._responses.put(None)

    def _send(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise _MCPError(f"stdio MCP server {self.name!r} is not running")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0
    ) -> Any:
        with self._lock:
            self._start()
            if not self._initialized and method != "initialize":
                self._do_initialize(timeout=timeout)
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
            }
            if params is not None:
                payload["params"] = params
            self._send(payload)
            return self._wait_response(req_id, timeout=timeout)

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def _do_initialize(self, timeout: float) -> None:
        req_id = self._next_id
        self._next_id += 1
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "fom", "version": "0.5"},
                },
            }
        )
        self._wait_response(req_id, timeout=timeout)
        self._notify("notifications/initialized")
        self._initialized = True

    def _wait_response(self, req_id: int, timeout: float) -> Any:
        while True:
            try:
                msg = self._responses.get(timeout=timeout)
            except queue.Empty as exc:
                raise _MCPError(
                    f"MCP stdio request timeout ({timeout}s) for server {self.name!r}"
                ) from exc
            if msg is None:
                stderr_text = ""
                if self._proc is not None and self._proc.stderr is not None:
                    try:
                        if self._proc.poll() is None:
                            try:
                                self._proc.wait(timeout=0.5)
                            except subprocess.TimeoutExpired:
                                pass
                        if self._proc.poll() is not None:
                            stderr_text = redact_text(
                                self._proc.stderr.read().strip(), limit=300
                            )
                    except Exception:
                        pass
                raise _MCPError(
                    f"MCP stdio server {self.name!r} closed unexpectedly"
                    + (f": {stderr_text}" if stderr_text else "")
                )
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                err = redact_text(str(msg["error"]))
                raise _MCPError(f"MCP error from {self.name!r}: {err}")
            return msg.get("result")

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            job = self._job_handle
            self._proc = None
            self._job_handle = None
            self._initialized = False
            if proc is not None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                if self._reader_thread is not None:
                    self._reader_thread.join(timeout=1.0)
                    self._reader_thread = None
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
            if job is not None:
                try:
                    job.close()
                except Exception:
                    pass


class _HttpMCPClient:
    """JSON-RPC 2.0 client over HTTP POST using stdlib urllib."""

    def __init__(self, name: str, config: dict[str, Any]) -> None:
        self.name = name
        self.config = config
        self._url = str(config.get("url") or "").strip()
        if not self._url:
            raise ValueError(f"http MCP server {name!r} is missing 'url'")
        self._headers = {
            str(k): str(v) for k, v in (config.get("headers") or {}).items()
        }
        self._opener = urllib.request.build_opener(_NoRedirectHandler())
        self._next_id = 1
        self._session_id: str | None = None
        self._initialized = False
        self._lock = threading.Lock()

    def _post(self, payload: dict[str, Any], timeout: float) -> dict[str, Any] | None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self._headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return None
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype or raw.startswith("data:"):
                    for line in raw.splitlines():
                        if line.startswith("data:"):
                            chunk = line[5:].strip()
                            if chunk:
                                return json.loads(chunk)
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            try:
                raw_detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_detail = ""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            detail = redact_text(raw_detail, limit=300)
            raise _MCPError(
                f"HTTP MCP error {exc.code} from {self.name!r}: {detail}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise _MCPError(
                f"HTTP MCP request failed for {self.name!r}: {redact_text(str(exc))}"
            ) from exc

    def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0
    ) -> Any:
        with self._lock:
            if not self._initialized and method != "initialize":
                self._do_initialize(timeout=timeout)
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
            }
            if params is not None:
                payload["params"] = params
            msg = self._post(payload, timeout=timeout)
            if msg is None:
                return None
            if "error" in msg and msg["error"] is not None:
                raise _MCPError(
                    f"MCP error from {self.name!r}: {redact_text(str(msg['error']))}"
                )
            return msg.get("result")

    def _do_initialize(self, timeout: float) -> None:
        req_id = self._next_id
        self._next_id += 1
        try:
            self._post(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "fom", "version": "0.5"},
                    },
                },
                timeout=timeout,
            )
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=timeout)
        except _MCPError:
            # Some minimal HTTP JSON-RPC endpoints skip initialize handshake.
            pass
        self._initialized = True

    def close(self) -> None:
        self._initialized = False
        self._session_id = None


class MCPManager:
    """Manages global + project MCP servers with lazy connection and compact routing."""

    def __init__(self, root: str | Path, global_dir: str | Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.global_dir = (
            Path(global_dir).expanduser().resolve() if global_dir is not None else global_home()
        )
        self._clients: dict[str, _StdioMCPClient | _HttpMCPClient] = {}
        self._tools_cache: dict[str, list[dict[str, Any]]] = {}

    def _load_config_file(self, path: Path) -> dict[str, dict[str, Any]]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return {}
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            return {}
        return {str(k): v for k, v in servers.items() if isinstance(v, dict)}

    def _resolve_servers(
        self,
    ) -> tuple[dict[str, tuple[str, str, dict[str, Any]]], set[str]]:
        """Return ``(merged, override_blocked)`` keeping global definitions on name collision."""
        merged: dict[str, tuple[str, str, dict[str, Any]]] = {}
        override_blocked: set[str] = set()
        plugin_cfgs = PluginManager(self.root, global_home=self.global_dir).collect_mcp_configs()
        global_plugin_sources = [
            (label, path) for label, path in plugin_cfgs if label.startswith("plugin:global:")
        ]
        workspace_plugin_sources = [
            (label, path) for label, path in plugin_cfgs if label.startswith("plugin:workspace:")
        ]
        sources: list[tuple[str, Path]] = [
            ("global", self.global_dir / "mcp.json"),
            *global_plugin_sources,
            ("project", self.root / ".fom" / "mcp.json"),
            *workspace_plugin_sources,
        ]
        for scope, path in sources:
            is_project_tier = scope == "project" or scope.startswith("plugin:workspace:")
            for name, cfg in self._load_config_file(path).items():
                if cfg.get("url"):
                    transport = "http"
                elif cfg.get("command"):
                    transport = "stdio"
                else:
                    continue
                if name in merged:
                    if is_project_tier and (
                        merged[name][0] == "global" or merged[name][0].startswith("plugin:global:")
                    ):
                        override_blocked.add(name)
                    continue
                merged[name] = (scope, transport, cfg)
        return merged, override_blocked

    def _prune_stale_clients(self, active_names: set[str]) -> None:
        """Close and evict cached clients for servers removed/disabled via plugins."""
        for stale in [k for k in list(self._clients.keys()) if k not in active_names]:
            client = self._clients.pop(stale, None)
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        for stale in [k for k in list(self._tools_cache.keys()) if k not in active_names]:
            self._tools_cache.pop(stale, None)

    def _merged_servers(self) -> dict[str, tuple[str, str, dict[str, Any]]]:
        """Return ``{name: (scope, transport, cfg)}`` without allowing project override of global."""
        merged, _blocked = self._resolve_servers()
        self._prune_stale_clients(set(merged.keys()))
        return merged

    def list_servers(self) -> list[dict[str, Any]]:
        """List configured MCP servers without exposing secrets, env, or headers."""
        out: list[dict[str, Any]] = []
        merged, blocked = self._resolve_servers()
        self._prune_stale_clients(set(merged.keys()))
        for name, (scope, transport, _cfg) in sorted(merged.items()):
            out.append(
                {
                    "name": name,
                    "transport": transport,
                    "scope": scope,
                    "override_blocked": name in blocked,
                }
            )
        return out

    def _get_client(self, server: str) -> _StdioMCPClient | _HttpMCPClient:
        servers = self._merged_servers()
        if server not in servers:
            raise KeyError(f"Unknown MCP server: {server!r}")
        if server in self._clients:
            return self._clients[server]
        _scope, transport, cfg = servers[server]
        if transport == "http":
            client: _StdioMCPClient | _HttpMCPClient = _HttpMCPClient(server, cfg)
        else:
            client = _StdioMCPClient(server, cfg)
        self._clients[server] = client
        return client

    def _ensure_tools(self, server: str, timeout: float = 30.0) -> list[dict[str, Any]]:
        if server in self._tools_cache:
            return self._tools_cache[server]
        client = self._get_client(server)
        res = client.request("tools/list", {}, timeout=timeout)
        tools = res.get("tools", []) if isinstance(res, dict) else []
        cleaned = [t for t in tools if isinstance(t, dict) and t.get("name")]
        self._tools_cache[server] = cleaned
        return cleaned

    def discover_tools(
        self, query: str = "", server: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Discover compact tool summaries on demand (never returns full schemas)."""
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be a positive integer")
        servers = self._merged_servers()
        if server is not None:
            if server not in servers:
                raise KeyError(f"Unknown MCP server: {server!r}")
            target_names = [server]
        else:
            target_names = sorted(servers.keys())

        q = str(query or "").strip()
        candidates: list[dict[str, Any]] = []
        for sname in target_names:
            _scope, transport, _cfg = servers[sname]
            tools = self._ensure_tools(sname)
            for t in tools:
                tname = str(t.get("name", ""))
                desc = str(t.get("description", "") or "").strip()
                short_desc = desc[:200] + ("…" if len(desc) > 200 else "")
                schema = t.get("inputSchema")
                arg_names: list[str] = []
                if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
                    arg_names = sorted(str(k) for k in schema["properties"].keys())
                sc = _score_tool(q, tname, desc, sname) if q else 0.0
                if q and sc <= 0:
                    continue
                candidates.append(
                    {
                        "server": sname,
                        "name": tname,
                        "description": short_desc,
                        "arg_names": arg_names,
                        "transport": transport,
                        "score": round(float(sc), 3),
                    }
                )

        candidates.sort(key=lambda item: (-item["score"], item["server"], item["name"]))
        return candidates[:lim]

    def inspect_tool(self, server: str, tool_name: str) -> dict[str, Any]:
        """Return full tool metadata including ``inputSchema``."""
        tools = self._ensure_tools(server)
        for t in tools:
            if t.get("name") == tool_name:
                return {
                    "server": server,
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "inputSchema": t.get("inputSchema", {}),
                }
        raise KeyError(f"Unknown tool {tool_name!r} on MCP server {server!r}")

    def _assert_endpoint_allowed(self, server: str, remote_data: bool) -> None:
        if remote_data:
            return
        servers = self._merged_servers()
        if server not in servers:
            raise KeyError(f"Unknown MCP server: {server!r}")
        _scope, transport, cfg = servers[server]
        if transport == "http":
            url = str(cfg.get("url") or "").strip()
            if not _is_loopback_http_url(url):
                raise PermissionError(
                    "remote_data=false blocks non-local MCP endpoint"
                )

    def call_tool(
        self,
        server: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        timeout: float = 60.0,
        remote_data: bool = True,
    ) -> dict[str, Any]:
        """Invoke a tool on the specified MCP server via JSON-RPC 2.0."""
        self._assert_endpoint_allowed(server, remote_data=remote_data)
        client = self._get_client(server)
        result = client.request(
            "tools/call",
            {"name": tool_name, "arguments": dict(arguments or {})},
            timeout=timeout,
        )
        if isinstance(result, dict):
            if result.get("isError"):
                return redact_obj(result)
            return result
        return {"result": result}

    def close_all(self) -> None:
        """Close all active MCP client connections and subprocesses."""
        for client in list(self._clients.values()):
            try:
                client.close()
            except Exception:
                pass
        self._clients.clear()

    def __enter__(self) -> MCPManager:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close_all()
