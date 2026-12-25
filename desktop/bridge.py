"""Trusted native services. Imported plugins contain data only."""

import copy
from fom import activity
import base64, json, os, re, shutil, threading, time, uuid, hashlib
from pathlib import Path
from types import SimpleNamespace
from fom import catalog, host, policy, state, work, magpie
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
            return {"events": events, "running": self._running}
        if act == "stop":
            if x not in self._jobs:
                raise ValueError("该任务已结束")
            self._jobs[x]["cancel"].set()
            return True
        raise ValueError("Unknown action")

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
        chosen = route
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
        if images and (backend != "freehand" or opts.get("image") is False):
            raise ValueError(
                "当前模型或宿主不支持图片，请切换到带视觉能力的 Magpie 模型"
            )
        prompt = (
            work.prompt_for(self._root, cfg, x["text"], x.get("context", False)) + notes
        )
        if c and c.get("transfer") and not c.get("session"):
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
        self._jobs[c["id"]] = {"cancel": cancel, "root": root}
        c["_busy"] = True  # authoritative even before worker thread records a result
        retries = int(self._prefs.get("retries", 1))
        idle = int(self._prefs.get("idle", 300))

        def worker():
            initial_session = c.get("session")
            started = time.monotonic()
            r = {}
            calls = 0
            trace = []
            attempts = []
            seen_text = False

            def post(e):
                nonlocal calls, seen_text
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
                    if e["type"] == "session" and e.get("session_id"):
                        c["session"] = e["session_id"]
                        write(store, data)
                    self._events.append({**e, "id": c["id"], "root": str(root)})

            try:
                for n in range(retries + 1):
                    left = args.timeout - (time.monotonic() - started)
                    if left <= 0 or cancel.is_set():
                        break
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
            except Exception as exc:
                msg = {"role": "assistant", "text": "", "error": str(exc)}
            with self._lock:
                if r.get("session_id"):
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


def retry_allowed(r, calls, seen_text, n, limit):
    if (
        calls
        or seen_text
        or n >= limit
        or not r.get("returncode")
        or r.get("status") == "cancelled"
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
