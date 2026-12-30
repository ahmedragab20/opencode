#!/usr/bin/env python3
"""orchestrate (opencode): the shared dotfiles orchestrator with OpenCode workers and models.

Runs are kept in the same place as Claude's, so either lead sees that the other is working in a repository.

Invoke as: python3 /Users/ahmedragab/.config/opencode/scripts/orchestrate.py <subcommand>
"""

import argparse
import fcntl
import importlib.util
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
from contextvars import ContextVar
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
    "sh", "spawn_ready", "add_attempt", "log", "view", "collect", "build_parser", "apply_plan",
    "save", "commit_task")}
taken_over = []
command = ContextVar("command", default=None)


def active_run(repo):
    state = original["active_run"](repo)
    if state and state.get("lead", {}).get("backend") != "opencode":
        raise core.Fail("This run belongs to Claude or another backend. Continue it with its original client.")
    return state


def resolve(args):
    # The shared start holds the home lock through the last initial spawn/save.
    # Cross that barrier before acquiring a run lock or starting recovery.
    with core.locked(core.home() / ".lock"):
        command.set(getattr(args, "command", None))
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
        start["worker_session"] = meta.get("worker_session")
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
    if state.get("status", "active") != "active":
        raise core.Fail("this run already ended; inspect runs")
    # Recheck under the run lock: the command may have queued before finish began.
    if state.get("landing") and command.get() not in ("finish", "status"):
        raise core.Fail("landing in progress; use status then resume finish")
    if state.get("aborting") and command.get() not in ("abort", "status"):
        raise core.Fail("abort in progress; use status then resume abort")
    old = state["lead"]["session"]
    lead = core.current_lead()
    if old != lead["session"]:
        try:
            live = core.wp().OpenCode().owner_live(old)
        except (RuntimeError, OSError, ValueError) as error:
            raise core.Fail("cannot verify the previous lead; restore terminal connectivity before takeover") from error
        if live:
            raise core.Fail("another OpenCode session owns this run; continue it there")
    # A fast-forward can succeed just before the process dies in accept.
    for t in state["tasks"].values():
        tip = t.get("candidate")
        if (tip and t["status"] == "review" and t["attempts"][-1]["run_id"] == tip["run_id"]
                and core.git(state["repo"], "merge-base", "--is-ancestor", tip["sha"], state["integration"])[0] == 0):
            t.update(status="merged", commit=tip["sha"])
            t["attempts"][-1]["result"] = "merged"
            core.log(state, f"{t['id']} recovered merge {tip['sha']}")
            core.save(state)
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
        state.setdefault("former_leads", []).append(old)
        if "run_dir" in state:
            core.log(state, "lead handoff: restore context from status and jot.md")


def commit_task(args, state):
    task, tip, rebased = original["commit_task"](args, state)
    task["candidate"] = {"sha": tip, "run_id": task["attempts"][-1]["run_id"]}
    return task, tip, rebased


def apply_plan(state, plan):
    phases = {}
    for item in plan["tasks"]:
        tid = str(item.get("id", ""))
        old = state["tasks"].get(tid, {})
        if old.get("status", "planned") == "planned":
            phase = item.get("phase", old.get("phase", "main"))
            if not isinstance(phase, str) or not core.ID_RE.fullmatch(phase):
                raise core.Fail(f"{tid}: use a lowercase phase id, e.g. main")
            phases[tid] = phase
    previous_goal = state.get("goal")
    notes = original["apply_plan"](state, plan)
    if previous_goal != state.get("goal") and state.get("evidence"):
        state["qa_start"] = len(state["evidence"])
        core.log(state, "goal changed: verify all tasks and phases again")
    for tid, phase in phases.items():
        state["tasks"][tid]["phase"] = phase
    return notes


def qa_status(state, head):
    """A new integrated commit invalidates prior evidence, including lead edits."""
    tasks = {tid: t.get("phase", "main") for tid, t in state["tasks"].items() if t["status"] != "dropped"}
    phases = dict.fromkeys(tasks.values())
    results = dict.fromkeys(tasks)
    for event in state.get("evidence", [])[state.get("qa_start", 0):]:
        if event["head"] != head:
            continue
        if "task" in event:
            tid = event["task"]
            if tid in tasks:
                results[tid] = event["result"]
                phases[tasks[tid]] = None
        elif event["phase"] in phases:
            phases[event["phase"]] = event["result"]
    return {"base": state["start_sha"], "head": head, "tasks": results, "phases": phases,
            "need_pass": [k for k, v in results.items() if v != "PASS"],
            "need_lgtm": [k for k, v in phases.items() if v != "LGTM"]}


def notebook(state):
    entries = state.get("jots", [])
    resolved = {e["resolve"] for e in entries if "resolve" in e}
    return {"path": str(Path(state["run_dir"]) / "jot.md"),
            "todos": {str(i): e["todo"] for i, e in enumerate(entries, 1) if "todo" in e and i not in resolved},
            "next": next((e["next"] for e in reversed(entries) if "next" in e), ""),
            "decisions": [e["decision"] for e in entries if "decision" in e][-5:],
            "notes": [e["note"] for e in entries if "note" in e][-5:]}


def save(state):
    original["save"](state)
    if "integration" not in state or state.get("lead", {}).get("backend") != "opencode":
        return
    # Derived from locked state; a crash between writes is repaired on next status.
    book = notebook(state)
    lines = [f"# {state['run_id']} · {state['status']}", state.get("goal", ""),
             f"Checkout: {state['repo']} · {state['integration']} · base {state['start_sha']}",
             f"Next: {book['next']}", "", "## Open todos"]
    lines.extend(f"- [ ] {i}: {text}" for i, text in book["todos"].items())
    lines.extend(["", "## Tasks"])
    for tid in state["order"]:
        t = state["tasks"][tid]
        attempt = (t["attempts"] or [{}])[-1]
        lines.append(f"- {tid} ({t.get('phase', 'main')}): {t['title']} · {t['status']} · "
                     f"{t.get('commit') or attempt.get('run_id', '')} · {t.get('branch') or ''} "
                     f"{t.get('worktree') or ''} · deps {', '.join(t['deps']) or 'none'}")
    lines.extend(["", "## Lead history"])
    for i, e in enumerate(state.get("jots", []), 1):
        lines.append(f"- {i} {e['at']} " + " · ".join(f"{k}: {v}" for k, v in e.items() if k != "at"))
    lines.extend(["", "## QA history (use status for current requirements)"])
    for e in state.get("evidence", []):
        lines.append(f"- {e['at']} {e.get('task') or e.get('phase')} {e['result']} {e['head']} "
                     f"{e['by']} {e.get('model', '')}: {e['evidence']}")
    if state.get("landing"):
        lines.append(f"\nLanding: {state['landing']['stage']} · {state['landing']['head']}")
    if state.get("aborting"):
        lines.append(f"\nAbort: {state['aborting']['stage']} · {state['aborting']['head']}")
    core.wp().panes.atomic_write(book["path"], "\n".join(lines) + "\n")


@core.with_run
def jot(args, state):
    entry = {}
    for key in ("todo", "note", "decision", "next"):
        value = getattr(args, key)
        if value is not None:
            if not value.strip():
                raise core.Fail(f"empty {key}")
            entry[key] = value.strip()
    if args.resolve is not None:
        if str(args.resolve) not in notebook(state)["todos"]:
            raise core.Fail("no such open todo; check status")
        entry["resolve"] = args.resolve
    if entry:
        state.setdefault("jots", []).append(dict(entry, at=core.utcnow().isoformat()))
    return view(state, probe=False)


def tracked_changes(repo):
    # An unstaged edit can cancel an index change in a combined diff against HEAD.
    return (core.git(repo, "diff", "--cached", "--quiet", "HEAD", "--")[0] != 0
            or core.git(repo, "diff", "--quiet", "--")[0] != 0)


def clean_head(state):
    repo = state["repo"]
    if core.must(repo, "branch", "--show-current") != state["integration"] or tracked_changes(repo):
        raise core.Fail(f"require clean tracked files on {state['integration']}")
    return core.must(repo, "rev-parse", "HEAD")


def scratch_root(state):
    rd = Path(state["run_dir"])
    if rd.parent != core.home() or rd.name != state["run_id"] or rd.is_symlink():
        raise core.Fail("unexpected run directory; refusing scratch cleanup")
    return rd


def remove_scratch(marker):
    # Keep the marker outside the tree so a partial deletion can be retried.
    folder = marker.with_suffix("")
    try:
        if folder.is_symlink():
            raise core.Fail("scratch directory replaced by a symlink; inspect before cleanup")
        if folder.exists():
            shutil.rmtree(folder)
        marker.unlink()
    except OSError as error:
        raise core.Fail(f"scratch cleanup incomplete: {error}") from error


def reap_scratch(state, *, require_idle=True):
    """Called under the run lock. A surviving verifier inherits the shared lease."""
    rd = scratch_root(state)
    with (rd / ".scratch.lock").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if require_idle:
                raise core.Fail("QA scratch still in use; finish verification before cleanup")
            return
        for marker in rd.glob(".scratch-*.owned"):
            if not re.fullmatch(r"\.scratch-[0-9a-f]{24}\.owned", marker.name) or marker.is_symlink():
                continue
            if marker.is_file() and marker.read_bytes() == state["run_id"].encode():
                remove_scratch(marker)


def scratch(args):
    """Run one verifier against a disposable archive without transferring lead ownership."""
    cmd = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not cmd:
        raise core.Fail("supply a verification command after --")
    run = resolve(args)
    rd = scratch_root(run)
    token = secrets.token_hex(12)
    folder, evidence = rd / f".scratch-{token}", rd / f"evidence-{token}"
    marker = folder.with_suffix(".owned")
    tree, tmp = folder / "tree", folder / "tmp"
    with (rd / ".scratch.lock").open("a") as lease:
        with core.locked(rd / ".lock"):
            state = core.load(rd)
            if scratch_root(state) != rd or state["repo"] != run["repo"]:
                raise core.Fail("run changed before verification")
            if state["status"] != "active" or state.get("landing") or state.get("aborting"):
                raise core.Fail("this run is closing or closed")
            repo = state["repo"]
            if core.must(repo, "rev-parse", state["integration"]) != args.head:
                raise core.Fail("stale verification commit; check status")
            reap_scratch(state, require_idle=False)
            fcntl.flock(lease, fcntl.LOCK_SH)
            if os.path.lexists(folder):
                raise core.Fail("scratch directory already exists")
            with marker.open("x") as f:
                f.write(state["run_id"])
        try:
            folder.mkdir(mode=0o700)
            tree.mkdir()
            tmp.mkdir()
            evidence.mkdir(mode=0o700)
            archive = folder / "source.tar"
            with archive.open("xb") as output:
                subprocess.run(["git", "-C", repo, "archive", "--format=tar", args.head],
                               stdout=output, check=True, pass_fds=(lease.fileno(),))
            with tarfile.open(archive) as source:
                source.extractall(tree, filter="data")
            archive.unlink()
            env = dict(os.environ, TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp), PWD=str(tree),
                       GIT_CEILING_DIRECTORIES=str(folder), ORCH_EVIDENCE=str(evidence), ORCH_HEAD=args.head)
            for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
                env.pop(name, None)
            result = subprocess.run(cmd, cwd=tree, env=env, stdout=sys.stderr, pass_fds=(lease.fileno(),))
        except (OSError, tarfile.TarError, subprocess.CalledProcessError) as error:
            raise core.Fail(f"scratch verification failed: {error}", evidence=str(evidence)) from error
        finally:
            remove_scratch(marker)
            if evidence.is_dir() and not evidence.is_symlink() and not any(evidence.iterdir()):
                evidence.rmdir()
    core.emit({"head": args.head, "exit": result.returncode,
               "evidence": str(evidence) if evidence.exists() else None})
    if result.returncode:
        raise SystemExit(1)


@core.with_run
def qa(args, state):
    head = clean_head(state)
    if args.head != head:
        raise core.Fail("stale evidence: verify the current integration commit", head=head)
    author, evidence = args.by.strip(), args.evidence.strip()
    workers = {a.get("worker_session") for t in state["tasks"].values() for a in t["attempts"]}
    if (not evidence or not author or author in workers or author == state["lead"]["session"]
            or author in state.get("former_leads", [])):
        raise core.Fail("supply an independent agent ID and nonempty, sanitized evidence")
    current = qa_status(state, head)
    entry = dict(head=head, by=author, evidence=evidence, result=args.result)
    if args.task:
        task = core.task_of(state, args.task)
        if any(e["by"] == author and "phase" in e for e in state.get("evidence", [])):
            raise core.Fail("use a separate task verifier")
        if task["status"] not in core.FINISHED or args.result not in ("PASS", "FAIL", "BLOCKED"):
            raise core.Fail("task evidence requires an integrated task and PASS, FAIL or BLOCKED")
        entry.update(task=args.task)
    else:
        if args.phase not in current["phases"] or args.result not in ("LGTM", "CHANGES_REQUESTED"):
            raise core.Fail("choose a retained phase and LGTM or CHANGES_REQUESTED")
        if args.base != current["base"] or not args.model or not re.fullmatch(r"\S+/\S+#\S+", args.model):
            raise core.Fail("phase review requires the full --base and --model provider/model#effort")
        if any(e["by"] == author and "task" in e for e in state.get("evidence", [])):
            raise core.Fail("use a separate phase reviewer")
        if args.result == "LGTM" and any(state["tasks"][k].get("phase", "main") == args.phase
                                        for k in current["need_pass"]):
            raise core.Fail("record PASS for every retained task in the phase first")
        entry.update(phase=args.phase, base=args.base, model=args.model)
    state.setdefault("evidence", []).append(dict(entry, at=core.utcnow().isoformat()))
    core.log(state, f"QA {args.task or args.phase} {args.result} {head} by {author}")
    return view(state, probe=False)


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
    if "integration" in state:
        closing = state.get("landing") or state.get("aborting")
        head = closing["head"] if closing else core.must(state["repo"], "rev-parse", state["integration"])
        checks = qa_status(state, head)
        result.update(qa=checks, jot=notebook(state), goal=state["goal"])
        for row in result["tasks"]:
            task = state["tasks"][row["id"]]
            row.update(phase=task.get("phase", "main"), branch=task.get("branch"), worktree=task.get("worktree"))
        if closing:
            key, cmd = ("landing", "finish") if state.get("landing") else ("aborting", "abort")
            result[key] = closing
            result["next"] = [f"resume {cmd}: {closing['stage']}"]
        elif all(t["status"] in core.CLOSED for t in state["tasks"].values()):
            result["next"] = ["before finish: read the integrated diff, resolve open todos, "
                              "record independent task PASS and phase LGTM for this head"
                              if checks["need_pass"] or checks["need_lgtm"] or result["jot"]["todos"]
                              else "finish: run the goal check and land the verified head"]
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
        # Coalesce a burst of durable reports without probing each session's API.
        if any((core.wp().run_dir_for(rid) / "report.json").exists() for rid in running.values()):
            with core.locked(Path(run_dir) / ".lock"):
                fresh = core.load(run_dir)
                if fresh["status"] != "active" or fresh["lead"]["session"] != session:
                    continue
                ready = [t["attempts"][-1]["run_id"] for t in fresh["tasks"].values() if t["status"] == "running"
                         and (core.wp().run_dir_for(t["attempts"][-1]["run_id"]) / "report.json").exists()]
                if ready:
                    return core.emit({"watch": f"{len(ready)} workers reported", "reports": ready,
                                      "next": [f"review --run-id {rid}" for rid in ready]})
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


def prepare_landing(args, state):
    repo, branch = state["repo"], state["integration"]
    pending = [tid for tid, t in state["tasks"].items() if t["status"] not in core.CLOSED]
    if pending:
        raise core.Fail("not every task is closed", open=pending)
    stale = [x for x in core.leftovers(repo) if x["branch"].startswith(f"orch-task/{state['slug']}/")]
    if stale:
        raise core.Fail("task branches or worktrees remain", leftovers=stale)
    head = clean_head(state)
    checks, book = qa_status(state, head), notebook(state)
    if not checks["tasks"] or checks["need_pass"] or checks["need_lgtm"] or book["todos"]:
        raise core.Fail("finish requires retained tasks, independent PASS, phase LGTM and resolved todos",
                        qa=checks, jot=book)
    reap_scratch(state)
    check = (args.goal_check or state.get("goal_check") or "").strip()
    if check:
        done = core.wp().run_check(check, repo, Path(state["run_dir"]) / "goal.check.log", args.timeout)
        if not done["passed"]:
            core.log(state, f"goal check failed (exit {done['exit']})")
            raise core.Fail("the goal check fails — fix forward, reverify and finish again",
                            command=check, exit=done["exit"], output=done["output"], log=done["log"])
        if clean_head(state) != head:
            raise core.Fail("integration changed during the goal check; reverify")
        result = f"`{check}` passed"
    elif state.get("no_goal_check"):
        result = f"manual: {state['no_goal_check']}"
    else:
        raise core.Fail("a goal check is required")
    start = state["start_branch"]
    target = {"branch": branch, "how": "kept"}
    if not start:
        target["why"] = "the run started on a detached HEAD"
    elif start == core.default_branch(repo):
        target["why"] = f"the run started on the default branch {start}: merge it or open a PR yourself"
    elif core.git(repo, "merge-base", "--is-ancestor", start, head)[0]:
        target["why"] = f"{start} moved during the run and cannot be fast-forwarded"
    else:
        target = {"branch": start, "how": "fast-forwarded"}
    state["landing"] = dict(stage="verified", head=head, target=target, goal_check=result,
                            commits=int(core.must(repo, "rev-list", "--count", f"{state['start_sha']}..{head}")))
    core.save(state)


def land(state):
    plan = state["landing"]
    repo, branch, head, target = state["repo"], state["integration"], plan["head"], plan["target"]
    current = core.must(repo, "branch", "--show-current")
    if current not in (branch, target["branch"]) or tracked_changes(repo):
        raise core.Fail("checkout changed during landing; inspect status before retrying finish")
    if core.branch_exists(repo, branch) and core.must(repo, "rev-parse", branch) != head:
        if current == branch:
            del state["landing"]
        raise core.Fail("integration moved during landing; inspect and reverify")
    if target["how"] == "fast-forwarded":
        if current == branch:
            core.must(repo, "switch", "-q", target["branch"])
        if core.must(repo, "rev-parse", "HEAD") != head:
            if not core.branch_exists(repo, branch) or core.git(repo, "merge-base", "--is-ancestor", "HEAD", head)[0]:
                raise core.Fail("destination diverged during landing; inspect both branches")
            core.must(repo, "merge", "-q", "--ff-only", head)
    if (core.must(repo, "branch", "--show-current") != target["branch"]
            or core.must(repo, "rev-parse", "HEAD") != head or tracked_changes(repo)):
        raise core.Fail("landing target changed; inspect before retrying")
    plan["stage"] = "cleanup"
    core.save(state)


def cleanup(state, plan, summary):
    purged = core.cleanup_worker_runs(state)
    core.rmdir_empty(core.main_of(state), state["slug"])
    if not plan.get("summary"):
        core.write_summary(state, summary)
        plan["summary"] = True
        core.save(state)
    try:
        core.close_run_dir(state)
    except OSError as error:
        raise core.Fail("progress saved; inspect status and retry cleanup", detail=str(error)) from error
    plan["stage"] = "complete"
    return purged


@core.with_run
def finish(args, state):
    """Journal the exact target before switching. Never re-merge during cleanup."""
    if not state.get("landing"):
        prepare_landing(args, state)
    plan = state["landing"]
    repo, branch, head, target = state["repo"], state["integration"], plan["head"], plan["target"]
    if plan["stage"] == "verified":
        land(state)
    destination = core.must(repo, "rev-parse", f"refs/heads/{target['branch']}")
    if core.git(repo, "merge-base", "--is-ancestor", head, destination)[0]:
        raise core.Fail("destination no longer contains the verified commit; inspect before cleanup")
    if target["how"] == "fast-forwarded" and core.branch_exists(repo, branch):
        if core.must(repo, "rev-parse", branch) != head:
            raise core.Fail("integration moved; retaining branch")
        core.must(repo, "branch", "-d", branch)
    purged = cleanup(state, plan, [f"goal check: {plan['goal_check']}", f"landed: {head} on {target['branch']}",
                                   f"QA: {len(state['evidence'])} records in jot.md and state.json"])
    state.update(status="done", finished_at=core.utcnow().isoformat(), landed=target)
    return {"finished": state["run_id"], "goal_check": plan["goal_check"], "landed": target,
            "destination_head": destination, "moved_after_landing": destination != head,
            "commits": plan["commits"], "qa": qa_status(state, head), "jot": notebook(state),
            "tasks": [{"id": t["id"], "title": t["title"], "status": t["status"], "commit": t.get("commit"),
                       "attempts": [f"{a['model']}/{a['effort']}" for a in t["attempts"]],
                       "usage": [a.get("usage", {}) for a in t["attempts"]]} for t in state["tasks"].values()],
            "cleaned": {"worker_runs": purged, "worktrees": "all removed", "task_branches": "all deleted"},
            "log": str(Path(state["run_dir"]) / "log.md"),
            "next": ["report checks, evidence and landing; offer /review-pane; never push"]}


@core.with_run
def abort(args, state):
    repo, branch = state["repo"], state["integration"]
    target = state["start_branch"] or state["start_sha"]
    if not state.get("aborting"):
        held = [t for t in state["tasks"].values() if t.get("worktree")]
        if held and not args.discard:
            raise core.Fail("unmerged work: ask the user before abort --discard", tasks=[t["id"] for t in held])
        reap_scratch(state)
        for task in held:
            core.discard_attempt(state, task, "discarded", "run aborted")
            task["status"] = "dropped"
            core.save(state)
        head = core.must(repo, "rev-parse", branch)
        kept = int(core.must(repo, "rev-list", "--count", f"{state['start_sha']}..{head}"))
        state["aborting"] = dict(stage="switch", head=head, kept=kept)
        core.save(state)
    plan = state["aborting"]
    if plan["stage"] == "switch":
        if core.must(repo, "branch", "--show-current") == branch:
            core.must(repo, "switch", "-q", *([] if state["start_branch"] else ["--detach"]), target)
        plan["stage"] = "cleanup"
        core.save(state)
    if plan["kept"]:
        result = f"{branch} kept with {plan['kept']} merged commits"
    else:
        if core.branch_exists(repo, branch):
            if core.must(repo, "rev-parse", branch) != plan["head"]:
                raise core.Fail("integration moved during abort; retaining branch")
            core.must(repo, "branch", "-d", branch)
        result = f"{branch} deleted (nothing merged)"
    cleanup(state, plan, [f"aborted: {result}"])
    state.update(status="aborted", finished_at=core.utcnow().isoformat())
    return {"aborted": state["run_id"], "result": result, "back_on": target,
            "log": str(Path(state["run_dir"]) / "log.md")}


def build_parser():
    parser = original["build_parser"]()
    commands = parser._subparsers._group_actions[0]
    verify = commands.add_parser("scratch", help="run a command on a disposable copy of the integration commit")
    verify.add_argument("--cwd")
    verify.add_argument("--slug")
    verify.add_argument("--head", required=True)
    verify.add_argument("argv", nargs=argparse.REMAINDER)
    verify.set_defaults(func=scratch)
    for name, fn in (("jot", jot), ("qa", qa)):
        sub = commands.add_parser(name)
        sub.add_argument("--cwd")
        sub.add_argument("--slug")
        sub.set_defaults(func=fn)
        if name == "jot":
            for key in ("todo", "note", "decision", "next"):
                sub.add_argument("--" + key)
            sub.add_argument("--resolve", type=int)
        else:
            which = sub.add_mutually_exclusive_group(required=True)
            which.add_argument("--phase")
            which.add_argument("--task")
            for key in ("head", "by", "result", "evidence"):
                sub.add_argument("--" + key, required=True)
            sub.add_argument("--base")
            sub.add_argument("--model")
    return parser


core.build_parser, core.apply_plan, core.save = build_parser, apply_plan, save
core.cmd_finish, core.cmd_abort, core.commit_task = finish, abort, commit_task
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
