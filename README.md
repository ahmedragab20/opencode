# OpenCode config

Personal global config for [OpenCode](https://opencode.ai) v2.

**Change the lead with `/models` in OpenCode.** The selection applies to this
session. Standalone retries, `worker-pane.py spawn --model=lead`, orchestration
tier 4 and the final escalation follow it on their next launch. Existing
workers and independent reviews keep their own models.

The global `provider.use` policies allow only OpenAI (`openai`) and Gemini
(`google-ai-plan`). Other providers stay unavailable even with saved accounts.
This also applies to models used by tools, including image and video generation.

Global defaults live in `opencode.json`:

- `model`: default for new sessions and fallback when the session model is unavailable. Build and Plan follow the session.
- `agents.general`, `agents.compaction`, `agents.summary`, `agents.title`: separate built-in roles.
- `agents.reviewer.model`: independent reviews. Leave off `#effort` so the lead chooses it for the scope.
- `agents.worker.model`: worker subagents, worker panes and tiers 1–3.
- `agents.explore.model`: read-only searches.

Standalone lead panes use the session's effort when supported, otherwise `high`.
Tier 1 requests `medium`, tiers 3–4 `xhigh`, and the final escalation `max`.
Automatic lead tiers step down when the selected model offers a lower maximum.
Explicit model and effort overrides take precedence.

For one worker, ask for the model by name. An orchestrated task can set
`"model": "google-ai-plan/gemini-4-neon", "effort": "high"` without changing the default.
The plan needs paths and checks; the skill documents manual verification.
The lead chooses concurrency per run. Set `panes` to any positive integer or
omit it for all ready tasks. `spawn --panes N` changes the count without
interrupting running workers. Standalone worker limits apply separately.
Acceptance stops for out-of-scope files and requires fresh review after edits.
The run log records each attempt's elapsed seconds and available OpenCode usage
counters. USD is the reported session cost; subscription charges may differ.

For `/review-pane`, the lead selects `low` through `max` based on risk and scope.
When calling `review-pane.py spawn` directly, pass `--effort=<level>`. A follow-up
with `--prev-run-id` keeps the same model and effort. Use `--model=provider/model`
for a one-off override. The old `REVIEW_PANE_MODEL` and `REVIEW_PANE_EFFORT`
environment variables no longer override the global role.

## Design and permissions

Ask to “submit new design proposals” to use the shared `penpot-design` skill.
OpenCode connects to the global Penpot MCP server automatically. In Penpot,
choose **MCP → Connect** in one tab. The account setting persists. Keep that tab
awake and navigate between files in it; reconnect after a reload or a new tab.
Use `opencode mcp list` for client status and `/mcps` for sign-in. See
[Penpot's connection guide](https://help.penpot.app/mcp/#keep-the-penpot-tab-active).

The TUI auto-accepts prompts. Global `tool.use` denials still block matched
destructive shell commands. Worker and reviewer profiles deny Penpot access.
Shell matching covers commands OpenCode can inspect; it cannot isolate arbitrary
scripts or the setup and verification commands run inside the orchestrator.

| Path | What it does |
|------|--------------|
| `opencode.json` | Allowed providers, model roles, compaction settings, tool policies and denied skills |
| `cli.json` | TUI look and TUI plugins |
| `AGENTS.md` | Shared rules, synced from `~/dotfiles/ai/AGENTS.md`. Edit the shared part there |
| `agents/worker.md` | Scoped worker instructions and permissions |
| `agents/reviewer.md` | Independent review instructions and read-only code permissions |
| `commands/review-pane.md` | `/review-pane`: a review in its own pane |
| `skills/worker-pane/` | Runs a worker in its own pane, with a check and one retry on the current lead model. Only when I ask for a pane; repetitive work goes to the `worker` subagent |
| `skills/orchestrate/` | Several workers at once, each in its own Git worktree |
| `scripts/` | `worker-pane.py` and `orchestrate.py` reuse `~/dotfiles/ai/claude/scripts` with OpenCode's models and sessions. Tests: `python3 scripts/test_review_pane.py`, `python3 scripts/test_worker_pane.py`, `python3 scripts/tests/orchestrate/run.py` |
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

Valid `cli.json` changes reload live. Reopen the TUI if a changed terminal plugin needs to be loaded again.
