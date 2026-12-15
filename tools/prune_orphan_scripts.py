#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""删除 TTT-MIX/script 中卡池里没有对应卡片的脚本。

「有对应卡片」= 卡号出现在任一 TTT-MIX/*.cdb 的 datas.id，或被某张卡的 datas.alias
指向（客户端按 alias 取脚本，alias 指向的号即使自己没有 id 行也要留）。
任一 cdb 读不出来就整体中止、一个文件都不删：宁可这轮不清理，也不能因为卡池读空
而把脚本全删掉。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

CARD_RE = re.compile(r"^c(\d+)\.lua$")


class PruneError(RuntimeError):
    """卡池读取失败：整体中止，不删任何文件。"""


def pool_card_ids(cdb_dir: Path, rules: Path | None = None) -> tuple[set[int], int]:
    """卡池里存在的卡号（含 alias 指向的号），以及读过的 cdb 数量。"""
    files = sorted(cdb_dir.glob("*.cdb"))
    if not files:
        raise PruneError(f"{cdb_dir} 下没有 cdb，无法判断脚本有没有对应卡片")
    if rules:
        try:
            config = json.loads(rules.read_text(encoding="utf-8"))
            expected = {Path(p).name for s in config["sections"] for p in s["pools"]}
            expected.update(Path(p).name for p in config["aux"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PruneError(f"读取卡库清单 {rules} 失败：{exc}") from exc
        if not expected:
            raise PruneError("卡库清单为空")
        missing = expected - {f.name for f in files}
        if missing:
            raise PruneError("缺少已登记的卡库：" + "、".join(sorted(missing)))
    ids: set[int] = set()
    for f in files:
        try:
            con = sqlite3.connect(f.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise PruneError(f"{f.name} 完整性检查失败")
                cols = {r[1] for r in con.execute("PRAGMA table_info(datas)")}
                if "id" not in cols:
                    raise PruneError(f"{f.name} 的 datas 表没有 id 列")
                if rules and "alias" not in cols:
                    raise PruneError(f"{f.name} 缺少 alias 列，无法确认脚本引用")
                # 没有 alias 列的库按全 0 处理：那种库里不存在 alias 指向
                sql = "SELECT id, alias FROM datas" if "alias" in cols else "SELECT id, 0 FROM datas"
                rows = con.execute(sql).fetchall()
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise PruneError(f"读取 {f.name} 失败：{exc}") from exc
        if not rows:
            raise PruneError(f"{f.name} 的 datas 表是空的")
        for cid, alias in rows:
            ids.add(int(cid))
            if alias:
                ids.add(int(alias))
    return ids, len(files)


def find_orphans(scripts_dir: Path, ids: set[int]) -> tuple[list[Path], int]:
    """卡池里没有对应卡片的脚本（按卡号排序），以及脚本总数。

    只认 c<数字>.lua；其他 .lua 一律不碰。
    """
    if not scripts_dir.is_dir():
        raise PruneError(f"找不到脚本目录：{scripts_dir}")
    files = [p for p in scripts_dir.iterdir() if p.is_file() and p.suffix == ".lua"]
    orphans = [p for p in files
               if (m := CARD_RE.match(p.name)) and int(m.group(1)) not in ids]
    return sorted(orphans, key=lambda p: int(CARD_RE.match(p.name).group(1))), len(files)


def render(cdb_count, card_count, total, orphans, error=None, dry_run=False) -> str:
    lines = ["## 清理无对应卡片的脚本", ""]
    if error:
        lines += [f"- **未能清理**：{error}", "- 本次没有删除任何脚本，下一轮会重试。"]
        return "\n".join(lines) + "\n"
    lines.append(f"- 卡池 {cdb_count} 个 cdb 共 {card_count} 个卡号（含 alias 指向），"
                 f"`script` 共 {total} 个脚本")
    if orphans:
        action = "预览，未删除" if dry_run else "删除"
        lines.append(f"- {action} {len(orphans)} 个卡池中没有对应卡片的脚本：")
        lines += [f"  - `{p.name}`" for p in orphans]
    else:
        lines.append("- 没有需要清理的脚本。")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="删除卡池中没有对应卡片的脚本")
    ap.add_argument("--scripts-dir", default="TTT-MIX/script")
    ap.add_argument("--cdb-dir", default="TTT-MIX")
    ap.add_argument("--rules", default="tools/lflist-rules.json", help="确认登记的卡库全部在场")
    ap.add_argument("--dry-run", action="store_true", help="列出清理清单，不删除脚本")
    ap.add_argument("--report", help="清理报告")
    ap.add_argument("--result", help="写结果 JSON，供汇总步骤决定 PR 标题")
    ap.add_argument("--probe", action="store_true",
                    help="只查不删，stdout 输出一行 true/false 供门控判断")
    args = ap.parse_args(argv)

    result = {"status": "error", "cdb": 0, "cards": 0, "scripts": 0,
              "orphans": [], "error": None}
    orphans, total = [], 0
    try:
        ids, cdb_count = pool_card_ids(Path(args.cdb_dir), Path(args.rules))
        orphans, total = find_orphans(Path(args.scripts_dir), ids)
        result.update(status="ok", cdb=cdb_count, cards=len(ids), scripts=total,
                      orphans=[p.name for p in orphans])
    except PruneError as exc:
        result["error"] = str(exc)

    if args.probe:
        if result["error"]:
            print(f"[警告] 孤儿脚本探测失败：{result['error']}", file=sys.stderr)
            return 1
        print("true" if orphans else "false")
        return 0

    if not result["error"] and not args.dry_run:
        for p in orphans:
            p.unlink()
    report = render(result["cdb"], result["cards"], total, orphans, result["error"], args.dry_run)
    if args.report:
        Path(args.report).write_bytes(report.encode("utf-8"))  # 报告一律 LF
    if args.result:
        Path(args.result).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(report, end="")
    if result["error"]:
        print(f"[警告] {result['error']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
