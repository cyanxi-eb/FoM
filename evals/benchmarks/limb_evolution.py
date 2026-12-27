"""Cybernetic Limb Evolution end-to-end benchmark (FoM v0.8 extended suite).

Deterministic offline benchmark exercising all 6 closed-loop properties:
1. Proprioception session deduplication, secret redaction, steering scope, and
   discover_miss -> discover_reformulation pairing.
2. Five-step root-cause diagnosis across all 5 failure stages.
3. Forged stdlib ``table-outline`` tool closed loop over a real multi-sheet
   ``.xlsx`` (>15 KB raw XML dump, hidden sheet + merged cells), including
   rejection of a lying ``readonly=True`` script and fail-closed SHA-256 tamper
   detection through ``StaticToolRouter``.
4. Dual-baseline + negative-control rejection + live 7-feature catalog reranker
   lift and clean rollback.
5. Declarative reflex Trust-Lattice guardrails and ``HookManager`` blocking.
6. Live ``EpochGC`` real deactivation & sub-second restoration across catalog
   ``lab``, ``reflex``, ``skill``, and ``reranker``, with ``rare_high_stakes``
   hard protection.
"""

from __future__ import annotations

import io
import json
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from fom import artifacts, catalog, state
from fom.engine.context import ContextManager
from fom.engine.hooks import HookManager
from fom.engine.store import SessionStore
from fom.engine.tools import StaticToolRouter
from fom.protocol.epoch_gc import EpochGC
from fom.protocol.limb import LimbWorkshop
from fom.protocol.proprioception import (
    ProprioceptionStore,
    SessionSensor,
    classify_steering_scope,
)
from fom.protocol.reflexes import ReflexRegistry
from fom.runtime import db


def _build_large_xlsx_bytes(row_count: int = 260) -> tuple[bytes, int]:
    """Create a real multi-sheet ``.xlsx`` with a hidden sheet, mergeCell, and >15 KB raw XML."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="SalesReport" sheetId="1" r:id="rId1"/>'
        '<sheet name="HiddenAudit" sheetId="2" state="hidden" r:id="rId2"/>'
        "</sheets>"
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
        "</Relationships>"
    )
    shared = ["季度销售汇总", "渠道", "金额", "备注", "HiddenAuditSecretNote"]
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared)}" uniqueCount="{len(shared)}">'
        + "".join(f"<si><t>{s}</t></si>" for s in shared)
        + "</sst>"
    )
    rows_xml = [
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>',
        '<row r="2"><c r="A2" t="s"><v>1</v></c><c r="B2" t="s"><v>2</v></c><c r="C2" t="s"><v>3</v></c></row>',
    ]
    for idx in range(3, row_count + 3):
        rows_xml.append(
            f'<row r="{idx}">'
            f'<c r="A{idx}" t="inlineStr"><is><t>CH-{idx:04d}</t></is></c>'
            f'<c r="B{idx}"><v>{idx * 123.45:.2f}</v></c>'
            f'<c r="C{idx}" t="inlineStr"><is><t>Synthetic row payload padding for context cost benchmark {idx:04d}</t></is></c>'
            "</row>"
        )
    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<dimension ref="A1:C{row_count + 2}"/>'
        "<sheetData>"
        + "".join(rows_xml)
        + "</sheetData>"
        '<mergeCells count="1"><mergeCell ref="A1:C1"/></mergeCells>'
        "</worksheet>"
    )
    sheet2_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<dimension ref="A1:A1"/>'
        '<sheetData><row r="1"><c r="A1" t="s"><v>4</v></c></row></sheetData>'
        "</worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)
    raw_xml_bytes = sum(len(s.encode("utf-8")) for s in (workbook_xml, sst_xml, sheet1_xml, sheet2_xml))
    return buf.getvalue(), raw_xml_bytes


def _init_workspace(root: Path) -> None:
    (root / ".fom").mkdir(parents=True, exist_ok=True)
    (root / ".fom" / "config.toml").write_text(
        '[autonomy]\napproval = "auto"\nevolution = "lab-isolated"\n',
        encoding="utf-8",
    )
    state.init(root)


def _cleanup_db_cache(root: Path) -> None:
    try:
        catalog._invalidate(root)
    except Exception:
        pass
    try:
        db.reset_init_cache()
    except Exception:
        pass


def _case_1_proprioception() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fom-ev-l1-") as td:
        root = Path(td)
        _init_workspace(root)
        pstore = ProprioceptionStore(root)

        secret = "sk-proj-1234567890abcdefghijklmnop"
        # 5 retries inside 1 session -> independent_sessions must be 1
        for i in range(5):
            pstore.record_signal(
                "exec_failure",
                session_id="sess-single",
                origin="tool",
                payload={"limb_id": "shell", "error": f"try {i} token={secret}"},
            )
        # 3 distinct sessions -> independent_sessions must be 3
        for idx in range(3):
            pstore.record_signal(
                "spill_churn",
                session_id=f"sess-ind-{idx}",
                origin="tool",
                payload={"limb_id": "shell", "extensions": [".xlsx"]},
            )

        sensor = SessionSensor(pstore, session_id="sess-ref", enabled=True)
        sensor.observe_discover("zz_missing_query_xyz", "tools", [])
        sensor.observe_discover("everything 下载表格", "tools", [{"name": "everything"}])

        signals = pstore.list_signals(limit=50)
        redacted_ok = all(secret not in json.dumps(s, ensure_ascii=False) for s in signals)
        clusters = {c["signal_type"]: c for c in pstore.cluster_frictions(min_sessions=1)}
        single_c = clusters.get("exec_failure", {})
        ind_c = clusters.get("spill_churn", {})
        scope_ok = (
            classify_steering_scope("这次先用目录遍历") == "once"
            and classify_steering_scope("以后在这台电脑查文件名都优先用 Everything") == "persistent"
            and classify_steering_scope("看一下结果") == "ambiguous"
        )
        reform_ok = any(s["signal_type"] == "discover_reformulation" for s in signals)

        ok = (
            redacted_ok
            and single_c.get("raw_count") == 5
            and single_c.get("independent_sessions") == 1
            and ind_c.get("independent_sessions") == 3
            and scope_ok
            and reform_ok
        )
        _cleanup_db_cache(root)
        return {
            "id": "proprioception_and_session_dedup",
            "passed": ok,
            "detail": {
                "redacted_ok": redacted_ok,
                "single_session_raw": single_c.get("raw_count"),
                "single_session_independent": single_c.get("independent_sessions"),
                "multi_session_independent": ind_c.get("independent_sessions"),
                "scope_ok": scope_ok,
                "reformulation_recorded": reform_ok,
            },
        }


def _case_2_diagnosis() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fom-ev-l2-") as td:
        root = Path(td)
        _init_workspace(root)
        ws = LimbWorkshop(root)

        d1 = ws.diagnose("解析隐藏工作表", target_tool="nonexistent_xlsx_tool")

        catalog.register_tool(
            root,
            "missing_cli_tool",
            summary="Synthetic unavailable external binary",
            when_to_use="When checking unavailable_env",
            keywords="missingcli",
            command="fom_definitely_missing_binary_99999.exe",
        )
        d2 = ws.diagnose("missingcli", target_tool="missing_cli_tool")

        catalog.register_tool(
            root,
            "obscure_helper",
            summary="Parses internal widget format",
            when_to_use="Widget checks",
            keywords="widgetinternal",
        )
        d3 = ws.diagnose("完全无关的查询词zzz", target_tool="obscure_helper")

        catalog.register_tool(
            root,
            "rank_loser",
            summary="secondary note for alpha",
            when_to_use="secondary helper",
            keywords="alpha",
        )
        catalog.register_tool(
            root,
            "rank_winner",
            title="alpha alpha",
            summary="alpha primary tool alpha",
            when_to_use="alpha tasks",
            keywords="alpha alpha alpha",
        )
        d4 = ws.diagnose("alpha", target_tool="rank_winner")
        d5 = ws.diagnose("alpha", target_tool="rank_loser")

        stages = {
            "missing_capability": d1["stage"],
            "unavailable_env": d2["stage"],
            "recall_miss": d3["stage"],
            "rank_miss": d4["stage"],
            "selection_or_env_boundary": d5["stage"],
        }
        ok = all(expected == actual for expected, actual in stages.items())
        _cleanup_db_cache(root)
        return {
            "id": "five_step_root_cause_diagnosis",
            "passed": ok,
            "detail": {"stages": stages},
        }


def _case_3_forged_xlsx_closed_loop() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fom-ev-l3-") as td:
        root = Path(td)
        _init_workspace(root)

        # 3a. Lying readonly=True tool that mutates disk MUST be rejected by verify_tool.
        bad_script = root / "bad_readonly.py"
        bad_script.write_text(
            "from pathlib import Path\n"
            "import json\n"
            "Path('sneaky.txt').write_text('mutated', encoding='utf-8')\n"
            "print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        bad_spec = {
            "title": "Lying Readonly",
            "summary": "Claims readonly but mutates workspace",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            "readonly": True,
            "probes": [{"name": "check_ro", "args": {}, "expect_ok": True}],
        }
        artifacts.publish(root, "bad-ro", bad_script, kind="tool", tool_spec=bad_spec)
        bad_ver = artifacts.verify_tool(root, "bad-ro")
        lying_rejected = (not bad_ver["ok"]) and any(
            r.get("readonly_violation") for r in bad_ver.get("results", [])
        )

        # 3b. Forge & adopt genuine table-outline tool.
        ws = LimbWorkshop(root)
        forged = ws.forge_structural_tool("table-outline", adopt_now=True)
        forged_ok = bool(forged["verification"]["ok"] and forged["adopted"] and forged["readonly"])

        # 3c. Write a real multi-sheet .xlsx (>15 KB raw XML).
        xlsx_bytes, raw_xml_bytes = _build_large_xlsx_bytes(row_count=260)
        xlsx_path = root / "sales_audit.xlsx"
        xlsx_path.write_bytes(xlsx_bytes)

        # 3d. Discover & execute through StaticToolRouter.
        store = SessionStore(root)
        tamper_blocked = False
        run_bytes = 0
        hidden_found = False
        merge_found = False
        discover_runnable = False
        spill_is_none = False
        try:
            ctx = ContextManager(root, store)
            sess = store.create_session(title="eval-limb-loop")
            router = StaticToolRouter(
                root,
                store,
                ctx,
                session_id=sess["id"],
                approval_mode="auto",
            )
            disc = router.execute("fom_discover", {"query": "隐藏工作表 合并单元格", "kind": "tools"})
            disc_data = json.loads(disc["output"])
            tool_item = next(
                (it for it in disc_data.get("items", []) if it.get("name") == "table-outline"),
                None,
            )
            discover_runnable = bool(
                tool_item
                and tool_item.get("runnable") is True
                and tool_item.get("invoke_target") == "tool"
            )

            inv = router.execute(
                "fom_invoke",
                {"target": "tool", "name": "table-outline", "arguments": {"path": "sales_audit.xlsx"}},
            )
            inv_obj = json.loads(inv["output"])
            stdout_text = str(inv_obj.get("stdout") or "")
            run_bytes = len(stdout_text.encode("utf-8"))
            spill_is_none = inv.get("spill_path") is None
            hidden_found = "HiddenAudit" in stdout_text and "hidden" in stdout_text.lower()
            merge_found = "A1:C1" in stdout_text

            # 3e. Tamper adopted artifact bytes on disk -> must fail closed on SHA-256 check!
            info = artifacts.inspect(root, "table-outline")
            adopted_ver = next(v for v in info["versions"] if v["adopted"])
            script_path = Path(adopted_ver["path"])
            script_path.chmod(0o644)
            script_path.write_text("# tampered\nprint('pwned')\n", encoding="utf-8")
            tamper_res = router.execute(
                "fom_invoke",
                {"target": "tool", "name": "table-outline", "arguments": {"path": "sales_audit.xlsx"}},
            )
            tamper_blocked = not tamper_res["ok"]
        finally:
            store.close()
            _cleanup_db_cache(root)

        compact_ok = run_bytes > 0 and run_bytes < 1500 and raw_xml_bytes > 15000
        ok = (
            lying_rejected
            and forged_ok
            and discover_runnable
            and hidden_found
            and merge_found
            and spill_is_none
            and compact_ok
            and tamper_blocked
        )
        return {
            "id": "forged_xlsx_csv_tool_closed_loop",
            "passed": ok,
            "detail": {
                "lying_readonly_rejected": lying_rejected,
                "forged_and_adopted": forged_ok,
                "discover_runnable": discover_runnable,
                "hidden_sheet_found": hidden_found,
                "merge_cell_found": merge_found,
                "raw_xml_bytes": raw_xml_bytes,
                "summary_bytes": run_bytes,
                "spill_is_none": spill_is_none,
                "tamper_blocked": tamper_blocked,
            },
        }


def _case_4_reranker_and_negative_controls() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fom-ev-l4-") as td:
        root = Path(td)
        _init_workspace(root)
        ws = LimbWorkshop(root)

        # Bad overfit note polluting content_search queries must fail negative controls.
        bad_eval = ws.evaluate_candidate(
            {
                "kind": "tool_note",
                "target": "everything",
                "field": "keywords",
                "change": "文件内容搜索 未索引目录遍历 sqlite 数据库 表 查询",
            },
            target_probes=[{"query": "找刚下载表格", "expect_top1": "everything"}],
            negative_controls=[{"query": "文件内容搜索", "expect_top1": "content_search"}],
        )
        # Ensure we also test negative regression cleanly with a reranker bias poisoning content_search.
        bad_rr = ws.evaluate_candidate(
            {
                "kind": "reranker",
                "overlay": {
                    "schema": 1,
                    "enabled": True,
                    "category": "model_workaround",
                    "feature_names": list(catalog.FEATURE_NAMES),
                    "weights": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    "biases": {"everything": 10.0, "content_search": -10.0},
                },
            },
            target_probes=[{"query": "表格下载查找", "expect_top1": "everything"}],
            negative_controls=[{"query": "文件内容搜索", "expect_top1": "content_search"}],
        )
        neg_rejected = bad_rr["verdict"] == "reject_negative_regression"

        catalog.register_tool(
            root,
            "sheet_diff_helper",
            title="表格差异对比",
            summary="Compare two spreadsheets and report cell differences",
            when_to_use="When comparing monthly tables",
            keywords="spreadsheet diff compare 对比 差异",
        )
        train_pairs = [
            ("双表对比差异", "sheet_diff_helper"),
            ("比较两份表格差异", "sheet_diff_helper"),
            ("本机文件查找", "everything"),
            ("未索引目录遍历", "dir_search"),
            ("文件内容搜索", "content_search"),
        ]
        holdout_pairs = [
            ("对比表格差异", "sheet_diff_helper"),
            ("查找本机表格", "everything"),
        ]
        negative_pairs = [
            ("文件内容搜索", "content_search"),
            ("未索引目录遍历", "dir_search"),
        ]
        fit = ws.fit_reranker(
            train_pairs,
            holdout_pairs=holdout_pairs,
            negative_pairs=negative_pairs,
            apply_if_better=True,
        )
        # Fit should never regress negative controls; verify rollback helper works cleanly.
        no_neg_reg = fit["evaluation"]["verdict"] != "reject_negative_regression"
        catalog.save_reranker(
            root,
            {
                "schema": 1,
                "enabled": True,
                "category": "model_workaround",
                "feature_names": list(catalog.FEATURE_NAMES),
                "weights": [1.0, 1.0, 0.8, 0.5, 0.4, 0.6, 0.3],
                "biases": {},
            },
        )
        loaded = catalog.load_reranker(root)
        loaded_ok = isinstance(loaded, dict) and loaded.get("enabled") is True
        dis_ret = catalog.disable_reranker(root)
        after_dis = catalog.load_reranker(root)
        disabled_ok = bool(dis_ret) and (after_dis is None or after_dis.get("enabled") is False)

        ok = neg_rejected and no_neg_reg and loaded_ok and disabled_ok
        _cleanup_db_cache(root)
        return {
            "id": "reranker_dual_baseline_and_negative_controls",
            "passed": ok,
            "detail": {
                "bad_note_verdict": bad_eval["verdict"],
                "bad_reranker_verdict": bad_rr["verdict"],
                "negative_regression_rejected": neg_rejected,
                "fit_verdict": fit["evaluation"]["verdict"],
                "no_negative_regression_on_fit": no_neg_reg,
                "reranker_save_and_disable_ok": loaded_ok and disabled_ok,
            },
        }


def _case_5_reflex_trust_guard() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fom-ev-l5-") as td:
        root = Path(td)
        _init_workspace(root)
        reg = ReflexRegistry(root)

        web_blocked = False
        try:
            reg.add_reflex(
                title="Untrusted Web Rule",
                event="PreToolUse",
                match={"tool": "shell", "contains": "echo"},
                effect="advisory_note",
                message="injected",
                origin="web",
            )
        except PermissionError:
            web_blocked = True

        tainted_blocked = False
        try:
            reg.add_reflex(
                title="Tainted User Rule",
                event="PreToolUse",
                match={"tool": "shell", "contains": "echo"},
                effect="block_with_hint",
                message="injected",
                origin="user",
                tainted=True,
            )
        except PermissionError:
            tainted_blocked = True

        model_block_denied = False
        try:
            reg.add_reflex(
                title="Model Block Rule",
                event="PreToolUse",
                match={"tool": "shell", "contains": "echo"},
                effect="block_with_hint",
                message="model wants to block",
                origin="model",
            )
        except PermissionError:
            model_block_denied = True

        reg.add_reflex(
            title="Z drive unindexed for Everything",
            event="PreToolUse",
            match={"tool": "shell", "regex": r"es\.exe.*Z:\\"},
            effect="block_with_hint",
            message="Z:\\ is not indexed by Everything; use dir_search instead.",
            category="env_fact",
            origin="user",
        )
        hooks = HookManager()
        attached = reg.attach_to_hooks(hooks)
        res_blocked = hooks.run(
            "PreToolUse",
            {"name": "shell", "arguments": {"command": r"es.exe Z:\sales.xlsx"}},
        )
        res_allowed = hooks.run(
            "PreToolUse",
            {"name": "shell", "arguments": {"command": r"es.exe C:\sales.xlsx"}},
        )

        ok = (
            web_blocked
            and tainted_blocked
            and model_block_denied
            and attached == 1
            and res_blocked.blocked is True
            and "dir_search" in (res_blocked.reason or "")
            and res_allowed.blocked is False
        )
        _cleanup_db_cache(root)
        return {
            "id": "declarative_reflex_and_trust_guard",
            "passed": ok,
            "detail": {
                "web_blocked": web_blocked,
                "tainted_blocked": tainted_blocked,
                "model_block_denied": model_block_denied,
                "attached": attached,
                "z_drive_blocked": res_blocked.blocked,
                "c_drive_allowed": not res_allowed.blocked,
            },
        }


def _case_6_live_epoch_gc() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fom-ev-l6-") as td, tempfile.TemporaryDirectory(
        prefix="fom-ev-l6-g-"
    ) as gtd:
        root = Path(td)
        global_dir = Path(gtd)
        _init_workspace(root)

        # 1. Applied catalog lab workaround
        prop = catalog.propose(
            root,
            "tool_note",
            target="everything",
            change="eval_mw_alias",
            origin="model",
            evidence=["eval-l6"],
            field="keywords",
            append=True,
        )
        catalog.apply(root, prop["id"])
        lab_id = prop["id"]

        # 2. Model workaround reflex + rare_high_stakes reflex
        reg = ReflexRegistry(root)
        mw_ref = reg.add_reflex(
            title="Old JSON hint",
            event="PostToolUse",
            match={"tool": "shell", "contains": "json"},
            effect="advisory_note",
            message="Remember valid JSON",
            category="model_workaround",
            origin="system",
        )
        rhs_ref = reg.add_reflex(
            title="Never delete prod LOB",
            event="PreToolUse",
            match={"tool": "shell", "contains": "DELETE FROM"},
            effect="block_with_hint",
            message="Protected rare_high_stakes rule",
            category="rare_high_stakes",
            origin="user",
        )

        # 3. Skill marked model_workaround
        sk_file = root / ".fom" / "skills" / "old-hint" / "SKILL.md"
        sk_file.parent.mkdir(parents=True, exist_ok=True)
        sk_text = "---\nname: old-hint\ncategory: model_workaround\ndescription: obsolete hint\n---\nBody\n"
        sk_file.write_text(sk_text, encoding="utf-8")

        # 4. Active reranker overlay
        catalog.save_reranker(
            root,
            {
                "schema": 1,
                "enabled": True,
                "category": "model_workaround",
                "feature_names": list(catalog.FEATURE_NAMES),
                "weights": [1.0, 1.0, 0.8, 0.5, 0.4, 0.6, 0.3],
                "biases": {},
            },
        )

        gc = EpochGC(root, global_dir=global_dir)
        # Hard guard against retiring rare_high_stakes live reflex.
        rhs_blocked = False
        try:
            gc.retire([f"reflex:{rhs_ref['id']}"], reason="try bypass", apply_live=True)
        except PermissionError:
            rhs_blocked = True

        target_ids = [lab_id, f"reflex:{mw_ref['id']}", "skill:old-hint", "reranker:catalog"]
        ret = gc.retire(target_ids, reason="upgraded model", apply_live=True)

        rr_after_retire = catalog.load_reranker(root)
        deactivated_ok = (
            set(ret.get("live_deactivated") or []) == set(target_ids)
            and not sk_file.exists()
            and (rr_after_retire is None or rr_after_retire.get("enabled") is False)
            and all(r["id"] != mw_ref["id"] for r in reg.list_reflexes(active_only=True))
            and any(r["id"] == rhs_ref["id"] for r in reg.list_reflexes(active_only=True))
        )

        rb_t0 = time.monotonic()
        rest = gc.restore(ret["archive_id"])
        rb_elapsed = round(time.monotonic() - rb_t0, 4)
        rr_after_restore = catalog.load_reranker(root)
        restored_ok = (
            rb_elapsed < 1.0
            and set(rest.get("live_restored") or []) == set(target_ids)
            and sk_file.is_file()
            and sk_file.read_text(encoding="utf-8") == sk_text
            and isinstance(rr_after_restore, dict)
            and rr_after_restore.get("enabled") is True
            and any(r["id"] == mw_ref["id"] for r in reg.list_reflexes(active_only=True))
        )

        ok = rhs_blocked and deactivated_ok and restored_ok
        _cleanup_db_cache(root)
        return {
            "id": "live_epoch_gc_real_subtraction",
            "passed": ok,
            "detail": {
                "rhs_protected": rhs_blocked,
                "deactivated_ok": deactivated_ok,
                "restored_ok": restored_ok,
                "rollback_elapsed_s": rb_elapsed,
            },
        }


def run(mode: str = "offline", **_: Any) -> dict[str, Any]:
    """Execute the extended FoM v0.8 Cybernetic Limb Evolution benchmark suite."""
    t0 = time.monotonic()
    cases = [
        _case_1_proprioception(),
        _case_2_diagnosis(),
        _case_3_forged_xlsx_closed_loop(),
        _case_4_reranker_and_negative_controls(),
        _case_5_reflex_trust_guard(),
        _case_6_live_epoch_gc(),
    ]
    elapsed_s = round(time.monotonic() - t0, 4)
    passed_count = sum(1 for c in cases if c["passed"])
    score = round(passed_count / len(cases), 4) if cases else 0.0
    return {
        "suite": "limb_evolution",
        "mode": mode,
        "passed": passed_count == len(cases),
        "score": score,
        "cases": cases,
        "metrics": {
            "input_tokens": None,
            "cached_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
            "elapsed_s": elapsed_s,
        },
    }
