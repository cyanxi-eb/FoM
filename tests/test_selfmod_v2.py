import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop import app
from desktop import forge_runtime as rt
from desktop import forge_evidence as fe
from desktop import attachments
from fom import selfmod as s


class FakeWindow:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.destroyed = threading.Event()

    def create_confirmation_dialog(self, title, message):
        self.calls.append((title, message))
        return self.answers.pop(0) if self.answers else False

    def destroy(self):
        self.destroyed.set()


class SelfmodV2Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "home"
        self.work = self.tmp / "work"
        self.state = self.tmp / "state"
        self.base = self.tmp / "base"
        self.work.mkdir(parents=True)
        shutil.copytree("desktop", self.base / "desktop")
        shutil.copytree("fom", self.base / "fom")
        shutil.copytree("tests", self.base / "tests")
        (self.base / "scripts").mkdir()
        for name in ("fom_cli.py", "README.md"):
            shutil.copyfile(name, self.base / name)
        self.env = patch.dict(os.environ, {
            "FOM_DESKTOP_HOME": str(self.home),
            "FOM_DESKTOP_ROOT": str(self.work),
            "FOM_FORGE_STATE_DIR": str(self.state),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        p = patch("fom.selfmod.base", return_value=self.base)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(rt, "base_root", return_value=self.base)
        p.start(); self.addCleanup(p.stop)
        self.sig = rt.base_signature()

    def verified_candidate(self, marker):
        cid = s.start({"goal": marker, "title": marker})["id"]
        d = s.candidate(cid)
        s.write_file(cid, "desktop/ui/app.js", marker)
        self.complete_verified(cid)
        return cid, d

    def complete_verified(self, cid):
        d = s.candidate(cid)
        meta = s.read(d / "meta.json", {}) or {}
        if meta.get("sealed") is not True:
            s.seal(cid)
        m = s.read(d / "manifest.json")
        h = m["file_hashes"]
        mh = rt.sha(json.dumps({"files": h, "base": m["base_signature"], "edition": m["edition"]}, ensure_ascii=True, sort_keys=True).encode())
        changed = [r for r, hh in h.items() if hh != rt.sha(s.base_file(r).read_bytes())]
        # compare against effective current for meta.changed
        changed_now = [r for r, hh in h.items() if hh != s.digest(s.effective_file(r).read_bytes())]
        report = {
            "candidate_id": cid,
            "base_signature": self.sig,
            "manifest_hash": mh,
            "files": h,
            "changed": changed_now or changed,
            "ok": True,
            "tests": {"ok": True, "output": "Ran tests OK"},
            "smoke": {"ok": True, "output": "smoke ok"},
            "page_handshake": {"ok": True, "detail": "ok"},
            "evidence": {"ok": True, "screenshots": ["01-home.png"], "steps": [{"name": "页面加载并完成桥接", "ok": True}], "elapsed_s": 1.2},
        }
        rt.write_json_atomic(d / "manifest.json", {**m, "manifest_hash": mh})
        meta = s.read(d / "meta.json") or {}
        meta.update(changed=report["changed"], manifest_hash=mh, status="verified")
        rt.write_json_atomic(d / "meta.json", meta)
        rt.write_json_atomic(d / "report.json", report)
        return report


class StorageV2Tests(SelfmodV2Base):
    def test_single_version_and_at_most_three_rollback_records(self):
        markers = ["v1-marker", "v2-marker", "v3-marker", "v4-marker"]
        gens, cids, dirs = [], [], []
        for marker in markers:
            cid, d = self.verified_candidate(marker)
            cids.append(cid); dirs.append(d)
            res = s.adopt(d)
            gens.append(res["generation"])
            self.assertEqual(res["records"], min(len(gens), 3))
            # Only one materialised version + at most three point records.
            self.assertTrue((self.state / "current" / "files" / "desktop/ui/app.js").is_file())
            self.assertFalse((self.state / "generations").exists())
            self.assertLessEqual(len(list((self.state / "records").glob("*.json"))), 3)
            self.assertEqual(s.effective_file("desktop/ui/app.js").read_text(encoding="utf8"), marker)
            self.assertFalse((d / "workspace").exists(), "candidate full copy must be removed after adopt")
            hist = rt._read_active(self.state)["history"]
            self.assertEqual(hist[0], "base")
            self.assertEqual(hist[1:], gens[-3:])
        # Oldest record was pruned along with its candidate metadata.
        self.assertFalse((self.state / "candidates" / cids[0]).exists())
        self.assertEqual(len(list((self.state / "records").glob("*.json"))), 3)
        # Roll back three versions: v4 -> v3 -> v2 -> base.
        self.assertEqual(s.rollback(cids[3])["generation"], gens[2])
        self.assertEqual(s.effective_file("desktop/ui/app.js").read_text(encoding="utf8"), markers[2])
        self.assertEqual(s.rollback(cids[2])["generation"], gens[1])
        self.assertEqual(s.effective_file("desktop/ui/app.js").read_text(encoding="utf8"), markers[1])
        self.assertEqual(s.rollback(cids[1])["generation"], "base")
        self.assertEqual(s.effective_file("desktop/ui/app.js").read_bytes(), s.base_file("desktop/ui/app.js").read_bytes())
        self.assertFalse((self.state / "current").exists())
        self.assertEqual(list((self.state / "records").glob("*.json")), [])
        with self.assertRaises(ValueError):
            s.rollback(cids[0])

    def test_record_uses_change_points_and_rejects_tamper(self):
        cid1, d1 = self.verified_candidate("tamper-v1")
        s.adopt(d1)
        cid2, d2 = self.verified_candidate("tamper-v2")
        s.adopt(d2)
        recs = sorted((self.state / "records").glob("*.json"), key=lambda p: p.stat().st_mtime)
        rec_path = recs[0]
        rec = rt.read_json(rec_path)
        self.assertIn("desktop/ui/app.js", rec["files"])
        self.assertNotIn("tamper-v1" + "x" * 10, json.dumps(rec))  # no fake full copy marker
        self.assertLess(len(json.dumps(rec["files"])), 20000)
        rec["files"]["desktop/ui/app.js"]["after_sha"] = "0" * 64
        rt.write_json_atomic(rec_path, rec)
        with self.assertRaises(ValueError):
            s.rollback(cid2)
        # Failed rollback must leave the active version intact.
        self.assertEqual(s.effective_file("desktop/ui/app.js").read_text(encoding="utf8"), "tamper-v2")
        self.assertEqual(rt._read_active(self.state)["history"][-1], s.read(s.candidate(cid2) / "adopted.json")["generation"])

    def test_adopt_requires_evidence(self):
        cid, d = self.verified_candidate("no-evidence")
        rep = self.complete_verified(cid)
        rep.pop("evidence")
        rt.write_json_atomic(d / "report.json", rep)
        with self.assertRaisesRegex(ValueError, "evidence"):
            s.adopt(d)

    def test_change_point_roundtrip_crlf_and_insert_delete(self):
        for before, after in [
            (b"a\r\nb\r\nc\r\n", b"a\r\nB\r\nc\r\n"),
            (b"a\nb\nc\n", b"a\nc\nd\n"),
            (b"", b"new\nlines\n"),
            (b"remove\nall\n", b""),
        ]:
            entry = rt.record_file_entry(before, after)
            self.assertEqual(rt.apply_file_entry(before, entry), after)
            with self.assertRaises(ValueError):
                rt.apply_file_entry(before + b"x", entry)

    def test_crlf_to_lf_content_change_stays_compact(self):
        before = b"line1\r\nline2\r\nline3\r\n"
        after = b"line1\nLINE-TWO\nline3\n"
        entry = rt.record_file_entry(before, after)
        self.assertEqual(rt.apply_file_entry(before, entry), after)
        self.assertEqual(len(entry["ops"]), 1)
        self.assertEqual(entry["ops"][0]["tag"], "replace")


class ChatSelfmodTests(SelfmodV2Base):
    def test_chat_selfmod_with_image_auto_verifies_and_switches_directly(self):
        api = app._api(self.home)
        self.addCleanup(api.close)
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
        item = attachments.stage(api._root, "参考图.png", png)
        calls = []

        def fake_execute(root, prompt, host, model, timeout, resume, gateway, **kw):
            calls.append({"root": root, "prompt": prompt, "host": host, "model": model, "gateway": gateway, "images": kw.get("images")})
            p = Path(root) / "desktop/ui/app.js"
            p.write_text((p.read_text(encoding="utf8") or "") + "\n// in-chat-selfmod-marker\n", encoding="utf8")
            return {"returncode": 0, "text": "已按图片完成修改", "run_id": "r1"}

        def fake_verify(cid, progress=None):
            if progress:
                progress("运行完整单元测试")
                progress("启动候选应用并操作取证")
            return self.complete_verified(cid)

        with (
            patch("fom.magpie.config", return_value={"model": "test/model"}),
            patch("fom.host.execute", side_effect=fake_execute),
            patch("fom.selfmod.verify", side_effect=fake_verify),
        ):
            res = api.forge_start({
                "goal": "按图片改进首页文案", "files": [item], "approved": True, "in_chat": True,
                "chat_id": None, "root": str(api._root), "model": "native", "profile": "",
            })
            cid = res["candidate"]; chat_id = res["chat_id"]
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and (getattr(api, "_forge_cancel", None) is not None or (s.read(self.state / "job.json", {}) or {}).get("status") in ("running", "verifying")):
                time.sleep(0.02)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["host"], "freehand")
        self.assertEqual(len(calls[0]["images"]), 1)
        self.assertEqual(calls[0]["images"][0]["mimeType"], "image/png")
        self.assertIn("参考图.png", calls[0]["prompt"])
        self.assertIn("本地副本", calls[0]["prompt"])
        job = s.read(self.state / "job.json")
        self.assertEqual(job["status"], "verified")
        self.assertEqual(job["chat_id"], chat_id)
        chat = next(c for c in api._data["chats"] if c["id"] == chat_id)
        self.assertEqual(chat["messages"][0]["role"], "user")
        self.assertEqual(chat["messages"][0]["files"][0]["id"], item["id"])
        msg = chat["messages"][-1]
        self.assertEqual(msg["kind"], "selfmod")
        self.assertEqual(msg["selfmod"]["status"], "verified")
        self.assertTrue(msg["selfmod"]["adoptable"])
        self.assertEqual(msg["selfmod"]["report"]["evidence"]["screenshots"], ["01-home.png"])
        self.assertNotIn("_busy", chat)
        snap = api.forge_snapshot()
        self.assertEqual(snap["job"]["status"], "verified")
        self.assertTrue(snap["latest"]["adoptable"])
        self.assertEqual(snap["storage"], {"versions_kept": 0, "records": 0, "max_records": 3})

        # Single final option: cancel leaves state untouched, confirm adopts and relaunches directly.
        win_no = FakeWindow([False])
        api._window = win_no
        with patch("desktop.forge_bridge.subprocess.Popen") as pop:
            r = api.forge_switch({"id": cid})
            self.assertFalse(r["switched"])
            self.assertTrue(r["cancelled"])
            pop.assert_not_called()
        self.assertEqual(rt._read_active(self.state)["history"], ["base"])

        win_yes = FakeWindow([True])
        api._window = win_yes
        with patch("desktop.forge_bridge.subprocess.Popen") as pop:
            r = api.forge_switch({"id": cid})
            self.assertTrue(r["switched"])
            self.assertEqual(len(win_yes.calls), 1)
            pop.assert_called_once()
            self.assertTrue(pop.call_args.args[0])
        self.assertEqual(rt._read_active(self.state)["history"], ["base", r["generation"]])
        chat = next(c for c in api._data["chats"] if c["id"] == chat_id)
        self.assertTrue(chat["messages"][-1]["selfmod"]["adopted"])
        self.assertEqual(chat["messages"][-1]["selfmod"]["generation"], r["generation"])
        self.assertTrue(win_yes.destroyed.wait(2))
        self.assertTrue(api._pending_restart)
        self.assertFalse((s.candidate(cid) / "workspace").exists())
        self.assertTrue((self.state / "current" / "files" / "desktop/ui/app.js").is_file())
        self.assertEqual(len(list((self.state / "records").glob("*.json"))), 1)

    def test_chat_selfmod_requires_approval_and_reports_rejection(self):
        api = app._api(self.home)
        self.addCleanup(api.close)
        with self.assertRaisesRegex(ValueError, "approved"):
            api.forge_start({"goal": "x", "approved": False, "in_chat": True, "model": "native"})

        def fake_execute(root, prompt, host, model, timeout, resume, gateway, **kw):
            p = Path(root) / "desktop/ui/app.js"
            p.write_text(p.read_text(encoding="utf8") + "\n// rejected-change\n", encoding="utf8")
            return {"returncode": 0, "text": "done", "run_id": "r2"}

        def fake_verify(cid, progress=None):
            d = s.candidate(cid)
            meta = s.read(d / "meta.json") or {}
            rep = {"candidate_id": cid, "ok": False, "cancelled": True, "tests": {"ok": False, "output": "fail"}, "evidence": {"ok": False, "error": "候选页面未就绪"}}
            rt.write_json_atomic(d / "report.json", rep)
            meta.update(status="cancelled")
            rt.write_json_atomic(d / "meta.json", meta)
            return rep

        with (
            patch("fom.magpie.config", return_value={"model": "test/model"}),
            patch("fom.host.execute", side_effect=fake_execute),
            patch("fom.selfmod.verify", side_effect=fake_verify),
        ):
            res = api.forge_start({"goal": "会失败的改动", "approved": True, "in_chat": True, "model": "native", "root": str(api._root)})
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and getattr(api, "_forge_cancel", None) is not None:
                time.sleep(0.02)
        job = s.read(self.state / "job.json")
        self.assertEqual(job["status"], "cancelled")
        chat = next(c for c in api._data["chats"] if c["id"] == res["chat_id"])
        self.assertEqual(chat["messages"][-1]["selfmod"]["status"], "cancelled")
        self.assertFalse(chat["messages"][-1]["selfmod"]["adoptable"])

    def test_direct_rollback_confirms_and_restores_previous_version(self):
        api = app._api(self.home)
        self.addCleanup(api.close)
        cid, d = self.verified_candidate("rollback-v1")
        s.adopt(d)
        api._window = FakeWindow([True])
        with patch("desktop.forge_bridge.subprocess.Popen") as pop:
            r = api.forge_rollback_direct({"id": cid})
            self.assertTrue(r["rolled_back"])
            self.assertEqual(r["generation"], "base")
            pop.assert_called_once()
        self.assertEqual(rt._read_active(self.state)["history"], ["base"])
        self.assertFalse((self.state / "current").exists())
        self.assertTrue(api._pending_restart)

    def test_evidence_asset_is_confined_to_evidence_dir(self):
        ev = self.state / "evidence" / "c-abc"
        ev.mkdir(parents=True)
        (ev / "01-home.png").write_bytes(b"pngbytes")
        url = fe.read_asset(self.state, "c-abc", "01-home.png")
        self.assertTrue(url.startswith("data:image/png;base64,"))
        for bad in ("../secret.png", "x.txt", "a/b.png"):
            with self.assertRaises(ValueError):
                fe.read_asset(self.state, "c-abc", bad)
        with self.assertRaises(ValueError):
            fe.read_asset(self.state, "../c-abc", "01-home.png")


if __name__ == "__main__":
    unittest.main()
