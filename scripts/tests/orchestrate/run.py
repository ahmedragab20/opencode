#!/usr/bin/env python3
"""Claude Code's own orchestrate tests, run against the opencode scripts in this folder's parent.

The opencode server and rex are faked (bin/); git, worktrees, checks and both scripts are real.
The tests are read from ~/.claude/scripts, and every text swapped below must still be there.

Run: python3 run.py        (whole runs, then interrupted commands and limits; about a minute)
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLAUDE = (Path.home() / ".claude" / "scripts" / "orchestrate.py").resolve().parent
NEON, ASTRA = "google-ai-plan/gemini-4-neon", "openai/gpt-6.3-astra"
SWAPS = {
    "e2e.py": [
        ('"REX_BLOCK": "block:lead"', '"REX_BLOCK": "block:lead", "OPENCODE_SESSION_ID": "ses_lead"'),
        ('"REX_BLOCK": "block:lead2"', '"REX_BLOCK": "block:lead2", "OPENCODE_SESSION_ID": "ses_lead2"'),
        # The panes record a session's model without its provider.
        ('[("sonnet", "medium"), ("sonnet", "high"), ("sonnet", "medium")]',
         '[("gemini-4-neon", "medium"), ("gemini-4-neon", "high"), ("gemini-4-neon", "medium")]'),
        # There is no trust dialog here; a server that refuses the session has to end just as clean.
        ('"folder-trust" in st["failed"]["error"]', '"refused the session" in st["failed"]["error"]'),
    ],
    "test_orchestrate.py": [
        ("_spec.loader.exec_module(orch)", "_spec.loader.exec_module(orch)\norch = orch.core"),
        # The slow step of a start is the prompt, not the terminal's capture.
        ("self.slow_rex(f'[ \"$1\" = capture ] && [ -e {slow} ] && {{ echo starting; exit 0; }}')",
         'self.env["FAKE_PROMPT_HOLD"] = str(slow)'),
    ],
    "harness.py": [('"REX_BLOCK": "block:lead"', '"REX_BLOCK": "block:lead", "OPENCODE_SESSION_ID": "ses_lead"')],
}


def adapt(path):
    text = path.read_text()
    for old, new in SWAPS[path.name]:
        assert old in text, f"{path.name} no longer contains: {old}"
        text = text.replace(old, new)
    # Tier 3 is Neon here, where Claude's moves to Opus.
    return text.replace("sonnet/", f"{NEON}/").replace("opus/high", f"{NEON}/xhigh").replace("opus/", f"{ASTRA}/")


def main():
    with tempfile.TemporaryDirectory(prefix="oc-orch-") as tmp:
        tmp = Path(tmp).resolve()
        home, scripts = tmp / "home", tmp / "scripts"
        # A home with Claude's scripts, the fake server where panes.py looks first, and two leads on screen.
        for link, target in ((home / ".claude" / "scripts", CLAUDE),
                             (home / ".opencode" / "bin" / "opencode", HERE / "bin" / "opencode")):
            link.parent.mkdir(parents=True)
            link.symlink_to(target)
        registry = home / ".local" / "state" / "opencode" / "pane-registry"
        registry.mkdir(parents=True)
        for lead in ("lead", "lead2"):
            (registry / f"ses_{lead}.json").write_text(
                json.dumps({"pid": os.getpid(), "env": {"REX_BLOCK": f"block:{lead}"}}))
        # The tests find the scripts and the fake rex by their own place in the tree.
        orch_dir, pane_dir = scripts / "tests" / "orchestrate", scripts / "tests" / "pane_skills"
        orch_dir.mkdir(parents=True)
        pane_dir.mkdir()
        # Deliberately independent of the user's current models; matches bin/opencode.
        (tmp / "opencode.json").write_text(json.dumps({
            "model": ASTRA, "agents": {"worker": {"model": NEON + "#high"}}
        }))
        for name in ("orchestrate.py", "worker-pane.py", "worker-prompt.md", "panes.py"):
            (scripts / name).write_text((HERE.parents[1] / name).read_text())
        (orch_dir / "bin").symlink_to(HERE / "bin")
        (orch_dir / "e2e.py").write_text(adapt(CLAUDE / "tests" / "orchestrate" / "e2e.py"))
        (orch_dir / "test_orchestrate.py").write_text(adapt(CLAUDE / "tests" / "orchestrate" / "test_orchestrate.py"))
        (pane_dir / "harness.py").write_text(adapt(CLAUDE / "tests" / "pane_skills" / "harness.py"))

        drop = ("XDG_STATE_HOME", "OPENCODE_SESSION_ID", "FAKE_PROMPT_HOLD", "WORKER_PANE_MODEL", "WORKER_PANE_EFFORT")
        env = {**{k: v for k, v in os.environ.items() if k not in drop}, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
        suites = {name: subprocess.Popen([sys.executable, str(orch_dir / name)], env=env, text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                  for name in ("e2e.py", "test_orchestrate.py")}
        failed = False
        for name, proc in suites.items():
            out = proc.communicate()[0]
            failed |= proc.returncode != 0
            print(f"{name}: {'ok' if proc.returncode == 0 else 'FAILED'}\n{out if proc.returncode else out.strip().splitlines()[-1]}")
    sys.exit(failed)


if __name__ == "__main__":
    main()
