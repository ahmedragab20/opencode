# OpenCode config

Personal global config for [OpenCode](https://opencode.ai) v2.

Switch models in `opencode.json` using `provider/model` or `provider/model#effort`:

- `model`: default lead, pane retries and orchestration tier 4.
- `agents.worker.model`: worker subagents, worker panes and tiers 1–3.
- `agents.explore.model`: read-only searches.

Pane scripts read this global JSON file on each invocation. Session selections and
project overrides stay local to OpenCode. Standard panes and retries use the role's
effort (high if omitted). Check variant support before switching: tier 1 requests
medium, tiers 3–4 xhigh, and the final escalation max.

| Path | What it does |
|------|--------------|
| `opencode.json` | Model roles, compaction buffer, 5-minute stall limit for Zen and Go, denied skills |
| `cli.json` | TUI look and TUI plugins |
| `AGENTS.md` | Shared rules, synced from `~/dotfiles/ai/AGENTS.md`. Edit the shared part there |
| `agents/worker.md` | Scoped worker instructions and permissions |
| `agents/reviewer.md` | Independent reviewer, Claude Opus (max), can't edit the code |
| `commands/review-pane.md` | `/review-pane`: a review in its own pane |
| `skills/worker-pane/` | Runs a worker in its own pane, with a check and one retry on the configured lead model. Only when I ask for a pane; repetitive work goes to the `worker` subagent |
| `skills/orchestrate/` | Several workers at once, each in its own Git worktree |
| `scripts/` | The code behind the pane tools. `worker-pane.py` and `orchestrate.py` run Claude Code's scripts from `~/dotfiles/ai/claude/scripts` with OpenCode's models and sessions, so a change there reaches both. Tests: `python3 scripts/test_worker_pane.py`, and `python3 scripts/tests/orchestrate/run.py`, which runs Claude's own orchestrate tests on this version |
| `pane-registry/` | TUI plugin that records which herdr or Rex pane shows each session |
| `plugins/compact-at-240k.js` | Caps every model's window at 272k so compaction starts at 240k |
| `plugins/herdr-agent-state.js`, `herdr-*`, `tui.jsonc` | Installed and checked by herdr. Don't edit |

`service.json` holds the background server's password and is ignored by Git.

## Compaction

It starts at `window - buffer`. The buffer is 32,000 tokens and the plugin caps the window at 272,000,
so large models compact at 240,000. Models with a smaller window compact 32,000 tokens before their own
limit: about 230,000 for a 262k model and 168,000 for a 200k one. To move the trigger, change `WINDOW` in the plugin.

## After a change

```sh
opencode reload        # config, agents, skills and server plugins
opencode debug config  # which files were loaded
```

If `reload` says `Directory not found` for a deleted folder, such as an old worker's worktree, run it again: the first try drops the folder.

Restart the TUI after changing `cli.json` or `pane-registry/`.
