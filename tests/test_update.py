import json
import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from tools import update_state
from tools.check_upstream_scripts import render_manual
from tools.update_report import MAX_BYTES, assemble, bounded_report

OLD = {"cards_sha": "1" * 40, "scripts_sha": "a" * 40, "generated_at": "yesterday"}
CARDS = "2" * 40
SCRIPTS = {
    "status": "ok", "upstream": "u/r", "advance": True,
    "base": OLD["scripts_sha"], "head": "b" * 40, "changed": ["c1.lua"],
    "reviews": [{"name": "c1.lua", "kind": "修改", "in_source5": True}],
}


def plan(old=OLD, *, pool=False, adopted=True, scripts=None, pruned=False):
    return update_state.plan(old, CARDS, pool_changed=pool, lflist_hash="digest",
                             adopted=adopted, scripts=scripts or {}, pruned=pruned)


def gate(state=OLD, *, noop=False, scripts=False, orphans=False):
    return update_state.needs_update(state, CARDS, noop=noop, scripts=scripts, orphans=orphans)


class StateTests(unittest.TestCase):
    def test_noop_marker_cannot_suppress_scripts_or_cleanup(self):
        self.assertTrue(gate())
        self.assertFalse(gate(noop=True))
        self.assertTrue(gate(noop=True, scripts=True))
        self.assertTrue(gate(noop=True, orphans=True))

    def test_partial_sync_does_not_skip_next_adoption(self):
        state, batch, _ = plan(pool=True, adopted=False, scripts=SCRIPTS)
        self.assertEqual(state["cards_sha"], CARDS)
        self.assertEqual(state["lflist_sha256"], "digest")
        self.assertTrue(state["adopt_pending"])
        self.assertTrue(gate(state, noop=True))
        self.assertIn("- [ ] `c1.lua` 上游修改（源数卡库）", batch)
        self.assertIn(SCRIPTS["base"] + "..." + SCRIPTS["head"], batch)
        self.assertEqual(state["scripts_sha"], SCRIPTS["head"])
        complete, batch, _ = plan(state)
        self.assertFalse(gate(complete))
        self.assertEqual(batch, "")
        self.assertNotIn("adopt_pending", complete)

    def test_script_only_update_records_reviews_even_if_adoption_off(self):
        state, batch, title = plan(adopted=False, scripts=SCRIPTS)
        self.assertEqual(state["cards_sha"], OLD["cards_sha"])
        self.assertEqual(state["scripts_sha"], SCRIPTS["head"])
        self.assertIn("c1.lua", batch)
        self.assertIn("提醒", title)

    def test_no_card_baseline_change_on_cleanup_or_unrelated_scripts(self):
        state, batch, title = plan(pruned=True, scripts={**SCRIPTS, "advance": False, "changed": []})
        self.assertEqual(state, OLD)
        self.assertFalse(batch)
        self.assertIn("清理", title)

    def test_failed_check_keeps_baseline_even_when_pool_changes(self):
        state, batch, _ = plan(pool=True, scripts={**SCRIPTS, "status": "error"})
        self.assertEqual(state["cards_sha"], CARDS)
        self.assertEqual(state["scripts_sha"], OLD["scripts_sha"])
        self.assertFalse(batch)

    def test_first_baseline_and_reset_are_not_reminders(self):
        for note, old in (("created", {}), ("reset", OLD)):
            state, batch, title = plan(old, scripts={
                **SCRIPTS, "note": note, "base": old.get("scripts_sha", ""), "changed": []})
            self.assertFalse(batch)
            self.assertNotIn("提醒", title)
            self.assertEqual(state["scripts_sha"], SCRIPTS["head"])

    def test_stale_or_incomplete_review_cannot_advance(self):
        for override in ({"base": "c" * 40}, {"reviews": []}, {"head": "d" * 40 + "\n"}):
            with self.assertRaises(ValueError):
                plan(scripts={**SCRIPTS, **override})

    def test_closed_items_survive_and_noop_does_not_rewrite_state(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            root = Path(tmp)
            (root / "TTT-MIX").mkdir()
            (root / "TTT-MIX/lflist.conf").write_bytes(b"!test\n")
            state, reviews = root / "state", root / "reviews"
            state.write_text(json.dumps(OLD))
            reviews.write_text("- [x] c0.lua\n")
            (root / "prune-result.json").write_text('{"status":"ok","orphans":[]}')
            result = root / "scripts-result.json"
            result.write_text(json.dumps(SCRIPTS, ensure_ascii=False), encoding="utf-8")
            with (patch.multiple(update_state, STATE=state, REVIEWS=reviews),
                  patch("builtins.print"),
                  patch.dict(os.environ, ADOPTED="true"),
                  patch("tools.update_state.subprocess.check_output") as status):
                status.side_effect = [b"", b" M tools/script-review.md"]
                self.assertEqual(update_state.record(root, CARDS)["noop"], "false")
                first = state.read_bytes(), reviews.read_bytes()
                result.write_text('{"status":"ok","advance":false}')
                status.side_effect = [b"", b""]
                self.assertEqual(update_state.record(root, CARDS)["noop"], "true")
                self.assertEqual((state.read_bytes(), reviews.read_bytes()), first)
                self.assertIn("- [x] c0.lua", reviews.read_text(encoding="utf-8"))
                self.assertEqual(reviews.read_text(encoding="utf-8").count("c1.lua"), 1)
                status.side_effect = [b"", b"?? TTT-MIX/pics/1.jpg"]
                self.assertEqual(update_state.record(root, CARDS)["noop"], "false")


class ReportTests(unittest.TestCase):
    def test_missing_reviews_keeps_failure_report(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            reports = Path("reports")
            reports.mkdir()
            (reports / "scripts.md").write_text("未能检查上游脚本", encoding="utf-8")
            body = assemble(reports, "url", "")
            self.assertIn("未能检查上游脚本", body)
            self.assertIn("步骤未运行，没有生成报告", body)
            self.assertNotIn("待核对", body)

    def test_report_counts_only_open_reviews(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("tools").mkdir()
            Path("tools/script-review.md").write_text("- [x] c1.lua\n- [ ] c2.lua\n", encoding="utf-8")
            self.assertIn("有 1 项上游脚本待核对", assemble(Path(tmp), "url", ""))

    def test_small_report_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(bounded_report(["一\n", "二"], root, "url"), "一\n\n二\n")
            self.assertFalse(list(root.iterdir()))

    def test_large_report_keeps_full_text_and_link(self):
        changes = [{"name": f"c{i}.lua", "diff": ["@@", "-" + "旧" * 100, "+" + "新" * 100],
                    "kind": "modified", "in_source5": False} for i in range(527)]
        manual, detail = render_manual("u/r", "a" * 40, "b" * 40, changes)
        self.assertIn("c526.lua", detail)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            url = "https://example.invalid/actions/runs/1"
            body = bounded_report([manual, "## 卡片同步\n" + "字" * 30000,
                                   "## 禁限表重建\n无新增"], root, url)
            self.assertLessEqual(len(body.encode("utf-8")), MAX_BYTES)
            self.assertIn(url, body)
            self.assertIn("detail-report.md", body)
            self.assertIn("无新增", body)
            full = (root / "detail-report.md").read_text(encoding="utf-8")
            self.assertIn("c526.lua", full)
            self.assertIn("字" * 30000, full)
