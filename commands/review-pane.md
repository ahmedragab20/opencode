---
description: Spin up an independent reviewer in a split herdr or Rex pane, then collect its verdict
---

Independent review in its own herdr or Rex pane, running in parallel while you keep working. **You adjudicate the verdict, not the reviewer.** Arguments: `$ARGUMENTS` — `[--model=X] [--effort=X] [--max-rounds=N] [scope — blank = uncommitted changes, --staged, main..feature]`.

1. Guard: the script finds this session's pane through the `pane-registry` TUI plugin and errors if this TUI isn't in herdr or Rex. On that error, say so and stop.
2. Separate `--model`, `--effort` and `--max-rounds` from the scope. Use `agents.reviewer.model` from `~/.config/opencode/opencode.json`. Only pass `--model=provider/model` when the user names an override. Use `opencode.models` to confirm availability and supported efforts. Honor an explicit effort; report unsupported choices before launching.
   - Otherwise **the lead chooses effort**. Inspect the scoped diff stat and enough relevant changes to judge risk and dependencies. For an empty scope include `git diff --stat HEAD` and untracked files from `git status --short`. Size alone is a poor signal: one permission change can deserve more scrutiny than hundreds of renames.
   - `low`: copy, formatting or mechanical edits. `medium`: a localized behavior change with clear tests. `high`: a feature, several interacting files or unclear coverage. `xhigh`: cross-module contracts, concurrency, migrations or a complex integration diff. `max`: critical security, data integrity or similarly high-impact changes with subtle failure modes.
   - Run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py spawn --effort=<level> [other flags] --scope="<scope>"` and keep the `run_id`. Keep the `=` for `--scope=--staged`. The round limit defaults to `REVIEW_PANE_MAX_ROUNDS` or 8.
3. **End your turn immediately.** Name the pane, model and effort, with one short reason for the effort.
   - Never block waiting for it, and don't poll. No sleep loops, no repeated `status`.
4. The reviewer queues `REVIEW_RECORDED <run-id> <LGTM|BLOCKED>` on this session. When it arrives, run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py pickup --run-id <id>` — it returns the verdict and findings, and closes the reviewer's pane.
5. Adjudicate every finding yourself — confirm or kill against the real code. BLOCKED is not automatically right, and LGTM is not automatically trustworthy. Proposals (simplify / efficiency / reliability / scale) are optional: apply one only if you agree it's a net win and in scope.
6. Loop until LGTM, up to the cap (`max_rounds`, default 8). `spawn` and `pickup` return `round`/`max_rounds`, and `list` shows them. Say it each time ("round 3/8").
   - BLOCKED with confirmed findings → fix them, then spawn the next round with the same scope plus `--prev-run-id=<previous run_id>`. Don't repeat the other flags: model, effort and cap carry over. The script increments the round and refuses past the cap or after an LGTM.
   - BLOCKED but you killed every blocking finding → stop; report why each was rejected. Don't re-spawn just to fish for LGTM.
   - LGTM → stop.
   - Last round (`round == max_rounds`) still BLOCKED → stop. Report the open findings to the user and let them decide.

Stuck pane → `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py finish --run-id <id> --force` (also stops the reviewer session). Lost the run id → `... list`.

Run dirs clean themselves up: LGTM runs once picked up, BLOCKED runs 3 days after their verdict. So chain the next round within 3 days. Manual sweep → `... prune` (add `--dry-run` to preview).
