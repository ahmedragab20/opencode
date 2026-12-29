Review run {{RUN_ID}} ({{ROUND}})

- Repo: `{{CWD}}`
- Scope: `{{SCOPE_LABEL}}`
- Run dir: `{{RUN_DIR}}`
{{TASK}}

{{FOCUS}}
Inspect the relevant changes with `{{DIFF_CMD}}`.{{UNTRACKED}}

{{SWARM}}

Hold the same quality bar in every round. Verify the evidence independently, including disputed findings. Approve only when the current change satisfies the review criteria and all previous blockers are resolved.

Follow your system prompt. When done:

1. Write your findings to `{{RUN_DIR}}/findings.md` (sections **Blocking** and **Proposals**).
2. Run exactly this, once — use `BLOCKED` for an outstanding blocker or a material verification gap as defined in your instructions:

```
python3 {{SCRIPT}} record-verdict --run-id {{RUN_ID}} --nonce {{NONCE}} --verdict LGTM --reason "<one line>" --findings {{RUN_DIR}}/findings.md
```

3. Stop.
