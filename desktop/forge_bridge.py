"""Trusted desktop API for the self-development forge (never overlaid)."""
import os, sys, time, threading, subprocess, json, hmac, uuid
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
    _window = None
    _PRIVILEGED_FORGE_ACTIONS = frozenset((
        "forge_start",
        "forge_verify",
        "forge_cancel",
        "forge_cancel_verify",
        "forge_prepare_adopt",
        "forge_prepare_rollback",
        "forge_switch",
        "forge_rollback_direct",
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
                try:
                    info = forge.project(row['id'])
                except Exception:
                    info = dict(row)
                report = info.get('report') or {}
                adopted = bool(forge.read(forge.candidate(row['id']) / 'adopted.json'))
                cands.append({k: info.get(k) for k in ('id', 'title', 'goal', 'status', 'changed', 'files', 'diff', 'workdir', 'adopted_generation')} | {'report': {k: report.get(k) for k in ('ok', 'tests', 'smoke', 'page_handshake', 'evidence', 'changed', 'started_at', 'finished_at', 'cancelled')}, 'adopted': adopted,
                               'can_adopt': not adopted and row['status'] == 'verified',
                               'can_rollback': False, 'ready': self._adopt_after_close == row['id'], 'rollback_ready': self._rollback_after_close == row['id']})
            for c in cands:
                if c['adopted']:
                    try:
                        forge.rollback_target(c['id'])
                        c['can_rollback'] = True
                        c['rollback_ready'] = self._rollback_after_close == c['id']
                    except ValueError:
                        pass
            points = []
            for pt in st.get('points') or []:
                can_rb = False
                try:
                    can_rb = forge.rollback_target(pt.get('id')) == pt.get('generation')
                except ValueError:
                    pass
                points.append({**pt, 'can_rollback': can_rb, 'is_current': pt.get('generation') == st.get('current')})
            active = st['active']; hist = st['history']; job = forge.read(state / 'job.json', {}) or {}
            # Include the saved candidate metadata for the latest job so the in-chat
            # progress window can show live evidence even after a page reload.
            latest_candidate = None
            if job.get('candidate'):
                try:
                    latest_candidate = forge.project(job['candidate'])
                except Exception:
                    latest_candidate = None
            if latest_candidate and job.get('candidate'):
                report = latest_candidate.get('report') or {}
                latest_candidate = {k: latest_candidate.get(k) for k in ('id', 'title', 'goal', 'status', 'changed', 'files', 'diff', 'adopted_generation')} | {'report': {k: report.get(k) for k in ('ok', 'tests', 'smoke', 'page_handshake', 'evidence', 'changed', 'started_at', 'finished_at', 'cancelled')}, 'adoptable': bool(report.get('ok') and job.get('status') == 'verified' and not latest_candidate.get('adopted_generation') and latest_candidate.get('status') != 'rolled_back')}
            return dict(st, candidates=cands, points=points, job=job, latest=latest_candidate, forge_running=bool(getattr(self, '_forge_cancel', None)), storage={'versions_kept': 1 if (st.get('points') or []) else 0, 'records': len(st.get('points') or []), 'max_records': rt.MAX_RECORDS}, available=bool(frozenset(('fom', 'desktop')) <= frozenset(p.name for p in forge.base().iterdir())), palette=rt.read_json(state / 'palette.json', {}), limits=list(forge.FILES), forbidden=list(forge.TRUST), active_files=active, adopted_title=(hist[0].get('title') if hist[0].get('source') == 'forge' else ''))
        except Exception as e:
            return {'error': str(e), 'available': False, 'candidates': [], 'active': ['base'], 'edition': rt.EDITION}

    def forge_evidence(self, x):
        """Read one saved evidence image as a data URL for display in the chat UI."""
        from desktop import forge_evidence as fe
        if not isinstance(x, dict):
            raise ValueError("证据参数无效")
        return fe.read_asset(forge.state(), x.get("candidate"), x.get("name"))

    def _forge_route(self, x):
        from fom import magpie as mp
        route = str((x or {}).get('model') or '').strip()
        resolved = (x or {}).get('resolved')
        gateway_map = self._gateway or {}
        if not route:
            chosen = mp.config().get('model')
            if not chosen:
                raise ValueError('请先在 Magpie 的 Agent 页面为 FoM 选择模型')
            opts = gateway_map.get(chosen, {})
            if chosen.startswith('codex/') and not opts:
                opts = {'provider': 'openai-responses'}
            return {'route': '', 'backend': 'freehand', 'model': chosen, 'chosen': chosen,
                    'gateway': chosen.startswith('gs-ds/') or chosen in gateway_map, 'opts': opts}
        if route == 'native' or route.startswith('native:'):
            chosen = route[7:] if route.startswith('native:') else ((resolved or mp.config().get('model')))
            if not chosen:
                raise ValueError('请先在 Magpie 的 Agent 页面为 FoM 选择模型')
            opts = gateway_map.get(chosen, {})
            if chosen.startswith('codex/') and not opts:
                opts = {'provider': 'openai-responses'}
            return {'route': route, 'backend': 'freehand', 'model': chosen, 'chosen': chosen,
                    'gateway': route == 'native' or chosen.startswith('gs-ds/') or chosen in gateway_map, 'opts': opts}
        if route == 'magpie' or route.startswith('magpie:'):
            chosen = route[7:] if route.startswith('magpie:') else (resolved or mp.config().get('model'))
            if not chosen:
                raise ValueError('请在 Magpie 的 Agent 页面为 FoM Desktop 选择模型')
            opts = gateway_map.get(chosen, {})
            if chosen.startswith('codex/') and not opts:
                opts = {'provider': 'openai-responses'}
            return {'route': route, 'backend': 'freehand', 'model': chosen, 'chosen': chosen, 'gateway': True, 'opts': opts}
        if route.startswith('gs-ds/'):
            opts = gateway_map.get(route, {})
            if route.startswith('codex/') and not opts:
                opts = {'provider': 'openai-responses'}
            return {'route': route, 'backend': 'freehand', 'model': route, 'chosen': route, 'gateway': True, 'opts': opts}
        if route == 'dsh':
            return {'route': route, 'backend': 'dsh', 'model': None, 'chosen': None, 'gateway': False, 'opts': {}}
        if route == 'freehand':
            return {'route': route, 'backend': 'freehand', 'model': None, 'chosen': None, 'gateway': False, 'opts': {}}
        opts = gateway_map.get(route, {})
        if route.startswith('codex/') and not opts:
            opts = {'provider': 'openai-responses'}
        return {'route': route, 'backend': 'freehand', 'model': route, 'chosen': route,
                'gateway': route.startswith('gs-ds/') or route in gateway_map, 'opts': opts}

    def _chat_blob(self, root):
        root_p = Path(root).resolve()
        if root_p == Path(self._root).resolve():
            return root_p, self._store, self._data
        return self._project(root_p)

    def _finalize_chat(self, chat_root, chat_id, cid, title, goal, job, summary_text=None):
        def upd(c):
            msg = None
            for m in reversed(c.get('messages') or []):
                if m.get('kind') == 'selfmod' and (m.get('selfmod') or {}).get('candidate') == cid:
                    msg = m
                    break
            if msg is None:
                msg = {'role': 'assistant', 'kind': 'selfmod', 'text': ''}
                c.setdefault('messages', []).append(msg)
            meta = forge.read(forge.candidate(cid) / 'meta.json', {}) or {}
            rep = forge.read(forge.candidate(cid) / 'report.json', {}) or {}
            try:
                proj = forge.project(cid)
            except Exception:
                proj = {}
            status_now = job.get('status')
            sm = {
                'candidate': cid, 'status': status_now, 'phase': job.get('phase', 'done'),
                'title': title, 'goal': goal,
                'changed': proj.get('changed') if proj.get('changed') is not None else (meta.get('changed') or []),
                'diff': proj.get('diff') if proj.get('diff') is not None else (meta.get('diff') or ''),
                'report': {k: rep.get(k) for k in ('ok', 'tests', 'smoke', 'page_handshake', 'evidence', 'changed', 'started_at', 'finished_at', 'cancelled')},
                'adoptable': bool(status_now == 'verified' and rep.get('ok')),
                'adopted': bool(meta.get('adopted_generation')),
                'generation': meta.get('adopted_generation'),
                'rolled_back': meta.get('status') == 'rolled_back',
                'error': job.get('error') or '',
            }
            msg['selfmod'] = sm
            msg['text'] = summary_text if summary_text is not None else (job.get('summary') or '')
            if job.get('error'):
                msg['error'] = str(job.get('error'))[:600]
            c.pop('_busy', None)
        with self._lock:
            try:
                root_p, store, data = self._chat_blob(chat_root)
                c = next((x for x in data['chats'] if x['id'] == chat_id), None)
                if c:
                    upd(c)
                    forge.atomic(store, data)
            except Exception:
                pass

    def forge_start(self, x):
        if self._adopt_after_close or self._rollback_after_close:
            raise ValueError('已有待重启的版本操作')
        if getattr(self, '_forge_cancel', None):
            raise ValueError('已有自修改在运行')
        x = x or {}
        goal = (x.get('goal') or '').strip()
        title = (x.get('title') or '').strip()
        if not goal:
            raise ValueError('先描述要改进什么')
        if len(goal) > 3000:
            raise ValueError('目标过长')
        in_chat = bool(x.get('in_chat') or x.get('chat_id'))
        route_text = str(x.get('model') or ('native' if in_chat else ''))
        items = x.get('files') if isinstance(x.get('files'), list) else []
        if len(items) > 12:
            raise ValueError('每次最多 12 个附件')
        from desktop import attachments
        if in_chat and x.get('approved') is not True:
            raise ValueError('缺少显式发送授权（approved 必须为 true）')
        if in_chat and x.get('root', str(self._root)) != str(self._root):
            raise ValueError('工作区已切换')
        notes, images = attachments.prepare(self._root, items) if items else ('', [])
        chat_id = x.get('chat_id') or x.get('id') if in_chat else None
        chat_obj = None
        chat_root = str(self._root)
        if in_chat:
            if chat_id:
                chat_obj = next((v for v in self._data['chats'] if v['id'] == chat_id), None)
                if chat_obj is None:
                    raise ValueError('找不到当前对话')
                if chat_id in self._jobs or chat_obj.get('_busy'):
                    raise ValueError('当前对话正在运行')
                if chat_obj.get('model') != route_text:
                    raise ValueError('切换模型请新建对话')
                chats = self._data['chats']
                chats.remove(chat_obj)
                chats.insert(0, chat_obj)
            else:
                chat_obj = {'id': uuid.uuid4().hex, 'title': goal.strip().splitlines()[0][:42], 'messages': [], 'model': route_text}
                self._data['chats'].insert(0, chat_obj)
            chat_id = chat_obj['id']
            chat_obj['time'] = time.time()
            chat_obj['messages'].append({'role': 'user', 'text': goal, 'files': items})
        d = forge.start({'goal': goal, 'title': title or ('改进 FoM：' + goal[:40])})
        prompt = self._forge_prompt(d, in_chat=in_chat) + (notes or '')
        state = forge.state()
        if in_chat:
            chat_obj['messages'].append({'role': 'assistant', 'kind': 'selfmod', 'text': '', 'selfmod': {
                'candidate': d['id'], 'status': 'running', 'phase': 'thinking', 'title': title or goal[:40],
                'goal': goal, 'changed': [], 'diff': '', 'report': {}, 'adoptable': False, 'adopted': False,
            }})
            chat_obj['_busy'] = True
            forge.atomic(self._store, self._data)
        forge.atomic(state / 'job.json', {
            'candidate': d['id'], 'goal': goal, 'title': title or ('改进 FoM：' + goal[:40]),
            'phase': 'thinking', 'started_at': time.time(), 'status': 'running', 'events': 0,
            'summary': '', 'trace': [], 'in_chat': in_chat, 'chat_id': chat_id, 'chat_root': chat_root,
            'model': route_text, 'files': items,
        })
        cancel = threading.Event()
        self._forge_cancel = cancel
        model_hint = x.get('model')
        resolved_hint = x.get('resolved')
        idle_timeout = int(self._prefs.get('idle', 300))

        def worker():
            from types import SimpleNamespace
            from fom import host, policy
            trace = []; live = ''; calls = 0; started = time.monotonic()
            def write_job(**updates):
                job = forge.read(state / 'job.json', {}) or {}
                if job.get('candidate') != d['id']:
                    return
                job.update(updates)
                if 'finished_at' not in updates and updates.get('status') in ('done', 'error', 'cancelled', 'verified', 'rejected') and not job.get('finished_at'):
                    job['finished_at'] = time.time()
                forge.atomic(state / 'job.json', job)
            def post(e):
                nonlocal calls, live
                job = forge.read(state / 'job.json', {}) or {}
                if job.get('candidate') != d['id']:
                    return
                typ = e.get('type')
                if typ in ('tool_start', 'tool_call'):
                    calls += 1
                    label = e.get('label') or e.get('description') or e.get('name') or e.get('tool') or '工具'
                    trace.append(label)
                    job.update(phase='editing', live='', event=str(label)[:180], events=int(job.get('events', 0)) + 1, trace=trace[-14:])
                elif typ == 'text' and e.get('delta'):
                    live = (live + e['delta'])[-2400:]
                    job.update(phase='replying', live=live)
                elif typ == 'model_call':
                    job.update(phase='thinking', turn=e.get('turn'))
                elif typ in ('tool_end', 'tool_result'):
                    job.update(phase='working', event='')
                elif typ == 'session' and e.get('session_id'):
                    job['session'] = e['session_id']
                job['elapsed'] = round(time.monotonic() - started, 1)
                forge.atomic(state / 'job.json', job)
            try:
                route = self._forge_route({'model': model_hint, 'resolved': resolved_hint})
                backend, model, gateway, opts = route['backend'], route['model'], route['gateway'], route['opts']
                if images and (backend != 'freehand' or opts.get('image') is False):
                    raise ValueError('自修改传图片需要支持视觉的 Freehand / Magpie 模型')
                cfg = policy.resolve(Path(d['workdir']))
                args = SimpleNamespace(host=backend, timeout=3600, approve=True)
                policy.check_launch(args, cfg)
                if in_chat and chat_obj is not None and route.get('chosen') and not chat_obj.get('resolved'):
                    chat_obj['resolved'] = route['chosen']
                r = host.execute(
                    d['workdir'], prompt, backend, model, args.timeout, None, gateway,
                    on_event=post, cancel=cancel, images=images or None,
                    idle_timeout=idle_timeout, provider=opts.get('provider'),
                )
                status = 'done' if not cancel.is_set() and r.get('returncode') == 0 else ('cancelled' if cancel.is_set() else 'error')
                err = '' if status == 'done' else str(r.get('error') or r.get('status') or '模型修改失败')[:500]
                write_job(status=status, phase='verifying' if (in_chat and status == 'done') else 'done',
                          summary=(r.get('text') or '')[-4000:], returncode=r.get('returncode'),
                          error=err, finished_at=time.time() if not (in_chat and status == 'done') else None)
                if in_chat and status == 'done' and not cancel.is_set():
                    write_job(status='running', phase='verifying', live='正在运行完整单元测试…', finished_at=None)
                    def progress(msg):
                        write_job(status='running', phase='verifying', live=str(msg)[:200])
                    try:
                        report = forge.verify(d['id'], progress=progress)
                        if report.get('cancelled') or cancel.is_set() or forge.cancelled(d['id']):
                            write_job(status='cancelled', phase='done', live='', error='已停止自修改', finished_at=time.time())
                        elif report.get('ok'):
                            write_job(status='verified', phase='done', live='', error='', report_ok=True, finished_at=time.time())
                        else:
                            ev_err = (report.get('evidence') or {}).get('error') or ''
                            test_out = (report.get('tests') or {}).get('output') or ''
                            reason = ev_err or (test_out[-240:] if not (report.get('tests') or {}).get('ok') else '验证未通过，请查看报告')
                            write_job(status='rejected', phase='done', live='', error='验证未通过：' + str(reason)[:400], report_ok=False, finished_at=time.time())
                    except Exception as exc:
                        write_job(status='error', phase='done', live='', error=str(exc)[:500], finished_at=time.time())
            except Exception as exc:
                write_job(status='error', phase='done', error=str(exc)[:500], finished_at=time.time())
                job = forge.read(state / 'job.json', {}) or {}
                if not job.get('summary'):
                    job['summary'] = str(exc)[:1000]
                    forge.atomic(state / 'job.json', job)
            finally:
                if in_chat:
                    job = forge.read(state / 'job.json', {}) or {}
                    self._finalize_chat(chat_root, chat_id, d['id'], title or ('改进 FoM：' + goal[:40]), goal, job)
                self._forge_cancel = None
        threading.Thread(target=worker, daemon=True).start()
        out = {'candidate': d['id'], 'running': True}
        if in_chat:
            out['chat_id'] = chat_id
        return out

    def _forge_prompt(self, d, in_chat=False):
        root = str(forge.root())
        if forge.executable():
            fom_cmd = f'"{forge.executable()}"'
        else:
            fom_cmd = f'python "{Path(root) / "fom_cli.py"}"'
        if in_chat:
            return f'''你正在使用 FoM 的自修改模式，实际修改 FoM 自己的源码。你的工作目录是一份隔离的候选副本，里面只包含允许修改的文件。\n改进目标：{d['goal']}\n\n规则（必须遵守）：直接在候选副本目录中读取和编辑文件，不要修改副本外的任何程序、安装的 exe、用户数据或其它工作区。可以改的文件只有：{"、".join(forge.FILES)}。信任与策略文件不在副本里，也不要尝试从别处修改它们。不要自行采用、回滚、重启，也不要自行运行 selfmod verify；你结束本轮后，FoM 会自动封存、运行完整单元测试，并真实启动候选应用操作取证。\n如果用户附了图片，请结合图片理解目标。完成后用简洁中文报告你改了什么、为什么和注意事项。'''
        return f'''你正在使用 FoM 的自修改工坊，实际修改 FoM 自己的源码。你的工作目录是一份隔离的候选副本，里面只包含允许修改的文件。\n改进目标：{d['goal']}\n\n规则（必须遵守）：直接在候选副本目录中读取和编辑文件，不要修改副本外的任何程序、安装的 exe、用户数据或其它工作区。可以改的文件只有：{"、".join(forge.FILES)}。信任与策略文件不在副本里，也不要尝试从别处修改它们。不要自行采用、回滚或重启，采用只由用户在桌面界面确认。\n\n完成后，运行下面的验证命令（会在全新副本中运行完整单元测试、真实启动应用操作取证）：\n{fom_cmd} selfmod verify {d['id']} --wait\n然后用同样的命令查看结果：{fom_cmd} selfmod show {d['id']}\n如果失败，读取报告定位并修正（未封存前可继续编辑；如果已经封存请新建候选或在副本允许时修改），不要修改测试或伪造结果。成功标准是测试、真实桌面冒烟和操作取证都通过。最后用简洁中文报告你改了什么、为什么、验证结果和任何注意事项。'''

    def forge_cancel(self, _):
        cancel = getattr(self, '_forge_cancel', None)
        if cancel:
            cancel.set()
        state = forge.state()
        job = forge.read(state / 'job.json', {}) or {}
        cid = job.get('candidate')
        if cid:
            try:
                forge.cancel_worker(cid)
            except Exception:
                pass
        if job.get('status') in ('running', 'verifying'):
            job.update(status='cancelled', phase='done', error='已停止自修改')
            forge.atomic(state / 'job.json', job)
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

    def _forge_window(self):
        w = getattr(self, "_window", None)
        if w is not None:
            return w
        try:
            import webview
            ws = getattr(webview, "windows", None)
            return ws[0] if ws else None
        except Exception:
            return None

    def _update_selfmod_messages(self, cid, updater, *, generation=None):
        with self._lock:
            roots = {Path(self._root).resolve(), *[Path(r).resolve() for r in list(self._projects.keys())]}
            for r in roots:
                try:
                    _, store, data = self._chat_blob(r)
                except Exception:
                    continue
                changed = False
                for c in data.get("chats", []):
                    for m in c.get("messages", []):
                        if not isinstance(m, dict) or m.get("kind") != "selfmod":
                            continue
                        sm = m.get("selfmod")
                        if not isinstance(sm, dict):
                            continue
                        hit = sm.get("candidate") == cid or (generation is not None and sm.get("generation") == generation)
                        if hit and updater(m, sm, c):
                            changed = True
                if changed:
                    try:
                        forge.atomic(store, data)
                    except Exception:
                        pass

    def _stop_before_restart(self, window):
        if self._running:
            self._cancel_all()
            for _ in range(120):
                if not self._running:
                    break
                threading.Event().wait(.05)
            if self._running:
                raise ValueError("仍有会话未停止，未切换版本")
        if getattr(self, "_forge_cancel", None):
            self.forge_cancel(None)
            for _ in range(120):
                if not getattr(self, "_forge_cancel", None):
                    break
                threading.Event().wait(.05)
            if getattr(self, "_forge_cancel", None):
                raise ValueError("自修改任务仍在停止中，请稍后重试")

    def _restart_into(self, window, exe, args):
        self._pending_restart = True
        subprocess.Popen([exe, *args])
        destroy = getattr(window, "destroy", None)
        if callable(destroy):
            def closer():
                time.sleep(0.9)
                try:
                    destroy()
                except Exception:
                    pass
            threading.Thread(target=closer, daemon=True).start()

    def forge_switch(self, x):
        """User-confirmed direct switch to a verified candidate (one option, then restart).

        The native confirmation dialog is the trust boundary: editable UI code may
        request this action, but adoption only happens after the user confirms it.
        """
        cid = x.get("id") if isinstance(x, dict) else x
        if not isinstance(cid, str) or not cid:
            raise ValueError("缺少候选 ID")
        if self._adopt_after_close or self._rollback_after_close:
            raise ValueError("已有待重启的版本操作")
        if getattr(self, "_forge_cancel", None):
            raise ValueError("自修改仍在运行，等待完成或停止后再切换")
        job = forge.read(forge.state() / "job.json", {}) or {}
        if job.get("candidate") == cid and job.get("status") in ("running", "verifying"):
            raise ValueError("候选仍在验证中")
        forge.validate_adopt(forge.candidate(cid))
        win = self._forge_window()
        if win is None or not hasattr(win, "create_confirmation_dialog"):
            raise ValueError("当前窗口不支持确认框，无法切换版本")
        msg = "已验证的新版本已就绪。选择确定后立即切换到新版本并重启 FoM？\n\n旧版本只保留修改点位记录（最多 3 版），可在自修改记录中回退。"
        if self._running:
            msg = "有会话正在运行。选择确定后会先停止这些任务，然后立即切换到新版本并重启 FoM？\n\n旧版本只保留修改点位记录（最多 3 版），可在自修改记录中回退。"
        if not win.create_confirmation_dialog("FoM 自修改 · 切换到新版本", msg):
            return {"switched": False, "cancelled": True}
        self._stop_before_restart(win)
        res = forge.adopt(forge.candidate(cid))
        self._update_selfmod_messages(cid, lambda m, sm, c: (sm.update(adopted=True, generation=res["generation"], status="adopted", adoptable=False, error="", rolled_back=False) or True))
        exe, args = self._relaunch()
        self._restart_into(win, exe, args)
        return {"switched": True, "generation": res["generation"], "restarting": True, "relaunch": exe}

    def forge_rollback_direct(self, x):
        ref = x.get("id") if isinstance(x, dict) else x
        if not isinstance(ref, str) or not ref:
            raise ValueError("缺少版本或回退记录 ID")
        if self._adopt_after_close or self._rollback_after_close:
            raise ValueError("已有待重启的版本操作")
        if getattr(self, "_forge_cancel", None):
            raise ValueError("自修改仍在运行，等待完成或停止后再回退")
        gid = forge.rollback_target(ref)
        win = self._forge_window()
        if win is None or not hasattr(win, "create_confirmation_dialog"):
            raise ValueError("当前窗口不支持确认框，无法回退版本")
        msg = "回退到上一版本并重启 FoM？当前版本会从保留记录中移除，仅保留最近 3 版修改点位。"
        if self._running:
            msg = "有会话正在运行。选择确定后会先停止这些任务，然后回退到上一版本并重启 FoM？"
        if not win.create_confirmation_dialog("FoM 自修改 · 回退版本", msg):
            return {"rolled_back": False, "cancelled": True}
        self._stop_before_restart(win)
        res = forge.rollback(ref)
        self._update_selfmod_messages(None, lambda m, sm, c: (sm.update(adopted=False, rolled_back=True, status="rolled_back", generation=sm.get("generation") or gid, adoptable=False) or True), generation=gid)
        exe, args = self._relaunch()
        self._restart_into(win, exe, args)
        return {"rolled_back": True, "generation": res["generation"], "previous": res["previous"], "restarting": True, "relaunch": exe}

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
