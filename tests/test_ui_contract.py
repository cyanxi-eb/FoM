from pathlib import Path
import unittest


class Contract(unittest.TestCase):
    def test_controls(self):
        s = (Path(__file__).resolve().parents[1] / "desktop/ui/app.js").read_text(
            encoding="utf8"
        )
        for marker in [
            "async function pollJobs()",
            "function transferDialog(id)",
            "let polling = false",
            "function record(m)",
        ]:
            self.assertIn(marker, s)
        self.assertIn("drafts.set(", s)
        self.assertTrue("btn('more'" in s or 'btn("more"' in s)
        self.assertNotIn("请先等待本轮结束或停止运行", s)
        forge = (Path(__file__).resolve().parents[1] / "desktop/forge_ui.js").read_text(encoding="utf8")
        self.assertIn("const T = {}", forge)
        self.assertIn("async function forgeAction(", forge)
        self.assertNotIn("--root", forge)
        # The forge view must be handled before the generic panel branch, or it is never initialized.
        self.assertLess(s.index('forgeInit()'), s.index('hydrate($("#content .body"), current)'))
