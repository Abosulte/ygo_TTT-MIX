import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools.prune_orphan_scripts import PruneError, find_orphans, main, pool_card_ids


def run(argv):
    """跑 main 并吞掉它打到 stdout 的报告，免得测试输出被刷屏。"""
    rules = Path(argv[argv.index("--cdb-dir") + 1]) / "rules.json"
    if not rules.exists():
        rules.write_text(json.dumps({"sections": [{"pools": ["1.cdb"]}], "aux": []}))
    with contextlib.redirect_stdout(io.StringIO()):
        return main([*argv, "--rules", str(rules)])


def make_cdb(path: Path, rows, alias=True):
    con = sqlite3.connect(path)
    if alias:
        con.execute("CREATE TABLE datas(id INTEGER PRIMARY KEY, alias INTEGER)")
        con.executemany("INSERT INTO datas VALUES (?,?)", rows)
    else:
        con.execute("CREATE TABLE datas(id INTEGER PRIMARY KEY)")
        con.executemany("INSERT INTO datas VALUES (?)", [(i,) for i, _ in rows])
    con.commit()
    con.close()


def make_scripts(d: Path, names):
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / n).write_text("-- stub\n", encoding="utf-8")


class PoolCardIdsTests(unittest.TestCase):
    def test_includes_alias_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_cdb(root / "1.cdb", [(100, 0), (101, 100)])   # 101 是异画，指向本体 100
            make_cdb(root / "2.cdb", [(200, 0)])
            ids, count = pool_card_ids(root)
            self.assertEqual(ids, {100, 101, 200})
            self.assertEqual(count, 2)

    def test_alias_pointing_outside_pool_is_kept(self):
        # alias 指向的号自己没有 id 行，但客户端按 alias 取脚本，必须算「有卡」
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_cdb(root / "1.cdb", [(40542826, 40542825)])
            ids, _ = pool_card_ids(root)
            self.assertIn(40542825, ids)

    def test_missing_alias_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_cdb(root / "1.cdb", [(1, 0), (2, 0)], alias=False)
            self.assertEqual(pool_card_ids(root)[0], {1, 2})
            rules = root / "rules.json"
            rules.write_text(json.dumps({"sections": [{"pools": ["1.cdb"]}], "aux": []}))
            with self.assertRaisesRegex(PruneError, "alias"):
                pool_card_ids(root, rules)

    def test_no_cdb_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PruneError):
                pool_card_ids(Path(tmp))

    def test_empty_datas_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_cdb(root / "1.cdb", [])
            with self.assertRaises(PruneError):
                pool_card_ids(root)

    def test_broken_cdb_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "1.cdb").write_bytes(b"not a database")
            with self.assertRaises(PruneError):
                pool_card_ids(root)


class FindOrphansTests(unittest.TestCase):
    def test_only_c_number_lua(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            make_scripts(d, ["c1.lua", "c2.lua", "c3.lua", "utility.lua",
                             "c9.lua.bak", "readme.txt"])
            orphans, total = find_orphans(d, {1, 2})
            self.assertEqual([p.name for p in orphans], ["c3.lua"])
            self.assertEqual(total, 4)  # 只数 .lua

    def test_sorted_by_card_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            make_scripts(d, ["c100.lua", "c9.lua", "c20.lua"])
            orphans, _ = find_orphans(d, set())
            self.assertEqual([p.name for p in orphans], ["c9.lua", "c20.lua", "c100.lua"])

    def test_missing_dir_is_an_error(self):
        with self.assertRaises(PruneError):
            find_orphans(Path("no-such-dir"), set())


class MainTests(unittest.TestCase):
    def _sandbox(self, tmp, scripts, rows=((1, 0), (2, 0))):
        root = Path(tmp)
        cdb_dir = root / "TTT-MIX"
        cdb_dir.mkdir()
        make_cdb(cdb_dir / "1.cdb", list(rows))
        scripts_dir = cdb_dir / "script"
        make_scripts(scripts_dir, scripts)
        return root, cdb_dir, scripts_dir

    def test_deletes_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, cdb_dir, scripts_dir = self._sandbox(tmp, ["c1.lua", "c2.lua", "c999.lua"])
            rc = run(["--scripts-dir", str(scripts_dir), "--cdb-dir", str(cdb_dir)])
            self.assertEqual(rc, 0)
            self.assertEqual(sorted(p.name for p in scripts_dir.iterdir()),
                             ["c1.lua", "c2.lua"])

    def test_probe_does_not_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, cdb_dir, scripts_dir = self._sandbox(tmp, ["c1.lua", "c999.lua"])
            rc = run(["--scripts-dir", str(scripts_dir), "--cdb-dir", str(cdb_dir), "--probe"])
            self.assertEqual(rc, 0)
            self.assertTrue((scripts_dir / "c999.lua").exists())

    def test_missing_one_registered_database_deletes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, cdb, scripts = self._sandbox(tmp, ["c999.lua"])
            (cdb / "rules.json").write_text(json.dumps({
                "sections": [{"pools": ["1.cdb"]}], "aux": ["missing.cdb"]}))
            self.assertEqual(run(["--scripts-dir", str(scripts), "--cdb-dir", str(cdb)]), 1)
            self.assertTrue((scripts / "c999.lua").exists())

    def test_dry_run_lists_but_keeps_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, cdb, scripts = self._sandbox(tmp, ["c999.lua"])
            report = root / "preview.md"
            self.assertEqual(run(["--scripts-dir", str(scripts), "--cdb-dir", str(cdb),
                                  "--dry-run", "--report", str(report)]), 0)
            self.assertIn("c999.lua", report.read_text(encoding="utf-8"))
            self.assertTrue((scripts / "c999.lua").exists())

    def test_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, cdb_dir, scripts_dir = self._sandbox(tmp, ["c1.lua", "c999.lua"])
            args = ["--scripts-dir", str(scripts_dir), "--cdb-dir", str(cdb_dir)]
            self.assertEqual(run(args), 0)
            before = sorted(p.name for p in scripts_dir.iterdir())
            self.assertEqual(run(args), 0)
            self.assertEqual(sorted(p.name for p in scripts_dir.iterdir()), before)

    def test_unreadable_cdb_deletes_nothing(self):
        # 读卡池失败时绝不能删：一删就是全部脚本
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdb_dir = root / "TTT-MIX"
            cdb_dir.mkdir()
            (cdb_dir / "1.cdb").write_bytes(b"not a database")
            scripts_dir = cdb_dir / "script"
            make_scripts(scripts_dir, ["c1.lua", "c2.lua"])
            rc = run(["--scripts-dir", str(scripts_dir), "--cdb-dir", str(cdb_dir)])
            self.assertEqual(rc, 1)
            self.assertEqual(sorted(p.name for p in scripts_dir.iterdir()),
                             ["c1.lua", "c2.lua"])

    def test_report_and_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, cdb_dir, scripts_dir = self._sandbox(tmp, ["c1.lua", "c999.lua"])
            report, result = root / "p.md", root / "r.json"
            run(["--scripts-dir", str(scripts_dir), "--cdb-dir", str(cdb_dir),
                 "--report", str(report), "--result", str(result)])
            self.assertIn("`c999.lua`", report.read_text(encoding="utf-8"))
            self.assertIn("c999.lua", result.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
