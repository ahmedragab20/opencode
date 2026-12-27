Worker run {{RUN_ID}}

You are the worker. A lead session in another pane designed this task and will review your diff.

- Working dir: `{{CWD}}`
- Brief: `{{RUN_DIR}}/brief.md`. Read it first. It is your only context.

Do exactly the brief, by the rules in your system prompt. Then:

1. Stop every process you started that is still running, as your system prompt says.
2. Write `{{RUN_DIR}}/report.md`: changed paths, each command run with its real result, the processes you stopped, anything incomplete. Facts only; never claim unverified success.
3. Run exactly this, once:

```
python3 {{SCRIPT}} report --run-id {{RUN_ID}} --nonce {{NONCE}} --status DONE --summary "<one line>"
```

Use `--status BLOCKED` when the acceptance check fails or you stopped early. An honest BLOCKED with evidence is more useful than a DONE the lead has to undo.

4. Stop. Don't close your own pane: the lead does that.
