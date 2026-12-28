#!/usr/bin/env python3
"""orchestrate (opencode): the shared dotfiles orchestrator with OpenCode workers and models.

Runs are kept in the same place as Claude's, so either lead sees that the other is working in a repository.

Invoke as: python3 /Users/ahmedragab/.config/opencode/scripts/orchestrate.py <subcommand>
"""

import fcntl
import importlib.util
import os
import re
import subprocess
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
core.EFFORTS = core.wp().panes.EFFORTS
core.ROUTES = [(worker[0], "medium"), worker, (worker[0], "xhigh"),
               ("lead", "xhigh"), ("lead", "max")]

original = {name: getattr(core, name) for name in (
    "route", "recover", "recover_spawn", "cmd_sweep", "resolve", "active_run", "wp_cli",
    "sh", "spawn_ready", "add_attempt", "log", "view", "collect")}
taken_over = []


def active_run(repo):
    state = original["active_run"](repo)
    if state and state.get("lead", {}).get("backend") != "opencode":
        raise core.Fail("This run belongs to Claude or another backend. Continue it with its original client.")
    return state


def resolve(args):
    # The shared start holds the home lock through the last initial spawn/save.
    # Cross that barrier before acquiring a run lock or starting recovery.
    with core.locked(core.home() / ".lock"):
        return original["resolve"](args)


def sweep(args):
    if not args.fix:
        return original["cmd_sweep"](args)
    with core.locked(core.home() / ".lock"):
        return original["cmd_sweep"](args)


def sh(cmd, cwd=None, timeout=None):
    if cmd[1:3] != [core.WORKER_PANE, "spawn"]:
        return original["sh"](cmd, cwd=cwd, timeout=timeout)
    # A launcher can outlive its parent. Inherit the lock across exec, before
    # even the catalog lookup, so recovery cannot reuse its tree or brief.
    brief = Path(next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--brief-file=")))
    with (brief.parent.parent / ".launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            result = subprocess.run(cmd, cwd=cwd, timeout=timeout, capture_output=True,
                                    text=True, pass_fds=(lock.fileno(),))
        except subprocess.TimeoutExpired:
            raise core.Fail("launcher timed out; run status to reconcile the attempt")
        return result.returncode, result.stdout, result.stderr


def spawn_ready(state, targets=None):
    if not core.free_panes(state):
        return [], None
    if state["lead"]["session"] != core.wp().panes.current_session():
        raise core.Fail("another OpenCode session owns this run; continue it there")
    # The shared CLI always supplies --effort. Carry the plan's intent to the
    # launcher, which has the model catalog for the actual worktree.
    def launch(command, *args, **kwargs):
        if command == "spawn":
            task = next(t for t in state["tasks"].values() if f"--cwd={t.get('worktree')}" in args)
            if not task.get("effort"):
                args = (*args, "--automatic-effort")
                if original["route"](dict(task, model=None))[0] == "lead":
                    args = (*args, "--lead-tier")
        return previous(command, *args, **kwargs)

    previous = core.wp_cli
    core.wp_cli = launch
    try:
        spawned, failed = original["spawn_ready"](state, targets)
        if failed:
            failed.pop("note", None)
        for row in spawned:
            att = state["tasks"][row["task"]]["attempts"][-1]
            row["model"] = f"{att['model']}/{att['effort']}"
        return spawned, failed
    finally:
        core.wp_cli = previous


def add_attempt(task, start, run_id, pane):
    meta = core.wp().load_meta(run_id)
    if meta:
        start["effort"] = meta["effort"]
    original["add_attempt"](task, start, run_id, pane)


def log(state, text):
    # The shared launcher formats this line with the tier before catalog resolution.
    launch = re.fullmatch(r"(\S+) spawn attempt (\d+) \S+ run (\S+)", text)
    if launch:
        tid, number, run_id = launch.groups()
        att = state["tasks"][tid]["attempts"][-1]
        text = f"{tid} spawn attempt {number} {att['model']}/{att['effort']} run {run_id}"
    original["log"](state, text)


def wp_cli(command, *args, **kwargs):
    rc, data = original["wp_cli"](command, *args, **kwargs)
    if command == "pickup" and (rc or data.get("disposition") not in ("done", "forced", "pending")):
        raise core.Fail(f"pickup failed; retaining worktree: {data.get('error', rc)}")
    if command == "pickup" and "--force" in args and data.get("disposition") == "pending":
        raise core.Fail("worker still pending; retaining worktree")
    if command == "spawn" and (rc or not data.get("run_id")):
        cwd = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--cwd="))
        for meta in core.wp().all_metas():
            if meta.get("cwd") != cwd or meta.get("state") == "closed":
                continue
            if meta.get("worker_session") or meta.get("state") in ("spawning", "starting"):
                raise core.Fail(f"uncertain spawn {meta['run_id']}; use status to recover before cleanup")
    return rc, data


def recover_spawn(state, task):
    # A lost response can leave a live server session even when its pane has
    # disappeared. Keep its handle for explicit pickup instead of discarding it.
    with core.locked(Path(state["run_dir"]) / ".launch.lock"):
        recover_launcher(state, task)


def recover_launcher(state, task):
    known = {a["run_id"] for a in task["attempts"]}
    for meta in core.wp().all_metas():
        if (meta.get("cwd") == task["worktree"] and meta["run_id"] not in known
                and meta.get("worker_session") and meta.get("state") != "closed"):
            core.add_attempt(task, task["spawning"], meta["run_id"], meta.get("worker_pane"))
            att = task["attempts"][-1]
            core.log(state, f"{task['id']} recovered {att['model']}/{att['effort']} run {meta['run_id']}")
            task["spawning"] = None
            return
    original["recover_spawn"](state, task)


@cache
def lead_model():
    return core.wp().lead_role()[0]


def route(task):
    model, effort = original["route"](task)
    model = task.get("model") or model
    effort = task.get("effort") or effort
    if model == "lead":
        model = lead_model()
    # The requested tier is a ceiling; only the worker knows its local catalog.
    return model, effort


def recover(state):
    """Whoever runs a command after the lead's pane was closed is the new lead: the workers report to them."""
    # open_run invokes this under the lock on every entry, including after checks.
    old = state["lead"]["session"]
    lead = core.current_lead()
    if old != lead["session"]:
        try:
            live = core.wp().OpenCode().owner_live(old)
        except (RuntimeError, OSError, ValueError) as error:
            raise core.Fail("cannot verify the previous lead; restore terminal connectivity before takeover") from error
        if live:
            raise core.Fail("another OpenCode session owns this run; continue it there")
    original["recover"](state)
    # Shared recovery logs cleanup failures and continues. A fresh spawn
    # would overwrite the only handle to the interrupted attempt.
    for task in state["tasks"].values():
        if task["status"] == "planned" and task.get("worktree"):
            raise core.Fail(f"{task['id']}: recovery incomplete; check the run log and retry status before spawning")
    runs = [t["attempts"][-1]["run_id"] for t in state["tasks"].values() if t["status"] == "running"]
    # The run is authoritative if a previous handoff stopped between worker saves.
    if old == lead["session"]:
        runs = [rid for rid in runs if (meta := core.wp().load_meta(rid))
                and meta["coordinator_session"] != old
                and not (core.wp().run_dir_for(rid) / "pickup-complete").exists()]
        if not runs:
            return
    try:
        core.wp().adopt(*runs)
    except (RuntimeError, OSError) as error:
        raise core.Fail(f"handoff incomplete; retry status: {error}") from error
    state["lead"] = lead
    if old != lead["session"]:
        taken_over.append(old)


def worker_state(run_id):
    wp = core.wp()
    meta = wp.load_meta(run_id)
    if not meta:
        return "missing"
    state = meta.get("state")
    reported = (wp.run_dir_for(run_id) / "report.json").exists()
    if state == "closed":
        return "closed" if reported else "gone"
    if reported:
        return "reported"
    if not meta.get("worker_session"):
        return state or "missing"
    try:
        return wp.OpenCode().agent_status(meta, meta.get("worker_pane")) or "gone"
    except (RuntimeError, OSError, ValueError):
        return "unknown"


CONNECTIVITY_HINT = "restore connectivity and check status before cleanup"


def collect(args, state):
    result, task = original["collect"](args, state)
    if result.get("pending") and result.get("worker") in ("unknown", "missing"):
        result["next"] = [CONNECTIVITY_HINT]
    return result, task


def view(state, probe=True):
    result = original["view"](state, probe)
    unknown = [row["id"] for row in result["tasks"] if row.get("worker") == "unknown"]
    if unknown:
        hints = result["next"]
        hints[:] = [h for h in hints if not h.startswith("workers are running:")]
        hints.insert(0, f"{', '.join(unknown)}: {CONNECTIVITY_HINT}")
    return result


def lead_alive(state):
    if taken_over:
        return False
    try:
        return core.wp().OpenCode().owner_live(state["lead"]["session"])
    except (RuntimeError, ValueError, OSError):
        return None


def watch(args):
    """Probe outside the lock; act only on the same owner's current attempt."""
    run_dir, pane = core.resolve(args)["run_dir"], core.wp().OpenCode()
    session, terminal = pane.current_session(), pane.terminal()
    lead = {"coordinator_session": session, "coordinator_pane": terminal.coordinator_pane, "pane_env": terminal.env}
    deadline, idle = time.monotonic() + args.max_minutes * 60, set()

    while time.monotonic() < deadline:
        state = core.load(run_dir)
        if state["lead"]["session"] != session:
            return core.emit({"watch": "another session leads this run", "next": ["leave the run alone"]})
        if state["status"] != "active":
            return core.emit({"watch": "the run has ended"})
        running = {tid: t["attempts"][-1]["run_id"] for tid, t in state["tasks"].items()
                   if t["status"] == "running"}
        if not running:
            return core.emit({"watch": "no worker is running", **core.view(state)})
        try:
            visible = pane.lead_is_open(lead)
        except (RuntimeError, OSError):
            visible = False
        if not visible:
            time.sleep(args.interval)
            continue
        for tid, run_id in running.items():
            found = worker_state(run_id)
            with core.locked(Path(run_dir) / ".lock"):
                fresh = core.load(run_dir)
                if fresh["lead"]["session"] != session:
                    return core.emit({"watch": "another session leads this run", "next": ["leave the run alone"]})
                task = fresh["tasks"].get(tid)
                if fresh["status"] != "active" or not task or task["status"] != "running":
                    continue
                att = task["attempts"][-1]
                if att["run_id"] != run_id:
                    continue
                if found in ("reported", "closed"):
                    return core.emit({"watch": f"worker {run_id} reported", "next": [f"review --run-id {run_id}"]})
                if found in ("unknown", "missing"):
                    return core.emit({"watch": f"{tid}: worker state {found}",
                                      "next": [CONNECTIVITY_HINT]})
                if found in ("gone", "failed") or (found == "idle" and run_id in idle):
                    core.emit({"watch": f"{tid}: worker gone or idle; left no report",
                               "next": [f"inspect worker {run_id} before review --run-id {run_id} --force"]})
                    raise SystemExit(3)
                idle.add(run_id) if found == "idle" else idle.discard(run_id)
                mins = core.minutes_since(att["spawned_at"])
                if mins >= core.budget(task) * (att.get("warned", 0) + 1):
                    att["warned"] = att.get("warned", 0) + 1
                    core.save(fresh)
                    core.emit({"watch": f"{tid} has run {mins} minutes without reporting",
                               "next": [f"inspect worker {run_id} before restarting watch"]})
                    raise SystemExit(4)
        time.sleep(args.interval)
    core.emit({"watch": "watch deadline reached; restart if workers are running"})


core.route, core.recover, core.cmd_watch = route, recover, watch
core.cmd_sweep = sweep
core.active_run, core.resolve, core.wp_cli = active_run, resolve, wp_cli
core.recover_spawn = recover_spawn
core.sh, core.spawn_ready, core.worker_state = sh, spawn_ready, worker_state
core.add_attempt = add_attempt
core.log = log
core.view = view
core.collect = collect
core.lead_alive = lead_alive

if __name__ == "__main__":
    core.main()
