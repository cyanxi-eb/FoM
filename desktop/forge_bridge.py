"""Trusted desktop API for the self-development forge (never overlaid)."""
import os, sys, time, threading, subprocess, json, hmac
from pathlib import Path
from desktop import forge_runtime as rt
from fom import selfmod as forge


class ForgeBridgeMixin:
    _token = None
    _forge_nonce = None
    _require_nonce = False
    _seen = 0
    _page_ready = threading.Event()
    _adopt_after_close = None
    _rollback_after_close = None
    _pending_restart = False
    _PRIVILEGED_FORGE_ACTIONS = frozenset((
        "forge_start",
        "forge_verify",
        "forge_cancel",
        "forge_cancel_verify",
        "forge_prepare_adopt",
        "forge_prepare_rollback",
    ))
    _INTERNAL_FORGE_ACTIONS = frozenset((
        "forge_adopt_confirmed",
        "forge_rollback_confirmed",
        "set_forge_nonce",
    ))

    def set_forge_nonce(self, nonce):
        if self._require_nonce or self._forge_nonce is not None:
            raise ValueError("受信任令牌已初始化，禁止覆盖")
        if not isinstance(nonce, str) or len(nonce) < 16:
            raise ValueError("受信任令牌无效")
        self._forge_nonce = nonce
        self._require_nonce = True

    def request(self, action, arg=None):
        """Enforce defense-in-depth nonce checks on privileged forge actions.

        Because pywebview executes editable UI code and forge_ui.js inside the
        same WebView2 document context, this is defense-in-depth rather than an
        OS/browser process sandbox. The native before_close confirmation dialog
        and OS user permissions remain the strong isolation boundaries.
        """
        if action in self._INTERNAL_FORGE_ACTIONS:
            return {"error": "受信任令牌无效，已拒绝执行自修改管理操作"}
        if self._require_nonce or self._forge_nonce:
            if action in self._PRIVILEGED_FORGE_ACTIONS:
                expected = self._forge_nonce
                if not isinstance(expected, str) or not isinstance(arg, dict):
                    return {"error": "受信任令牌无效，已拒绝执行自修改管理操作"}
                provided = arg.get("_nonce")
                if not isinstance(provided, str) or not hmac.compare_digest(provided, expected):
                    return {"error": "受信任令牌无效，已拒绝执行自修改管理操作"}
                cleaned = {k: v for k, v in arg.items() if k != "_nonce"}
                if action != "forge_start" and set(cleaned.keys()) == {"value"}:
                    arg = cleaned["value"]
                elif action == "forge_cancel" and not cleaned:
                    arg = None
                else:
                    arg = cleaned
            elif action == "start":
                if not isinstance(arg, dict) or arg.get("approved") is not True:
                    return {"error": "缺少显式发送授权（approved 必须为 true），已拒绝静默启动"}
        return super().request(action, arg)

    def wait_for_page(self, timeout=25):
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            boot = rt.read_json(rt.state_dir() / 'boot.json', {}) or {}
            if boot.get('ok') is True and boot.get('generation') == rt.active_generation():
                return True
            if self._page_ready.is_set():
                return True
            self._page_ready.wait(.15)
        return False

    def forge_snapshot(self, _=None):
        try:
            st = forge.status()
            state = Path(st['state'])
            cands = []
            for row in forge.list_candidates():
                info = forge.project(row['id'])
                report = info.get('report') or {}
                cands.append({k: info.get(k) for k in ('id', 'title', 'goal', 'status', 'changed', 'files', 'diff', 'workdir', 'adopted_generation')} | {'report': {k: report.get(k) for k in ('ok', 'tests', 'smoke', 'page_handshake', 'changed', 'started_at', 'finished_at')}, 'adopted': bool(forge.read(forge.candidate(row['id']) / 'adopted.json')),
                               'can_adopt': not bool(forge.read(forge.candidate(row['id']) / 'adopted.json')) and row['status'] == 'verified',
                               'can_rollback': False, 'ready': self._adopt_after_close == row['id'], 'rollback_ready': self._rollback_after_close == row['id']})
            for c in cands:
                if c['adopted']:
                    try:
                        forge.rollback_target(c['id'])
                        c['can_rollback'] = True
                        c['rollback_ready'] = self._rollback_after_close == c['id']
                    except ValueError:
                        pass
            active = st['active']; hist = st['history']
            return dict(st, candidates=cands, available=bool(frozenset(('fom', 'desktop')) <= frozenset(p.name for p in forge.base().iterdir())), palette=rt.read_json(state / 'palette.json', {}), limits=list(forge.FILES), forbidden=list(forge.TRUST), active_files=active, adopted_title=(hist[0].get('title') if hist[0].get('source') == 'forge' else ''))
        except Exception as e:
            return {'error': str(e), 'available': False, 'candidates': [], 'active': ['base'], 'edition': rt.EDITION}

    def forge_start(self, x):
        if self._adopt_after_close or self._rollback_after_close:
            raise ValueError('已有待重启的版本操作')
        if getattr(self, '_forge_cancel', None):
            raise ValueError('已有自修改在运行')
        goal = (x or {}).get('goal', '').strip(); title = (x or {}).get('title', '').strip()
        if not goal: raise ValueError('先描述要改进什么')
        if len(goal) > 3000: raise ValueError('目标过长')
        d = forge.start({'goal': goal, 'title': title or ('改进 FoM：' + goal[:40])})
        prompt = self._forge_prompt(d)
        state = forge.state()
        forge.atomic(state / 'job.json', {'candidate': d['id'], 'goal': goal, 'phase': 'thinking', 'started_at': time.time(), 'status': 'running', 'events': 0, 'summary': '', 'trace': []})
        cancel = threading.Event()
        self._forge_cancel = cancel
        def worker():
            from types import SimpleNamespace
            from fom import host, magpie as mp, policy
            trace=[]; live=''; calls=0; started=time.monotonic()
            def post(e):
                nonlocal calls, live
                job = forge.read(state / 'job.json', {}) or {}
                if job.get('candidate') != d['id']: return
                typ=e.get('type')
                if typ in ('tool_start','tool_call'):
                    calls += 1
                    label = e.get('label') or e.get('description') or e.get('name') or e.get('tool') or '工具'
                    trace.append(label)
                    job.update(phase='editing', live='', event=str(label)[:180], events=int(job.get('events', 0)) + 1, trace=trace[-14:])
                elif typ == 'text' and e.get('delta'):
                    live = (live + e['delta'])[-2400:]; job.update(phase='replying', live=live)
                elif typ == 'model_call':
                    job.update(phase='thinking', turn=e.get('turn'))
                elif typ in ('tool_end','tool_result'):
                    job.update(phase='working', event='')
                elif typ == 'session' and e.get('session_id'):
                    job['session'] = e['session_id']
                job['elapsed'] = round(time.monotonic() - started, 1)
                forge.atomic(state / 'job.json', job)
            try:
                cfg = policy.resolve(Path(d['workdir']))
                args = SimpleNamespace(host='freehand', timeout=3600, approve=True)
                policy.check_launch(args, cfg)
                chosen = mp.config().get('model')
                if not chosen: raise ValueError('请先在 Magpie 的 Agent 页面为 FoM 选择模型')
                gateway = chosen.startswith('gs-ds/') or chosen in (self._gateway or {})
                model = chosen
                opts = (self._gateway or {}).get(chosen, {})
                if gateway and chosen.startswith('codex/') and not opts: opts = {'provider': 'openai-responses'}
                r = host.execute(d['workdir'], prompt, 'freehand', model, args.timeout, None, gateway, on_event=post, cancel=cancel, idle_timeout=int(self._prefs.get('idle', 300)), provider=opts.get('provider'))
                job = forge.read(state / 'job.json', {}) or {}
                job.update(status='done' if not cancel.is_set() and r.get('returncode') == 0 else ('cancelled' if cancel.is_set() else 'error'), phase='done', summary=(r.get('text') or '')[-4000:], returncode=r.get('returncode'), finished_at=time.time())
                forge.atomic(state / 'job.json', job)
            except Exception as exc:
                job = forge.read(state / 'job.json', {}) or {}
                job.update(status='error', phase='done', error=str(exc)[:500], finished_at=time.time(), summary=(str(exc) if not job.get('summary') else job.get('summary')))
                forge.atomic(state / 'job.json', job)
            finally:
                self._forge_cancel = None
        threading.Thread(target=worker, daemon=True).start()
        return {'candidate': d['id'], 'running': True}

    def _forge_prompt(self, d):
        root = str(forge.root())
        if forge.executable():
            fom_cmd = f'"{forge.executable()}"'
        else:
            fom_cmd = f'python "{Path(root) / "fom_cli.py"}"'
        return f'''你正在使用 FoM 的自修改工坊，实际修改 FoM 自己的源码。你的工作目录是一份隔离的候选副本，里面只包含允许修改的文件。\n改进目标：{d['goal']}\n\n规则（必须遵守）：直接在候选副本目录中读取和编辑文件，不要修改副本外的任何程序、安装的 exe、用户数据或其它工作区。可以改的文件只有：{"、".join(forge.FILES)}。信任与策略文件不在副本里，也不要尝试从别处修改它们。不要自行采用、回滚或重启，采用只由用户在桌面界面确认。\n\n完成后，运行下面的验证命令（会在全新副本中运行完整单元测试和真实桌面冒烟）：\n{fom_cmd} selfmod verify {d['id']} --wait\n然后用同样的命令查看结果：{fom_cmd} selfmod show {d['id']}\n如果失败，读取报告定位并修正（未封存前可继续编辑；如果已经封存请新建候选或在副本允许时修改），不要修改测试或伪造结果。成功标准是测试与真实页面冒烟都通过。最后用简洁中文报告你改了什么、为什么、验证结果和任何注意事项。'''

    def forge_cancel(self, _):
        cancel = getattr(self, '_forge_cancel', None)
        if cancel:
            cancel.set()
        job = forge.read(forge.state() / 'job.json', {}) or {}
        if job.get('status') == 'running':
            job.update(status='cancelled', phase='done'); forge.atomic(forge.state() / 'job.json', job)
        return True

    def forge_verify(self, cid):
        d = forge.candidate(cid); m = forge.read(d / 'meta.json', {}) or {}
        if not m: raise ValueError('候选不存在')
        if m.get('status') == 'verifying':
            worker = forge.read(forge.state() / 'workers' / (cid + '.json'), {}) or {}
            pid = worker.get('pid') if isinstance(worker, dict) else None
            if pid and forge._pid_alive(pid):
                raise ValueError('该候选正在验证中，请等待或先取消')
        if m.get('sealed') is not True: forge.seal(cid)
        if not m.get('changed'):
            p = forge.project(cid)
            if not p.get('changed'): raise ValueError('候选还没有修改')
        return forge.verify_in_background(cid)

    def forge_cancel_verify(self, cid):
        forge.cancel_worker(cid); return True

    def forge_prepare_adopt(self, cid):
        if self._adopt_after_close or self._rollback_after_close: raise ValueError('已有待重启操作')
        if getattr(self, '_forge_cancel', None): raise ValueError('当前自改仍在进行，先停止或等待完成')
        forge.validate_adopt(forge.candidate(cid))
        p = forge.project(cid)
        if not p.get('report', {}).get('ok'): raise ValueError('尚未通过验证')
        self._adopt_after_close = cid
        self._rollback_after_close = None
        return True

    def forge_prepare_rollback(self, cid):
        if self._adopt_after_close or self._rollback_after_close: raise ValueError('已有待重启操作')
        forge.rollback_target(cid)
        self._rollback_after_close = cid; self._adopt_after_close = None
        return True

    def _relaunch(self):
        if forge.executable():
            # Frozen: prefer the trusted launcher (clean env, boot-gui).
            launcher = Path(forge.executable()).parent / "FoM Desktop.exe"
            if launcher.is_file():
                return str(launcher), []
            return str(forge.executable()), ["--boot-gui"]
        root = Path(forge.root())
        return sys.executable, [str(root / "fom_cli.py"), "--boot-gui"]

    def forge_adopt_confirmed(self, x):
        """Only called by trusted app.before_close after the user confirms."""
        if self._adopt_after_close != x.get("id"):
            raise ValueError("未获批准的候选")
        res = forge.adopt(forge.candidate(self._adopt_after_close))
        exe, args = self._relaunch()
        return {"generation": res["generation"], "relaunch": exe, "args": args}

    def forge_rollback_confirmed(self, x):
        """Only called after the user confirms rollback on close."""
        if self._rollback_after_close != x.get("id"):
            raise ValueError("未获批准的回滚")
        res = forge.rollback(self._rollback_after_close)
        exe, args = self._relaunch()
        return {"generation": res["generation"], "relaunch": exe, "args": args}

    def before_close(self, window, base):
        import threading
        if getattr(self, "_pending_restart", False):
            return True
        rollback = getattr(self, "_rollback_after_close", None)
        adopt = getattr(self, "_adopt_after_close", None)
        forge_running = bool(getattr(self, "_forge_cancel", None))
        if rollback:
            msg = "回滚需要结束正在运行的任务，停止并退出后用上一版本重启？" if (self._running or forge_running) else "回滚到上一代并重启 FoM？未发送草稿不会保留。"
            if not window.create_confirmation_dialog("FoM 自修改 · 回滚", msg):
                self._rollback_after_close = None
                return False
            if self._running:
                self._cancel_all()
            if getattr(self, "_forge_cancel", None):
                self.forge_cancel(None)
            for _ in range(120):
                if not self._running and not getattr(self, "_forge_cancel", None): break
                threading.Event().wait(.05)
            if self._running: return False
            try:
                res = self.forge_rollback_confirmed({"id": rollback})
                self._pending_restart = True
                subprocess.Popen([res["relaunch"], *res.get("args", [])])
                return True
            except Exception as exc:
                self._rollback_after_close = None
                window.create_confirmation_dialog("FoM 未能回滚", str(exc) + "\n当前版本保留。")
                return False
        if adopt:
            msg = "仍有任务在运行。采用已验证版本需要结束这些任务并重启，未发送草稿不会保留。继续？" if (self._running or forge_running) else "采用已验证候选并重启 FoM？未发送草稿不会保留，可在自修改工坊回滚。"
            if not window.create_confirmation_dialog("FoM 自修改", msg):
                self._adopt_after_close = None
                return False
            if self._running:
                self._cancel_all()
            if getattr(self, "_forge_cancel", None):
                self.forge_cancel(None)
            for _ in range(120):
                if not self._running and not getattr(self, "_forge_cancel", None): break
                threading.Event().wait(.05)
            if self._running: return False
            try:
                res = self.forge_adopt_confirmed({"id": adopt, "pid": os.getpid()})
                self._pending_restart = True
                subprocess.Popen([res["relaunch"], *res.get("args", [])])
                return True
            except Exception as exc:
                self._adopt_after_close = None; self._rollback_after_close = None
                window.create_confirmation_dialog("FoM 未能切换", str(exc) + "\n当前 FoM 保留运行。")
                return False
        if self._running or forge_running:
            msg = "仍有会话或自修改任务在运行，停止全部任务并退出？" if forge_running else "仍有会话在运行，停止全部任务并退出？"
            if not window.create_confirmation_dialog("FoM", msg): return False
            if self._running:
                self._cancel_all()
            if getattr(self, "_forge_cancel", None):
                self.forge_cancel(None)
            for _ in range(100):
                if not self._running and not getattr(self, "_forge_cancel", None): break
                threading.Event().wait(.05)
        return True
