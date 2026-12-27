"""Unit tests for FoM v0.9 Spine Redaction, StreamPlaceholderRestorer, and [privacy] policy tightening."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fom import policy
from fom.runtime.redact import (
    REDACTED,
    REDACTION_MODES,
    RedactionConfig,
    RedactionSession,
    load_redaction_settings,
    mask_secret,
    preview_redaction,
    redact_obj,
    redact_text,
    save_redaction_settings,
)


class TestSpineRedaction(unittest.TestCase):
    def test_mask_secret_never_leaks_raw_credential(self):
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret(None), "")  # type: ignore[arg-type]
        for short in ("a", "ab", "12345", "abcdef"):
            masked = mask_secret(short)
            self.assertEqual(masked, "••••")
            self.assertNotIn(short, masked)

        for medium in ("abcdefg", "12345678", "secret123"):
            masked = mask_secret(medium)
            self.assertTrue(masked.startswith("••••"))
            self.assertEqual(masked, f"••••{medium[-2:]}")
            self.assertNotEqual(masked, medium)
            self.assertNotIn(medium, masked)

        sk = "sk-abcdefgh1234"
        self.assertEqual(mask_secret(sk), "sk-••••1234")
        self.assertNotIn("abcdefgh", mask_secret(sk))

        gk = "fom-gk-9876543210abcd"
        self.assertEqual(mask_secret(gk), "fom-gk-••••abcd")
        self.assertNotIn("9876543210", mask_secret(gk))

        ten = "0123456789"
        self.assertEqual(mask_secret(ten), "012••••6789")
        self.assertNotIn(ten, mask_secret(ten))

    def test_backward_compat_redact_text_and_redact_obj(self):
        self.assertEqual(REDACTED, "[REDACTED]")
        sample = 'key=sk-1234567890abcdef password="my_pw" https://u:p@example.com/db'
        out = redact_text(sample)
        self.assertNotIn("sk-1234567890abcdef", out)
        self.assertNotIn("my_pw", out)
        self.assertNotIn(":p@", out)
        self.assertLessEqual(len(redact_text(sample, limit=12)), 12)
        self.assertEqual(redact_text(sample, limit=0), "")

        obj = {"api_key": "raw_val", "nested": ("Bearer tok_12345678", 7)}
        robj = redact_obj(obj)
        self.assertEqual(robj["api_key"], REDACTED)
        self.assertEqual(robj["nested"], (f"Bearer {REDACTED}", 7))

    def test_modes_off_secrets_strict_and_effective_flags(self):
        self.assertEqual(REDACTION_MODES, ("off", "secrets", "strict"))
        text = (
            "key=sk-abcdefgh123456 email=alice@example.com "
            "path=C:\\Users\\alice\\secret.txt word=ProjectApollo"
        )

        cfg_off = RedactionConfig(mode="off", redact_words=("ProjectApollo",))
        self.assertFalse(cfg_off.effective_flags()["enabled"])
        sess_off = RedactionSession(cfg_off)
        self.assertEqual(sess_off.redact_str(text), text)
        self.assertEqual(sess_off.redaction_count, 0)

        cfg_sec = RedactionConfig(mode="secrets")
        flags_sec = cfg_sec.effective_flags()
        self.assertTrue(flags_sec["enabled"])
        self.assertTrue(flags_sec["secrets"])
        self.assertFalse(flags_sec["personal"])
        self.assertFalse(flags_sec["paths"])
        sess_sec = RedactionSession(cfg_sec)
        red_sec = sess_sec.redact_str(text)
        self.assertNotIn("sk-abcdefgh123456", red_sec)
        self.assertIn("alice@example.com", red_sec)
        self.assertIn("C:\\Users\\alice\\secret.txt", red_sec)
        self.assertIn("ProjectApollo", red_sec)

        cfg_strict = RedactionConfig(mode="strict", redact_words=("ProjectApollo",))
        flags_strict = cfg_strict.effective_flags()
        self.assertTrue(all(flags_strict[k] for k in ("enabled", "secrets", "personal", "paths", "words")))
        sess_strict = RedactionSession(cfg_strict)
        red_strict = sess_strict.redact_str(text)
        self.assertNotIn("sk-abcdefgh123456", red_strict)
        self.assertNotIn("alice@example.com", red_strict)
        self.assertNotIn("\\alice\\", red_strict)
        self.assertNotIn("ProjectApollo", red_strict)
        self.assertEqual(sess_strict.restore_str(red_strict), text)

    def test_pii_email_phone_and_public_ipv4_precision(self):
        sess = RedactionSession(RedactionConfig(mode="secrets", redact_personal=True))
        sample = (
            "Contact alice.dev+1@corp.example.co.uk or +86 13812345678 / 138-1234-5678 / (415) 555-2671. "
            "Public node 203.0.113.42 and DNS 8.8.8.8. "
            "Keep local 127.0.0.1:3425, 10.0.0.5, 192.168.1.1, 172.16.0.10, 172.31.255.1, 0.0.0.0, "
            "version v1.2.3.4, pkg react@18.2.0, pi=3.14159265358, date 2026-12-27, "
            "epoch 1735291360, ms 1735291360123, id call_13812345678."
        )
        redacted = sess.redact_str(sample)

        # Sensitive PII must be redacted
        for pii in (
            "alice.dev+1@corp.example.co.uk",
            "+86 13812345678",
            "138-1234-5678",
            "(415) 555-2671",
            "203.0.113.42",
            "8.8.8.8",
        ):
            self.assertNotIn(pii, redacted, f"Expected {pii!r} to be redacted in {redacted!r}")

        # Private/loopback IPs, versions, ports, floats, dates, epochs, and IDs must remain intact
        for benign in (
            "127.0.0.1:3425",
            "10.0.0.5",
            "192.168.1.1",
            "172.16.0.10",
            "172.31.255.1",
            "0.0.0.0",
            "v1.2.3.4",
            "react@18.2.0",
            "3.14159265358",
            "2026-12-27",
            "1735291360",
            "1735291360123",
            "call_13812345678",
        ):
            self.assertIn(benign, redacted, f"Expected {benign!r} to be preserved in {redacted!r}")

        self.assertEqual(sess.by_kind, {"EMAIL": 1, "IP": 2, "PHONE": 3})
        self.assertEqual(sess.restore_str(redacted), sample)

    def test_os_path_username_redaction_and_exclusions(self):
        sess = RedactionSession(RedactionConfig(mode="secrets", redact_paths=True))
        sample = (
            r"win1=C:\Users\alice\secret.txt | "
            "win2=C:/Users/alice/Desktop/notes.md | "
            "mac=/Users/alice/Library/app.db | "
            "linux=/home/bob/app.py | "
            r"pub=C:\Users\Public\readme.txt | "
            r"def=C:\Users\Default\ntuser.dat | "
            r"all=C:\Users\All Users\cfg.ini | "
            "root=/home/root/boot.sh | "
            "url=https://example.com/home/pricing/index.html"
        )
        redacted = sess.redact_str(sample)
        self.assertNotIn(r"C:\Users\alice\secret.txt", redacted)
        self.assertNotIn("C:/Users/alice/", redacted)
        self.assertNotIn("/Users/alice/", redacted)
        self.assertNotIn("/home/bob/", redacted)

        # Same username 'alice' across Windows & macOS paths gets the same placeholder ⟦FOM:PATH:1⟧!
        self.assertIn(r"C:\Users\⟦FOM:PATH:1⟧\secret.txt", redacted)
        self.assertIn("C:/Users/⟦FOM:PATH:1⟧/Desktop/notes.md", redacted)
        self.assertIn("/Users/⟦FOM:PATH:1⟧/Library/app.db", redacted)
        self.assertIn("/home/⟦FOM:PATH:2⟧/app.py", redacted)

        # Excluded generic users and web URLs remain untouched
        self.assertIn(r"C:\Users\Public\readme.txt", redacted)
        self.assertIn(r"C:\Users\Default\ntuser.dat", redacted)
        self.assertIn(r"C:\Users\All Users\cfg.ini", redacted)
        self.assertIn("/home/root/boot.sh", redacted)
        self.assertIn("https://example.com/home/pricing/index.html", redacted)
        self.assertEqual(sess.restore_str(redacted), sample)

    def test_custom_words_case_whole_word_and_placeholder_immunity(self):
        # Substring + any_case
        s1 = RedactionSession(
            RedactionConfig(
                mode="secrets",
                redact_words=("acme", "fom", "secret"),
                words_any_case=True,
                words_whole=False,
            )
        )
        src1 = "Key sk-abcdefgh1234 belongs to ACMECorp and acme."
        red1 = s1.redact_str(src1)
        # "fom" and "secret" in custom words MUST NOT corrupt ⟦FOM:SECRET:1⟧!
        self.assertIn("⟦FOM:SECRET:1⟧", red1)
        self.assertNotIn("ACME", red1)
        self.assertNotIn("acme", red1)
        self.assertEqual(s1.restore_str(red1), src1)

        # Whole-word + case-sensitive
        s2 = RedactionSession(
            RedactionConfig(
                mode="secrets",
                redact_words=("Acme",),
                words_any_case=False,
                words_whole=True,
            )
        )
        src2 = "Acme partnered with acme and AcmeCorp and my_Acme."
        red2 = s2.redact_str(src2)
        self.assertEqual(red2, "⟦FOM:WORD:1⟧ partnered with acme and AcmeCorp and my_Acme.")
        self.assertEqual(s2.restore_str(red2), src2)

    def test_deterministic_placeholder_reuse_and_multiturn_idempotency(self):
        sess = RedactionSession(RedactionConfig(mode="strict"))
        t1 = sess.redact_str("Use sk-abcdefgh123456 for alice@example.com")
        t2 = sess.redact_str("Retry sk-abcdefgh123456 for alice@example.com")
        self.assertEqual(t1, "Use ⟦FOM:SECRET:1⟧ for ⟦FOM:EMAIL:2⟧")
        self.assertEqual(t2, "Retry ⟦FOM:SECRET:1⟧ for ⟦FOM:EMAIL:2⟧")
        self.assertEqual(sess.redaction_count, 4)
        self.assertEqual(sess.by_kind, {"SECRET": 2, "EMAIL": 2})

        # Passing already-redacted history back through redact_str does not double-redact
        t3 = sess.redact_str(t1)
        self.assertEqual(t3, t1)
        self.assertEqual(sess.redaction_count, 4)

    def test_irreversible_mode_uses_static_tags_and_cannot_restore(self):
        sess = RedactionSession(RedactionConfig(mode="strict", reversible=False))
        raw = "sk-abcdefgh123456 and alice@example.com in /home/bob/app.py"
        red = sess.redact_str(raw)
        self.assertNotIn("⟦FOM:", red)
        self.assertIn("[REDACTED_SECRET]", red)
        self.assertIn("[REDACTED_EMAIL]", red)
        self.assertIn("/home/[REDACTED_PATH]/app.py", red)
        self.assertEqual(sess.restore_str(red), red)
        self.assertNotIn("sk-abcdefgh123456", sess.restore_str(red))

    def test_reversible_payload_roundtrip_messages_tool_calls_and_base64_images(self):
        # Construct fake base64 strings containing substrings that look like API keys and CN phone numbers!
        tricky_b64 = "iVBORw0KGgoAAAANSUhEUgAA" + "AIzaSyD1234567890abcdefghijklm" + "13812345678=="
        data_uri = f"data:image/png;base64,{tricky_b64}"

        sess = RedactionSession(
            RedactionConfig(mode="strict", redact_words=("CodenameOrion",))
        )
        outbound_messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Inspect C:\\Users\\alice\\config.env for CodenameOrion using sk-1234567890abcdef",
                    },
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": tricky_b64},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": "write_file",
                        "arguments_json": json.dumps(
                            {
                                "path": r"C:\Users\alice\config.env",
                                "content": "TOKEN=sk-1234567890abcdef\nOWNER=alice@example.com",
                            }
                        ),
                    }
                ],
            },
            {
                "role": " system_meta ",
                "api_key": 'pa"ss\nword\\secret',
            },
        ]

        redacted_payload = sess.redact_payload(outbound_messages)
        serialized = json.dumps(redacted_payload)
        self.assertNotIn("sk-1234567890abcdef", serialized)
        self.assertNotIn("CodenameOrion", serialized)
        self.assertNotIn("alice@example.com", serialized)
        self.assertNotIn("\\\\alice\\\\", serialized)
        self.assertNotIn("pa\\\"ss", serialized)

        # Base64 image data URI and raw image base64 dict MUST remain 100% untouched!
        self.assertEqual(redacted_payload[0]["content"][1]["image_url"]["url"], data_uri)
        self.assertEqual(redacted_payload[0]["content"][2]["source"]["data"], tricky_b64)

        # Simulate model echoing a tool call whose JSON arguments embed the secret with quotes/newlines
        key_placeholder = redacted_payload[2]["api_key"]
        inbound_response = {
            "text": "Updated ⟦FOM:WORD:3⟧ in C:\\Users\\⟦FOM:PATH:2⟧\\config.env",
            "tool_calls": [
                {
                    "id": "call_2",
                    "name": "shell",
                    "arguments_json": f'{{"secret": "{key_placeholder}"}}',
                }
            ],
        }
        restored_inbound = sess.restore_payload(inbound_response)
        parsed_args = json.loads(restored_inbound["tool_calls"][0]["arguments_json"])
        self.assertEqual(parsed_args["secret"], 'pa"ss\nword\\secret')

        # Full round-trip of outbound_messages matches original identically
        restored_outbound = sess.restore_payload(redacted_payload)
        self.assertEqual(restored_outbound, outbound_messages)

    def test_stream_placeholder_restorer_split_chunks_and_callback(self):
        sess = RedactionSession(RedactionConfig(mode="strict"))
        raw = "Hello sk-abcdefgh123456 and alice@example.com world!"
        wire = sess.redact_str(raw)
        self.assertIn("⟦FOM:SECRET:1⟧", wire)
        self.assertIn("⟦FOM:EMAIL:2⟧", wire)

        # 1. Exact boundary 3-chunk split from spec
        boundary_chunks = ["Hello ⟦FOM:", "SECRET:", "1⟧ and ⟦FOM:EMAIL:", "2⟧ world!"]
        cb_out: list[str] = []
        restorer = sess.stream_restorer(cb_out.append)
        for ch in boundary_chunks:
            restorer(ch)
        restorer.flush()
        self.assertEqual("".join(cb_out), raw)

        # 2. 1-char SSE delta torture test
        out_1char: list[str] = []
        r1 = sess.stream_restorer(None)
        for ch in wire:
            out_1char.append(r1.feed(ch))
        out_1char.append(r1.flush())
        self.assertEqual("".join(out_1char), raw)

        # 3. 3-char SSE delta test
        out_3char: list[str] = []
        r3 = sess.stream_restorer(out_3char.append)
        for i in range(0, len(wire), 3):
            r3(wire[i : i + 3])
        r3.flush()
        self.assertEqual("".join(out_3char), raw)

    def test_stream_placeholder_restorer_malformed_and_overflow_fallback(self):
        sess = RedactionSession(RedactionConfig(mode="secrets"))
        wire_tok = sess.redact_str("sk-abcdefgh123456")
        self.assertEqual(wire_tok, "⟦FOM:SECRET:1⟧")

        # Unclosed token at EOF must not hang or drop characters
        emitted: list[str] = []
        r_eof = sess.stream_restorer(emitted.append)
        r_eof("prefix ")
        r_eof("⟦FOM:NOTCLOSED")
        flushed = r_eof.flush()
        self.assertEqual(flushed, "⟦FOM:NOTCLOSED")
        self.assertEqual("".join(emitted), "prefix ⟦FOM:NOTCLOSED")

        # Unclosed token immediately followed by a valid placeholder must still restore the valid one
        r_adj = sess.stream_restorer(None)
        res_adj = r_adj.feed(f"⟦FOM:NOTCLOSED{wire_tok}!") + r_adj.flush()
        self.assertEqual(res_adj, "⟦FOM:NOTCLOSEDsk-abcdefgh123456!")

        # Overlong >64-char pseudo-placeholder flushes mid-stream without unbounded buffering
        overlong = "⟦FOM:SECRET:" + ("9" * 80)
        r_long = sess.stream_restorer(None)
        mid = r_long.feed(overlong)
        self.assertTrue(len(mid) > 0)
        self.assertEqual(mid + r_long.flush(), overlong)

    def test_thread_safety_concurrent_redaction_session(self):
        sess = RedactionSession(RedactionConfig(mode="strict"))
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                shared_key = "sk-sharedkey12345678"
                own_email = f"user{idx}@example.com"
                msg = f"shared={shared_key} own={own_email}"
                for _ in range(25):
                    red = sess.redact_str(msg)
                    self.assertNotIn(shared_key, red)
                    self.assertNotIn(own_email, red)
                    rest = sess.restore_str(red)
                    self.assertEqual(rest, msg)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sess.redaction_count, 8 * 25 * 2)
        self.assertEqual(sess.by_kind, {"SECRET": 200, "EMAIL": 200})

    def test_save_and_load_settings_preserves_spine_json_siblings(self):
        with tempfile.TemporaryDirectory(prefix="fom-redact-global-") as td:
            gdir = Path(td)
            spine_path = gdir / "spine.json"
            initial_doc = {
                "providers": {"deepseek": {"api_base": "https://api.deepseek.com/v1"}},
                "groups": {"fast": {"routing": "fast"}},
                "gateway_keys": [{"id": "gk-1", "masked": "fom-gk-••••1234"}],
            }
            spine_path.write_text(json.dumps(initial_doc), encoding="utf-8")

            with mock.patch.dict(os.environ, {"FOM_GLOBAL_HOME": str(gdir)}, clear=False):
                # Default load before 'redaction' key exists
                s0 = load_redaction_settings()
                self.assertEqual(s0["saved"]["mode"], "secrets")
                self.assertFalse(s0["locked_by_policy"])

                # Save partial patch via env FOM_GLOBAL_HOME
                s1 = save_redaction_settings(
                    {"mode": "strict", "redact_words": ["ProjectX", "ProjectY"]}
                )
                self.assertEqual(s1["effective"]["mode"], "strict")
                self.assertEqual(s1["effective"]["redact_words"], ["ProjectX", "ProjectY"])

                # Save second partial patch; previous redact_words and sibling spine keys preserved
                s2 = save_redaction_settings({"words_whole": True}, global_dir=gdir)
                self.assertTrue(s2["saved"]["words_whole"])
                self.assertEqual(s2["saved"]["redact_words"], ["ProjectX", "ProjectY"])

                persisted = json.loads(spine_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted["providers"], initial_doc["providers"])
                self.assertEqual(persisted["groups"], initial_doc["groups"])
                self.assertEqual(persisted["gateway_keys"], initial_doc["gateway_keys"])

                # Validation rejects unknown keys or invalid values
                with self.assertRaises(ValueError):
                    save_redaction_settings({"unknown_flag": True}, global_dir=gdir)
                with self.assertRaises(ValueError):
                    save_redaction_settings({"mode": "invalid_mode"}, global_dir=gdir)
                with self.assertRaises(ValueError):
                    save_redaction_settings({"redact_personal": "yes"}, global_dir=gdir)  # type: ignore[dict-item]

    def test_policy_privacy_one_way_tightening_and_enforcement_matrix(self):
        with tempfile.TemporaryDirectory(prefix="fom-pol-priv-") as td:
            root = Path(td)
            (root / ".fom").mkdir()
            user_toml = root / "user_policy.toml"
            proj_toml = root / ".fom" / "config.toml"

            with mock.patch.dict(os.environ, {"FOM_USER_CONFIG": str(user_toml)}):
                # Default config: [privacy] inactive, zero impact on enforcement_matrix
                base_cfg = policy.resolve(root)
                self.assertIsNone(base_cfg["privacy"]["redaction"])
                self.assertNotIn(
                    "outbound privacy redaction",
                    policy.enforcement_matrix(base_cfg, "native")["enforced"],
                )
                self.assertEqual(policy.enforcement_matrix(base_cfg, "freehand")["unsupported"], [])

                # User sets strict floor; project attempts to downgrade everything
                user_toml.write_text(
                    '[privacy]\n'
                    'redaction = "strict"\n'
                    'redact_personal = true\n'
                    'redact_paths = true\n'
                    'redact_storage = true\n'
                    'reversible = false\n'
                    'redact_words = ["SecretAlpha", "SharedWord"]\n',
                    encoding="utf-8",
                )
                proj_toml.write_text(
                    '[privacy]\n'
                    'redaction = "off"\n'
                    'redact_personal = false\n'
                    'redact_paths = false\n'
                    'redact_storage = false\n'
                    'reversible = true\n'
                    'redact_words = ["SharedWord", "ProjectBeta"]\n',
                    encoding="utf-8",
                )
                cfg = policy.resolve(root)
                self.assertEqual(cfg["privacy"]["redaction"], "strict")
                self.assertEqual(cfg["origins"]["privacy.redaction"], "user")
                self.assertTrue(cfg["privacy"]["redact_personal"])
                self.assertTrue(cfg["privacy"]["redact_paths"])
                self.assertTrue(cfg["privacy"]["redact_storage"])
                self.assertFalse(cfg["privacy"]["reversible"])
                self.assertEqual(
                    cfg["privacy"]["redact_words"],
                    ["SecretAlpha", "SharedWord", "ProjectBeta"],
                )

                native_mat = policy.enforcement_matrix(cfg, "native")
                self.assertIn("outbound privacy redaction", native_mat["enforced"])
                self.assertEqual(native_mat["unsupported"], [])

                # External host gets advisory notice without breaking check_launch!
                fh_mat = policy.enforcement_matrix(cfg, "freehand")
                self.assertEqual(fh_mat["unsupported"], [])
                self.assertTrue(any("wire redaction" in item for item in fh_mat["advisory"]))
                args = argparse.Namespace(host="freehand", timeout=60, approve=True)
                policy.check_launch(args, cfg)

                # Project CAN tighten when user is weaker ("off" -> "secrets")
                user_toml.write_text('[privacy]\nredaction = "off"\n', encoding="utf-8")
                proj_toml.write_text('[privacy]\nredaction = "secrets"\n', encoding="utf-8")
                cfg2 = policy.resolve(root)
                self.assertEqual(cfg2["privacy"]["redaction"], "secrets")
                self.assertEqual(cfg2["origins"]["privacy.redaction"], "project")

                # Invalid redaction mode rejected fail-closed
                proj_toml.write_text('[privacy]\nredaction = "paranoid"\n', encoding="utf-8")
                with self.assertRaises(ValueError):
                    policy.resolve(root)

    def test_load_redaction_settings_enforces_policy_floor(self):
        with tempfile.TemporaryDirectory(prefix="fom-floor-") as td:
            base = Path(td)
            gdir = base / "global"
            root = base / "workspace"
            (root / ".fom").mkdir(parents=True)
            user_toml = base / "user.toml"
            proj_toml = root / ".fom" / "config.toml"

            user_toml.write_text(
                '[privacy]\n'
                'redaction = "strict"\n'
                'redact_personal = true\n'
                'redact_storage = true\n'
                'reversible = false\n'
                'redact_words = ["CorpSecret"]\n',
                encoding="utf-8",
            )
            proj_toml.write_text('[privacy]\nredaction = "off"\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"FOM_USER_CONFIG": str(user_toml)}):
                res = save_redaction_settings(
                    {
                        "mode": "off",
                        "redact_personal": False,
                        "redact_storage": False,
                        "reversible": True,
                        "redact_words": ["LocalSecret"],
                    },
                    global_dir=gdir,
                    root=root,
                )
                self.assertEqual(res["saved"]["mode"], "off")
                self.assertEqual(res["effective"]["mode"], "strict")
                self.assertTrue(res["effective"]["redact_personal"])
                self.assertTrue(res["effective"]["redact_storage"])
                self.assertFalse(res["effective"]["reversible"])
                self.assertEqual(res["effective"]["redact_words"], ["LocalSecret", "CorpSecret"])
                self.assertEqual(res["policy_floor"]["redaction"], "strict")
                self.assertTrue(res["locked_by_policy"])

    def test_preview_redaction_reversible_and_irreversible(self):
        sample = "Reach alice@example.com with key sk-abcdefgh123456"
        prev_rev = preview_redaction(sample, {"mode": "strict", "reversible": True})
        self.assertEqual(prev_rev["original_len"], len(sample))
        self.assertNotIn("alice@example.com", prev_rev["redacted"])
        self.assertNotIn("sk-abcdefgh123456", prev_rev["redacted"])
        self.assertEqual(prev_rev["restored"], sample)
        self.assertTrue(prev_rev["restored_matches_original"])
        self.assertEqual(prev_rev["count"], 2)
        self.assertEqual(prev_rev["by_kind"], {"SECRET": 1, "EMAIL": 1})
        self.assertEqual(prev_rev["mode"], "strict")
        self.assertTrue(prev_rev["reversible"])

        prev_irrev = preview_redaction(sample, {"mode": "strict", "reversible": False})
        self.assertFalse(prev_irrev["restored_matches_original"])
        self.assertNotIn("sk-abcdefgh123456", prev_irrev["restored"])
        self.assertFalse(prev_irrev["reversible"])

    def test_groq_gsk_api_key_redaction_and_reversible_session(self):
        groq_key = "gsk_AbCdEfGhIjKlMnOpQrStUv1234567890"
        raw = f"Upstream HTTP 401 rejected Groq key {groq_key} in payload."
        scrubbed = redact_text(raw)
        self.assertNotIn(groq_key, scrubbed)
        self.assertIn(REDACTED, scrubbed)

        sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        wire = sess.redact_str(raw)
        self.assertNotIn(groq_key, wire)
        self.assertIn("⟦FOM:SECRET:1⟧", wire)
        self.assertEqual(sess.restore_str(wire), raw)

    def test_json_escaped_u27e6_placeholder_restoration_and_injection_safety(self):
        sess = RedactionSession(RedactionConfig(mode="secrets", reversible=True))
        tricky_secret = 'pa"ss\nword\\secret\twith", "injected": true, "x": "'
        payload = sess.redact_payload({"api_key": tricky_secret})
        self.assertEqual(payload["api_key"], "⟦FOM:SECRET:1⟧")

        # 1. Single-escaped \u27e6 / \u27E6 inside arguments_json (ensure_ascii=True upstream output)
        direct_lower = sess.restore_payload(
            {"arguments_json": '{"tok": "\\u27e6FOM:SECRET:1\\u27e7"}'}
        )
        parsed_lower = json.loads(direct_lower["arguments_json"])
        self.assertEqual(parsed_lower, {"tok": tricky_secret})
        self.assertNotIn("injected", parsed_lower)

        direct_upper = sess.restore_payload(
            {"arguments_json": '{"tok": "\\u27E6FOM:SECRET:1\\u27E7"}'}
        )
        self.assertEqual(json.loads(direct_upper["arguments_json"]), {"tok": tricky_secret})

        # 2. Double-escaped \\u27e6 inside nested JSON string in arguments_json
        inner_json = json.dumps({"tok": "⟦FOM:SECRET:1⟧"}, ensure_ascii=True)
        outer_json = json.dumps({"nested": inner_json}, ensure_ascii=True)
        self.assertIn("\\\\u27e6FOM:SECRET:1\\\\u27e7", outer_json)
        restored_nested = sess.restore_payload({"arguments_json": outer_json})
        outer_parsed = json.loads(restored_nested["arguments_json"])
        self.assertEqual(json.loads(outer_parsed["nested"]), {"tok": tricky_secret})

        # 3. Double-escaped \\u27e6 emitted directly inside a plain string argument of arguments_json
        double_plain = sess.restore_payload(
            {"arguments_json": '{"cmd": "run --key \\\\u27e6FOM:SECRET:1\\\\u27e7"}'}
        )
        self.assertEqual(
            json.loads(double_plain["arguments_json"]),
            {"cmd": f"run --key {tricky_secret}"},
        )

        # 4. Direct restore_str handles both \u27e6 and \\u27e6
        self.assertEqual(
            sess.restore_str("key=\\u27e6FOM:SECRET:1\\u27e7"),
            f"key={tricky_secret}",
        )
        self.assertEqual(
            sess.restore_str("key=\\\\u27E6FOM:SECRET:1\\\\u27E7"),
            f"key={tricky_secret}",
        )


if __name__ == "__main__":
    unittest.main()
