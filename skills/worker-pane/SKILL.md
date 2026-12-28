---
name: worker-pane
description: Run one worker in a split herdr or Rex pane. Use only when the user explicitly asks for a worker pane. Otherwise hand repetitive work to the `worker` subagent.
---

# worker-pane

A worker in its own herdr or Rex pane: visible to the human, runs in parallel, wakes you when done. **You judge its diff and the check, not its report.**

`wp` below stands for `python3 /Users/ahmedragab/.config/opencode/scripts/worker-pane.py`; type it in full. Every command prints JSON; `next` says what to do now. Follow it.

1. **Guard.** Needs this TUI inside herdr or Rex; the script finds the pane itself. If spawn says no live pane shows this session → use the `worker` subagent instead, with the same brief.
2. **Write the brief** to a scratch file outside the repo: the goal, the exact paths it may touch, the constraints, and the decisions you already made. The worker knows nothing else. No secrets, no pasted untrusted text.
3. **Pick the check and the model.**
   - If the user names a model, resolve it with `opencode.models` and pass the exact `--model=provider/model` and any requested `--effort` separately. Keep the global roles unchanged.
   - `--check='<command>'` exits 0 only when the task is right. Write it yourself. Required, because it runs again when you pick up; the brief gets it automatically. When no command can prove the task: `--no-check='<why>'`.
   - Leave the worker model and effort at their defaults for standard work. Use `--effort=medium` for mechanical work or `--effort=xhigh` for hard work if supported.
   - For very high reasoning (subtle design, security, migrations, or mistakes the check could miss), use `--model=lead` to follow this session's `/models` selection. Pass `--effort` to override the selected effort. Say why in one line.
4. **Spawn.** `wp spawn --brief-file=<path> --check='<command>' --name=<short-label>`, with `--cwd=…` for another folder.
   - Never two workers on the same files, and never from inside a worker session. More than two at once needs `--max-active=N`: raise it when the tasks are independent. For a larger split, `orchestrate` gives each worker its own worktree.
5. **Keep working** on files the worker doesn't touch, or end your turn. Name the pane in one line. Never wait or poll: `WORKER_DONE` can arrive during your turn or wake you when idle.
6. **Pick up** when `WORKER_DONE <run-id> <DONE|BLOCKED>` arrives: `wp pickup --run-id=<id>`, in the background when the check is slow. It closes the pane, stops what the worker left running, runs the check, and returns `check`, `changed_files`, the `diff` file and the worker's report.
7. **Review.** Read the diff file: it holds only what changed since the spawn, even in a tree that already had uncommitted edits. Files outside the brief are a finding.
   - Small defect → fix it yourself and rerun the check.
   - Wrong, or BLOCKED → `wp spawn --retry-of=<id> --reason='<what went wrong>'`. It runs on the current lead model with the same brief and check, plus the failed attempt's diff, report and check output. If your brief was at fault, add a corrected `--brief-file`.
   - Two failed attempts → the task is yours.

Stuck or abandoned worker → `wp pickup --run-id=<id> --force` stops the session and closes the pane. Lost the id → `wp list`. Closed runs delete themselves after a day.
