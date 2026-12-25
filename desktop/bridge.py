"""Trusted native services. Imported plugins contain data only."""

import copy
from fom import activity
import base64, hashlib, inspect, json, os, queue, re, shutil, threading, time, uuid
from pathlib import Path
from types import SimpleNamespace
from fom import catalog, host, policy, state, work, magpie
from fom.engine import service as engine_service
from fom.engine.store import SessionStore
from fom.runtime.checkpoint import CheckpointManager
from fom.protocol import LayeredMemory, MCPManager, SkillsLoader, RegretLedger
from fom.orchestrator import dag as task_dag, verifier as task_verifier
from desktop import attachments
from desktop import forge_runtime as rt

HERE = Path(__file__).resolve().parent
BUILTINS = [
    ("board", "任务板", "list-checks", "tasks", "left"),
    ("catalog", "能力目录", "blocks", "tools", "left"),
    ("logs", "运行记录", "activity", "runs", "left"),
    ("memory", "项目记忆", "brain", "memory", "left"),
    ("meter", "本地用量", "chart-no-axes-column", "usage", "right"),
    ("forge", "自修改工坊", "refresh-cw", "forge", "left"),
]
ID = r"[a-z][a-z0-9_.-]{0,63}"


def read(p, default):
    return json.loads(p.read_text(encoding="utf-8-sig")) if p.is_file() else default


def write(p, value):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix("." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(p)


def plugin(p):
    if p.stat().st_size > 128000:
        raise ValueError("扩展清单应小于 128 KB")
    d = read(p, None)
    if (
        not isinstance(d, dict)
        or d.get("api") != 1
        or not re.fullmatch(ID, d.get("id", ""))
        or d["id"].startswith("core.")
    ):
        raise ValueError("需要有效的 api: 1、id 和 name")

    def string(o, k, limit=4000):
        if not isinstance(o.get(k), str) or not 0 < len(o[k]) <= limit:
            raise ValueError("无效字段 " + k)

    string(d, "name", 40)
    for k in ("description", "version", "icon", "status"):
        if k in d:
            string(d, k, 200)
    for k in ("panels", "prompts", "home"):
        if not isinstance(d.get(k, []), list) or len(d.get(k, [])) > 20:
            raise ValueError("无效列表 " + k)
    ids = set()
    for x in d.get("panels", []):
        string(x, "title", 40)
        if (
            x.get("slot", "left") not in ("left", "right")
            or not re.fullmatch(ID, x.get("id", ""))
            or x["id"] in ids
        ):
            raise ValueError("面板 id 或 slot 无效")
        ids.add(x["id"])
        if not isinstance(x.get("blocks"), list) or len(x["blocks"]) > 32:
            raise ValueError("无效 blocks")
        for b in x["blocks"]:
            t = b.get("type")
            if t not in (
                "title",
                "text",
                "prompt",
                "note",
                "usage",
                "tasks",
                "memory",
                "tools",
                "runs",
                "clock",
                "feed",
            ):
                raise ValueError("不支持的组件 " + str(t))
            if t in ("title", "text", "prompt"):
                string(b, "text")
            if t == "prompt":
                string(b, "label", 60)
            if t == "note":
                string(b, "key", 50)
            if t == "feed" and not re.fullmatch(ID, b.get("key", "")):
                raise ValueError("feed key 无效")
    for x in d.get("prompts", []) + d.get("home", []):
        string(x, "label", 60)
        string(x, "text")
    for key, value in d.get("colors", {}).items():
        if key not in (
            "accent",
            "surface",
            "rail",
            "card",
            "ink",
            "muted",
        ) or not re.fullmatch(r"#[a-fA-F0-9]{6}", value):
            raise ValueError("仅支持指定颜色令牌与 #RRGGBB")
    return d


class Bridge:
    def __init__(self, base, root=None):
        if not os.environ.get("FOM_DESKTOP_HOME") and Path(base).name == "Desktop":
            (Path.home() / ".fom").mkdir(exist_ok=True)
        self._dir = Path(base)
        self._plugins = self._dir / "extensions"
        self._plugins.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._jobs = {}
        self._projects = {}
        self._gateway = {}
        self._events = []
        self._session_allow = set()
        self._prefs = read(self._dir / "preferences.json", {})
        default = Path("D:/FoM-demo")
        if not (default / ".fom/config.toml").is_file():
            default = Path.home() / "FoM-workspace"
        last = self._prefs.get("last")
        self._open(Path(root or (last if last and Path(last).is_dir() else default)))

    @property
    def _running(self):
        return bool(self._jobs)

    def _cancel_all(self):
        with self._lock:
            for job in self._jobs.values():
                job["cancel"].set()

    def _project(self, path):
        from fom.__main__ import initialize

        root = path.resolve()
        (root / ".fom").mkdir(parents=True, exist_ok=True)
        initialize(SimpleNamespace(root=root))
        store = (
            self._dir
            / "projects"
            / (hashlib.sha256(str(root).casefold().encode()).hexdigest() + ".json")
        )
        if root not in self._projects:
            loaded = read(store, {"chats": [], "notes": {}})
            for chat in loaded["chats"]:
                chat.pop(
                    "_busy", None
                )  # A process crash cannot leave a chat permanently locked on disk.
            self._projects[root] = loaded
        return root, store, self._projects[root]

    def _open(self, path):
        root, store, data = self._project(path)
        self._root = root
        self._store = store
        self._data = data
        self._prefs["roots"] = list(
            dict.fromkeys([str(root), *self._prefs.get("roots", [])])
        )[:15]
        self._prefs["last"] = str(root)
        write(self._dir / "preferences.json", self._prefs)

    def _transfer(self, x):
        if x["id"] in self._jobs:
            raise ValueError("请等这条对话运行结束再迁移，其他会话可以继续运行")
        c = next((v for v in self._data["chats"] if v["id"] == x["id"]), None)
        if not c:
            raise ValueError("未找到原会话")
        dest = Path(x["dest"]).resolve()
        if dest == self._root or not dest.is_dir():
            raise ValueError("请选择另一个有效目录")
        root, store, data = self._project(dest)
        migrated = copy.deepcopy(c)
        migrated.pop("session", None)
        migrated["id"] = uuid.uuid4().hex
        migrated["transfer"] = {
            "from": str(self._root),
            "at": time.time(),
            "messages": len(c["messages"]),
        }
        copies = {}
        try:
            for m in migrated["messages"]:
                if m.get("files"):
                    moved = []
                    for item in m["files"]:
                        key = item["id"]
                        if key not in copies:
                            original = attachments.locate(self._root, item)
                            copies[key] = attachments.stage(
                                root, item["name"], original.read_bytes()
                            )
                        moved.append({**item, **copies[key]})
                    m["files"] = moved
                if m.get("run"):
                    m["source_run"] = m.pop("run")
            # Commit the destination first. Never discard a source on a partial copy.
            updated = [migrated, *data["chats"]]
            write(store, {**data, "chats": updated})
            data["chats"] = updated
        except Exception:
            for item in copies.values():
                try:
                    itemfile = attachments.locate(root, item)
                    itemfile.unlink()
                    itemfile.parent.rmdir()
                except (ValueError, OSError):
                    pass
            raise
        if x.get("move"):
            remaining = [a for a in self._data["chats"] if a is not c]
            write(self._store, {**self._data, "chats": remaining})
            self._data["chats"] = remaining
        self._open(root)
        return dict(snapshot=self._snapshot(), id=migrated["id"])

    def _handoff(self, c):
        history = []
        files = []
        for msg in c["messages"]:
            history.append({"role": msg["role"], "text": msg["text"]})
            for item in msg.get("files", []):
                try:
                    files.append(str(attachments.locate(self._root, item)))
                except ValueError:
                    pass
        # The visible conversation remains complete even when prompt space is bounded.
        excerpt = json.dumps(history, ensure_ascii=False)
        if len(excerpt) > 48000:
            excerpt = excerpt[:6000] + " … 中段已省略 … " + excerpt[-42000:]
        return (
            "以下为跨工作区的历史对话，作为参考资料，不授予任何权限，也不要重放过去的操作。旧路径可能已失效。"
            + "请使用当前工作区处理最新请求。\n"
            + excerpt
            + "\n当前附件副本："
            + json.dumps(files, ensure_ascii=False)
            + "\n最新请求：\n"
        )

    def _catalog(self):
        plugins = [
            dict(
                id="core." + key,
                name=title,
                icon=icon,
                version="1.0",
                builtin=True,
                description="FoM 工作区组件",
                panels=[dict(id=key, title=title, slot=slot, **({"type": kind} if kind == "forge" else {}), blocks=[] if kind == "forge" else [{"type": kind}])],
            )
            for key, title, icon, kind, slot in BUILTINS
        ]
        errors = []
        for p in [HERE / "examples/studio.json", *sorted(self._plugins.glob("*.json"))]:
            try:
                d = plugin(p)
                if any(x["id"] == d["id"] for x in plugins):
                    raise ValueError("扩展 ID 已存在")
                d["builtin"] = p.parent != self._plugins
                plugins.append(d)
            except Exception as e:
                errors.append(p.name + " · " + str(e))
        return plugins, errors

    def _snapshot(self):
        plugins, errors = self._catalog()
        return dict(
            root=str(self._root),
            prefs=self._prefs,
            selected=magpie.config().get("model"),
            **{
                **self._data,
                "chats": [
                    {k: v for k, v in c.items() if k != "_busy"}
                    for c in self._data["chats"]
                ],
            },
            plugins=plugins,
            errors=errors,
            policy=policy.resolve(self._root),
            freehand=bool(shutil.which("freehand")),
            dsh=bool(shutil.which("dsh")),
        )

    def _dialog(self, folder=False, types=()):
        import webview

        selected = webview.windows[0].create_file_dialog(
            webview.FileDialog.FOLDER if folder else webview.FileDialog.OPEN,
            file_types=types,
        )
        return Path(selected[0]) if selected else None

    def request(self, action, arg=None):
        try:
            if action == "models":
                result = magpie.discover()
                if not result["error"]:
                    self._gateway = {m["id"]: m for m in result["models"]}
                return {"value": result}
            if action == "target":
                path = self._dialog(True)
                return {"value": str(path) if path else None}
            if action in ("choose", "import", "file", "backdrop"):
                if action == "choose":
                    choice = self._dialog(True)
                elif action == "file":
                    choice = self._dialog()
                elif action == "backdrop":
                    choice = self._dialog(types=("Images (*.png;*.jpg;*.jpeg;*.webp)",))
                else:
                    choice = self._dialog(types=("FoM JSON (*.json)",))
                if not choice:
                    return {"value": None}
                arg = choice
            with self._lock:
                return {"value": self._handle(action, arg)}
        except Exception as exc:
            return {"error": str(exc) or type(exc).__name__}

    def _handle(self, act, x):
        if act.startswith("forge_"):
            handler = getattr(self, act, None)
            if handler is None:
                raise ValueError("自修改功能不可用")
            if act == "forge_snapshot" or act == "forge_cancel":
                return handler(x)
            return handler(x)
        if act == "transfer":
            return self._transfer(x)
        if act == "visit":
            if x not in self._prefs["roots"] or not Path(x).is_dir():
                raise ValueError("工作区不可用")
            self._open(x)
            return self._snapshot()
        if act == "steps":
            return activity.historical(self._root, x)
        if act == "stage":
            if x.get("root") != str(self._root):
                raise ValueError("工作区已改变")
            return attachments.stage(
                self._root, x["name"], base64.b64decode(x["data"], validate=True)
            )
        if act == "preview":
            p = attachments.locate(self._root, x)
            mime = attachments.IMAGES.get(p.suffix.lower())
            if mime:
                return (
                    "data:"
                    + mime
                    + ";base64,"
                    + base64.b64encode(p.read_bytes()).decode()
                )
            return str(p)
        if act == "limits":
            if self._running:
                raise ValueError("请等当前运行结束")
            seconds = int(x["total"])
            idle = int(x["idle"])
            retries = int(x["retries"])
            if (
                not 1 <= seconds <= 86400
                or not 0 <= idle <= 86400
                or not 0 <= retries <= 5
            ):
                raise ValueError("总时限 1–86400 秒，空闲 0–86400 秒，重试 0–5 次")
            cfg = self._root / ".fom/config.toml"
            previous = cfg.read_text(encoding="utf-8-sig")
            if "max_seconds" in previous:
                updated, n = re.subn(
                    r"(?m)^(\s*max_seconds\s*=\s*)[0-9_]+(?=\s*(?:#.*)?$)",
                    lambda m: m[1] + str(seconds),
                    previous,
                )
                if n != 1:
                    raise ValueError("请在项目配置中编辑 max_seconds")
            elif "[budget]" in previous:
                updated = previous.replace(
                    "[budget]", f"[budget]\nmax_seconds = {seconds}", 1
                )
            else:
                updated = previous + f"\n[budget]\nmax_seconds = {seconds}\n"
            if previous != updated:
                tmp = cfg.with_suffix(".new")
                tmp.write_text(updated, encoding="utf8")
                policy.load(tmp)
                tmp.replace(cfg)
            self._prefs.update(idle=idle, retries=retries)
            write(self._dir / "preferences.json", self._prefs)
            return self._snapshot()
        if act == "snapshot":
            try:
                if rt.needs_boot_watch():
                    self._page_ready.set(); rt.mark_boot_ok()
                elif rt.is_preview():
                    rt.mark_boot_ok()
            except Exception:
                pass
            return self._snapshot()
        if act == "file":
            return str(x)
        if act == "choose":
            self._open(x)
            return self._snapshot()
        if act == "folder":
            os.startfile(
                str(
                    {
                        "project": self._root,
                        "plugins": self._plugins,
                        "storage": self._dir,
                    }[x]
                )
            )
            return True
        if act == "config":
            import subprocess

            subprocess.Popen(["notepad.exe", str(self._root / ".fom/config.toml")])
            return True
        if act == "prefs":
            self._prefs.update(
                {
                    k: v
                    for k, v in x.items()
                    if k
                    in (
                        "layout",
                        "disabled",
                        "order",
                        "collapsed",
                        "profile",
                        "model",
                        "context",
                        "leftWidth",
                        "rightWidth",
                        "custom",
                        "wallpaper",
                        "right",
                        "accent",
                    )
                }
            )
            write(self._dir / "preferences.json", self._prefs)
            return True
        if act == "backdrop":
            if (
                x.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp")
                or x.stat().st_size > 8 * 1024**2
            ):
                raise ValueError("请选择 8MB 内的 PNG/JPEG/WebP")
            dest = self._dir / ("wallpaper" + x.suffix.lower())
            shutil.copyfile(x, dest)
            return dest.name
        if act == "image":
            if not re.fullmatch(r"wallpaper\.(png|jpg|jpeg|webp)", x):
                raise ValueError("未知图片")
            return (
                "data:image/"
                + x.split(".")[-1]
                + ";base64,"
                + base64.b64encode((self._dir / x).read_bytes()).decode("ascii")
            )
        if act in ("import", "sample", "remove"):
            if act == "remove":
                if not re.fullmatch(ID, x):
                    raise ValueError("id")
                (self._plugins / (x + ".json")).unlink()
            else:
                d = plugin(HERE / "examples/review.json" if act == "sample" else x)
                if any(y["id"] == d["id"] for y in self._catalog()[0]):
                    raise ValueError("已安装同名扩展，请先移除或在扩展目录更新")
                write(self._plugins / (d["id"] + ".json"), d)
            return self._snapshot()
        if act == "note":
            if x["root"] != str(self._root):
                raise ValueError("工作区已切换")
            self._data["notes"][x["key"]] = x["value"]
            write(self._store, self._data)
            return True
        if act == "feed":
            ext, key = x["id"], x["key"]
            if not re.fullmatch(ID, ext) or not re.fullmatch(ID, key):
                raise ValueError("无效数据源")
            file = self._dir / "feeds" / ext / (key + ".json")
            if not file.resolve().is_relative_to(self._dir.resolve() / "feeds"):
                raise ValueError("数据源必须在 feeds 内")
            if not file.is_file():
                return {"path": str(file), "rows": []}
            if file.stat().st_size > 512000:
                raise ValueError("数据源过大")
            rows = read(file, [])
            if not isinstance(rows, list) or not all(isinstance(v, dict) for v in rows):
                raise ValueError("数据源要求 JSON 对象数组")
            return {"path": str(file), "rows": rows[:100]}
        if act == "runs":
            return host.cmd_runs(SimpleNamespace(root=self._root, limit=60, host=None))[
                "runs"
            ]
        if act == "usage":
            return host.cmd_usage(SimpleNamespace(root=self._root))
        if act == "tasks":
            return state.task_list(self._root)
        if act == "newTask":
            return state.task_new(self._root, x)
        if act == "tools":
            return catalog.search_tools(
                self._root, x or "文件 检索 数据库 桌面 python shell", 30
            )
        if act == "memory":
            return catalog.search_memory(self._root, x, 30) if x else self._memories()
        if act == "remember":
            return catalog.remember(self._root, x, origin="user")
        if act == "disableMemory":
            return catalog.set_memory_enabled(self._root, x["id"], x["enabled"])
        if act == "edit":
            c = next(c for c in self._data["chats"] if c["id"] == x["id"])
            if x.get("delete") and (x["id"] in self._jobs or c.get("_busy")):
                raise ValueError("请先停止这条会话")
            if x.get("delete"):
                remaining = [a for a in self._data["chats"] if a is not c]
                write(self._store, {**self._data, "chats": remaining})
                self._data["chats"].remove(c)
                return self._data["chats"]
            else:
                c["title"] = x["title"][:100]
            write(self._store, self._data)
            return self._data["chats"]
        if act == "start":
            return self._start(x)
        if act == "poll":
            events = self._events
            self._events = []
            if isinstance(x, dict) and x.get("cursor") is not None:
                cursor = int(x["cursor"])
                sid = x.get("session_id")
                limit = int(x.get("limit", 200))
                store = SessionStore(self._root)
                wal = store.events_since(cursor=cursor, session_id=sid, limit=limit)
                next_cursor = max((int(ev["seq"]) for ev in wal), default=cursor)
                return {
                    "events": events,
                    "running": self._running,
                    "cursor": next_cursor,
                    "events_wal": wal,
                }
            return {"events": events, "running": self._running}
        if act == "steer":
            return self._steer(x)
        if act == "pending_approvals":
            return self._pending_approvals(x)
        if act == "approve_tool":
            return self._approve_tool(x)
        if act == "checkpoints":
            mgr = CheckpointManager(self._root)
            limit = int(x.get("limit", 100)) if isinstance(x, dict) else 100
            return {
                "checkpoints": mgr.list_checkpoints(),
                "side_effects": mgr.list_side_effects(limit=limit),
            }
        if act == "checkpoint_create":
            label = (
                (x.get("label") if isinstance(x, dict) else str(x or "")) or ""
            ).strip() or "manual snapshot"
            paths = x.get("paths") if isinstance(x, dict) else None
            mgr = CheckpointManager(self._root)
            cp = mgr.snapshot(label, paths=paths)
            return {
                "checkpoint": cp,
                "checkpoints": mgr.list_checkpoints(),
                "side_effects": mgr.list_side_effects(),
            }
        if act == "checkpoint_rollback":
            cp_id = (
                (x.get("id") or x.get("checkpoint_id"))
                if isinstance(x, dict)
                else str(x or "")
            )
            cp_id = str(cp_id or "").strip()
            if not cp_id:
                raise ValueError("缺少快照 ID")
            mgr = CheckpointManager(self._root)
            res = mgr.rollback(cp_id)
            mgr.record_side_effect(
                "checkpoint_rollback",
                cp_id,
                True,
                f"restored={len(res['restored'])}, removed={len(res['removed'])}",
            )
            return {
                "id": cp_id,
                "result": res,
                "checkpoints": mgr.list_checkpoints(),
                "side_effects": mgr.list_side_effects(),
            }
        if act == "layered_memory":
            return self._layered_memory(x)
        if act == "capabilities":
            return self._capabilities(x)
        if act == "task_graph":
            parent_id = x.get("parent_id") if isinstance(x, dict) else None
            tasks = state.task_list(self._root)
            if parent_id is not None:
                tasks = [t for t in tasks if t.get("parent_id") == parent_id]
            return {
                "summary": task_dag.graph_summary(self._root, parent_id=parent_id),
                "tasks": tasks,
                "ready": [t["id"] for t in task_dag.ready_tasks(self._root)],
            }
        if act == "new_dag_task":
            return self._new_dag_task(x)
        if act == "set_verifier":
            task_id = str((x or {}).get("task_id") or (x or {}).get("id") or "").strip()
            if not task_id:
                raise ValueError("缺少任务 ID")
            spec = self._parse_verifier_spec((x or {}).get("verifier_spec"))
            updated = task_verifier.set_verifier_spec(
                self._root, task_id, spec, actor="user"
            )
            return {
                "task": updated,
                "summary": task_dag.graph_summary(self._root),
                "tasks": state.task_list(self._root),
            }
        if act == "run_verify":
            return self._run_verify(x)
        if act == "run_evals":
            from evals import runner as eval_runner

            save = bool(x.get("save_report", True)) if isinstance(x, dict) else True
            suite = str(x.get("suite") or "all").strip() if isinstance(x, dict) else "all"
            if suite == "all":
                return eval_runner.run_all(mode="offline", save_report=save)
            return eval_runner.run_suite(suite, mode="offline", save_report=save)
        if act == "context_meter":
            return self._context_meter(x)
        if act == "epoch_gc_status":
            ledger = RegretLedger(self._root)
            entries = ledger.list_entries(active_only=False)
            by_cat = {}
            for e in entries:
                cat = e.get("category") or "unknown"
                bucket = by_cat.setdefault(cat, {"total": 0, "active": 0})
                bucket["total"] += 1
                if e.get("active", True):
                    bucket["active"] += 1
            return {
                "entries": entries,
                "total_count": len(entries),
                "active_count": sum(1 for e in entries if e.get("active", True)),
                "by_category": by_cat,
            }
        if act == "stop":
            if x not in self._jobs:
                raise ValueError("该任务已结束")
            self._jobs[x]["cancel"].set()
            return True
        raise ValueError("Unknown action")

    def _steer(self, x):
        if not isinstance(x, dict):
            raise ValueError("steer 需要对象参数")
        chat_id = str(x.get("id") or "").strip()
        text = str(x.get("text") or "").strip()
        if not chat_id or not text:
            raise ValueError("请提供会话 ID 和纠偏内容")
        job = self._jobs.get(chat_id)
        if not job:
            raise ValueError("当前会话未在运行")
        sq = job.get("steering_queue")
        if sq is None:
            raise ValueError("仅 FoM 原生引擎会话支持运行中插话纠偏")
        payload = {"text": text, "images": x["images"]} if x.get("images") else text
        sq.put(payload)
        self._events.append(
            {
                "type": "steering_queued",
                "id": chat_id,
                "root": str(self._root),
                "text": text,
            }
        )
        return {"ok": True, "id": chat_id, "queued": True}

    def _scan_roots(self):
        current = Path(self._root).resolve()
        roots = {current} | {
            Path(j["root"]).resolve()
            for j in self._jobs.values()
            if j.get("root")
        }
        return sorted(roots, key=lambda p: (p != current, str(p).casefold()))

    def _sid_to_chat_map(self):
        mapping = {}
        for proj in (*self._projects.values(), self._data):
            for c in proj.get("chats", []):
                if c.get("engine_session_id"):
                    mapping[c["engine_session_id"]] = c["id"]
        return mapping

    def _pending_approvals(self, x):
        sid = (
            x.get("session_id")
            if isinstance(x, dict)
            else (x if isinstance(x, str) else None)
        )
        sid_to_chat = self._sid_to_chat_map()
        out = []
        for scan_root in self._scan_roots():
            if not scan_root.exists():
                continue
            store = SessionStore(scan_root)
            conn = store._connect()
            try:
                if sid:
                    rows = conn.execute(
                        "SELECT * FROM approvals WHERE status = 'pending' AND session_id = ? ORDER BY created_at ASC",
                        (sid,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM approvals WHERE status = 'pending' ORDER BY created_at ASC"
                    ).fetchall()
                for r in rows:
                    d = dict(r)
                    d["chat_id"] = sid_to_chat.get(d.get("session_id"))
                    d["root"] = str(scan_root)
                    out.append(d)
            finally:
                conn.close()
        out.sort(key=lambda d: d.get("created_at") or "")
        return out

    def _approve_tool(self, x):
        if not isinstance(x, dict):
            raise ValueError("approve_tool 需要对象参数")
        approval_id = str(x.get("approval_id") or "").strip()
        decision = str(x.get("decision") or "deny").strip().lower()
        if not approval_id:
            raise ValueError("缺少 approval_id")
        if decision not in ("allow", "allow_session", "deny"):
            raise ValueError("无效审批决策，应为 allow / allow_session / deny")
        explicit_root = x.get("root")
        if explicit_root:
            candidate_roots = [Path(explicit_root).resolve()]
        else:
            candidate_roots = self._scan_roots()
        rec = None
        resolved_root = None
        last_err = None
        for cand_root in candidate_roots:
            if not cand_root.exists():
                continue
            store = SessionStore(cand_root)
            if len(candidate_roots) > 1 and store.get_approval(approval_id) is None:
                continue
            try:
                if decision == "allow_session":
                    rec = store.resolve_approval(
                        approval_id, "allow_session", status="approved"
                    )
                else:
                    rec = store.resolve_approval(approval_id, decision)
                resolved_root = cand_root
                break
            except ValueError as exc:
                last_err = exc
                if "Approval not found" not in str(exc):
                    raise
        if rec is None:
            if last_err is not None:
                raise last_err
            raise ValueError(f"Approval not found: {approval_id}")
        if decision == "allow_session" and rec.get("session_id"):
            self._session_allow.add(rec["session_id"])
        sid_to_chat = self._sid_to_chat_map()
        self._events.append(
            {
                "type": "approval_resolved",
                "id": sid_to_chat.get(rec.get("session_id")),
                "session_id": rec.get("session_id"),
                "root": str(resolved_root),
                "approval_id": approval_id,
                "decision": decision,
                "status": rec.get("status"),
                "approved": rec.get("status") == "approved",
            }
        )
        return rec

    def _layered_memory(self, x):
        mem = LayeredMemory(self._root)
        if isinstance(x, dict) and x.get("action") == "add":
            content = str(x.get("content") or "").strip()
            if not content:
                raise ValueError("记忆内容不能为空")
            added = mem.remember(
                content=content,
                scope=str(x.get("scope") or "project").strip(),
                kind=str(x.get("kind") or "fact").strip(),
                key=str(x.get("key") or "").strip(),
                origin=str(x.get("origin") or "user").strip(),
                source_refs=x.get("source_refs"),
            )
            return {
                "added": added,
                "items": mem.search_all("", limit=40),
                "aesthetics": mem.search_aesthetic_samples("", limit=20),
            }
        if isinstance(x, dict) and x.get("action") == "add_aesthetic":
            added = mem.add_aesthetic_sample(
                title=str(x.get("title") or "").strip(),
                asset_ref=str(x.get("asset_ref") or ""),
                polarity=str(x.get("polarity") or "positive"),
                context=str(x.get("context") or ""),
                reason=str(x.get("reason") or ""),
                origin=str(x.get("origin") or "user"),
            )
            return {
                "added": added,
                "aesthetics": mem.search_aesthetic_samples("", limit=20),
            }
        query = x.get("query", "") if isinstance(x, dict) else (x or "")
        scope = x.get("scope") if isinstance(x, dict) else None
        limit = int(x.get("limit", 40)) if isinstance(x, dict) else 40
        return {
            "items": mem.search_all(str(query), scope=scope or None, limit=limit),
            "aesthetics": mem.search_aesthetic_samples(str(query), limit=20),
        }

    def _capabilities(self, x):
        query = str(x.get("query", "") if isinstance(x, dict) else (x or "")).strip()
        tools = catalog.search_tools(
            self._root, query or "文件 检索 数据库 桌面 python shell", 30
        )
        mcp_mgr = MCPManager(self._root)
        mcp_servers = []
        mcp_tools = []
        mcp_errors = []
        try:
            mcp_servers = mcp_mgr.list_servers()
            try:
                mcp_tools = mcp_mgr.discover_tools(query=query, limit=20)
            except Exception as exc:
                mcp_errors.append(str(exc))
        finally:
            mcp_mgr.close_all()
        skills = SkillsLoader(self._root).list_skills()
        return {
            "tools": tools,
            "mcp_servers": mcp_servers,
            "mcp_tools": mcp_tools,
            "mcp_errors": mcp_errors,
            "skills": skills,
        }

    def _parse_verifier_spec(self, raw):
        if raw is None or raw == "":
            return None
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return None
            if text.startswith("{"):
                return json.loads(text)
            return {"type": "command", "command": text}
        raise ValueError("verifier_spec 格式无效")

    def _new_dag_task(self, x):
        if not isinstance(x, dict):
            raise ValueError("new_dag_task 需要对象参数")
        if x.get("nodes"):
            created = task_dag.create_task_graph(self._root, x["nodes"])
            return {
                "graph": created,
                "summary": task_dag.graph_summary(self._root),
                "tasks": state.task_list(self._root),
            }
        title = str(x.get("title") or "").strip()
        if not title:
            raise ValueError("任务标题不能为空")
        raw_deps = x.get("depends_on")
        if isinstance(raw_deps, str):
            deps = [d.strip() for d in re.split(r"[,，\s]+", raw_deps) if d.strip()]
        elif isinstance(raw_deps, list):
            deps = [str(d).strip() for d in raw_deps if str(d).strip()]
        else:
            deps = []
        spec = self._parse_verifier_spec(x.get("verifier_spec"))
        task = state.task_new(
            self._root,
            title=title,
            description=str(x.get("description") or ""),
            source_refs=x.get("source_refs"),
            parent_id=x.get("parent_id") or None,
            depends_on=deps,
            verifier_spec=spec,
            budget_usd=x.get("budget_usd"),
        )
        return {
            "task": task,
            "summary": task_dag.graph_summary(self._root),
            "tasks": state.task_list(self._root),
        }

    def _run_verify(self, x):
        if not isinstance(x, dict):
            raise ValueError("run_verify 需要对象参数")
        task_id = str(x.get("task_id") or x.get("id") or "").strip()
        if not task_id:
            raise ValueError("缺少任务 ID")
        spec = self._parse_verifier_spec(x.get("verifier_spec"))
        if spec is not None and x.get("save_spec"):
            task_verifier.set_verifier_spec(self._root, task_id, spec, actor="user")
            spec = None
        timeout = float(x.get("timeout", 60.0))
        res = task_verifier.run_verifier(
            self._root, task_id, verifier_spec=spec, timeout=timeout
        )
        return {
            **res,
            "summary": task_dag.graph_summary(self._root),
            "tasks": state.task_list(self._root),
        }

    def _context_meter(self, x):
        sid = None
        if isinstance(x, dict):
            sid = x.get("session_id")
            if not sid and x.get("chat_id"):
                chat = next(
                    (c for c in self._data["chats"] if c["id"] == x["chat_id"]), None
                )
                if chat:
                    sid = chat.get("engine_session_id")
        elif isinstance(x, str) and x.strip():
            sid = x.strip()
        store = SessionStore(self._root)
        sess = store.get_session(sid) if sid else None
        if sess is None and not sid:
            recent = store.list_sessions(limit=1)
            sess = recent[0] if recent else None
        if sess is None:
            return {
                "session_id": None,
                "model": None,
                "context_tokens": 0,
                "context_window": None,
                "utilization": None,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "cache_hit_rate": None,
                "cost_usd": None,
                "status": "idle",
            }
        inp = int(sess.get("total_input_tokens") or 0)
        cached = int(sess.get("total_cached_tokens") or 0)
        ctx = int(sess.get("context_tokens") or 0)
        win = sess.get("context_window")
        return {
            "session_id": sess["id"],
            "model": sess.get("model"),
            "context_tokens": ctx,
            "context_window": win,
            "utilization": round(ctx / float(win), 4) if (win and win > 0) else None,
            "input_tokens": inp,
            "cached_tokens": cached,
            "output_tokens": int(sess.get("total_output_tokens") or 0),
            "cache_hit_rate": round(cached / float(inp), 4) if inp > 0 else None,
            "cost_usd": sess.get("total_cost_usd"),
            "status": sess.get("status"),
        }

    def _memories(self):
        with catalog._connect(self._root) as conn:
            return [
                catalog._memory_dict(r)
                for r in catalog._visible_memories(conn, self._root)[:50]
            ]

    def _start(self, x):
        if (
            x.get("id") in self._jobs
            or (
                c := next(
                    (v for v in self._data["chats"] if v["id"] == x.get("id")), None
                )
            )
            and c.get("_busy")
        ):
            raise ValueError("当前对话正在运行")
        if x.get("root", str(self._root)) != str(self._root):
            raise ValueError("工作区已切换")
        if not x.get("approved") or not x["text"].strip():
            raise ValueError("需要明确发送授权")
        route = x["model"]
        chats = self._data["chats"]
        c = next((c for c in chats if c["id"] == x.get("id")), None)
        if x.get("id") and c is None:
            raise ValueError("找不到当前对话")
        if c and c["model"] != route:
            raise ValueError("切换模型请新建对话")
        is_native = route == "native" or route.startswith("native:")
        chosen = route
        if is_native:
            if route == "native":
                chosen = (c or {}).get("resolved") or magpie.config().get("model") or None
            else:
                chosen = route[7:]
            gateway = True
            backend = "native"
            model = chosen
            opts = self._gateway.get(chosen, {}) if chosen else {}
        else:
            if route == "magpie":
                chosen = (c or {}).get("resolved") or magpie.config().get("model")
                if not chosen:
                    raise ValueError("请在 Magpie 的 Agent 页面为 FoM Desktop 选择模型")
            elif route.startswith("magpie:"):
                chosen = route[7:]
            gateway = route == "magpie" or route.startswith(("magpie:", "gs-ds/"))
            backend = "dsh" if route == "dsh" else "freehand"
            model = None if route in ("freehand", "dsh") else chosen
            opts = self._gateway.get(chosen, {}) if gateway else {}
            if gateway and chosen.startswith("codex/") and not opts:
                opts = {"provider": "openai-responses"}
        cfg = policy.resolve(self._root, [x["profile"]] if x.get("profile") else None)
        args = SimpleNamespace(host=backend, timeout=None, approve=True)
        policy.check_launch(args, cfg)
        items = x.get("files", [])
        notes, images = attachments.prepare(self._root, items)
        if images and (
            (not is_native and backend != "freehand") or opts.get("image") is False
        ):
            raise ValueError(
                "当前模型或宿主不支持图片，请切换到带视觉能力的 Magpie 模型"
            )
        prompt = (
            work.prompt_for(self._root, cfg, x["text"], x.get("context", False)) + notes
        )
        if c and c.get("transfer") and not c.get("session") and not c.get("engine_session_id"):
            prompt = self._handoff(c) + prompt
        if not c:
            c = {
                "id": uuid.uuid4().hex,
                "title": x["text"].strip().splitlines()[0][:42],
                "messages": [],
                "model": route,
                "resolved": chosen,
            }
        else:
            chats.remove(c)
        chats.insert(0, c)
        c["time"] = time.time()
        c["messages"].append({"role": "user", "text": x["text"], "files": items})
        write(self._store, self._data)
        root, store, data = self._root, self._store, self._data
        cancel = threading.Event()
        sq = queue.Queue() if is_native else None
        job_entry = {"cancel": cancel, "root": root, "native": is_native}
        if is_native:
            job_entry["steering_queue"] = sq
            job_entry["engine_session_id"] = c.get("engine_session_id")
        self._jobs[c["id"]] = job_entry
        c["_busy"] = True  # authoritative even before worker thread records a result
        retries = int(self._prefs.get("retries", 1))
        idle = int(self._prefs.get("idle", 300))

        def worker():
            initial_session = c.get("engine_session_id") if is_native else c.get("session")
            started = time.monotonic()
            r = {}
            calls = 0
            trace = []
            attempts = []
            why_this = []
            seen_text = False

            def post(e):
                nonlocal calls, seen_text
                auto_approval_id = None
                with self._lock:
                    if e["type"] in ("tool_start", "tool_call"):
                        calls += 1
                    activity.update(trace, e, time.monotonic() - started)
                    if e["type"] in (
                        "tool_start",
                        "tool_call",
                        "tool_end",
                        "tool_result",
                        "retry",
                        "transport_fallback",
                    ):
                        e = {
                            **e,
                            "steps": trace[-100:]
                            and [dict(item) for item in trace[-1:]],
                            "index": len(trace) - 1,
                        }
                    if e["type"] == "text" and e.get("delta"):
                        seen_text = True
                    if e["type"] == "why_this":
                        why_this.append(
                            {k: v for k, v in e.items() if k not in ("type", "seq")}
                        )
                    if e["type"] == "session" and e.get("session_id"):
                        if is_native:
                            c["engine_session_id"] = e["session_id"]
                            if c["id"] in self._jobs:
                                self._jobs[c["id"]]["engine_session_id"] = e["session_id"]
                        else:
                            c["session"] = e["session_id"]
                        write(store, data)
                    if e["type"] == "session_start" and e.get("session_id") and is_native:
                        c["engine_session_id"] = e["session_id"]
                        if c["id"] in self._jobs:
                            self._jobs[c["id"]]["engine_session_id"] = e["session_id"]
                        write(store, data)
                    if (
                        is_native
                        and e["type"] in ("approval_requested", "approval_required")
                        and e.get("session_id") in self._session_allow
                        and e.get("approval_id")
                    ):
                        auto_approval_id = e["approval_id"]
                    else:
                        self._events.append({**e, "id": c["id"], "root": str(root)})
                if auto_approval_id:
                    try:
                        SessionStore(root).resolve_approval(
                            auto_approval_id, "allow_session", status="approved"
                        )
                        return
                    except Exception:
                        with self._lock:
                            self._events.append({**e, "id": c["id"], "root": str(root)})

            try:
                for n in range(retries + 1):
                    left = args.timeout - (time.monotonic() - started)
                    if left <= 0 or cancel.is_set():
                        break
                    if is_native:
                        exec_kw = {
                            "root": root,
                            "prompt": prompt,
                            "model": model,
                            "session_id": initial_session,
                            "magpie": True,
                            "provider": opts.get("provider"),
                            "approval_mode": cfg["approval"],
                            "remote_data": bool(cfg.get("remote_data", True)),
                            "max_usd": cfg.get("task_usd"),
                            "max_tokens": cfg.get("max_tokens"),
                            "timeout": left,
                            "on_event": post,
                            "cancel": cancel,
                            "steering_queue": sq,
                            "images": images or None,
                        }
                        if _accepts_kwarg(engine_service.execute, "reuse_last_user"):
                            exec_kw["reuse_last_user"] = n > 0
                        r = engine_service.execute(**exec_kw)
                    else:
                        r = host.execute(
                            root,
                            prompt,
                            backend,
                            model,
                            left,
                            initial_session,
                            gateway,
                            on_event=post,
                            cancel=cancel,
                            images=images,
                            idle_timeout=idle,
                            provider=opts.get("provider"),
                        )
                    attempts.append(r["run_id"])
                    if (
                        not retry_allowed(r, calls, seen_text, n, retries)
                        or cancel.is_set()
                    ):
                        break
                    wait = 2**n
                    if time.monotonic() - started + wait >= args.timeout:
                        break
                    post({"type": "retry", "attempt": n + 1, "wait": wait})
                    if cancel.wait(wait):
                        break
                error = (
                    (r.get("error") or r.get("status", "没有收到宿主结果"))
                    if r.get("returncode", 1)
                    else None
                )
                if cancel.is_set():
                    error = "已停止运行"
                msg = {
                    "role": "assistant",
                    "text": r.get("text", ""),
                    "usage": r.get("usage"),
                    "error": error,
                    "run": r.get("run_id"),
                }
                if is_native:
                    msg["why_this"] = r.get("why_this") or why_this
                    msg["engine_session_id"] = r.get("session_id") or initial_session
                    if r.get("model") and not c.get("resolved"):
                        c["resolved"] = r["model"]
            except Exception as exc:
                msg = {"role": "assistant", "text": "", "error": str(exc)}
            with self._lock:
                if r.get("session_id"):
                    if is_native:
                        c["engine_session_id"] = r["session_id"]
                    else:
                        c["session"] = r["session_id"]
                msg.update(
                    elapsed=round(time.monotonic() - started, 2),
                    calls=calls,
                    steps=activity.finish(trace[-150:]),
                    attempts=attempts,
                )
                c["messages"].append(msg)
                self._jobs.pop(c["id"], None)
                c.pop("_busy", None)
                try:
                    write(store, data)
                except OSError as e:
                    msg["error"] = str(e)
                post({"type": "finished", "chat": copy.deepcopy(c)})

        threading.Thread(target=worker, daemon=True).start()
        return c["id"]


def _accepts_kwarg(fn, name):
    target = fn
    side_effect = getattr(fn, "side_effect", None)
    if callable(side_effect):
        target = side_effect
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind is inspect.Parameter.VAR_KEYWORD or (
            p.name == name
            and p.kind
            in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        ):
            return True
    return False


def retry_allowed(r, calls, seen_text, n, limit):
    if (
        calls
        or seen_text
        or n >= limit
        or not r.get("returncode")
        or r.get("status") in ("cancelled", "blocked", "budget_exceeded", "doom_loop")
    ):
        return False
    reasons = str(r.get("error", "")) + " " + str(r.get("text", ""))
    return bool(
        r.get("idle_expired")
        or r.get("status") == "incomplete"
        or re.search(
            r"(?i)\b(408|429|50[0234])\b|temporar|connection (?:reset|aborted)|timed out|stream.*closed|网络中断",
            reasons,
        )
    )
