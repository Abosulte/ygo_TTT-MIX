import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools.check_upstream_scripts import (
    SOURCE5_HINT,
    changed_scripts,
    diff_lines,
    render_manual,
    source5_ids,
)


def entry(name, kind="modified", diff=(), in_source5=False):
    return {"name": name, "kind": kind, "diff": list(diff), "in_source5": in_source5}


class ChangedScriptsTests(unittest.TestCase):
    def test_only_same_name_scripts(self):
        names = ["c2.lua", "c1.lua", "c10.lua", "c3.lua"]
        base = {"c1.lua": "a", "c2.lua": "b", "c3.lua": "c", "unrelated.lua": "u"}
        head = {"c1.lua": "a", "c2.lua": "B", "c3.lua": "c", "c10.lua": "d",
                "unrelated.lua": "U"}
        got = [(c["name"], c["kind"]) for c in changed_scripts(names, base, head)]
        # 按卡号数值排序；上游改了但本地没有的脚本不出现
        self.assertEqual(got, [("c2.lua", "modified"), ("c10.lua", "added")])

    def test_removed_and_unchanged(self):
        self.assertEqual(changed_scripts(["c1.lua"], {"c1.lua": "a"}, {}),
                         [{"name": "c1.lua", "kind": "removed"}])
        self.assertEqual(changed_scripts(["c1.lua"], {"c1.lua": "a"}, {"c1.lua": "a"}), [])


class DiffTests(unittest.TestCase):
    def test_keeps_lua_comment_lines(self):
        body = diff_lines("local()\n-- old comment\nreturn 1\n", "local()\n-- new comment\nreturn 2\n")
        self.assertIn("--- old comment", body)  # 被删的 Lua 注释行不能当成文件头滤掉
        self.assertIn("@@", body[0])


class ReportTests(unittest.TestCase):
    def test_source5_hint(self):
        manual, detail = render_manual("u/r", "a" * 40, "b" * 40,
                                       [entry("c1.lua", diff=["@@ -1 +1 @@"]), entry("c2.lua")])
        self.assertIn("| `c1.lua` | 修改 |", manual)
        self.assertNotIn(SOURCE5_HINT, manual)
        self.assertEqual(detail, "")

        manual, _ = render_manual("u/r", "a" * 40, "b" * 40,
                                  [entry("c1.lua", diff=["@@ -1 +1 @@"], in_source5=True)])
        self.assertIn(f"**{SOURCE5_HINT}**", manual)
        self.assertIn(f"{SOURCE5_HINT}。", manual)

    def test_truncation_moves_full_diff_to_detail(self):
        diff = diff_lines("\n".join(f"line{i}" for i in range(80)) + "\n",
                          "\n".join(f"new{i}" for i in range(80)) + "\n")
        manual, detail = render_manual("u/r", "a" * 40, "b" * 40, [entry("c1.lua", diff=diff)])
        self.assertIn("已截断", manual)
        self.assertNotIn("new79", manual)
        self.assertIn("new79", detail)

    def test_no_entries(self):
        self.assertEqual(render_manual("u/r", "a" * 40, "b" * 40, []), ("", ""))


class Source5Tests(unittest.TestCase):
    def test_reads_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "5.cdb"
            con = sqlite3.connect(p)
            con.execute("CREATE TABLE datas(id INTEGER PRIMARY KEY)")
            con.execute("INSERT INTO datas VALUES (14878871)")
            con.commit()
            con.close()
            self.assertEqual(source5_ids(p), {14878871})

    def test_missing_file_is_an_error(self):
        with self.assertRaises(Exception):
            source5_ids("no-such.cdb")


if __name__ == "__main__":
    unittest.main()
