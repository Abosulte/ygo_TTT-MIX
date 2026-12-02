#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁限表生成后的守门检查，任一不过即退出码 1。

1. 分段标题与顺序不变
2. 「全集 - 卡池」的每张卡都被写成 0（防漏禁），异画除外——它们不写行
3. 环境内卡的限制状态只允许 0 → 不写（且只对异画开口子），其余变化一律判错
4. 单次新增禁卡不超过阈值
5. 表里不许出现异画或衍生物卡号（前者只会误伤，后者根本不能进卡组）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from lflist_common import check_counts, check_declared, open_cdb, read_alts, read_tokens

ENTRY_RE = re.compile(r"^\s*(\d{1,9})\s+([0-3])(?:\s*--.*)?$")


def ids_of(paths) -> set[int]:
    out: set[int] = set()
    for p in paths:
        con = open_cdb(p)
        try:
            out.update(int(r[0]) for r in con.execute("SELECT id FROM datas"))
        finally:
            con.close()
    return out


def load(path: Path) -> tuple[list[str], dict[str, dict[int, int]]]:
    order: list[str] = []
    data: dict[str, dict[int, int]] = {}
    cur = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s.startswith("!"):
            cur = s[1:].strip()
            order.append(cur)
            data[cur] = {}
        elif cur and not s.startswith("#"):
            m = ENTRY_RE.match(s)
            if m:
                data[cur][int(m.group(1))] = int(m.group(2))
    return order, data


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cards", required=True)
    ap.add_argument("--rules", required=True)
    ap.add_argument("--lflist", required=True)
    ap.add_argument("--baseline")
    ap.add_argument("--max-new", type=int, default=500)
    args = ap.parse_args()

    rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    base = Path(args.rules).resolve().parent

    def resolve(p: str) -> Path:
        return (base / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()

    sections = rules["sections"]
    declared = {resolve(p) for r in sections for p in r["pools"]}
    declared |= {resolve(p) for p in rules.get("aux", [])}
    check_declared(declared)

    universe = ids_of([args.cards, *sorted(declared)])
    alts = read_alts(Path(args.cards))
    tokens = read_tokens(Path(args.cards))
    order, data = load(Path(args.lflist))
    _, baseline = load(Path(args.baseline)) if args.baseline else ([], {})
    # 与生成端同口径：旧表卡号也计入全集。
    if baseline:
        universe |= set().union(*[set(s) for s in baseline.values()])
    check_counts(len(universe), len(alts), rules.get("sanity"))

    errors: list[str] = []
    want = [r["title"] for r in sections]
    if order != want:
        errors.append(f"分段标题/顺序变化：期望 {want}，实际 {order}")

    for rule in sections:
        title = rule["title"]
        if title not in data:
            continue
        sec = data[title]
        pool = ids_of([resolve(p) for p in rule["pools"]])
        missing = [i for i in (universe - pool - alts - tokens) if sec.get(i) != 0]
        if missing:
            errors.append(f"{title}: {len(missing)} 张环境外卡未禁用，示例 {missing[:5]}")

        leftover = [i for i in (alts | tokens) if i in sec]
        if leftover:
            errors.append(f"{title}: 出现了 {len(leftover)} 个异画/衍生物卡号，示例 {leftover[:5]}")

        old = baseline.get(title)
        if old:
            changed = [
                (cid, old.get(cid, 3), sec.get(cid, 3))
                for cid in pool
                if old.get(cid, 3) != sec.get(cid, 3)
                # 只有异画的死条目可以被清掉：异画的可用性由本体决定，
                # 普通卡的环境内禁卡被放行一定是 bug。
                and not (old.get(cid, 3) == 0 and sec.get(cid, 3) == 3 and (cid in alts or cid in tokens))
            ]
            if changed:
                errors.append(f"{title}: 环境内卡的限制状态被改动，示例 {changed[:5]}")

            sem = [cid for cid in (set(old) | set(sec))
                   if old.get(cid, 3) != sec.get(cid, 3) and cid not in alts and cid not in tokens]
        else:
            sem = []

        new = [i for i in (universe - pool - alts - tokens) if i not in baseline.get(title, {})]
        if len(new) > args.max_new:
            errors.append(f"{title}: 新增禁卡 {len(new)} 张，超过阈值 {args.max_new}")
        print(f"[检查] {title}: 卡池 {len(pool)}，表内 {len(sec)}，"
              f"新增禁卡 {len(new)}，语义差异 {len(sem)}")

    if errors:
        print("\n".join("[失败] " + e for e in errors), file=sys.stderr)
        return 1
    print("[通过] 全部检查项通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
