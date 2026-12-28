Review run {{RUN_ID}}

- Repo: `{{CWD}}`
- Scope: `{{SCOPE_LABEL}}`
- Run dir: `{{RUN_DIR}}`
{{TASK}}
{{SWARM}}

Read the change with `{{DIFF_CMD}}` (start with `--stat`). {{UNTRACKED}}

Apply the reviewer's scope, reachability and impact criteria to your own findings and every investigator report. On follow-ups, prioritize verifying fixes and checking for regressions. A clean review is a valid outcome.

Follow your system prompt. When done:

1. Write your findings to `{{RUN_DIR}}/findings.md` (sections **Blocking** and **Proposals**).
2. Run exactly this, once — `BLOCKED` instead of `LGTM` when there is a confirmed blocking finding:

```
python3 {{SCRIPT}} record-verdict --run-id {{RUN_ID}} --nonce {{NONCE}} --verdict LGTM --reason "<one line>" --findings {{RUN_DIR}}/findings.md
```

3. Stop.
