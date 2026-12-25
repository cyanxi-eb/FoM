import json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from desktop.bridge import Bridge, plugin, HERE
from fom import host
from tests.test_host import make_popen, event_bytes


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.api = Bridge(self.root / "home", self.root / "work")

    def test_install_remove_reload(self):
        s = self.api.request("sample")["value"]
        self.assertEqual(s["plugins"][-1]["id"], "sample.review")
        self.assertIn("error", self.api.request("sample"))
        self.api.request(
            "prefs", {"right": "studio.notes:quick", "disabled": ["core.logs"]}
        )
        b = Bridge(self.root / "home")
        self.assertEqual(b._prefs["disabled"], ["core.logs"])
        self.assertNotIn(
            "sample.review",
            [p["id"] for p in b.request("remove", "sample.review")["value"]["plugins"]],
        )
        self.assertIn("error", b.request("remove", "../preferences"))

    def test_bad_manifest_isolated(self):
        (self.api._plugins / "broken.json").write_text("{")
        self.assertEqual(len(self.api.request("snapshot")["value"]["errors"]), 1)
        d = plugin(HERE / "examples/review.json")
        d["panels"][0]["blocks"] = [{"type": "execute"}]
        p = self.root / "bad.json"
        p.write_text(json.dumps(d))
        with self.assertRaises(ValueError):
            plugin(p)

    def test_notes_per_project(self):
        self.api.request("note", dict(root=str(self.api._root), key="foo", value="abc"))
        self.api._open(self.root / "other")
        self.assertEqual(self.api._data["notes"], {})
        self.api._open(self.root / "work")
        self.assertEqual(self.api._data["notes"]["foo"], "abc")

    def test_feed(self):
        v = {"id": "local.insights", "key": "daily"}
        path = Path(self.api.request("feed", v)["value"]["path"])
        path.parent.mkdir(parents=True)
        path.write_bytes((HERE / "examples/daily.json").read_bytes())
        self.assertEqual(len(self.api.request("feed", v)["value"]["rows"]), 1)
        self.assertIn("error", self.api.request("feed", dict(id="../a", key="b")))

    def test_resume_and_sanitized_stream(self):
        events = [
            {"type": "session", "id": "test"},
            {"type": "reasoning", "delta": "SECRET"},
            {"type": "text", "delta": "Hi"},
            {"type": "result", "status": "replied", "summary": "Hi"},
        ]
        seen = []
        fake, _ = make_popen(event_bytes(events))
        with (
            patch.object(host, "_command", return_value=["test"]),
            patch.object(host.subprocess, "Popen", fake),
        ):
            res = host.execute(self.root, "test", on_event=seen.append, resume="test")
        self.assertEqual(res["returncode"], 0)
        self.assertNotIn("SECRET", str(seen))
        self.assertIn("Hi", str(seen))
