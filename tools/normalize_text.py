#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把卡库里效果文本的行尾统一成上游格式（CRLF）。

上游 mycard/ygopro-database 的 cards.cdb 里，desc 一律是 CRLF：
实测 zh-CN 22070 处换行全为 CRLF、零纯 LF，ja-JP 同理（48887/0）。
本仓库的卡池却是 CRLF 与 LF 混排——因为正文从上游复制（CRLF），
而追加环境标记的脚本用的是 "\\n\\n★…"，于是每张带标记的卡都成了
「正文 CRLF + 标记 LF」的混合体，同一张卡内还能再混。

本工具只做一件事：把 desc 里所有换行统一成 CRLF。
内容一个字符都不改——写库前会逐卡断言「去掉行尾差异后完全相同」，
不成立就整体中止，绝不把内容变化混进格式统一里。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

CRLF = "\r\n"


def canonical(s: str) -> str:
    """把所有换行折叠成 \\n，用于内容比对。"""
    return s.replace("\r\n", "\n").replace("\r", "\n")


def to_crlf(s: str) -> str:
    """把所有换行统一成 CRLF（\\n / \\r / \\r\\n 一律转）。"""
    return canonical(s).replace("\n", CRLF)


def style_of(s: str) -> str:
    d = s or ""
    crlf = d.count("\r\n")
    lf = d.count("\n") - crlf
    lone_cr = d.count("\r") - crlf
    if not (crlf or lf or lone_cr):
        return "单行"
    if crlf and not lf and not lone_cr:
        return "CRLF"
    if lf and not crlf and not lone_cr:
        return "LF"
    if lone_cr and not crlf and not lf:
        return "CR"
    return "混合"


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def main() -> int:
    ap = argparse.ArgumentParser(description="统一卡库效果文本的行尾为 CRLF")
    ap.add_argument("--rules", required=True, help="tools/lflist-rules.json")
    ap.add_argument("--report")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--samples", type=int, default=8,
                    help="每个库在报告里列出几张样本（默认 8）")
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    names = rules.get("text_normalize") or []
    targets = [(rules_path.parent / p).resolve() for p in names]
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 text_normalize（待统一的 cdb 清单）")
    for p in targets:
        if not p.is_file():
            sys.exit(f"[错误] 找不到卡库文件 {p}")

    report: list[str] = []
    rows_detail: list[tuple[str, int, str, str, str]] = []  # 文件, 卡号, 卡名, 原风格, 现风格
    totals = {"changed": 0, "checked": 0}

    for target in targets:
        con = connect(target)
        try:
            has_texts = con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='texts'"
            ).fetchone()[0]
            if not has_texts:
                report.append(f"- {target.name}：没有 texts 表，跳过")
                continue

            tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)")]
            has_desc = "desc" in tcols
            has_name = "name" in tcols
            if not has_desc:
                report.append(f"- {target.name}：texts 无 desc 字段，跳过")
                continue

            sel = "SELECT id, name, desc FROM texts" if has_name else \
                  "SELECT id, NULL AS name, desc FROM texts"
            rows = list(con.execute(sel))

            changed = 0
            before: dict[str, int] = {}
            after: dict[str, int] = {}
            for row in rows:
                old = row["desc"] or ""
                before[style_of(old)] = before.get(style_of(old), 0) + 1
                new = to_crlf(old)
                after[style_of(new)] = after.get(style_of(new), 0) + 1
                totals["checked"] += 1
                if new == old:
                    continue
                # 铁律：只允许行尾变化
                if canonical(new) != canonical(old):
                    sys.exit(f"[中止] {target.name} {row['id']}：规范化会改动内容，"
                             f"这不是纯行尾问题，需人工检查")
                changed += 1
                totals["changed"] += 1
                rows_detail.append((target.name, int(row["id"]), row["name"] or "",
                                    style_of(old), "CRLF"))
                if not args.dry_run:
                    con.execute("UPDATE texts SET desc=? WHERE id=?", (new, int(row["id"])))
            if not args.dry_run and changed:
                con.commit()
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                if ok != "ok":
                    sys.exit(f"[中止] {target.name} integrity_check 失败：{ok}")

            def fmt(d: dict[str, int]) -> str:
                return "、".join(f"{k} {v}" for k, v in sorted(d.items())) or "—"

            report.append(
                f"- {target.name}：{len(rows)} 张，"
                f"{'待统一' if args.dry_run else '已统一'} {changed} 张｜"
                f"改前 {fmt(before)} → 改后 {fmt(after)}")
        finally:
            con.close()

    lines = ["## 效果文本行尾统一（CRLF）", "",
             "> 上游 `mycard/ygopro-database` 的 `cards.cdb` 里 `desc` 一律 CRLF"
             "（zh-CN 实测 22070 处换行全为 CRLF、零纯 LF）。本步骤把各卡库对齐到这个格式，"
             "**只改行尾、不改内容**——写库前逐卡断言「折叠行尾后完全相同」。", ""]
    lines += report
    lines.append("")
    lines.append(f"- 合计检查 {totals['checked']} 张，"
                 f"{'待统一' if args.dry_run else '统一'} **{totals['changed']}** 张")

    if rows_detail:
        lines.append("")
        sample = rows_detail[: args.samples]
        lines += [f"### 样本（共 {len(rows_detail)} 张，列前 {len(sample)} 张）", "",
                  "| 库 | 卡号 | 卡名 | 改前行尾 | 改后行尾 |", "|---|---|---|---|---|"]
        lines += [f"| {f} | {cid} | {nm} | {old} | {new} |"
                  for f, cid, nm, old, new in sample]
        lines.append("")
        lines.append("> 明细仅示样本：统一行尾后同一张卡的可见文本完全相同，"
                     "逐张 diff 只会是行尾噪音。")

    text = "\n".join(lines).rstrip() + "\n"
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
