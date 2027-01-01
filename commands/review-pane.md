---
description: Run an independent review in Herdr or Rex and resolve concrete blockers until the reviewer records LGTM
---

**Aim for an independent `LGTM` on the final change.** You own the fixes and the evidence. Only the reviewer can approve. Arguments: `$ARGUMENTS` — `[--model=X] [--effort=X] [--swarm-model=provider/model#variant] [--max-rounds=N] [scope — blank = uncommitted changes, --staged, main..feature]`.

## Launch

1. Guard: the script finds this session's pane through the `pane-registry` TUI plugin and errors if this TUI isn't in herdr or Rex. On that error, say so and stop.
2. Separate the flags from the scope. Use `agents.reviewer.model` from `~/.config/opencode/opencode.json`. Only pass `--model=provider/model` when the user names an override. Use `opencode.models` to confirm availability and supported efforts. Honor an explicit effort; report unsupported choices before launching.
   - Give the reviewer a short `--task` brief: intended behavior, supported workflows, relevant checks and any explicit exclusions or accepted tradeoffs. Keep it grounded in the user's request and project evidence.
   - The reviewer decides whether to delegate specific questions to read-only `review-swarm` investigators on `agents.review-swarm.model` (defaults to `agents.swarm.model` if unset). For an explicit swarm override, verify it with `opencode.models` and pass `--swarm-model=provider/model#variant` separately.
   - When effort is unspecified, **the lead chooses effort**. Inspect the scoped diff stat and enough relevant changes to judge risk and dependencies. For an empty scope include `git diff --stat HEAD` and untracked files from `git status --short`. Size alone is a poor signal: one permission change can deserve more scrutiny than hundreds of renames.
   - `low`: copy, formatting or mechanical edits. `medium`: a localized behavior change with clear tests. `high`: a feature, several interacting files or unclear coverage. `xhigh`: cross-module contracts, concurrency, migrations or a complex integration diff. `max`: critical security, data integrity or similarly high-impact changes with subtle failure modes.
   - Run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py spawn --effort=<level> [other flags] --scope='<scope>' --task='<brief>'` and keep the `run_id`. Shell-quote each value and keep the `=` for `--scope=--staged`. Leave `--max-rounds` unset unless explicitly requested.
3. Start `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py watch --run-id <id>` with `background: true`, then **end your turn**. Name the pane, model, effort and progress from `spawn` (`cycle 2, round 1/3` using `cycle` and `cycle_round`), with one short reason for the effort.
   - Never block waiting for it, and don't poll. No sleep loops, no repeated `status`.
4. The reviewer queues `REVIEW_RECORDED <run-id> <LGTM|BLOCKED>` on this session. On that message or a watcher verdict, run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py pickup --run-id <id>`. This rechecks the snapshot, delivers findings and closes the pane. Handle each run ID once. `already_collected` signals a replay; check for existing follow-ups before acting.

## Work toward LGTM

1. **LGTM:** confirm the approved scope still matches the final change, report the verdict and checks, and finish. Proposals are optional. Moving revisions, changed scoped content or unreadable snapshots invalidate approval. For `stale: true`, stabilize the scope and resubmit with `--prev-run-id` for a fresh full review. Check `status` again if the change moved after pickup.
2. **BLOCKED:** check every finding against the requirements and code. Prioritize user safety, data integrity, correctness and reliability in supported workflows. Test the original trigger, including any guard or recovery that could disprove the claim. Preserve rare, credible risks of serious harm.
3. Fix confirmed root causes together and run targeted regression checks plus the project's required checks. For each disputed finding, supply a concrete counterexample, test result or source trace. If a claim repeats, resolve the disputed assumption with better evidence before resubmitting. Never resend unchanged work with the same argument.
4. **After every BLOCKED, return for independent verification**, even when local checks pass or you dispute every finding. Use the same scope and `--prev-run-id=<previous run_id>`. Ensure the reviewer can see the fixes. In `--task`, restate the intended behavior, each blocker, changed paths, fixes, counterevidence and checks. Keep the brief factual. Follow the launch and pickup steps again.
5. Each cycle starts with a full review. Rounds 2 and 3 verify prior findings and direct regressions unless `full_review` is true (stale approval or changed scope). **After a blocked round 3, address the findings and continue with `--prev-run-id` as usual.** The launcher starts round 1 of the next cycle with the same settings. Repeat until the reviewer records `LGTM`.

Honor explicit review-only requests and total limits (`--max-rounds` or `REVIEW_PANE_MAX_ROUNDS`). If such a constraint or a concrete external blocker prevents progress, report the outstanding `BLOCKED` verdict, evidence and what is needed to resume. Never claim approval based on local checks, elapsed rounds or a disagreement.

## Cleanup

Stuck pane or failed close → reconnect to the original terminal and run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py finish --run-id <id> --force`. Check `skipped` for unfinished session or pane cleanup. If the split returned no usable ID, add `--confirm-pane-closed` only after a human has verified the new pane is gone. Never guess the ID or confirm automatically. Lost the run id → `... list`.

After interruption or compaction, use `list`, then `status --run-id <id>` and `pickup` for available verdicts. Restart a timed-out watcher if the reviewer is still working. From a replacement session use `watch --run-id <id> --adopt` once the previous lead is closed and inactive. On inactivity without a verdict, inspect the session before retrying. On connectivity loss, reconnect before cleanup.

If launch or an update is still in progress, retry cleanup after it finishes. `finish` handles cleanup only. Collect even a late verdict with `pickup`. Uncollected verdicts are retained. Both outcomes are eligible for pruning only after cleanup and 30 days from collection. Manual sweep → `... prune` (add `--dry-run` to preview).
