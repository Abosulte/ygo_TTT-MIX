#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_lflist / verify_lflist 共用：异画识别与数量兜底。

客户端的禁限表查询先按 alias 换成原卡号（MDPro3 Banlist.GetQuantity、老 YGOPro
get_duel_code，EDOPro 非白名单模式下查不到自身就回落 alias），所以异画自己的
卡号写进 lflist 没有任何作用，只会误伤——EDOPro 会先命中自身卡号而真的禁掉它。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

MARKER_RE = re.compile(r"\s*★[^\n]*环境\s*$")
TYPE_TOKEN = 0x4000

# 合理性区间：上游卡库或异画判定一旦异常（字段改名、texts 缺失），差集会跟着失真。
MIN_UNIVERSE, MAX_UNIVERSE = 10000, 30000
MIN_ALTS, MAX_ALTS = 400, 1200


def norm(text: str | None) -> str:
    return MARKER_RE.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()


def check_counts(n_universe: int, n_alts: int) -> None:
    if not MIN_UNIVERSE <= n_universe <= MAX_UNIVERSE:
        sys.exit(f"[错误] 全集 {n_universe} 张，超出合理区间 "
                 f"{MIN_UNIVERSE}~{MAX_UNIVERSE}，检查 cards.cdb 是否完整")
    if not MIN_ALTS <= n_alts <= MAX_ALTS:
        sys.exit(f"[错误] 识别到异画 {n_alts} 张，超出合理区间 "
                 f"{MIN_ALTS}~{MAX_ALTS}，检查 alias/文本比对是否失效")


def check_declared(declared: set[Path]) -> None:
    """TTT-MIX 下的每个 cdb 都必须在 rules 里登记，否则会被当成环境外卡全禁。"""
    if not declared:
        return
    ttt = sorted(declared)[0].parent
    undeclared = sorted({p.resolve() for p in ttt.glob("*.cdb")} - declared)
    if undeclared:
        names = "\n  ".join(p.name for p in undeclared)
        sys.exit(f"[错误] 以下 cdb 没登记在 lflist-rules.json（pools 或 aux）：\n  {names}\n"
                 f"未登记会被当成环境外卡，全部分段禁用")


def open_cdb(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)


def read_alts(path: Path) -> set[int]:
    """严格异画：alias 指向另一张卡，且类型/攻守/星级/种族/属性/卡名/文本全同。"""
    con = open_cdb(path)
    try:
        rows = {
            int(r[0]): r
            for r in con.execute(
                "SELECT d.id, d.alias, d.type, d.atk, d.def, d.level, d.race, d.attribute,"
                " t.name, t.desc FROM datas d JOIN texts t USING(id)"
            )
        }
    finally:
        con.close()

    alts: set[int] = set()
    for cid, row in rows.items():
        base = rows.get(int(row[1] or 0))
        if not base or int(row[2]) & TYPE_TOKEN:
            continue
        if row[2:8] == base[2:8] and row[8] == base[8] and norm(row[9]) == norm(base[9]):
            alts.add(cid)
    return alts
