#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁限表生成后的守门检查，任一不过即退出码 1。

1. 分段标题与顺序不变
2. 「全集 - 卡池」的每张卡都被写成 0（防漏禁），异画除外——它们不写行
3. 环境内卡的限制状态只允许 0 → 不写（且只对异画开口子），其余变化一律判错
4. 单次新增禁卡不超过阈值
5. 表里不许出现异画卡号（写了只会误伤，见 lflist_common）
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

from lflist_common import open_cdb, read_alts

ENTRY_RE = re.compile(r"^\s*(\d{1,9})\s+([0-3])(?:\s*--.*)?$")

MIN_UNIVERSE, MAX_UNIVERSE = 10000, 30000
MIN_ALTS, MAX_ALTS = 400, 1200


def check_counts(n_universe: int, n_alts: int) -> None:
    if not MIN_UNIVERSE <= n_universe <= MAX_UNIVERSE:
        sys.exit(f"[错误] 全集 {n_universe} 张，超出合理区间 "
                 f"{MIN_UNIVERSE}~{MAX_UNIVERSE}，检查 cards.cdb 是否完整")
    if not MIN_ALTS <= n_alts <= MAX_ALTS:
        sys.exit(f"[错误] 识别到异画 {n_alts} 张，超出合理区间 "
                 f"{MIN_ALTS}~{MAX_ALTS}，检查 alias/文本比对是否失效")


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
    ap.add_argument("--extra", nargs="*", default=[])
    ap.add_argument("--rules", required=True)
    ap.add_argument("--lflist", required=True)
    ap.add_argument("--baseline")
    ap.add_argument("--max-new", type=int, default=500)
    args = ap.parse_args()

    rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    base = Path(args.rules).resolve().parent
    universe = ids_of([args.cards] + list(args.extra))
    alts = read_alts(Path(args.cards))
    order, data = load(Path(args.lflist))
    _, baseline = load(Path(args.baseline)) if args.baseline else ([], {})
    # 生成端把旧表卡号并进全集（防上游一时缺卡导致放行），守门端必须同口径，
    # 否则这半边等于没人守。
    if baseline:
        universe |= set().union(*[set(s) for s in baseline.values()])
    check_counts(len(universe), len(alts))

    errors: list[str] = []
    want = [r["title"] for r in rules["sections"]]
    if order != want:
        errors.append(f"分段标题/顺序变化：期望 {want}，实际 {order}")

    for rule in rules["sections"]:
        title = rule["title"]
        if title not in data:
            continue
        sec = data[title]
        pool = ids_of([base / p if not Path(p).is_absolute() else Path(p) for p in rule["pools"]])
        missing = [i for i in (universe - pool - alts) if sec.get(i) != 0]
        if missing:
            errors.append(f"{title}: {len(missing)} 张环境外卡未禁用，示例 {missing[:5]}")

        leftover = [i for i in alts if i in sec]
        if leftover:
            errors.append(f"{title}: 出现了 {len(leftover)} 个异画卡号，示例 {leftover[:5]}")

        old = baseline.get(title)
        if old:
            changed = [
                (cid, old.get(cid, 3), sec.get(cid, 3))
                for cid in pool
                if old.get(cid, 3) != sec.get(cid, 3)
                # 只有异画的死条目可以被清掉：异画的可用性由本体决定，
                # 普通卡的环境内禁卡被放行一定是 bug。
                and not (old.get(cid, 3) == 0 and sec.get(cid, 3) == 3 and cid in alts)
            ]
            if changed:
                errors.append(f"{title}: 环境内卡的限制状态被改动，示例 {changed[:5]}")

            sem = [cid for cid in (set(old) | set(sec))
                   if old.get(cid, 3) != sec.get(cid, 3) and cid not in alts]
        else:
            sem = []

        new = [i for i in (universe - pool - alts) if i not in baseline.get(title, {})]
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
