#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把上游 cards.cdb 的卡名与效果文本同步进环境卡池（1-4 号库）。

只动 texts 的 name 与 desc，datas 和 str1~16 不碰。
desc 的头部装饰（4 号库的 AI 前缀）与尾部环境标记（★…环境）原样保留，只换中间正文。
行尾跟随上游（CRLF），由 normalize_text.py 先行统一。
5/6 号库不参与同步，只在其卡被改动时提示维护者人工判断。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from pathlib import Path

AI_PREFIX = "【AI专用卡】"
MARK_RE = re.compile(r"\n*★[^\n]*环境\s*$")
OVERLAYS = ("5_", "6_")


def upstream_nl(descs) -> str:
    """上游 desc 的主流行尾。"""
    crlf = sum((d or "").count("\r\n") for d in descs)
    lf = sum((d or "").count("\n") for d in descs) - crlf
    return "\r\n" if crlf >= lf else "\n"


def norm_nl(s: str | None) -> str:
    """行尾折叠成 \\n，用于内容比对。"""
    return (s or "").replace("\r\n", "\n").replace("\r", "\n")


def split_desc(desc: str) -> tuple[str, str, str]:
    """拆成（头部装饰, 正文, 尾部环境标记），统一按 \\n 处理。"""
    d = norm_nl(desc)
    head = ""
    if d.startswith(AI_PREFIX):
        i = d.find("\n")
        head, d = (d[: i + 1], d[i + 1 :]) if i >= 0 else (d, "")
    tail = ""
    m = MARK_RE.search(d)
    if m:
        tail, d = d[m.start() :], d[: m.start()]
    return head, d.strip("\n"), tail


def rebuild(old_desc: str, new_body: str, nl: str = "\r\n") -> str:
    """头部装饰 + 上游正文 + 尾部标记，行尾用 nl。"""
    head, _, tail = split_desc(old_desc)
    body = norm_nl(new_body).strip("\n")
    return f"{head}{body}{tail}".replace("\n", nl)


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


def diff_block(old: str, new: str) -> list[str]:
    """改前/改后逐行差异。只留增删与上下文行，不带 diff 的文件头与行号。"""
    if old == new:
        return []
    lines = list(difflib.unified_diff(
        norm_nl(old).split("\n"), norm_nl(new).split("\n"), lineterm="", n=2))
    body = lines[2:]                      # 丢掉 --- / +++ 文件头
    if sum(1 for x in body if x.startswith("@@")) == 1:
        body = [x for x in body if not x.startswith("@@")]   # 单段时行号无意义
    # 脚本类长文本截断，避免 PR 正文爆炸
    if len(body) > 60:
        body = body[:60] + [f"…（diff 共 {len(body)} 行，已截断）"]
    return body


def plan(targets, cards, nl) -> list[tuple[Path, list[dict], int]]:
    """逐卡算出改动，不写库。返回 [(目标, 改动列表, 上游查无张数)]。"""
    out = []
    for target in targets:
        con = connect(target)
        try:
            has_name = "name" in [r[1] for r in con.execute("PRAGMA table_info(texts)")]
            file_changes = []
            missing = 0
            for row in con.execute("SELECT id, name, desc FROM texts"):
                cid = int(row["id"])
                if cid not in cards:
                    missing += 1
                    continue
                name_old, desc_old = row["name"] or "", row["desc"] or ""
                name_new = cards[cid][0]
                name_changed = has_name and name_new != name_old
                desc_new = rebuild(desc_old, cards[cid][1], nl)
                desc_changed = desc_new != desc_old
                if not (name_changed or desc_changed):
                    continue
                file_changes.append({
                    "id": cid, "file": target.name,
                    "name_old": name_old, "name_new": name_new,
                    "name_changed": name_changed,
                    "desc_old": desc_old, "desc_new": desc_new,
                    "desc_changed": desc_changed,
                })
            out.append((target, file_changes, missing))
        finally:
            con.close()
    return out


def apply(planned) -> None:
    """按 plan 的结果写库，并逐库 integrity_check。"""
    for target, file_changes, _ in planned:
        if not file_changes:
            continue
        con = connect(target)
        try:
            for c in file_changes:
                sets, vals = [], []
                if c["name_changed"]:
                    sets.append("name=?")
                    vals.append(c["name_new"])
                if c["desc_changed"]:
                    sets.append("desc=?")
                    vals.append(c["desc_new"])
                con.execute(f"UPDATE texts SET {', '.join(sets)} WHERE id=?",
                            (*vals, c["id"]))
            con.commit()
            ok = con.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise RuntimeError(f"{target.name} integrity_check 失败: {ok}")
        finally:
            con.close()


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
        sys.exit("[错误] lflist-rules.json 里没有 text_sync")
    for p in targets:
        if not p.is_file():
            sys.exit(f"[错误] 找不到卡池文件 {p}")

    overlays = {p.name: load_ids(p) for p in targets[0].parent.glob("*.cdb")
                if p.name.startswith(OVERLAYS)}

    cards = load_cards(Path(args.cards))
    planned = plan(targets, cards, upstream_nl(d for _, d in cards.values()))
    changes = [c for _, cs, _ in planned for c in cs]
    over = len(changes) > args.max_changes

    if not args.dry_run and not over:
        apply(planned)

    done = "待改" if (args.dry_run or over) else "已改"
    lines = ["## 效果文本同步", "",
             f"- 上游卡库 {len(cards)} 张，来源 `{Path(args.cards).name}`"]
    lines += [f"- {t.name}：{done} {len(cs)} 张，上游查无保持原样 {m} 张"
              for t, cs, m in planned]
    lines.append(f"- 合计{done} **{len(changes)} 张**（单次上限 {args.max_changes}）")
    lines.append("")

    if over:
        lines += [f"> ⚠️ 改动 {len(changes)} 张超过单次上限 {args.max_changes}，"
                  "本次**没有写库**。确认无误后调大上限重跑。", ""]

    hit = [c for c in changes if any(c["id"] in ids for ids in overlays.values())]
    if hit:
        lines += ["### ⚠️ 以下改动卡同时出现在覆盖层，请判断是否同步对照库", "",
                  "> 5/6 号库不会被本流程修改；若是效果变更或简中先行文本，"
                  "需要人工更新对照文本。", "",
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
        lines += [f"| {c['id']} | {c['name_new']} | {c['file']} | "
                  f"{'改' if c['name_changed'] else '—'} | "
                  f"{'改' if c['desc_changed'] else '—'} |" for c in changes]
        lines += ["", "### 逐张明细（改前 / 改后）", ""]
        for c in changes:
            lines += [f"#### {c['id']} {c['name_new']}（{c['file']}）", ""]
            if c["name_changed"]:
                lines.append(f"- 卡名：`{c['name_old']}` → `{c['name_new']}`")
            if c["desc_changed"]:
                lines += ["", "```diff"] + diff_block(c["desc_old"], c["desc_new"]) + ["```"]
            lines.append("")

    text = "\n".join(lines).rstrip() + "\n"
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")

    if over:
        print(f"[中止] 改动 {len(changes)} 张超过上限 {args.max_changes}，未写库",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
