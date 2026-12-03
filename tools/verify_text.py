#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sync_text 的守门：改完之后逐字段复核，任一项不过就 exit 1。

比的是「改动前的副本」（--baseline 目录里同名 cdb）：
  1. datas 全字段零改动；
  2. texts 的 str1~16 零改动，卡数与卡号集合不变；
  3. 每张卡的 desc 头部装饰（AI 专用前缀）与尾部环境标记逐字保留；
  4. 每张卡的 desc 行尾必须是纯 CRLF（与上游一致），不得混 LF / 孤立 CR；
  5. 上游有这张卡时 name/正文必须等于上游；上游查无时 name/desc 必须原样；
  6. 改动张数不超过上限。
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
    out = {}
    for row in con.execute(f"SELECT * FROM {table}"):
        vals = tuple(row)
        out[int(vals[idx])] = vals
    return out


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
    base_dir = Path(args.baseline)
    if not targets:
        sys.exit("[错误] lflist-rules.json 里没有 text_sync")

    con = connect(Path(args.cards))
    try:
        cards = {int(r["id"]): (r["name"] or "", r["desc"] or "")
                 for r in con.execute("SELECT id, name, desc FROM texts")}
    finally:
        con.close()

    errors: list[str] = []
    bad_nl: list[str] = []
    changed = 0

    for target in targets:
        base = base_dir / target.name
        if not base.is_file():
            errors.append(f"{target.name}：基线副本缺失（{base}）")
            continue

        cur = connect(target)
        old = connect(base)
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
            i_id, i_name, i_desc = (tcols.index(c) for c in ("id", "name", "desc"))
            str_cols = [i for i, c in enumerate(tcols) if c.startswith("str")]

            for cid, old_row in old_texts.items():
                new_row = new_texts[cid]
                for i in str_cols:
                    if old_row[i] != new_row[i]:
                        errors.append(f"{target.name} {cid}：str 字段被改动")
                        break
                old_name, old_desc = old_row[i_name] or "", old_row[i_desc] or ""
                new_name, new_desc = new_row[i_name] or "", new_row[i_desc] or ""
                # 行尾差异不算改动（内容比对上文已含）；行尾本身由下面第 4 项单独守
                if (old_name, norm_nl(old_desc)) != (new_name, norm_nl(new_desc)):
                    changed += 1

                crlf = new_desc.count("\r\n")
                lone_lf = new_desc.count("\n") - crlf
                lone_cr = new_desc.count("\r") - crlf
                if lone_lf or lone_cr:
                    bad_nl.append(f"{target.name} {cid}：行尾不是纯 CRLF"
                                  f"（裸 LF {lone_lf}、孤立 CR {lone_cr}）")

                head_o, _, tail_o = split_desc(old_desc)
                head_n, body_n, tail_n = split_desc(new_desc)
                if head_o != head_n:
                    errors.append(f"{target.name} {cid}：头部装饰被破坏")
                if tail_o != tail_n:
                    errors.append(f"{target.name} {cid}：环境标记被破坏"
                                  f"（{tail_o!r} → {tail_n!r}）")

                if cid in cards:
                    exp_name, exp_body = cards[cid]
                    if new_name != exp_name:
                        errors.append(f"{target.name} {cid}：卡名未跟上上游"
                                      f"（{new_name!r} ≠ {exp_name!r}）")
                    if body_n != norm_nl(exp_body).strip("\n"):
                        errors.append(f"{target.name} {cid}：正文不等于上游 desc")
                else:
                    if (old_name, norm_nl(old_desc)) != (new_name, norm_nl(new_desc)):
                        errors.append(f"{target.name} {cid}：上游查无此卡却被改动")
        finally:
            cur.close()
            old.close()

    if bad_nl:
        errors.append(f"行尾未统一为 CRLF 的卡共 {len(bad_nl)} 张（示例："
                      + "；".join(bad_nl[:3]) + "）")

    if changed > args.max_changes:
        errors.append(f"改动 {changed} 张，超过单次上限 {args.max_changes}")

    if errors:
        print("[错误] 文本同步守门未通过：", file=sys.stderr)
        for e in errors[:50]:
            print(f"  - {e}", file=sys.stderr)
        if len(errors) > 50:
            print(f"  …共 {len(errors)} 条", file=sys.stderr)
        return 1

    print(f"[ok] 文本守门通过：改动 {changed} 张，datas 与 str 字段零改动，标记全部保留")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
