# AGENTS.md

規則本體在 `CLAUDE.md`，這裡不重寫。本檔只補：非 Claude 的工具（Codex、Gemini CLI 等）要自己做哪些事。
Why：Claude 中斷時，每晚 D-Plan 要能從另一個入口接著做。

## 開工先讀

| 順序 | 檔案 | 為什麼 |
|---|---|---|
| 1 | `CLAUDE.md` | 寫碼、測試、回報規則 |
| 2 | `CONTEXT.md` | `CLAUDE.md` 開頭的 `@CONTEXT.md` 是 Claude 專用語法，其他工具要自己開 |
| 3 | `docs/style.md` | 寫碼或審 diff 前必讀 |

## Claude 會自動做、其他工具要手動做

| Claude 的機制 | 手動做法 |
|---|---|
| 開 session 帶入上次進度（SessionStart hook） | `echo '{}' \| /Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 .claude/hooks/session_context.py` |
| 回合結束強制跑測試（Stop hook） | 改過 `.py` 就跑 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 -m pytest` |
| `/daily-run`、`/issue` 等斜線指令 | 打開 `.claude/skills/<名稱>/SKILL.md` 照做；`$ARGUMENTS` 換成指令後面的參數 |

- 例：使用者說 `/daily-run test 2026-10-28`，就是照 `.claude/skills/daily-run/SKILL.md` 做，參數是 `test 2026-10-28`。
- SKILL.md 寫「停下來問」的地方，一樣要停，不可自己猜。
