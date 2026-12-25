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

    def test_popup_icon_buttons_do_not_stretch(self):
        root = Path(__file__).resolve().parents[1] / "desktop/ui"
        css = (root / "style.css").read_text(encoding="utf8")
        # Popup menu rows should fill the popup, but icon-only buttons (such as the
        # Magpie refresh button in the model picker header) must not steal 100% width
        # and squeeze the header title into a one-character column.
        self.assertNotIn("#pop button {", css)
        self.assertIn("#pop button:not(.icon) {", css)
        start = css.index("#pop button.icon {")
        self.assertIn("width: auto;", css[start : start + 120])
        js = (root / "app.js").read_text(encoding="utf8")
        self.assertIn('btn("syncModels", "refresh-cw", "", "icon", "刷新")', js)

    def test_in_chat_selfmod_contract(self):
        root = Path(__file__).resolve().parents[1] / "desktop"
        js = (root / "ui/app.js").read_text(encoding="utf8")
        forge = (root / "forge_ui.js").read_text(encoding="utf8")
        css = (root / "ui/style.css").read_text(encoding="utf8")
        for marker in [
            "selfmodMode",
            "sendSelfmod",
            "selfmod-hud",
            "selfmodEvidenceHtml",
            "forgeChatStart",
            "forgeSwitchVersion",
            "forgeRollbackVersion",
            "promptSelfmodSwitch",
            'btn("selfmode"',
            'data-act="selfSwitch"',
        ]:
            self.assertIn(marker, js)
        for marker in [
            "const _nonce = /*FORGE_NONCE*/;",
            'FForge.call("forge_start", payload)',
            'FForge.call("forge_switch", { id: cid })',
            'FForge.call("forge_rollback_direct", { id })',
            "async function forgeChatStart(",
            "async function forgeSwitchVersion(",
            "forgePoints",
        ]:
            self.assertIn(marker, forge)
        for marker in [".selfmod-hud", ".selfmod-card", ".sm-shots", ".ev-shot"]:
            self.assertIn(marker, css)
