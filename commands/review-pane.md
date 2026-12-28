---
description: Run an independent reviewer in a split Herdr or Rex pane, with read-only swarm investigations for complex changes
---

Independent review in its own herdr or Rex pane, running in parallel while you keep working. **You adjudicate the verdict, not the reviewer.** Arguments: `$ARGUMENTS` — `[--model=X] [--effort=X] [--swarm-model=provider/model#variant] [--max-rounds=N] [scope — blank = uncommitted changes, --staged, main..feature]`.

1. Guard: the script finds this session's pane through the `pane-registry` TUI plugin and errors if this TUI isn't in herdr or Rex. On that error, say so and stop.
2. Separate `--model`, `--effort` and `--max-rounds` from the scope. Use `agents.reviewer.model` from `~/.config/opencode/opencode.json`. Only pass `--model=provider/model` when the user names an override. Use `opencode.models` to confirm availability and supported efforts. Honor an explicit effort; report unsupported choices before launching.
   - **The reviewer decides how many investigators to use each round.** As coordinator, pass scope, concerns and relevant context via `--task`. Leave the count and assignments to the reviewer.
   - Investigators use the read-only `review-swarm` role on `agents.swarm.model`. For an explicit swarm override, verify it with `opencode.models` and pass `--swarm-model=provider/model#variant` separately. Later rounds inherit it. The reviewer owns the verdict.
   - Otherwise **the lead chooses effort**. Inspect the scoped diff stat and enough relevant changes to judge risk and dependencies. For an empty scope include `git diff --stat HEAD` and untracked files from `git status --short`. Size alone is a poor signal: one permission change can deserve more scrutiny than hundreds of renames.
   - `low`: copy, formatting or mechanical edits. `medium`: a localized behavior change with clear tests. `high`: a feature, several interacting files or unclear coverage. `xhigh`: cross-module contracts, concurrency, migrations or a complex integration diff. `max`: critical security, data integrity or similarly high-impact changes with subtle failure modes.
   - Run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py spawn --effort=<level> [other flags] --scope="<scope>"` and keep the `run_id`. Keep the `=` for `--scope=--staged`. The round limit defaults to `REVIEW_PANE_MAX_ROUNDS` or 16.
3. **End your turn immediately.** Name the pane, model and effort, with one short reason for the effort.
   - Never block waiting for it, and don't poll. No sleep loops, no repeated `status`.
4. The reviewer queues `REVIEW_RECORDED <run-id> <LGTM|BLOCKED>` on this session. When it arrives, run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py pickup --run-id <id>` — it returns the verdict and findings, and closes the reviewer's pane.
5. Check each finding against the actual code. Require an in-scope issue, a credible trigger and meaningful impact, supported by a reproduction or a clear source trace. Preserve serious safety findings even when rare. Treat test polish and optional hardening as advisory. Skip contrived scenarios and unrelated existing issues.
6. Loop until LGTM, up to the cap (`max_rounds`, default 16). `spawn` and `pickup` return `round`/`max_rounds`, and `list` shows them. Say it each time ("round 3/16").
   - BLOCKED with confirmed blockers → fix them, then spawn the next round with the same scope plus `--prev-run-id=<previous run_id>`. Use `--task` to summarize the fixes, evidence and remaining risks. Focus follow-ups on those fixes and regressions they could introduce. The reviewer model, effort, swarm model and cap carry over.
   - BLOCKED but you killed every blocking finding → stop; report why each was rejected. Don't re-spawn just to fish for LGTM.
   - LGTM → stop. Proposals alone never trigger another round. The cap is a ceiling; finish as soon as no material blockers remain.
   - Last round (`round == max_rounds`) still BLOCKED → stop. Report the open findings to the user and let them decide.

Stuck pane or failed close → reconnect to the original terminal and run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py finish --run-id <id> --force`. Check `skipped` for unfinished session or pane cleanup. If the split returned no usable ID, add `--confirm-pane-closed` only after a human has verified the new pane is gone. Never guess the ID or confirm automatically. Lost the run id → `... list`.

If launch or an update is still in progress, retry cleanup after it finishes. `finish` handles cleanup only. Collect even a late verdict with `pickup`. LGTM runs become eligible for pruning after cleanup and delivery of the findings by `pickup` or `wait`. BLOCKED runs expire 3 days after their verdict, so chain the next round within 3 days. Manual sweep → `... prune` (add `--dry-run` to preview).
