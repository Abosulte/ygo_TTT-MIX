"""合并各步 Markdown，限制 PR 正文和运行摘要的总长度，超长原文随明细上传。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

if __package__:
    from .lflist_common import MANUAL_HEAD, MANUAL_INTRO
else:
    from lflist_common import MANUAL_HEAD, MANUAL_INTRO

MAX_BYTES = 60_000
SECTIONS = [
    ("scripts", "上游脚本检查"), ("prune", "清理无对应卡片的脚本"),
    ("normalize", "行尾统一"), ("text", "卡片同步"),
    ("adopt", "异画收录"), ("report", "禁限表重建"),
]


def bounded_report(sections, directory, run_url):
    """保留完整小节，过长的节只留标题。避免截断 UTF-8 字符、表格或代码块。"""
    def join(parts):
        return "\n\n".join(p.rstrip("\n") for p in parts if p) + "\n"

    link = f"> [本次运行]({run_url})的 Artifact「报告明细」包含完整明细。"
    full = join(sections)
    footer = link if any(directory.glob("detail-*.md")) else ""
    body = join([full, footer])
    if len(body.encode("utf-8")) <= MAX_BYTES:
        return body

    (directory / "detail-report.md").write_text(full, encoding="utf-8", newline="\n")
    notice = "> 报告过长，已精简正文。完整汇总见 `detail-report.md`。\n" + link
    # 先给所有章节留出摘要位置，避免开头的大段 diff 把后面的人工待办挤掉。
    parts = [notice, *filter(None, sections)]
    for index in sorted(range(1, len(parts)), key=lambda i: len(parts[i].encode("utf-8")), reverse=True):
        heading = parts[index].partition("\n")[0][:100]
        parts[index] = f"{heading}\n\n> 此节请查阅完整汇总。"
        body = join(parts)
        if len(body.encode("utf-8")) <= MAX_BYTES:
            return body
    return notice + "\n"


def assemble(directory, run_url, status):
    def read(name, default=""):
        path = directory / (name + ".md")
        return path.read_text(encoding="utf-8") if path.is_file() else default

    sections = []
    reviews = Path("tools/script-review.md").read_text(encoding="utf-8")
    pending = sum(line.startswith("- [ ] ") for line in reviews.splitlines())
    if pending:
        sections.append(f"> `tools/script-review.md` 有 {pending} 项上游脚本待核对，合并不会自动勾选。")
    if "tools/lflist-state.json" in status:
        sections.append("> 合并后 `tools/lflist-state.json` 中本次更新的同步记录生效。")
    if os.environ.get("CARDS_SHA"):
        sections.append(f"> 本次检查的上游卡库版本为 `{os.environ['CARDS_SHA']}`。")
    manual = [read("manual-" + key) for key in ("scripts", "sync", "adopt")]
    if any(manual):
        sections.extend([MANUAL_HEAD, MANUAL_INTRO, *manual])
    for key, title in SECTIONS:
        sections.append(read(key, f"- {title}：**步骤未运行，没有生成报告**"))
    sections.append(f"## 改动文件\n\n```\n{status.rstrip()}\n```")
    return bounded_report(sections, directory, run_url)


if __name__ == "__main__":
    directory = Path("/tmp")
    repo = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
    run_url = f"{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    status = subprocess.check_output(["git", "status", "--porcelain"], text=True)
    report = assemble(directory, run_url, status)
    (directory / "pr-body.md").write_text(report, encoding="utf-8", newline="\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write(report)
