#!/usr/bin/env python3
"""orchestrate (opencode): the shared dotfiles orchestrator with OpenCode workers and models.

Runs are kept in the same place as Claude's, so either lead sees that the other is working in a repository.

Invoke as: python3 /Users/ahmedragab/.config/opencode/scripts/orchestrate.py <subcommand>
"""

import importlib.util
import os
import re
import time
from functools import cache
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "claude_orchestrate", Path.home() / "dotfiles/ai/claude/scripts/orchestrate.py")
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)

core.SCRIPT = os.path.abspath(__file__)
core.WORKER_PANE = str(Path(core.SCRIPT).with_name("worker-pane.py"))
core.MODEL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._:-]*)+")
worker = core.wp().worker
core.ROUTES = [(worker[0], "medium"), worker, (worker[0], "xhigh"),
               ("lead", "xhigh"), ("lead", "max")]

original = {name: getattr(core, name) for name in ("route", "recover", "lead_alive", "worker_state", "cmd_watch")}
taken_over = []


@cache
def lead_settings():
    """One snapshot per CLI invocation. No lookup for worker-only plans or watch."""
    wp = core.wp()
    model, _ = wp.lead_role()
    try:
        variants = wp.model_catalog(os.getcwd()).get(tuple(model.split("/", 1)), [])
    except (RuntimeError, OSError, ValueError):
        variants = []  # The pane launcher still checks in the actual worktree.
    return model, variants


def route(task):
    model, effort = original["route"](task)
    if model != "lead":
        return model, effort
    model, variants = lead_settings()
    # Only automatic tier choices may step down. Explicit efforts are checked as requested.
    if variants and (task.get("bumps") or not task.get("effort")):
        levels = core.EFFORTS[:core.EFFORTS.index(effort) + 1]
        effort = next((level for level in reversed(levels) if level in variants), effort)
    return model, effort


def recover(state):
    """Whoever runs a command after the lead's pane was closed is the new lead: the workers report to them."""
    original["recover"](state)
    old = (state.get("lead") or {}).get("session")
    try:
        lead = core.current_lead()
    except core.Fail:
        return  # Not in a pane: it can look, not lead.
    if old == lead["session"] or core.wp().OpenCode().shown(old):
        return
    state["lead"] = lead
    taken_over.append(old)
    for task in state["tasks"].values():
        if task["status"] == "running":
            core.wp().adopt(task["attempts"][-1]["run_id"])


class HandsOff(Exception):
    pass


def watch(args):
    """Claude's watch, with two differences. A worker that stopped without a report counts as gone: a provider
    error ends its turn and nobody is told. And the server keeps this command running after the lead's pane was
    closed, where ending it would start that lead again, unseen: so it holds still until the pane is back."""
    run_dir, me, pane = core.resolve(args)["run_dir"], core.current_lead(), core.wp().OpenCode()
    lead = {"coordinator_session": me["session"], "coordinator_pane": me["pane"], "pane_env": pane.terminal().env}
    deadline, idle = time.monotonic() + args.max_minutes * 60, set()

    def look(run_id):
        while True:
            state = core.load(run_dir)
            if state["lead"]["session"] != me["session"] or time.monotonic() > deadline:
                raise HandsOff
            if pane.lead_is_open(lead):
                break
            time.sleep(args.interval)
        found = original["worker_state"](run_id)
        # Only on the second look in a row, so a worker between two turns is left alone.
        if found == "idle" and run_id in idle:
            return "gone"
        idle.add(run_id) if found == "idle" else idle.discard(run_id)
        return found

    core.worker_state = look
    try:
        original["cmd_watch"](args)
    except HandsOff:
        core.emit({"watch": "another session leads this run now, or its lead was closed for too long",
                   "next": ["nothing to do: end your turn and leave the run alone"]})


core.route, core.recover, core.cmd_watch = route, recover, watch
core.lead_alive = lambda state: False if taken_over else original["lead_alive"](state)

if __name__ == "__main__":
    core.main()
