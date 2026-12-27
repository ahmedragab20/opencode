---
description: Spin up a fresh Claude reviewer session in a split herdr or Rex pane, then collect its verdict
---

Independent review in its own herdr or Rex pane, running in parallel while you keep working. **You adjudicate the verdict, not the reviewer.** Arguments: `$ARGUMENTS` — `[--model=X] [--effort=X] [--max-rounds=N] [scope — blank = uncommitted changes, --staged, main..feature]`.

1. Guard: the script finds this session's pane through the `pane-registry` TUI plugin and errors if this TUI isn't in herdr or Rex. On that error, say so and stop.
2. Split the arguments: pull out any `--model=…`, `--effort=…`, `--max-rounds=…` and pass them through as-is; everything left is the scope. Then run `python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py spawn [those flags] --scope="<scope>"` — note the `run_id`. Keep the `=`; a bare `--scope "--staged"` makes argparse swallow the flag.
   - `--model` takes `opus`/`sonnet`/`haiku`/`fable` (Claude subscription via `claude-agent`) or a full `provider/model`. `--effort` is `low|medium|high|xhigh|max`.
   - Unset flags fall back to `REVIEW_PANE_MODEL` / `REVIEW_PANE_EFFORT` / `REVIEW_PANE_MAX_ROUNDS`, then to `claude-agent/opus` / `max` / 8.
3. **End your turn immediately.** Say the reviewer is running and name the pane. Nothing else to do.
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
