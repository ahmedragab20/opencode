# OpenCode v2 · macOS

Personal [OpenCode](https://opencode.ai/docs/config) configuration for `~/.config/opencode`. One lead coordinates workers, reviews every diff and verifies the result.

[Configuration](opencode.json) · [Agent rules](AGENTS.md) · [Orchestration](skills/orchestrate/SKILL.md) · [Review pane](commands/review-pane.md)

## Choose a workflow

| I want to… | Type in OpenCode |
| :--- | :--- |
| Switch the lead model | `/models` |
| Investigate in parallel | “Use a swarm to trace the startup delay.” |
| Watch one [worker](skills/worker-pane/SKILL.md) | “Fix `src/parser/` in a worker pane and run its tests.” |
| Split a larger change | “Orchestrate CSV export across the API, CLI and docs.” |
| Review local, staged or committed changes | `/review-pane` · `/review-pane --staged` · `/review-pane main..feature` |
| Compare UI proposals | “Submit two dashboard designs to local Studio.” |

Visible panes require **Herdr or Rex**. Start orchestration with clean tracked files. Each task gets its own branch and worktree. Tasks that share files run in dependency order.

## How orchestration works

```mermaid
flowchart TD
    P[Lead plans tasks and phases] --> A[API worker]
    P --> B[CLI worker]
    P --> C[Docs worker]
    A & B & C --> D[Lead reviews and integrates each diff]
    D --> E{Independent task tests}
    E -->|PASS per task| G{Independent phase review}
    E -->|Fail| F[Fix and retest]
    G -->|Changes requested| F
    F --> D
    G -->|LGTM per phase| H[Close todos and run goal check]
    H -->|Pass| I[Land and clean up]
```

**Required:** The lead groups tasks into phases and dispatches independent verifiers and reviewers. `finish` requires [a pass for every retained task and approval for every phase](skills/orchestrate/SKILL.md#record-the-results). A new commit resets both.

**On request:** `/review-pane` runs a separate review. After `BLOCKED`, the lead investigates the findings and resubmits. `LGTM` applies only to the reviewed changes.

## Recovery and cleanup

| When | What happens |
| :--- | :--- |
| Context resets | `status` restores decisions, todos and pending QA. `jot.md` keeps the history. |
| QA ends | `scratch` removes the build and temp files, even on failure. `$ORCH_EVIDENCE` survives. |
| A task merges | Its `orch-task/…` branch and checkout under `.orchestrate/worktrees/` are removed. |
| The run finishes | The original feature branch fast-forwards if possible. Otherwise `orch/<slug>` keeps the result. |
| Records expire | Runs stay for 30 days after closure, reviews for 30 days after pickup. Uncollected verdicts stay. |

<details>
<summary><strong>Resume an interrupted run</strong></summary>

From the original checkout:

```sh
orch() { python3 "$HOME/.config/opencode/scripts/orchestrate.py" "$@"; }
orch status
orch sweep  # Inspect leftovers without deleting anything
```

Read `~/.orchestrate/<run>/jot.md`. Record the next step with `orch jot --next "Test CSV quoting"`. For `landing` or `aborting`, retry `orch finish` or `orch abort` respectively.

</details>

<details>
<summary><strong>Models and context</strong></summary>

| Role | Default |
| :--- | :--- |
| Lead and [reviewer](agents/reviewer.md) | GPT-6.3 Astra |
| `explore` and [swarm](agents/swarm.md) | DeepSeek V4.1 Flash · `max` |
| [Worker](agents/worker.md) | Gemini Helium · `high` |

Name a model for one task or edit `agents.<role>.model` in [opencode.json](opencode.json) to change the default. [Automatic compaction](plugins/compact-at-240k.js) starts around 240k tokens on large models.

</details>

<details>
<summary><strong>Local setup and tests</strong></summary>

Workers and orchestration depend on `~/dotfiles/ai/claude/scripts`. Edit [cli.json](cli.json) for the TUI. Run `opencode reload` to refresh configuration. Studio boards stay local unless you explicitly request sharing.

From `~/.config/opencode`:

```sh
python3 scripts/test_worker_pane.py
python3 scripts/test_review_pane.py
python3 scripts/tests/orchestrate/run.py
```

</details>

> [!WARNING]
> The TUI auto-accepts permission prompts. Worktrees isolate Git changes, but setup and check commands run with your permissions. Keep `service.json` out of Git.
