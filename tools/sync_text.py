#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把上游 cards.cdb 的卡名与效果文本同步进环境卡池（1-4 号 cdb）。

只动 texts 的 name 与 desc；datas、str1~16 一律不碰。
desc 的「头部装饰」（4 号库的 AI 专用前缀）和「尾部环境标记」（★…环境）原样保留，
中间正文整段换成 cards.cdb 的 desc——上游怎么写就怎么用，不做语义判断。

5_Neweffect / 6_SC_Newtext 是覆盖层，不在同步范围内，只在报告里提示维护者：
被改动的卡如果同时出现在这两个库里，需要人工判断要不要顺带更新对照文本。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

AI_PREFIX = "【AI专用卡】"
MARK_RE = re.compile(r"\n*★[^\n]*环境\s*$")
OVERLAYS = ("5_", "6_")


def default_nl(descs) -> str:
    """整库的主流行尾，用于给「原本只有一行」的卡兜底。"""
    crlf = sum((d or "").count("\r\n") for d in descs)
    lf = sum((d or "").count("\n") for d in descs) - crlf
    return "\r\n" if crlf > lf else "\n"


def card_nl(desc: str, fallback: str = "\n") -> str:
    """单张卡自己的行尾——各库 CRLF/LF 混用，必须按卡保留，否则整库会翻一遍。"""
    d = desc or ""
    crlf = d.count("\r\n")
    lf = d.count("\n") - crlf
    if crlf and crlf >= lf:
        return "\r\n"
    if lf:
        return "\n"
    return fallback


def split_desc(desc: str) -> tuple[str, str, str]:
    """拆成（头部装饰, 正文, 尾部环境标记），一律用 \\n 处理。"""
    d = (desc or "").replace("\r\n", "\n").replace("\r", "\n")
    head = ""
    if d.startswith(AI_PREFIX):
        i = d.find("\n")
        if i >= 0:
            head, d = d[: i + 1], d[i + 1 :]
        else:
            head, d = d, ""
    tail = ""
    m = MARK_RE.search(d)
    if m:
        tail, d = d[m.start() :], d[: m.start()]
    return head, d.strip("\n"), tail


def norm_nl(s: str | None) -> str:
    """行尾统一成 \\n，用于内容比对（不改原文件的行尾）。"""
    return (s or "").replace("\r\n", "\n").replace("\r", "\n")


def content_desc(old_desc: str, new_body: str) -> str:
    """头部装饰 + 上游正文 + 尾部标记，行尾统一为 \\n。"""
    head, _, tail = split_desc(old_desc)
    body = norm_nl(new_body).strip("\n")
    return f"{head}{body}{tail}"


def rebuild(old_desc: str, new_body: str, fallback_nl: str = "\n") -> str:
    """把 content_desc 写回时用该卡自己的行尾。"""
    return content_desc(old_desc, new_body).replace("\n", card_nl(old_desc, fallback_nl))


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def load_cards(path: Path) -> dict[int, tuple[str, str]]:
    con = connect(path)
    try:
        return {int(r["id"]): (r["name"] or "", r["desc"] or "")
                for r in con.execute("SELECT id, name, desc FROM texts")}
    finally:
        con.close()


def load_ids(path: Path) -> set[int]:
    con = connect(path)
    try:
        return {int(r[0]) for r in con.execute("SELECT id FROM texts")}
    finally:
        con.close()


def diff_block(label: str, old: str, new: str) -> list[str]:
    if old == new:
        return []
    # 仅用于展示：行尾统一，避免 CRLF/LF 把 diff 搅成噪音
    old = old.replace("\r\n", "\n").replace("\r", "\n")
    new = new.replace("\r\n", "\n").replace("\r", "\n")
    lines = list(difflib.unified_diff(
        old.split("\n"), new.split("\n"),
        fromfile=f"改前 / {label}", tofile=f"改后 / {label}", lineterm="", n=2))
    # 过长的卡（脚本类文本）截断，避免 PR 正文爆炸
    if len(lines) > 60:
        lines = lines[:60] + [f"…（diff 共 {len(lines)} 行，已截断）"]
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description="同步上游卡名与效果文本到环境卡池")
    ap.add_argument("--cards", required=True, help="上游 cards.cdb")
    ap.add_argument("--rules", required=True, help="tools/lflist-rules.json")
    ap.add_argument("--report")
    ap.add_argument("--max-changes", type=int, default=200,
                    help="单次允许改动的卡片数上限，超过则只报告不写库")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    targets = [(rules_path.parent / p).resolve() for p in rules.get("text_sync", [])]
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 text_sync（1-4 号 cdb 的清单）")
    for p in targets:
        if not p.is_file():
            sys.exit(f"[错误] 找不到卡池文件 {p}")

    overlays: dict[str, set[int]] = {}
    for p in targets[0].parent.glob("*.cdb"):
        if p.name.startswith(OVERLAYS):
            overlays[p.name] = load_ids(p)

    cards = load_cards(Path(args.cards))
    changes: list[dict] = []
    stats: list[str] = []

    for target in targets:
        con = connect(target)
        try:
            dcols = [r[1] for r in con.execute("PRAGMA table_info(datas)")]
            tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)")]
            has_name = "name" in tcols
            rows = list(con.execute("SELECT id, name, desc FROM texts"))
            dflt = default_nl(r["desc"] for r in rows)
            updated = 0
            missing = 0
            for row in rows:
                cid = int(row["id"])
                if cid not in cards:
                    missing += 1
                    continue
                new_name = row["name"] or ""
                old_desc = row["desc"] or ""
                content = content_desc(old_desc, cards[cid][1])
                card_name = cards[cid][0]
                name_changed = has_name and card_name != new_name
                # 只比内容：卡内行尾混用（如「…。\r\n①：…」结尾又是 \n）不算改动
                desc_changed = content != norm_nl(old_desc)
                if not (name_changed or desc_changed):
                    continue
                new_desc = content.replace("\n", card_nl(old_desc, dflt))
                changes.append({
                    "file": target.name, "id": cid,
                    "name_old": new_name, "name_new": card_name,
                    "name_changed": name_changed,
                    "desc_old": row["desc"] or "", "desc_new": new_desc,
                    "desc_changed": desc_changed,
                })
                if not args.dry_run:
                    sets, vals = [], []
                    if name_changed:
                        sets.append("name=?")
                        vals.append(card_name)
                    if desc_changed:
                        sets.append("desc=?")
                        vals.append(new_desc)
                    con.execute(f"UPDATE texts SET {', '.join(sets)} WHERE id=?", (*vals, cid))
                updated += 1
            if not args.dry_run:
                con.commit()
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                if ok != "ok":
                    raise RuntimeError(f"{target.name} integrity_check 失败: {ok}")
            stats.append(f"{target.name}：{'待改' if args.dry_run else '已改'} {updated} 张，"
                         f"上游查无保持原样 {missing} 张")
        finally:
            con.close()

    over = len(changes) > args.max_changes
    if over:
        print(f"[跳过] 待改动 {len(changes)} 张，超过单次上限 {args.max_changes}；"
              f"本次未写库（入库前仍会照常重建禁表）", file=sys.stderr)
        if not args.dry_run:
            sys.exit(f"[中止] 改动量异常，请人工确认后调大 --max-changes")

    # ---- 报告 ----
    lines = ["## 效果文本同步", ""]
    lines.append(f"- 上游卡库 {len(cards)} 张来源：`{Path(args.cards).name}`")
    lines += [f"- {s}" for s in stats]
    lines.append(f"- 合计{'待改' if args.dry_run else '改动'} **{len(changes)} 张**"
                 f"（单次上限 {args.max_changes}）")
    lines.append("")

    if over:
        lines += [f"> ⚠️ 改动量超过单次上限 {args.max_changes}，本次**没有写库**，只出报告。"
                  "确认无误后手动调大上限重跑。", ""]

    hit = [c for c in changes
           if any(c["id"] in ids for ids in overlays.values())]
    if hit:
        lines += ["### ⚠️ 以下改动卡同时出现在覆盖层，请判断是否同步对照库", "",
                  "> 覆盖层（5_Neweffect / 6_SC_Newtext）不会被本流程修改。"
                  "若这是效果变更或简中先行文本，需要人工更新对应库的对照文本。", "",
                  "| 卡号 | 卡名 | 出现在 | 本次改动 |", "|---|---|---|---|"]
        for c in hit:
            where = "、".join(n for n, ids in overlays.items() if c["id"] in ids)
            what = "、".join(x for x, f in (("卡名", c["name_changed"]),
                                            ("效果文本", c["desc_changed"])) if f)
            lines.append(f"| {c['id']} | {c['name_new']} | {where} | {what} |")
        lines.append("")

    if changes:
        lines += ["### 改动清单", "", "| 卡号 | 卡名 | 卡池 | 卡名 | 效果文本 |",
                  "|---|---|---|---|---|"]
        for c in changes:
            lines.append(f"| {c['id']} | {c['name_new']} | {c['file']} | "
                         f"{'改' if c['name_changed'] else '—'} | "
                         f"{'改' if c['desc_changed'] else '—'} |")
        lines.append("")
        lines += ["### 逐张明细（改前 / 改后）", ""]
        for c in changes:
            lines.append(f"#### {c['id']} {c['name_new']}（{c['file']}）")
            lines.append("")
            if c["name_changed"]:
                lines.append(f"- 卡名：`{c['name_old']}` → `{c['name_new']}`")
            if c["desc_changed"]:
                lines.append("")
                lines.append("```diff")
                lines += diff_block("效果文本", c["desc_old"], c["desc_new"])
                lines.append("```")
            lines.append("")

    text = "\n".join(lines).rstrip() + "\n"
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
