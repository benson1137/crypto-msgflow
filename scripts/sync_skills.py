#!/usr/bin/env python3
"""Sync the crypto-* skills from this repo to the personal workspace copy.

WHY TWO COPIES EXIST
    The repo copy (<repo>/.claude/skills/) is what gets published/backed up, so
    it must contain NO machine-specific absolute path -- it would be a broken
    path for anyone else. It also lives *inside* the project, so it can tell
    readers to derive the project root from the skill's own location.

    The workspace copy (~/.lark-channel-workspaces/claude/default/.claude/skills/)
    is personal and loads for every session in that workspace, including
    sessions whose cwd is not the project. It lives *outside* the project, so
    self-derivation is impossible there and the absolute path is mandatory.

    So the two copies are deliberately NOT byte-identical: same content, path
    guidance differs by deployment location. A plain `cp` in either direction is
    wrong -- it either leaks a personal path into the published copy or strips
    the absolute path the workspace copy needs. Hence this script.

WHAT IT GUARANTEES
    Repo is the single source of truth for content. Every rewrite below asserts
    its expected hit count, so if the wording drifts the sync fails loudly
    instead of silently shipping a half-translated file.

Usage:
    .venv/bin/python3 scripts/sync_skills.py --check    # CI/pre-commit: verify only
    .venv/bin/python3 scripts/sync_skills.py            # write workspace copy
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REPO_SKILLS = REPO / ".claude" / "skills"
WS_SKILLS = REPO.parent / ".claude" / "skills"

# The absolute project root the workspace copy must point at.
ABS_ROOT = str(REPO)

SKILLS = [
    "crypto-research-db",
    "crypto-news-triage",
    "crypto-priced-in-check",
    "crypto-verdict-write",
]

# repo text -> workspace text, with the exact number of expected occurrences.
# Keyed by skill name; skills absent here are copied verbatim.
REWRITES: dict[str, list[tuple[str, str, int]]] = {
    "crypto-research-db": [
        (
            "本 skill 在项目内（`<项目根>/.claude/skills/crypto-research-db/SKILL.md`），所以项目根就是\n"
            "自身往上 3 层。**不要写 `duckdb.connect(\"research.db\")`**——相对路径取决于 cwd，会连错库，\n"
            "或者悄悄建一个空库让你以为表都没了。用项目自带的 `connect_ro()`，它内部已解析绝对路径：",
            f"**项目根是绝对路径 `{ABS_ROOT}`。**\n"
            "本 skill 部署在工作目录的 `.claude/skills/` 下，**不在项目内**，所以不能靠 `Path(__file__)`\n"
            "往上推项目根，也不要写 `duckdb.connect(\"research.db\")`——相对路径会连错库（或悄悄建一个空库）。\n"
            "用项目自带的 `connect_ro()`，它内部已解析绝对路径：",
            1,
        ),
        (
            "# 从本文件位置推项目根：.claude/skills/<name>/SKILL.md → 上 3 层\n"
            "MSGFLOW = Path(__file__).resolve().parents[3]     # 脚本放在 skill 目录里时\n"
            "sys.path.insert(0, str(MSGFLOW))",
            f'MSGFLOW = "{ABS_ROOT}"\nsys.path.insert(0, MSGFLOW)',
            1,
        ),
        (
            "import sys\nfrom pathlib import Path\n\n",
            "import sys\n",
            1,
        ),
        (
            "临时脚本一般不放在 skill 目录里，此时最省事的是先 `cd` 到项目根再跑，`sys.path` 用 `\".\"`：\n\n"
            "```bash\ncd <项目根>            # 即本仓库 crypto-msgflow 的检出位置\n",
            "跑脚本用项目 venv（`duckdb` 等依赖装在里面，系统 python 没有）：\n\n"
            f"```bash\ncd {ABS_ROOT}\n",
            1,
        ),
        (
            "\n跑脚本**必须用项目 venv**（`duckdb`、`httpx` 等依赖装在里面，系统 python 没有）。\n",
            "\n",
            1,
        ),
    ],
    "crypto-verdict-write": [
        (
            "> **项目根**：本 skill 在 `<项目根>/.claude/skills/crypto-verdict-write/`，即自身往上 3 层。",
            f"> **项目根**：`{ABS_ROOT}`",
            1,
        ),
        (
            "cd <项目根>          # 本仓库 crypto-msgflow 的检出位置\n",
            f"cd {ABS_ROOT}\n",
            2,
        ),
    ],
}


def translate(skill: str, text: str) -> str:
    """Apply repo->workspace path rewrites, asserting each expected hit count."""
    for old, new, expected in REWRITES.get(skill, []):
        found = text.count(old)
        if found != expected:
            raise SystemExit(
                f"{skill}: expected {expected} occurrence(s) of\n"
                f"---\n{old[:160]}\n---\nbut found {found}. "
                "The repo wording drifted; update REWRITES in scripts/sync_skills.py."
            )
        text = text.replace(old, new)
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true",
                    help="verify the workspace copy is current; write nothing")
    args = ap.parse_args()

    stale, ok = [], []
    for skill in SKILLS:
        src = REPO_SKILLS / skill / "SKILL.md"
        if not src.exists():
            raise SystemExit(f"missing repo skill: {src}")
        if ABS_ROOT in src.read_text():
            raise SystemExit(
                f"{skill}: repo copy contains the absolute path {ABS_ROOT}. "
                "The published copy must stay machine-agnostic."
            )

        want = translate(skill, src.read_text())
        dst = WS_SKILLS / skill / "SKILL.md"
        if dst.exists() and dst.read_text() == want:
            ok.append(skill)
            continue
        stale.append(skill)
        if not args.check:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(want)

    for s in ok:
        print(f"  ok      {s}")
    for s in stale:
        print(f"  {'STALE' if args.check else'synced':7s} {s}")

    if args.check and stale:
        print(f"\n{len(stale)} skill(s) out of sync. Run without --check to fix.")
        return 1
    print(f"\n{len(ok)} current, {len(stale)} {'stale' if args.check else 'written'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
