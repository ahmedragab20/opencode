# OpenCode v2 on macOS

Personal [OpenCode](https://opencode.ai/docs/config) configuration for
`~/.config/opencode`. The lead owns the final diff and verification. It can
delegate work inside the session or open visible worker and review panes in
Herdr or Rex.

| To… | Use |
| --- | --- |
| Switch the lead for this session | `/models` |
| Investigate independent questions in parallel | “Use a swarm to check …” |
| Watch one scoped task run | “Run this in a worker pane …” |
| Split a larger change across Git worktrees | “Orchestrate …” |
| Get an independent verdict | `/review-pane`, `/review-pane --staged` or `/review-pane main..feature` |
| Compare editable UI proposals locally | “Submit new design proposals …” |

## Models and delegation

[opencode.json](opencode.json) sets the default `model` and each
`agents.<role>.model`. [AGENTS.md](AGENTS.md) describes when to delegate.
The [agent files](agents/) define instructions and permissions.

| Role | Configured model | Responsibility |
| --- | --- | --- |
| Build and Plan | Session selection, default `openai/gpt-6.3-astra` | Lead the task |
| `explore` | `opencode-go/deepseek-v4.1-flash#max` | Read-only searches |
| [swarm](agents/swarm.md) | `opencode-go/deepseek-v4.1-flash#max` | Investigate in parallel or edit explicitly assigned paths |
| [worker](agents/worker.md) | `google-ai-plan/gemini-helium#high` | Scoped edits with a check, including repetitive work |
| [reviewer](agents/reviewer.md) | `openai/gpt-6.3-astra` | Independently review a change at the effort chosen for its risk |
| [review-swarm](agents/review-swarm.md) | Inherits `agents.swarm.model` in review panes | Answer a specific review question using read and search tools |
| `general`, `summary`, `title` | `openai/gpt-6.3-astra` | Separately configurable built-in roles |
| `compaction` | Session model | Reduce context when the input budget runs low |

**For one task**, name the role and model in the request. “Use Helium for
this swarm” applies to every member and retry in that swarm. For a model-only
`swarm` or `explore` override, the lead checks for `max`, then `xhigh`, and
asks before going lower. An unsupported explicit effort stops the launch.

**For a lasting change**, edit the role in `opencode.json` using
`provider/model#effort`. Omit the suffix for the reviewer so the lead can
choose effort per review. The old `WORKER_PANE_*` and `REVIEW_PANE_*` model
and effort variables no longer select these roles.

The global `provider.use` policy allows only `openai`, `google-ai-plan` and
`opencode-go`, including models used by media tools. `claude-agent` models
are disabled. Signing in to another provider leaves the policy in place.

## Workers and worktrees

The [pane registry](pane-registry/tui.js) identifies the Herdr or Rex pane
showing the current session. Pane commands need a live match. Without one,
use in-session workers. An independent pane review requires the terminal.

### One visible worker

Ask for a [worker pane](skills/worker-pane/SKILL.md) with the intended result,
allowed paths and a check. The lead collects the result with `pickup`, reads
the diff and verifies the check. One retry can use the current lead with the
original brief, failed diff, report and check output.

`worker-pane.py spawn --model=lead` uses the session's selected effort or
`high` if unset. Switching `/models` affects the next lead launch. Running
workers and independent reviews keep their models.

### Several workers

[Orchestration](skills/orchestrate/SKILL.md) starts from a Git checkout with
no tracked changes. Give each task paths, a check and any dependencies. Ready
tasks run in separate worktrees. Set `panes` to a positive limit or omit it
to launch all ready tasks. `spawn --panes N` changes capacity while running
workers finish.

| Tier | Use for | Model and effort |
| --- | --- | --- |
| 1 | Mechanical edits covered by a check | Worker, `medium` |
| 2 (default) | Scoped features and fixes | Worker, configured effort |
| 3 | Cross-module changes or concurrency | Worker, `xhigh` |
| 4 | High-impact work a check might miss | Current lead, `xhigh` |
| Final escalation | A failed tier 4 attempt | Current lead, `max` |

Automatic lead efforts step down to the highest supported level within the
tier. Explicit task `model` and `effort` settings survive escalation independently.
The lead reviews every diff. Out-of-scope files block acceptance, and edits
after review require another review.

Run state, notebooks and logs live in `~/.orchestrate/<run>/` by default.
`ORCHESTRATE_HOME` overrides this shared directory for both clients. Each worker
uses `orch-task/<slug>/<task>` in its own `.orchestrate/worktrees/<slug>/<task>`
checkout under the main repository. Git ignores these via its local exclude file.
`status` shows the branch, path, current attempt, QA requirements and lead
notebook. Use
`jot --todo "..." --decision "..." --next "..."` to checkpoint the handoff,
`jot --note "..."` for observations and `jot --resolve N` to close a todo.
After compaction or takeover, read `status` and the generated `jot.md`.
`watch` returns a batch of pending reports; deduplicate by attempt ID.

Use `scratch --head <qa.head> -- <command> [args...]` for foreground QA
on a disposable Git archive. It removes the copy and its temporary files
after success or failure. Keep small reports in `$ORCH_EVIDENCE`. The next
`scratch`, `finish` or `abort` reclaims interrupted copies once QA is idle.
External caches and manually created worktrees need separate cleanup.
`sweep` reports leftovers; `sweep --fix` reports any failed removals.
`start`, `finish` and `abort` prune closed run records, notebooks and evidence
after 30 days by default (`ORCHESTRATE_LOG_TTL_DAYS`).

`finish` requires all todos resolved, a recorded independent `PASS` per
retained task and a separate `LGTM` per phase (default `main`) on the
current integration commit. See [how to record QA](skills/orchestrate/SKILL.md#record-the-results).
The lead verifies the agent identities and evidence. A new commit reopens
all QA. The goal check runs before landing. If interrupted, use `status`
then retry `finish` to resume the saved landing. On a feature branch it fast-forwards that
branch. From the default branch or a detached HEAD it leaves the result on
`orch/<slug>` for manual integration. The run log records elapsed time and
available token and USD counters per attempt. Reported cost can differ from
subscription charges.

## Independent review

Run [/review-pane](commands/review-pane.md) explicitly. With no scope it
reviews uncommitted changes. The lead supplies the intended behavior,
supported workflows, checks and tradeoffs, then selects `low` through `max`
based on risk. Direct `review-pane.py spawn` calls require `--effort=<level>`.
`--model=provider/model` selects the reviewer; `--swarm-model=provider/model#variant`
selects only the investigators for that chain.

The reviewer can work alone or delegate questions that could change the
verdict. A blocker needs a link to the change, a credible trigger and material
impact. Rare risks of serious harm count. The reviewer verifies the evidence.

1. **`BLOCKED`:** reproduce each issue, fix confirmed causes and test disputed
   claims. Record the requirements, fixes, checks and counterevidence in `--task`.
2. **Resubmit:** keep the same scope and pass `--prev-run-id=<previous run_id>`.
   The reviewer keeps the same model and effort. Passing local checks alone
   cannot close a blocked review.
3. **`LGTM`:** only the independent reviewer can record approval. Confirm the
   approved scope still matches the final change.

**Check the launcher's output for the round policy.** When `spawn` reports
`cycle` and `cycle_round`, round 1 is a full review. Rounds 2 and 3 verify
earlier findings and direct regressions unless `full_review` requests a full
review after a stale approval or scope change. After a blocked third round, address
the findings and resubmit as usual to start a fresh cycle. Cycles repeat
until approval by default. `round` counts submissions across all cycles.
Launchers that report only `round` and `max_rounds` default to 16 rounds.

`--max-rounds=N` or `REVIEW_PANE_MAX_ROUNDS` sets a total limit. Existing
chains retain their saved limit unless explicitly overridden. Reaching a
limit leaves unresolved blockers open.

### Recover a pane

Use the relevant script's `list` and `pickup` commands if a notification is
missing. Inspect the pane before retrying an uncertain delivery. For reviews,
`finish` handles cleanup only; collect even a late verdict with `pickup`.
Reconnect to the original terminal for cleanup and verify any missing pane ID
manually. Start `watch --run-id <id>` in the background to catch missed review
notifications or silent reviewers. Use `--adopt` after the former lead closes.
Review approval is bound to the scoped diff, including non-ignored untracked
files for a working-tree review, or to both resolved commits for a range.
Stale approvals return `BLOCKED` and require a full review. Uncollected
verdicts survive pruning; closed reviews are kept for 30 days after collection.

## Studio and permissions

The shared `local-studio` skill saves editable HTML boards and versioned
reviews locally. Only the lead can share selected boards through Cloudflare,
and only on an explicit request naming the boards and reviewers.

```sh
studio                           # Launch or focus the desktop canvas
studio demo                      # Open the Fieldnotes sample
studio docs/design               # Open a folder previously granted access
studio serve --dir docs/design --json  # Print a local URL
studio status                    # Check the desktop app
studio stop                      # Stop the app and its dedicated services
```

Grant first access with **Open folder** in Studio. The dotfiles installer
links [scripts/studio.py](scripts/studio.py) to `~/.local/bin/studio`. It
uses the latest installed nvm Node 24. The separate read-only MCP bridge
runs in a macOS sandbox with access to numbered snapshots under
`~/Ragab/Projects` and no network or write access.

Build alone has access to the Studio and Cloudflare MCP tools. Check
connections with `opencode mcp list` and sign in through `/mcps`. Scope
Cloudflare account permissions to the deployment.

**The TUI auto-accepts permission prompts.** Global `tool.use` denials still
block matched destructive commands. Shell matching cannot isolate arbitrary
scripts or orchestration setup and check commands. Worktrees separate Git
changes. Assigned paths are instructions; general swarm members have editing
tools. Use `explore` for read-only searches.

## Context and compaction

Automatic compaction is on and background compaction is off. OpenAI requests
native checkpoints for manual and automatic compaction where supported.
Other providers summarize with the session model. Switching away from a
native checkpoint can replay the original history.

The [compaction plugin](plugins/compact-at-240k.js) caps the input window at
272,000 tokens. `compaction.buffer` reserves 32,000, so the approximate
trigger is **240,000 tokens** for large models and **168,000** for a 200,000
token window. Change `WINDOW` for the cap or `compaction.buffer` for the reserve.

## Maintenance

- Edit [cli.json](cli.json) for the TUI, diff view and terminal plugins.
  Herdr manages `herdr-*`, `plugins/herdr-agent-state.js` and `tui.jsonc`.
- Edit the shared part of `AGENTS.md` in `~/dotfiles/ai/AGENTS.md`.
  The worker and orchestration scripts also reuse `~/dotfiles/ai/claude/scripts`.
- Keep `service.json` out of Git. It contains the background service password.

Config changes reload live. To force a refresh or check which files loaded:

```sh
opencode reload
opencode debug config
```

If a deleted worktree causes `Directory not found`, retry once after the first
reload drops the stale path. Reopen the TUI if a changed terminal plugin
needs to load again.

Run the workflow tests from this directory:

```sh
python3 scripts/test_review_pane.py
python3 scripts/test_worker_pane.py
python3 scripts/tests/orchestrate/run.py
```
