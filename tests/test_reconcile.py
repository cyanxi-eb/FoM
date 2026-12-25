"""Tests for fom.reconcile (synthetic CSV reconciliation batch demo)."""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fom import reconcile


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.root = self.base / "工作区"
        (self.root / ".fom").mkdir(parents=True)

    def tearDown(self):
        self._td.cleanup()

    # -- helpers ---------------------------------------------------------
    def demo(self, root=None):
        return (root or self.root) / "batch-demo"

    def out(self, stem, root=None):
        return self.demo(root) / "output" / f"{stem}.csv"

    def state(self, root=None):
        return json.loads((self.demo(root) / ".state" / "state.json").read_text(encoding="utf-8"))

    def rows(self, stem, root=None):
        with open(self.out(stem, root), encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))

    def by_key(self, stem, key):
        return [r for r in self.rows(stem) if r["key"] == key]

    def parser(self):
        p = argparse.ArgumentParser()
        p.add_argument("--root", type=Path)
        sub = p.add_subparsers(dest="command", required=True)
        reconcile.register(sub)
        return p

    # -- generate / status ----------------------------------------------
    def test_generate_fixtures_are_deterministic_and_safe(self):
        res = reconcile.generate(self.root)
        self.assertTrue(res["created"])
        self.assertEqual(res["items"], [f"2026-0{i}" for i in range(1, 7)])
        demo = self.demo()
        self.assertTrue((demo / ".demo.json").is_file())
        self.assertTrue((demo / "inputs" / "2026-01.sales.csv").is_file())
        self.assertTrue((demo / "inputs" / "2026-06.sales.csv").is_file())
        self.assertFalse((demo / "inputs" / "2026-06.settlement.csv").exists())
        # Nothing outside root/batch-demo was created.
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".fom", "batch-demo"])

        first_inputs = {p.name: p.read_bytes() for p in (demo / "inputs").iterdir()}
        # Second generate without force does not overwrite.
        res2 = reconcile.generate(self.root)
        self.assertFalse(res2["created"])
        self.assertEqual(res2["items"], res["items"])
        self.assertEqual(first_inputs, {p.name: p.read_bytes() for p in (demo / "inputs").iterdir()})
        # Deterministic across a fresh root.
        other = self.base / "other"
        (other / ".fom").mkdir(parents=True)
        reconcile.generate(other)
        self.assertEqual(
            first_inputs, {p.name: p.read_bytes() for p in (self.demo(other) / "inputs").iterdir()}
        )
        # Force regenerates and clears batch state.
        reconcile.process(self.root)
        self.assertTrue(reconcile.generate(self.root, force=True)["created"])
        self.assertEqual(self.state()["items"], {})

    def test_generate_refuses_foreign_directory(self):
        demo = self.demo()
        demo.mkdir(parents=True)
        (demo / "notes.txt").write_text("user data", encoding="utf-8")
        with self.assertRaises(ValueError):
            reconcile.generate(self.root)
        self.assertEqual((demo / "notes.txt").read_text(encoding="utf-8"), "user data")
        self.assertFalse((demo / ".demo.json").exists())

    def test_commands_require_demo(self):
        for fn in (reconcile.process, reconcile.status, reconcile.verify, reconcile.mutate):
            with self.assertRaises(ValueError):
                fn(self.root)
        with self.assertRaises(ValueError):
            reconcile.process(self.root, interrupt_after=-1)

    # -- full processing, edge cases, oracle ----------------------------
    def test_process_all_edge_cases_and_verify(self):
        reconcile.generate(self.root)
        before = reconcile.status(self.root)
        self.assertEqual(before["state_counts"], {"pending": 6})

        res = reconcile.process(self.root)
        self.assertTrue(res["ok"])
        self.assertFalse(res["interrupted"])
        self.assertEqual([e["stem"] for e in res["processed"]], [f"2026-0{i}" for i in range(1, 7)])
        self.assertEqual(res["skipped"], [])
        self.assertEqual(res["pending"], [])

        st = reconcile.status(self.root)
        self.assertEqual(st["state_counts"], {"current": 6})
        self.assertEqual(st["orphan_state"], [])

        v = reconcile.verify(self.root)
        self.assertTrue(v["ok"], v["failures"])
        self.assertEqual(v["checked"], 6)
        self.assertEqual(v["rows"], 27)
        self.assertEqual(
            v["status_counts"],
            {
                "AMOUNT_MISMATCH": 3,
                "DUPLICATE_SALE": 2,
                "DUPLICATE_SETTLEMENT": 1,
                "MATCHED": 15,
                "MISSING_SETTLEMENT": 4,
                "UNMATCHED_SETTLEMENT": 2,
            },
        )
        self.assertEqual(v["totals"]["diff_total"], "93.35")
        self.assertIn("线上", v["channel_totals"])
        self.assertEqual(v["channel_totals"]["store"]["diff"], "1.00")

        # 2026-01: leading zeros, prefixed zeros, precision, refund.
        r101 = self.by_key("2026-01", "101")[0]
        self.assertEqual(
            (r101["txn_id"], r101["status"], r101["note"]), ("000101", "MATCHED", "id_normalized")
        )
        r105 = self.by_key("2026-01", "105")[0]
        self.assertEqual(
            (r105["sale_amount"], r105["settlement_amount"], r105["status"]),
            ("20.00", "20.00", "MATCHED"),
        )
        self.assertEqual(self.by_key("2026-01", "104")[0]["note"], "id_normalized;refund")
        r103 = self.by_key("2026-01", "A103")[0]
        self.assertEqual(
            (r103["txn_id"], r103["sale_amount"], r103["status"]), ("A000103", "55.50", "MATCHED")
        )

        # 2026-02: duplicates, missing, mismatch, unmatched.
        r2002 = self.by_key("2026-02", "2002")
        self.assertEqual(
            [r["status"] for r in r2002], ["MATCHED", "DUPLICATE_SALE", "DUPLICATE_SETTLEMENT"]
        )
        self.assertEqual(self.by_key("2026-02", "2003")[0]["status"], "MISSING_SETTLEMENT")
        r2004 = self.by_key("2026-02", "2004")[0]
        self.assertEqual((r2004["status"], r2004["diff"]), ("AMOUNT_MISMATCH", "1.00"))
        self.assertEqual(self.by_key("2026-02", "2005")[0]["status"], "UNMATCHED_SETTLEMENT")
        self.assertEqual(self.by_key("2026-02", "2002")[1]["sale_line"], "4")

        # 2026-03: Chinese headers/BOM/reordered, cross-month refund, currency formats.
        r3001 = self.by_key("2026-03", "3001")[0]
        self.assertEqual(r3001["status"], "MATCHED")
        self.assertEqual(r3001["note"], "cross_month;id_normalized;refund")
        self.assertEqual((r3001["sale_date"], r3001["settlement_date"]), ("2026-02-28", "2026-03-02"))
        r3002 = self.by_key("2026-03", "3002")[0]
        self.assertEqual((r3002["status"], r3002["diff"]), ("AMOUNT_MISMATCH", "-1.00"))
        r3003 = self.by_key("2026-03", "3003")[0]
        self.assertEqual(
            (r3003["sale_amount"], r3003["settlement_amount"], r3003["status"]),
            ("1200.00", "1200.00", "MATCHED"),
        )
        r3004 = self.by_key("2026-03", "3004")[0]
        self.assertEqual(
            (r3004["sale_amount"], r3004["settlement_amount"], r3004["note"]),
            ("-45.00", "-45.00", "refund"),
        )
        self.assertTrue(r3004["status"] == "MATCHED")

        # 2026-04: header aliases, slash dates, float noise, channel case, cross month.
        r4001 = self.by_key("2026-04", "4001")[0]
        self.assertEqual(
            (r4001["sale_amount"], r4001["settlement_amount"], r4001["status"]),
            ("0.30", "0.30", "MATCHED"),
        )
        self.assertEqual(r4001["note"], "")
        self.assertEqual(r4001["sale_date"], "2026-04-01")
        self.assertEqual(self.by_key("2026-04", "4003")[0]["status"], "AMOUNT_MISMATCH")
        r4004 = self.by_key("2026-04", "4004")[0]
        self.assertEqual((r4004["status"], r4004["note"]), ("MATCHED", "cross_month"))

        # 2026-05: prefixed leading-zero ids and duplicate with different cent.
        r_inv = self.by_key("2026-05", "INV-7")[0]
        self.assertEqual(
            (r_inv["status"], r_inv["note"], r_inv["txn_id"]), ("MATCHED", "id_normalized", "INV-0007")
        )
        r8 = self.by_key("2026-05", "8")
        self.assertEqual([r["status"] for r in r8], ["MATCHED", "DUPLICATE_SALE"])
        self.assertEqual(r8[1]["sale_amount"], "12.35")
        self.assertEqual(self.by_key("2026-05", "9")[0]["status"], "MISSING_SETTLEMENT")
        self.assertEqual(self.by_key("2026-05", "10")[0]["status"], "UNMATCHED_SETTLEMENT")

        # 2026-06: sales only -> all missing settlement.
        self.assertEqual(
            [r["status"] for r in self.rows("2026-06")],
            ["MISSING_SETTLEMENT", "MISSING_SETTLEMENT"],
        )

        # State is stored only inside root/batch-demo and records revisions.
        self.assertTrue((self.demo() / ".state" / "state.json").is_file())
        state = self.state()
        self.assertEqual(state["items"]["2026-01"]["revision"], 1)
        self.assertEqual(len(state["runs"]), 1)
        self.assertFalse(state["runs"][0]["interrupted"])

        # Re-running is incremental and idempotent.
        res2 = reconcile.process(self.root)
        self.assertEqual(res2["processed"], [])
        self.assertEqual(len(res2["skipped"]), 6)
        self.assertTrue(reconcile.verify(self.root)["ok"])
        self.assertEqual(self.state()["items"]["2026-01"]["revision"], 1)

    # -- interrupted output-before-state fault and recovery -------------
    def test_interrupt_after_output_before_state_then_resume_adopts(self):
        # Reference full run in another root.
        clean = self.base / "clean"
        (clean / ".fom").mkdir(parents=True)
        reconcile.generate(clean)
        reconcile.process(clean)

        reconcile.generate(self.root)
        res = reconcile.process(self.root, interrupt_after=2)
        self.assertTrue(res["interrupted"])
        self.assertEqual(res["interrupted_at"], "2026-02")
        self.assertFalse(res["boundary"]["committed"])
        self.assertEqual([e["stem"] for e in res["processed"]], ["2026-01"])
        self.assertEqual(res["pending"], ["2026-02", "2026-03", "2026-04", "2026-05", "2026-06"])
        # Output for the boundary item exists on disk, but its state was not committed.
        self.assertTrue(self.out("2026-02").is_file())
        self.assertEqual(sorted(self.state()["items"]), ["2026-01"])

        st = reconcile.status(self.root)
        self.assertEqual(st["state_counts"], {"current": 1, "leftover": 1, "pending": 4})
        labels = {i["stem"]: i["state"] for i in st["items"]}
        self.assertEqual((labels["2026-01"], labels["2026-02"]), ("current", "leftover"))
        v0 = reconcile.verify(self.root)
        self.assertFalse(v0["ok"])
        self.assertIn({"stem": "2026-02", "reason": "not_processed"}, v0["failures"])

        mtime_before = self.out("2026-02").stat().st_mtime_ns
        res2 = reconcile.process(self.root)
        self.assertFalse(res2["interrupted"])
        self.assertEqual(res2["pending"], [])
        actions = {e["stem"]: e for e in res2["processed"]}
        self.assertEqual(actions["2026-02"]["action"], "adopted")
        self.assertTrue(actions["2026-02"]["recovered"])
        self.assertEqual(actions["2026-03"]["action"], "written")
        self.assertEqual(res2["skipped"], [{"stem": "2026-01", "reason": "current"}])
        self.assertEqual(self.out("2026-02").stat().st_mtime_ns, mtime_before)
        # No duplicate or missing rows: every output matches the clean run byte for byte.
        reconcile.process(clean)
        for stem in [f"2026-0{i}" for i in range(1, 7)]:
            self.assertEqual(self.out(stem).read_bytes(), self.out(stem, clean).read_bytes(), stem)
        self.assertEqual(len(self.rows("2026-02")), 7)
        v = reconcile.verify(self.root)
        self.assertTrue(v["ok"], v["failures"])
        self.assertEqual(v["rows"], 27)

        # Now it is fully current: nothing more to do, nothing double counted.
        res3 = reconcile.process(self.root)
        self.assertEqual(res3["processed"], [])
        self.assertEqual(len(res3["skipped"]), 6)
        self.assertEqual(self.state()["items"]["2026-02"]["revision"], 1)

    def test_interrupt_after_zero_and_one(self):
        reconcile.generate(self.root)
        res0 = reconcile.process(self.root, interrupt_after=0)
        self.assertTrue(res0["interrupted"])
        self.assertIsNone(res0["interrupted_at"])
        self.assertEqual(res0["processed"], [])
        self.assertEqual(len(res0["pending"]), 6)
        self.assertFalse((self.demo() / "output").exists())

        res1 = reconcile.process(self.root, interrupt_after=1)
        self.assertTrue(res1["interrupted"])
        self.assertEqual(res1["interrupted_at"], "2026-01")
        self.assertEqual(res1["processed"], [])
        self.assertEqual(self.state()["items"], {})
        self.assertTrue(self.out("2026-01").is_file())
        self.assertEqual(reconcile.status(self.root)["state_counts"], {"leftover": 1, "pending": 5})

        resumed = reconcile.process(self.root)
        actions = {e["stem"]: e["action"] for e in resumed["processed"]}
        self.assertEqual(actions["2026-01"], "adopted")
        self.assertEqual(len(resumed["processed"]), 6)
        self.assertTrue(reconcile.verify(self.root)["ok"])

    # -- input change invalidation --------------------------------------
    def test_input_mutation_invalidates_only_changed_item(self):
        reconcile.generate(self.root)
        reconcile.process(self.root)
        baseline = {s: self.out(s).read_bytes() for s in [f"2026-0{i}" for i in range(1, 7)]}

        mut = reconcile.mutate(self.root, stem="2026-01")
        self.assertEqual(mut["action"], "modified")
        self.assertNotEqual(mut["old_sha256"], mut["new_sha256"])

        st = reconcile.status(self.root)
        self.assertEqual(st["state_counts"], {"current": 5, "stale": 1})
        self.assertEqual({i["stem"]: i["state"] for i in st["items"]}["2026-01"], "stale")
        v = reconcile.verify(self.root)
        self.assertFalse(v["ok"])
        self.assertEqual(v["failures"], [{"stem": "2026-01", "reason": "stale_input"}])

        res = reconcile.process(self.root)
        self.assertEqual([e["stem"] for e in res["processed"]], ["2026-01"])
        self.assertEqual(res["processed"][0]["revision"], 2)
        self.assertEqual(len(res["skipped"]), 5)
        rec = self.state()["items"]["2026-01"]
        self.assertEqual(rec["revision"], 2)
        self.assertIn("invalidated_from", rec)
        r101 = self.by_key("2026-01", "101")[0]
        self.assertEqual(
            (r101["status"], r101["diff"], r101["settlement_amount"]),
            ("AMOUNT_MISMATCH", "-1.00", "121.00"),
        )
        self.assertTrue(reconcile.verify(self.root)["ok"])
        # Untouched outputs unchanged.
        self.assertEqual(self.out("2026-02").read_bytes(), baseline["2026-02"])

        # Restore pristine input -> stale again, recompute back to baseline.
        rest = reconcile.mutate(self.root, stem="2026-01", restore=True)
        self.assertEqual(rest["action"], "restored")
        self.assertEqual(reconcile.status(self.root)["state_counts"], {"current": 5, "stale": 1})
        res2 = reconcile.process(self.root)
        self.assertEqual([e["stem"] for e in res2["processed"]], ["2026-01"])
        self.assertEqual(self.state()["items"]["2026-01"]["revision"], 3)
        for stem, data in baseline.items():
            self.assertEqual(self.out(stem).read_bytes(), data, stem)
        self.assertTrue(reconcile.verify(self.root)["ok"])

        with self.assertRaises(ValueError):
            reconcile.mutate(self.root, stem="no-such-stem")

    # -- never overwrite foreign / modified user data -------------------
    def test_foreign_output_not_overwritten_and_state_is_durable(self):
        reconcile.generate(self.root)
        outdir = self.demo() / "output"
        outdir.mkdir(parents=True, exist_ok=True)
        foreign = outdir / "2026-02.csv"
        foreign.write_text("user,data\n1,keep me\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            reconcile.process(self.root)
        self.assertIn("Refusing to overwrite", str(ctx.exception))
        # Earlier item was durably committed; foreign file is untouched.
        self.assertEqual(foreign.read_text(encoding="utf-8"), "user,data\n1,keep me\n")
        self.assertEqual(sorted(self.state()["items"]), ["2026-01"])
        self.assertTrue(self.out("2026-01").is_file())
        self.assertIn("error", self.state()["runs"][-1])

        foreign.unlink()
        res = reconcile.process(self.root)
        self.assertEqual(
            [e["stem"] for e in res["processed"]],
            ["2026-02", "2026-03", "2026-04", "2026-05", "2026-06"],
        )
        self.assertEqual(self.state()["items"]["2026-02"]["revision"], 1)
        self.assertTrue(reconcile.verify(self.root)["ok"])

    # -- tampered output / state rejection and repair -------------------
    def test_tampered_output_and_state_rejected(self):
        reconcile.generate(self.root)
        reconcile.process(self.root)

        mut = reconcile.mutate(self.root, stem="2026-03", kind="output")
        self.assertEqual(mut["action"], "tampered")
        self.assertIn("TAMPERED", self.out("2026-03").read_text(encoding="utf-8"))
        st = reconcile.status(self.root)
        self.assertEqual({i["stem"]: i["state"] for i in st["items"]}["2026-03"], "modified")
        v = reconcile.verify(self.root)
        self.assertFalse(v["ok"])
        reasons = {(f["stem"], f["reason"]) for f in v["failures"]}
        self.assertIn(("2026-03", "output_modified"), reasons)
        self.assertIn(("2026-03", "oracle_mismatch"), reasons)
        tampered = self.out("2026-03").read_bytes()

        # Processing refuses to silently overwrite the modified output.
        with self.assertRaises(ValueError):
            reconcile.process(self.root)
        self.assertEqual(self.out("2026-03").read_bytes(), tampered)
        # --repair rewrites only the tampered item.
        res = reconcile.process(self.root, repair=True)
        self.assertEqual([e["stem"] for e in res["processed"]], ["2026-03"])
        self.assertEqual(len(res["skipped"]), 5)
        self.assertTrue(reconcile.verify(self.root)["ok"])

        # Tampering state alone is also rejected by the independent oracle.
        sp = self.demo() / ".state" / "state.json"
        original = sp.read_text(encoding="utf-8")
        data = json.loads(original)
        data["items"]["2026-02"]["output_sha256"] = "0" * 64
        sp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        v2 = reconcile.verify(self.root)
        self.assertFalse(v2["ok"])
        self.assertIn({"stem": "2026-02", "reason": "state_hash_mismatch"}, v2["failures"])
        sp.write_text(original, encoding="utf-8")
        self.assertTrue(reconcile.verify(self.root)["ok"])

    def test_mutate_output_chinese_header_file(self):
        reconcile.generate(self.root)
        reconcile.process(self.root)
        mut = reconcile.mutate(self.root, stem="2026-01", kind="output")
        self.assertEqual(mut["file"], "output/2026-01.csv")
        with self.assertRaises(ValueError):
            reconcile.mutate(self.root, stem="2026-01", kind="output", restore=True)
        with self.assertRaises(ValueError):
            reconcile.mutate(self.root, stem="2026-01", kind="bogus")

    # -- malformed input, deleted input, orphan state -------------------
    def test_malformed_input_fails_but_keeps_prior_progress(self):
        reconcile.generate(self.root)
        bad = self.demo() / "inputs" / "2026-07.sales.csv"
        bad.write_text(
            "txn_id,date,channel,amount\n7001,2026-07-01,线上,not-a-number\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError) as ctx:
            reconcile.process(self.root)
        self.assertIn("invalid amount", str(ctx.exception))
        # Items before the bad one were committed durably.
        self.assertEqual(sorted(self.state()["items"]), [f"2026-0{i}" for i in range(1, 7)])
        self.assertFalse(self.out("2026-07").exists())
        bad.unlink()
        self.assertTrue(reconcile.verify(self.root)["ok"])

    def test_deleted_input_reported_as_orphan(self):
        reconcile.generate(self.root)
        reconcile.process(self.root)
        (self.demo() / "inputs" / "2026-06.sales.csv").unlink()
        st = reconcile.status(self.root)
        self.assertEqual(st["orphan_state"], ["2026-06"])
        v = reconcile.verify(self.root)
        self.assertFalse(v["ok"])
        self.assertIn({"stem": "2026-06", "reason": "orphan_state"}, v["failures"])
        self.assertEqual(v["checked"], 5)

    # -- CLI registration and cross-process durability ------------------
    def test_cli_registration_flow(self):
        p = self.parser()

        def run(*argv):
            args = p.parse_args(["--root", str(self.root), "batch", *argv])
            return args.func(args)

        self.assertTrue(run("generate")["created"])
        self.assertEqual(run("status")["state_counts"], {"pending": 6})
        r1 = run("process", "--interrupt-after", "1")
        self.assertTrue(r1["interrupted"])
        self.assertEqual(r1["interrupted_at"], "2026-01")
        r2 = run("process")
        self.assertFalse(r2["interrupted"])
        self.assertEqual(r2["pending"], [])
        self.assertTrue(run("verify")["ok"])
        self.assertEqual(run("mutate", "--stem", "2026-04", "--kind", "output")["action"], "tampered")
        self.assertFalse(run("verify")["ok"])
        self.assertEqual([e["stem"] for e in run("process", "--repair")["processed"]], ["2026-04"])
        self.assertTrue(run("verify")["ok"])
        self.assertEqual(run("mutate", "--stem", "2026-01", "--restore")["action"], "restored")
        self.assertEqual(run("process")["pending"], [])
        self.assertTrue(run("verify")["ok"])

    def test_cross_process_interrupt_resume_and_verify(self):
        repo = Path(__file__).resolve().parent.parent
        subroot = self.base / "跨进程"
        subroot.mkdir()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(repo) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUTF8"] = "1"
        script = (
            "import json,sys\n"
            "from pathlib import Path\n"
            "from fom import reconcile as r\n"
            "root=Path(sys.argv[1]); mode=sys.argv[2]\n"
            "if mode=='first':\n"
            "    r.generate(root)\n"
            "    print(json.dumps(r.process(root, interrupt_after=2), ensure_ascii=False))\n"
            "else:\n"
            "    print(json.dumps({'process':r.process(root),'verify':r.verify(root)}, ensure_ascii=False))\n"
        )

        def call(mode):
            cp = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", script, str(subroot), mode],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=90,
            )
            self.assertEqual(cp.returncode, 0, f"stdout={cp.stdout}\nstderr={cp.stderr}")
            return json.loads(cp.stdout.strip().splitlines()[-1])

        first = call("first")
        self.assertTrue(first["interrupted"])
        self.assertEqual(first["interrupted_at"], "2026-02")
        second = call("second")
        self.assertFalse(second["process"]["interrupted"])
        self.assertEqual(second["process"]["pending"], [])
        actions = {e["stem"]: e["action"] for e in second["process"]["processed"]}
        self.assertEqual(actions["2026-02"], "adopted")
        self.assertEqual(second["process"]["skipped"], [{"stem": "2026-01", "reason": "current"}])
        self.assertTrue(second["verify"]["ok"], second["verify"]["failures"])
        self.assertEqual(second["verify"]["rows"], 27)


if __name__ == "__main__":
    unittest.main()
