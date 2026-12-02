#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把异画（同一张卡的另一个编号）收进对应的环境卡池 cdb，并补卡图。

判定只看 alias：
  alias 指向池内某张卡，且 卡名/类型/攻/守/星/种族/属性 全同、文本（去 ★XX环境）逐字相同 → 收录
  上述字段全同但文本不同 → 存疑（可能是官方改订，收进去会把新效果带进老环境）
  alias 指向池内但数据不同 → 存疑（"规则上当作"的另一张卡，是否该进环境要人判断）
  type 含 0x4000 → 衍生物，跳过

写库时 datas 取自 cards.cdb，texts 取自目标库里那张本体（连环境标记一起复制）。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import urllib.request
from pathlib import Path

TYPE_TOKEN = 0x4000
STATS = ("name", "type", "atk", "def", "level", "race", "attribute")
MARKER_RE = re.compile(r"\s*★[^\n]*环境\s*$")
PIC_SOURCES = (
    "https://cdn.233.momobako.com/ygopro/pics/{id}.jpg",
    "https://images.ygoprodeck.com/images/cards/{id}.jpg",
)


def norm(text: str | None) -> str:
    return MARKER_RE.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()


def identity(row) -> tuple:
    return (row["name"], row["type"], row["atk"], row["def"], row["level"],
            row["race"], row["attribute"], norm(row["desc"]))


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    return con


def load_cards(path: Path) -> dict[int, sqlite3.Row]:
    con = connect(path)
    try:
        return {int(r["id"]): r for r in con.execute(
            "SELECT d.*, t.name, t.desc FROM datas d JOIN texts t USING(id)")}
    finally:
        con.close()


def load_pool(paths: list[Path]) -> tuple[dict[int, Path], dict[int, sqlite3.Row]]:
    owner: dict[int, Path] = {}
    rows: dict[int, sqlite3.Row] = {}
    for p in paths:
        con = connect(p)
        try:
            for r in con.execute("SELECT d.*, t.name, t.desc FROM datas d JOIN texts t USING(id)"):
                cid = int(r["id"])
                if cid not in rows:
                    owner[cid] = p
                    rows[cid] = r
        finally:
            con.close()
    return owner, rows


def fetch_pic(cid: int, dest: Path) -> str:
    if dest.exists() and dest.stat().st_size > 3000:
        return "已有"
    for tpl in PIC_SOURCES:
        try:
            with urllib.request.urlopen(tpl.format(id=cid), timeout=30) as resp:
                data = resp.read()
        except Exception:
            continue
        if len(data) > 3000 and data[:3] == b"\xff\xd8\xff":
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            return "下载"
    return "缺失"


def drop_lflist_entries(path: Path, ids: set[int]) -> list[int]:
    """从禁表里删掉这些卡号的行，按字节处理：保留原有换行符与"末尾有没有换行"。"""
    data = path.read_bytes()
    trailing = data.endswith(b"\n")
    parts = data.split(b"\n")
    if trailing:
        parts = parts[:-1]
    kept: list[bytes] = []
    dropped: list[int] = []
    for raw in parts:
        s = raw.decode("utf-8", "replace").strip()
        m = re.match(r"^(\d{1,9})\s+[0-3]", s)
        if m and int(m.group(1)) in ids:
            dropped.append(int(m.group(1)))
            continue
        kept.append(raw)
    if dropped:
        out = b"\n".join(kept)
        if trailing:
            out += b"\n"
        path.write_bytes(out)
    return dropped


def insert_card(target: Path, base_row: sqlite3.Row, card_row: sqlite3.Row) -> None:
    con = sqlite3.connect(str(target))
    try:
        con.row_factory = sqlite3.Row
        dcols = [r[1] for r in con.execute("PRAGMA table_info(datas)")]
        tcols = [r[1] for r in con.execute("PRAGMA table_info(texts)")]
        con.execute(
            f"INSERT OR REPLACE INTO datas ({','.join(dcols)}) VALUES ({','.join('?' * len(dcols))})",
            [card_row[c] for c in dcols],
        )
        base = con.execute(f"SELECT {','.join(tcols)} FROM texts WHERE id=?", (base_row["id"],)).fetchone()
        if base is None:
            raise RuntimeError(f"{target.name} 中缺少本体 {base_row['id']} 的文本")
        tvals = list(base)
        tvals[tcols.index("id")] = card_row["id"]
        con.execute(
            f"INSERT OR REPLACE INTO texts ({','.join(tcols)}) VALUES ({','.join('?' * len(tcols))})",
            tvals,
        )
        con.commit()
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"{target.name} integrity_check 失败: {ok}")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="收录异画到环境卡池")
    ap.add_argument("--cards", required=True)
    ap.add_argument("--rules", required=True)
    ap.add_argument("--pics")
    ap.add_argument("--lflist", help="收录后清掉这些卡在禁表里的 0 行")
    ap.add_argument("--no-fetch-pics", action="store_true")
    ap.add_argument("--deny", help="不收的卡号，每行一个")
    ap.add_argument("--max-adopt", type=int, default=80)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report")
    args = ap.parse_args()

    rules_path = Path(args.rules).resolve()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    pool_files: list[Path] = []
    for rule in rules["sections"]:
        for p in rule["pools"]:
            pp = (rules_path.parent / p).resolve()
            if pp not in pool_files:
                pool_files.append(pp)
    for p in pool_files:
        if not p.is_file():
            raise SystemExit(f"[错误] 找不到卡池文件 {p}")

    deny: set[int] = set()
    if args.deny and Path(args.deny).is_file():
        for line in Path(args.deny).read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if line.isdigit():
                deny.add(int(line))

    cards = load_cards(Path(args.cards))
    owner, pool_rows = load_pool(pool_files)
    pool_ids = set(pool_rows)

    adopt: list[dict] = []
    ambiguous: list[dict] = []
    alias_only: list[dict] = []
    tokens = 0

    for cid, row in sorted(cards.items()):
        if cid in pool_ids:
            continue
        if int(row["type"]) & TYPE_TOKEN:
            tokens += 1
            continue
        if cid in deny:
            continue
        base = int(row["alias"] or 0)
        if base not in pool_ids:
            continue
        base_row = pool_rows[base]
        changed = [f for f in STATS if row[f] != base_row[f]]
        if changed:
            alias_only.append({"id": cid, "name": row["name"], "base": base,
                               "base_name": base_row["name"], "diff": "、".join(changed)})
        elif identity(row) == identity(base_row):
            adopt.append({"id": cid, "row": row, "base": base, "target": owner[base]})
        else:
            ambiguous.append({"id": cid, "name": row["name"], "base": base})

    over_limit = len(adopt) > args.max_adopt
    if over_limit:
        print(f"[跳过] 待收录 {len(adopt)} 张，超过单次上限 {args.max_adopt}；"
              f"本次不写卡池、不清禁表，禁表照常重建", file=sys.stderr)
    writable = [] if over_limit else adopt

    pic_missing: list[str] = []
    done = 0
    for item in writable:
        cid, base, target, row = item["id"], item["base"], item["target"], item["row"]
        pic = ""
        if args.pics:
            if args.dry_run:
                pic = "已有" if (Path(args.pics) / f"{cid}.jpg").exists() else "待下载"
            else:
                pic = "已有" if args.no_fetch_pics else fetch_pic(cid, Path(args.pics) / f"{cid}.jpg")
            if pic == "缺失":
                pic_missing.append(f"- {cid} {row['name']}：卡图下载失败")
        item["pic"] = pic
        if not args.dry_run:
            insert_card(target, pool_rows[base], row)
            done += 1
        print(f"[收录] {cid} {row['name']} → {target.name}（本体 {base}，卡图 {pic}）")

    released: list[int] = []
    if args.lflist and not args.dry_run and writable:
        released = drop_lflist_entries(Path(args.lflist), {it["id"] for it in writable})
        if released:
            print(f"[清理] 从禁表移除 {len(released)} 条异画自身的死条目")

    lines = [
        "# 异画收录报告",
        "",
        f"- 全集 {len(cards)} 张，卡池 {len(pool_ids)} 张",
        (f"- 自动收录 {len(adopt)} 张（**超过单次上限 {args.max_adopt}，本次全部跳过**）"
         if over_limit else
         f"- 自动收录 {len(adopt)} 张（{'试运行' if args.dry_run else f'写入 {done} 张'}）"),
        f"- 清理禁表死条目 {len(released)} 条",
        f"- 存疑：数据全同但文本不同 {len(ambiguous)} 张",
        f"- 存疑：alias 指向池内但数据不同 {len(alias_only)} 张",
        f"- 衍生物跳过 {tokens} 张",
        "",
    ]
    if over_limit:
        lines += [
            "> 待收录数量超过单次上限，为避免一次改动过大，本次没有写入卡池。"
            "禁表仍会照常重建；下一轮会再次尝试，也可以手动确认后调大 `--max-adopt`。",
            "",
        ]
    if adopt:
        lines += ["## 本次收录", "", "| 卡号 | 卡名 | 本体 | 目标库 | 卡图 |", "|---|---|---|---|---|"]
        for item in adopt:
            lines.append(f"| {item['id']} | {item['row']['name']} | {item['base']} | "
                         f"{item['target'].name} | {item.get('pic', '')} |")
        lines.append("")
    if ambiguous:
        lines += [
            "## 存疑：数据全同但文本不同",
            "",
            "> 可能是官方改订文本。不要自动收进卡池，否则会把新效果带进老环境。",
            "",
            "| 卡号 | 卡名 | 池内本体 |",
            "|---|---|---|",
        ]
        for a in ambiguous:
            lines.append(f"| {a['id']} | {a['name']} | {a['base']} |")
        lines.append("")
    if alias_only:
        lines += [
            "## 存疑：alias 指向池内但数据不同",
            "",
            "> 「规则上当作」某张卡使用的另一张卡，不是异画。是否该进当前环境要人判断，脚本不收。",
            "",
            "| 卡号 | 卡名 | alias 指向 | 差异字段 |",
            "|---|---|---|---|",
        ]
        for a in alias_only:
            lines.append(f"| {a['id']} | {a['name']} | {a['base']} {a['base_name']} | {a['diff']} |")
        lines.append("")
    if pic_missing:
        lines += ["## 卡图待补", ""] + pic_missing + [""]

    text = "\n".join(lines)
    print()
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
