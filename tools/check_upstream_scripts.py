#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查上游 ygopro-scripts 相对上次基线的改动，提醒维护者核对 TTT-MIX/script。

只比上游「基线 → 本次」两个版本：TTT-MIX/script 里是旧效果脚本，和上游内容本来就不同，
拿两边内容比对必然全量误报。基线 scripts_sha 记在 tools/lflist-state.json，随 PR 合并生效。
只提醒，不改脚本。
"""
from __future__ import annotations

import argparse
import difflib
import http.client
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

UPSTREAM = "Fluorohydride/ygopro-scripts"
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
CARD_RE = re.compile(r"^c(\d+)\.lua$")
KIND = {"added": "新增", "removed": "删除", "modified": "修改"}
SOURCE5_HINT = "该卡亦存在于源数卡库中"
DIFF_LINES = 60   # 单个脚本在正文展示的 diff 行数上限
DIFF_TOTAL = 600  # 正文 diff 总行数预算，超出部分只进 Artifact


class CheckError(RuntimeError):
    """上游查询失败：报告写明原因，不推进基线，下一轮重试。"""


def get(url: str, token: str | None = None) -> bytes:
    headers = {"User-Agent": "ttt-mix-script-check"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            # 404 / 422 由基线检查识别，权限错误等也不重试。
            if attempt == 2 or not (exc.code in (408, 429) or 500 <= exc.code < 600):
                raise
            exc.close()
        except (OSError, http.client.IncompleteRead) as exc:
            if attempt == 2:
                raise CheckError(f"请求 {url} 失败：{exc}") from exc
        time.sleep(2 ** attempt)


def api(url: str, token: str | None):
    try:
        return json.loads(get(url, token).decode("utf-8"))
    except ValueError as exc:
        raise CheckError(f"上游返回的不是合法 JSON：{url}") from exc


def latest_head(repo: str, token: str | None) -> str:
    data = api(f"{API}/repos/{repo}/commits?per_page=1", token)
    sha = data[0].get("sha") if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise CheckError(f"查询上游 {repo} 最新提交未返回有效 SHA")
    return sha


def fetch_tree(repo: str, sha: str, token: str | None, missing_ok: bool = False):
    """提交的完整文件树：路径 → blob sha。只比 blob sha，不下载全部脚本。"""
    try:
        data = api(f"{API}/repos/{repo}/git/trees/{sha}?recursive=1", token)
    except urllib.error.HTTPError as exc:
        if missing_ok and exc.code in (404, 422):
            return None  # 基线被强制推送重写，找不回来了
        raise CheckError(f"读取上游 {sha[:10]} 的文件树失败：HTTP {exc.code}") from exc
    if data.get("truncated"):
        raise CheckError(f"上游 {sha[:10]} 的文件树被 GitHub 截断，无法完整比对")
    return {i["path"]: i["sha"] for i in data["tree"] if i.get("type") == "blob"}


def fetch_script(repo: str, sha: str, name: str) -> str:
    url = f"{RAW}/{repo}/{sha}/{urllib.parse.quote(name)}"
    try:
        return get(url).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise CheckError(f"下载 {name}@{sha[:10]} 失败：HTTP {exc.code}") from exc


def card_id(name: str) -> int | None:
    m = CARD_RE.match(name)
    return int(m.group(1)) if m else None


def local_names(scripts_dir) -> list[str]:
    d = Path(scripts_dir)
    if not d.is_dir():
        raise CheckError(f"找不到脚本目录：{d}")
    return sorted(p.name for p in d.iterdir() if p.is_file() and p.suffix == ".lua")


def source5_ids(path) -> set[int]:
    """源数卡库里的卡号。文件缺失不能静默跳过，否则会漏掉提示。"""
    p = Path(path)
    if not p.is_file():
        raise CheckError(f"找不到源数卡库：{p}")
    try:
        con = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return {int(r[0]) for r in con.execute("SELECT id FROM datas")}
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise CheckError(f"读取源数卡库 {p} 失败：{exc}") from exc


def read_state(path) -> dict:
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"读取状态文件 {p} 失败：{exc}") from exc


def changed_scripts(names, base_tree: dict, head_tree: dict) -> list[dict]:
    """上游两版之间有差异的同名脚本，按卡号排序。"""
    out = []
    for name in names:
        old, new = base_tree.get(name), head_tree.get(name)
        if old != new:
            kind = "added" if old is None else "removed" if new is None else "modified"
            out.append({"name": name, "kind": kind})
    return sorted(out, key=lambda c: (card_id(c["name"]) is None, card_id(c["name"]) or 0))


def diff_lines(old: str, new: str) -> list[str]:
    """上游旧版 → 新版的 unified diff 正文；前两行是固定的 ---/+++ 文件头，去掉。"""
    return list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), fromfile="a", tofile="b", lineterm="", n=3))[2:]


def load_entries(changes, source5: set[int], repo: str, base: str, head: str) -> list[dict]:
    """给每个改动脚本取上游两版原文算 diff；上游一次重构可能命中很多脚本，并发下载。"""
    def load(ch):
        old = "" if ch["kind"] == "added" else fetch_script(repo, base, ch["name"])
        new = "" if ch["kind"] == "removed" else fetch_script(repo, head, ch["name"])
        return diff_lines(old, new)

    with ThreadPoolExecutor(max_workers=8) as pool:
        diffs = list(pool.map(load, changes))

    entries = []
    for ch, diff in zip(changes, diffs):
        cid = card_id(ch["name"])
        entries.append({**ch, "diff": diff, "in_source5": cid is not None and cid in source5})
    return entries


def render_summary(repo, base, head, total, entries, note, error=None) -> str:
    lines = ["## 上游脚本检查", ""]
    if error:
        lines += [f"- **未能检查上游脚本**：{error}", "- 本次不推进脚本基线，下一轮会重试。"]
    else:
        lines.append(f"- 上游 `{repo}`，本次 `{head[:10]}`（`TTT-MIX/script` 共 {total} 个脚本）")
        if note == "created":
            lines.append(f"- 首次记录脚本基线 `{head[:10]}`，本次不比对历史改动；基线随本 PR 合并后生效。")
        elif note == "reset":
            lines.append(f"- 上次基线 `{base[:10]}` 在上游已找不到（可能被强制推送重写），已重置为 "
                         f"`{head[:10]}`，本次不比对；请确认没有脚本改动被跳过。")
        elif entries:
            lines.append(f"- 基线 `{base[:10]}` → `{head[:10]}`：{len(entries)} 个同名脚本有改动，"
                         "已列进「需人工处理」并附 diff。")
        else:
            lines.append(f"- 基线 `{base[:10]}` → `{head[:10]}`：同名脚本无改动。")
    return "\n".join(lines) + "\n"


def render_manual(repo, base, head, entries) -> tuple[str, str]:
    """「需人工处理」小节，以及正文 diff 被截断时才需要的全量明细。"""
    if not entries:
        return "", ""
    lines = [
        f"### 上游脚本有修改（{len(entries)} 个，请检查对应脚本是否需要更新）", "",
        f"上游 `{repo}` 在 `{base[:10]}` → `{head[:10]}` 之间改动了下列与 `TTT-MIX/script` 同名的脚本"
        f"（[上游对比](https://github.com/{repo}/compare/{base}...{head})）。"
        "比的是上游新旧两版，**不是**拿上游和本地脚本比内容——本地是旧效果脚本，本来就不同。"
        "本流程不会改脚本，请逐个判断是否需要更新。", "",
        "| 脚本 | 上游改动 | 备注 |", "|---|---|---|",
    ]
    for e in entries:
        note = f"**{SOURCE5_HINT}**" if e["in_source5"] else ""
        lines.append(f"| `{e['name']}` | {KIND[e['kind']]} | {note} |")
    lines.append("")

    used, omitted, truncated = 0, 0, False
    detail = ["## 上游脚本检查：全量明细", ""]
    for e in entries:
        title = f"`{e['name']}` — 上游{KIND[e['kind']]}"
        hint = [f"{SOURCE5_HINT}。", ""] if e["in_source5"] else []
        detail += [f"### {title}", "", *hint, "```diff", *e["diff"], "```", ""]
        if used >= DIFF_TOTAL:
            omitted += 1
            truncated = True
            continue
        lines += [f"#### {title}", "", *hint]
        if not e["diff"]:
            lines += ["上游两版按文本 diff 没有差异（可能只改了空白或行尾）。", ""]
            continue
        room = min(DIFF_LINES, DIFF_TOTAL - used)
        shown = e["diff"][:room]
        used += len(shown)
        if len(shown) < len(e["diff"]):
            truncated = True
            shown.append(f"…（共 {len(e['diff'])} 行，已截断，完整版见 Artifact「报告明细」）")
        lines += ["```diff", *shown, "```", ""]

    if omitted:
        lines += [f"> 其余 {omitted} 个脚本的 diff 见本次运行的 Artifact「报告明细」。", ""]
    detail = "\n".join(detail) if truncated else ""
    return "\n".join(lines), f"{detail}\n" if detail else ""


def write(path, text: str) -> None:
    if path:
        Path(path).write_bytes(text.encode("utf-8"))  # 报告一律 LF


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="检查上游 ygopro-scripts 的改动并提醒维护者")
    ap.add_argument("--scripts-dir", default="TTT-MIX/script")
    ap.add_argument("--source5", default="TTT-MIX/5_Neweffect_TTT.cdb")
    ap.add_argument("--state", default="tools/lflist-state.json")
    ap.add_argument("--upstream", default=UPSTREAM)
    ap.add_argument("--base", help="覆盖基线提交号（默认取 state 的 scripts_sha）")
    ap.add_argument("--head", help="本次上游提交号（默认查上游最新提交）")
    ap.add_argument("--report", help="流程摘要报告")
    ap.add_argument("--manual-report", help="「需人工处理」小节（有改动才写内容）")
    ap.add_argument("--detail-report", help="正文 diff 被截断时写全量明细")
    ap.add_argument("--result", help="写检查结果 JSON，供工作流决定是否推进基线")
    ap.add_argument("--probe", action="store_true",
                    help="只比文件树、不下载原文，stdout 输出一行 true/false 供门控判断")
    args = ap.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or None
    result = {"status": "error", "upstream": args.upstream, "base": "", "head": "",
              "advance": False, "note": "", "changed": [], "error": None}
    summary = manual = detail = ""
    try:
        names = local_names(args.scripts_dir)
        base = (args.base or str(read_state(args.state).get("scripts_sha") or "")).strip()
        head = args.head or latest_head(args.upstream, token)
        result.update(base=base, head=head)
        changes, note = [], ""
        if not base:
            note = "created"
        elif base != head:
            base_tree = fetch_tree(args.upstream, base, token, missing_ok=True)
            if base_tree is None:
                note = "reset"
            else:
                changes = changed_scripts(names, base_tree, fetch_tree(args.upstream, head, token))
        result.update(status="ok", note=note, advance=bool(note or changes),
                      changed=[c["name"] for c in changes])
        if args.probe:
            print("true" if result["advance"] else "false")
            return 0
        entries = load_entries(changes, source5_ids(args.source5), args.upstream, base, head) if changes else []
        result["reviews"] = [{"name": e["name"], "kind": KIND[e["kind"]], "in_source5": e["in_source5"]}
                             for e in entries]
        summary = render_summary(args.upstream, base, head, len(names), entries, note)
        manual, detail = render_manual(args.upstream, base, head, entries)
    except (CheckError, urllib.error.HTTPError) as exc:
        error = str(exc) if isinstance(exc, CheckError) else f"GitHub API 返回 HTTP {exc.code}"
        result.update(status="error", advance=False, error=error)
        if args.probe:
            print(f"[警告] 上游脚本探测失败：{error}", file=sys.stderr)
            return 1
        summary = render_summary(args.upstream, result["base"], result["head"], 0, [], "", error)

    write(args.report, summary)
    write(args.manual_report, manual)
    if detail:  # 没截断就不写，免得汇总步骤以为有明细要指向 Artifact
        write(args.detail_report, detail)
    write(args.result, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(summary, end="")
    if result["error"]:
        print(f"[警告] 上游脚本检查失败：{result['error']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
