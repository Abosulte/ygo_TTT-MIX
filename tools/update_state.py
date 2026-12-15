"""禁限表工作流的门控和状态提交。仅在打包校验通过后写状态。"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

STATE = Path("tools/lflist-state.json")
REVIEWS = Path("tools/script-review.md")
POOL = ("TTT-MIX/*.cdb", "TTT-MIX/lflist.conf", "TTT-MIX/pics")


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def checked_sha(value: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}", value):
        raise ValueError("无效的上游提交号")
    return value


def needs_update(state, sha, *, noop, scripts, orphans):
    """缓存只证明同一对提交经过完整验证且无改动。两种脚本探测独立生效。"""
    if scripts or orphans or state.get("adopt_pending"):
        return True
    return state.get("cards_sha") != sha and not noop


def review_batch(result):
    reviews = result["reviews"]
    if not reviews or [r["name"] for r in reviews] != result["changed"]:
        raise ValueError("脚本变动与待办清单不符，不能推进基线")
    repo = result["upstream"]
    base, head = checked_sha(result["base"]), checked_sha(result["head"])
    url = f"https://github.com/{repo}/compare/{base}...{head}"
    lines = [f"## [{base[:10]} → {head[:10]}]({url})", ""]
    for row in reviews:
        hint = "（源数卡库）" if row["in_source5"] else ""
        lines.append(f"- [ ] `{row['name']}` 上游{row['kind']}{hint}")
    return "\n".join(lines) + "\n"


def plan(old, sha, *, pool_changed, lflist_hash, adopted, scripts, pruned):
    state = dict(old)
    titles = []
    batch = ""
    # 关闭收录或数量超限时，仍记录实际写入的字段和禁表，但不能跳过下轮收录。
    if pool_changed or not old or (adopted and old.get("adopt_pending")):
        state.update(upstream="mycard/ygopro-database", cards_sha=checked_sha(sha),
                     lflist_sha256=lflist_hash)
        if adopted:
            state.pop("adopt_pending", None)
        else:
            state["adopt_pending"] = True
        titles.append("自动更新卡池、效果文本与禁限表" if pool_changed else "记录卡库与异画收录状态")

    if scripts.get("status") == "ok" and scripts.get("advance"):
        if scripts["base"] != old.get("scripts_sha", ""):
            raise ValueError("检查使用的脚本基线与仓库不符")
        if scripts["changed"]:
            batch = review_batch(scripts)
            titles.append("上游脚本改动提醒")
        elif scripts["note"] in ("created", "reset"):
            titles.append("建立或重置上游脚本基线")
        else:
            raise ValueError("脚本基线推进缺少依据")
        state.update(scripts_upstream=scripts["upstream"], scripts_sha=checked_sha(scripts["head"]))
    if pruned:
        titles.append("清理无对应卡片的脚本")
    return state, batch, "、".join(titles)


def record(directory, sha):
    old = load(STATE)
    scripts = load(directory / "scripts-result.json")
    adopted = os.environ["ADOPTED"] == "true"
    prune = load(directory / "prune-result.json")
    pool_changed = bool(subprocess.check_output(["git", "status", "--porcelain", "--", *POOL]))
    digest = hashlib.sha256(Path("TTT-MIX/lflist.conf").read_bytes()).hexdigest()
    state, batch, title = plan(old, sha, pool_changed=pool_changed, lflist_hash=digest,
                               adopted=adopted, scripts=scripts, pruned=prune.get("orphans"))
    if batch:
        text = REVIEWS.read_text(encoding="utf-8")
        REVIEWS.write_text(text.rstrip("\n") + "\n\n" + batch, encoding="utf-8", newline="\n")
    if state != old:
        state["generated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8", newline="\n")
        print(STATE.read_text(encoding="utf-8"))
    # 只允许完整、无待提交文件的运行留下免重建标记，任何未合并的 PR 都不能靠它跳过。
    noop = (adopted and scripts.get("status") == prune.get("status") == "ok"
            and not subprocess.check_output(["git", "status", "--porcelain"]))
    return {"title": title or "自动更新卡池、效果文本与禁限表", "noop": str(noop).lower()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gate", action="store_true")
    parser.add_argument("--reports", type=Path, default=Path("/tmp"))
    args = parser.parse_args()
    sha = checked_sha(os.environ["CARDS_SHA"])
    if args.gate:
        state = load(STATE)
        noop = os.environ.get("NOOP_HIT") == "true"
        scripts = os.environ["SCRIPTS"] == "true"
        orphans = os.environ["ORPHANS"] == "true"
        changed = needs_update(state, sha, noop=noop, scripts=scripts, orphans=orphans)
        print(f"上游卡库 {sha}，仓库记录 {state.get('cards_sha') or '无'}，"
              f"命中无改动记录 {noop}，待收录 {state.get('adopt_pending', False)}，"
              f"脚本变动或基线更新 {scripts}，待清理 {orphans}")
        outputs = {"changed": str(changed).lower()}
    else:
        outputs = record(args.reports, sha)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for key, value in outputs.items():
            print(f"{key}={value}")
            print(f"{key}={value}", file=out)


if __name__ == "__main__":
    main()
