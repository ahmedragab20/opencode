# OpenCode config

Personal global config for [OpenCode](https://opencode.ai) v2.

**Change the lead with `/models` in OpenCode.** The selection applies to this
session. Standalone retries, `worker-pane.py spawn --model=lead`, orchestration
tier 4 and the final escalation follow it on their next launch. Existing
workers and independent reviews keep their own models.

The global `provider.use` policies allow OpenAI (`openai`), Gemini
(`google-ai-plan`) and OpenCode Go (`opencode-go`).
Other providers stay unavailable even with saved accounts.
This also applies to models used by tools, including image and video generation.

Change role models in `opencode.json` under `agents.<role>.model`.
Use `provider/model` with an optional `#effort`. Agent files hold instructions and permissions.

- `model`: default for new sessions and fallback when the session model is unavailable. Build and Plan follow the session.
- `agents.general`, `agents.compaction`, `agents.summary`, `agents.title`: separate built-in roles.
- `agents.reviewer.model`: independent reviews. Leave off `#effort` so the lead chooses it for the scope.
- `agents.worker.model`: worker subagents, worker panes and tiers 1–3.
- `agents.explore.model`: read-only searches.
- `agents.swarm.model`: swarm members and the secondary coding worker. Ask for a swarm to use this role in parallel. Otherwise the lead chooses when to use it.

For `/review-pane`, the coordinator supplies the scope and concerns. The reviewer
reads the diff each round and chooses how many investigators to use and what to
assign them. Straightforward reviews can run solo. There is no fixed swarm size.
`review-swarm` investigators use `agents.swarm.model` with read and search
permissions only. Their assigned paths are instructions, not a filesystem sandbox.
The reviewer checks their evidence and records the verdict.
`--swarm-model=provider/model#variant` overrides only the investigators for this
review chain.

Standalone lead panes use the session's selected effort, or `high` when unset.
`WORKER_PANE_MODEL` and `WORKER_PANE_EFFORT` do not override the roles.
Tier 1 requests `medium`, tiers 3–4 `xhigh`, and the final escalation `max`.
Automatic lead tiers step down when the selected model offers a lower maximum.
Choose a worker that supports the requested tiers. Unsupported explicit
efforts fail before launch. Orchestration preserves each explicit task model
and effort across escalation; unpinned fields follow the new tier.

The lead interprets plain-language overrides for one task. For example, “swarm using
Helium” runs every swarm member on Helium at `xhigh`, its highest available
effort. The next swarm returns to its configured default. An orchestrated task can set
`"model": "google-ai-plan/gemini-4-neon", "effort": "high"` without changing the default.
The plan needs paths and checks; the skill documents manual verification.
The lead chooses concurrency per run. Set `panes` to any positive integer or
omit it for all ready tasks. `spawn --panes N` changes the count without
interrupting running workers. Standalone worker limits apply separately.
Orchestration blocks acceptance of out-of-scope files and requires fresh
review after edits. Swarm members have editing tools for coding assignments.
Their research-only instructions and path limits rely on compliance with
the brief. Use `explore` for read-only searches. Worktrees isolate Git changes;
they do not sandbox shell commands.
The run log records each attempt's elapsed seconds and available OpenCode usage
counters. USD is the reported session cost; subscription charges may differ.

For `/review-pane`, the lead selects `low` through `max` based on risk and scope.
When calling `review-pane.py spawn` directly, pass `--effort=<level>`. A follow-up
with `--prev-run-id` keeps the same model and effort. Use `--model=provider/model`
for a one-off override. The old `REVIEW_PANE_MODEL` and `REVIEW_PANE_EFFORT`
environment variables no longer override the global role.

## Design and permissions

Ask to “submit new design proposals” to use the shared `local-studio` skill.
OpenDesign stores editable HTML and versioned reviews locally. Only an explicit
share request authorizes sending selected boards to Cloudflare. Build is the
only agent configured to use the read-only `studio` bridge and Cloudflare MCP.
Use `opencode mcp list` for status
and `/mcps` for sign-in. Keep account permissions scoped to the deployment.

Run `studio` to launch or focus the OpenDesign desktop canvas on this Mac.
`studio demo` opens Fieldnotes. `studio <folder>` selects a previously imported
folder; use Open folder in Studio to grant access the first time.
`studio status` checks the app and `studio stop` stops its dedicated services.
`studio serve --dir docs/design --json` prints a URL without opening a tab.
The dotfiles installer links `scripts/studio.py` as `~/.local/bin/studio`.
The launcher uses the latest installed nvm
Node 24. The MCP server runs separately in a macOS sandbox with access to
numbered snapshots under `~/Ragab/Projects` and no network or write access.

The TUI auto-accepts prompts. Global `tool.use` denials still block matched
destructive shell commands. Worker and reviewer profiles deny Cloudflare access.
Shell matching covers commands OpenCode can inspect; it cannot isolate arbitrary
scripts or the setup and verification commands run inside the orchestrator.

| Path | What it does |
|------|--------------|
| `opencode.json` | Allowed providers, model roles, compaction settings, tool policies and denied skills |
| `cli.json` | TUI look and TUI plugins |
| `AGENTS.md` | Shared rules, synced from `~/dotfiles/ai/AGENTS.md`. Edit the shared part there |
| `agents/worker.md` | Scoped worker instructions and permissions |
| `agents/swarm.md` | Parallel investigation and secondary coding instructions |
| `agents/reviewer.md` | Independent review instructions and read-only code permissions |
| `agents/review-swarm.md` | Read-only investigators for complex reviews |
| `commands/review-pane.md` | `/review-pane`: a review in its own pane |
| `skills/worker-pane/` | Runs a worker in its own pane, with a check and one retry on the current lead model. Only when I ask for a pane; repetitive work goes to the `worker` subagent |
| `skills/orchestrate/` | Several workers at once, each in its own Git worktree |
| `scripts/` | `worker-pane.py` and `orchestrate.py` reuse `~/dotfiles/ai/claude/scripts` with OpenCode's models and sessions. Tests: `python3 scripts/test_review_pane.py`, `python3 scripts/test_worker_pane.py`, `python3 scripts/tests/orchestrate/run.py` |
| `pane-registry/` | TUI plugin that records which herdr or Rex pane shows each session |
| `plugins/compact-at-240k.js` | Caps every model's window at 272k so compaction starts at 240k |
| `plugins/herdr-agent-state.js`, `herdr-*`, `tui.jsonc` | Installed and checked by herdr. Don't edit |

`service.json` holds the background server's password and is ignored by Git.

## Compaction

Compaction follows the session model. The OpenAI provider requests native
compaction for automatic and manual requests. Support depends on the model
and deployment. Other providers use session-model summaries. Switching away
from a native checkpoint can replay the original history. The `summary` and
`title` agents have separate model settings.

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
