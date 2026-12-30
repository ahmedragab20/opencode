"""Play the verifier and reviewer in the shared runner's simulated sessions."""


def approve(run, *, finish=True):
    checks = run("status")["qa"]
    for tid in checks["need_pass"]:
        run("qa", "--task", tid, "--head", checks["head"], "--result", "PASS",
            "--by", "ses_verifier", "--evidence", f"fixture verified {tid} on the integration checkout")
    for phase in checks["phases"]:
        run("qa", "--phase", phase, "--base", checks["base"], "--head", checks["head"],
            "--result", "LGTM", "--model", "example/reviewer#max", "--by", "ses_reviewer",
            "--evidence", "fixture reviewed the integrated change and task results")
    if finish:
        return run("finish")
