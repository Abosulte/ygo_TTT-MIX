#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文本守门：把改后的卡库与改动前的副本逐字段比对，任一项不过就 exit 1。

1. datas 全字段零改动；texts 卡号集合不变、str1~16 零改动；
2. 每张卡 desc 的头部装饰与尾部环境标记逐字保留；
3. 上游有这张卡时 name 与正文必须等于上游，上游查无时不得改动；
4. 所有登记的卡库 desc 必须是纯 CRLF；
5. 改动张数不超过上限（只计内容变化，行尾差异不算）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from sync_text import norm_nl, split_desc


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def table_rows(con: sqlite3.Connection, table: str) -> dict[int, tuple]:
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    idx = cols.index("id")
    return {int(row[idx]): tuple(row) for row in con.execute(f"SELECT * FROM {table}")}


def not_crlf(desc: str) -> bool:
    d = desc or ""
    crlf = d.count("\r\n")
    return d.count("\n") != crlf or d.count("\r") != crlf


def main() -> int:
    ap = argparse.ArgumentParser(description="同步文本后的守门检查")
    ap.add_argument("--cards", required=True)
    ap.add_argument("--rules", required=True)
    ap.add_argument("--baseline", required=True, help="改动前 cdb 的副本目录")
    ap.add_argument("--max-changes", type=int, default=200)
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    targets = [(rules_path.parent / p).resolve() for p in rules.get("text_sync", [])]
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 text_sync")
    base_dir = Path(args.baseline)

    con = connect(Path(args.cards))
    try:
        cards = {int(r["id"]): (r["name"] or "", r["desc"] or "")
                 for r in con.execute("SELECT id, name, desc FROM texts")}
    finally:
        con.close()

    errors: list[str] = []
    changed = 0

    for target in targets:
        base = base_dir / target.name
        if not base.is_file():
            errors.append(f"{target.name}：基线副本缺失（{base}）")
            continue

        cur, old = connect(target), connect(base)
        try:
            ok = cur.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                errors.append(f"{target.name}：integrity_check = {ok}")

            if table_rows(cur, "datas") != table_rows(old, "datas"):
                errors.append(f"{target.name}：datas 被改动（本流程只应改 texts）")

            tcols = [r[1] for r in cur.execute("PRAGMA table_info(texts)")]
            old_texts = table_rows(old, "texts")
            new_texts = table_rows(cur, "texts")
            if set(old_texts) != set(new_texts):
                errors.append(f"{target.name}：texts 卡号集合变化 "
                              f"（+{len(set(new_texts) - set(old_texts))} "
                              f"-{len(set(old_texts) - set(new_texts))}）")
                continue
            i_name, i_desc = tcols.index("name"), tcols.index("desc")
            str_cols = [i for i, c in enumerate(tcols) if c.startswith("str")]

            for cid, old_row in old_texts.items():
                new_row = new_texts[cid]
                if any(old_row[i] != new_row[i] for i in str_cols):
                    errors.append(f"{target.name} {cid}：str 字段被改动")
                    continue
                old_name, old_desc = old_row[i_name] or "", old_row[i_desc] or ""
                new_name, new_desc = new_row[i_name] or "", new_row[i_desc] or ""
                if (old_name, norm_nl(old_desc)) != (new_name, norm_nl(new_desc)):
                    changed += 1

                head_o, _, tail_o = split_desc(old_desc)
                head_n, body_n, tail_n = split_desc(new_desc)
                if head_o != head_n:
                    errors.append(f"{target.name} {cid}：头部装饰被破坏")
                if tail_o != tail_n:
                    errors.append(f"{target.name} {cid}：环境标记被破坏"
                                  f"（{tail_o!r} → {tail_n!r}）")

                if cid not in cards:
                    if (old_name, norm_nl(old_desc)) != (new_name, norm_nl(new_desc)):
                        errors.append(f"{target.name} {cid}：上游查无此卡却被改动")
                    continue
                exp_name, exp_body = cards[cid]
                if new_name != exp_name:
                    errors.append(f"{target.name} {cid}：卡名未跟上上游"
                                  f"（{new_name!r} ≠ {exp_name!r}）")
                if body_n != norm_nl(exp_body).strip("\n"):
                    errors.append(f"{target.name} {cid}：正文不等于上游 desc")
        finally:
            cur.close()
            old.close()

    for name in rules.get("text_normalize", []):
        p = (rules_path.parent / name).resolve()
        if not p.is_file():
            continue
        con = connect(p)
        try:
            bad = [cid for cid, d in con.execute("SELECT id, desc FROM texts")
                   if not_crlf(d)]
        finally:
            con.close()
        if bad:
            errors.append(f"{p.name}：{len(bad)} 张 desc 不是纯 CRLF（如 {bad[:5]}）")

    if changed > args.max_changes:
        errors.append(f"改动 {changed} 张，超过单次上限 {args.max_changes}")

    if errors:
        print("[错误] 文本守门未通过：", file=sys.stderr)
        for e in errors[:50]:
            print(f"  - {e}", file=sys.stderr)
        if len(errors) > 50:
            print(f"  …共 {len(errors)} 条", file=sys.stderr)
        return 1

    print(f"[ok] 文本守门通过：改动 {changed} 张；datas 与 str 零改动，"
          f"标记与行尾全部合规")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
