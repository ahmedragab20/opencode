#!/usr/bin/env python3
"""review-pane (opencode): spawn an independent reviewer session in a split herdr
or Rex pane and collect its verdict. Python 3 stdlib only.

Invoke as: python3 /Users/ahmedragab/.config/opencode/scripts/review-pane.py <subcommand>
"""

import argparse
import contextlib
import fcntl
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import panes  # noqa: E402

SCRIPT = os.path.abspath(__file__)
TEMPLATE_PATH = os.path.join(os.path.dirname(SCRIPT), "reviewer-prompt.md")
AGENT = "reviewer"
CYCLE_ROUNDS = 3
EFFORTS = panes.EFFORTS
# A BLOCKED run is kept this long so the next round can chain from it with --prev-run-id.
BLOCKED_TTL = timedelta(days=3)


def root_dir():
    # agents/reviewer.md allows edits only under this root; keep them in sync.
    return Path(os.environ.get("REVIEW_PANE_HOME", str(panes.state_root() / "review-pane")))


def run_dir_for(run_id):
    return root_dir() / run_id


now_iso = panes.now_iso
atomic_write = panes.atomic_write
save_json = panes.save_json


class RunBusy(RuntimeError):
    pass


@contextlib.contextmanager
def file_lock(path, *, blocking=True):
    f = open(path, "a+")
    try:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise RunBusy("review launch or update in progress; retry cleanup later")
        yield f
    finally:
        # A surviving split or prompt client must retain the inherited lock.
        f.close()


def append_event(run_dir, kind, **fields):
    run_dir = Path(run_dir)
    record = {"ts": now_iso(), "kind": kind}
    record.update(fields)
    with file_lock(str(run_dir / ".events.lock")):
        with open(run_dir / "events.ndjson", "a") as f:
            f.write(json.dumps(record) + "\n")


def load_meta(run_id):
    return panes.load_json(run_dir_for(run_id) / "meta.json")


def load_verdict(run_id):
    return panes.load_json(run_dir_for(run_id) / "verdict.json")


def resolve_run_id(arg):
    if arg is not None:
        return arg
    root = root_dir()
    if not root.exists():
        raise RuntimeError("no pending run found")
    candidates = [d.name for d in root.iterdir()
                  if d.is_dir() and not (d / "verdict.json").exists()
                  and (load_meta(d.name) or {}).get("state") in ("spawning", "reviewing")]
    if not candidates:
        raise RuntimeError("no pending run found")
    return sorted(candidates)[-1]


def close_reviewer(meta, run_dir, *, confirmed=False):
    with file_lock(Path(run_dir) / ".verdict.lock", blocking=False):
        meta.update(load_meta(meta["run_id"]))
        if confirmed and not meta.get("unresolved_split"):
            raise RuntimeError("manual confirmation requires an unresolved split")
        return close_reviewer_locked(meta, run_dir, confirmed=confirmed)


def close_reviewer_locked(meta, run_dir, *, confirmed):
    closed, skipped = [], []
    if meta["state"] == "closed":
        return closed, skipped
    session = meta.get("reviewer_session")
    if session and not meta.get("session_stopped") and (meta.get("interrupt_pending") or not load_verdict(meta["run_id"])):
        stopped = False
        try:
            if panes.interrupt_session(session):
                active = panes.api("GET", "/api/session/active")
                stopped = isinstance(active, dict) and session not in active
        except (RuntimeError, OSError, ValueError):
            pass
        meta.update(session_stopped=stopped, interrupt_pending=not stopped)
        append_event(run_dir, "session_interrupted", ok=stopped)
        if not stopped:
            skipped.append({"session": session, "error": "cannot confirm reviewer stopped"})
    receipt = Path(run_dir) / "split.json"
    if meta.get("unresolved_split") and receipt.exists():
        try:
            pane = panes.split_id(panes.backend_for_env(meta["pane_env"]),
                                  receipt.read_text(errors="replace"), meta["coordinator_pane"])
        except panes.UnclosedSplit:
            pass
        else:
            meta.update(reviewer_pane=pane, unresolved_split=False)
    pane = meta.get("reviewer_pane")
    if meta.get("unresolved_split"):
        if confirmed:
            meta.update(unresolved_split=False, manual_pane_cleanup=True)
        else:
            skipped.append({"error": "inspect the terminal and verify manual pane cleanup"})
    if pane and not meta.get("pane_closed"):
        if panes.live_coordinator(meta["pane_env"], pane):
            done, err = None, "review pane now shows the coordinator"
        else:
            done, err = panes.close_session_pane(meta, pane)
        if done:
            meta["pane_closed"] = True
            closed.append(pane)
            append_event(run_dir, "pane_closed", pane=pane)
        else:
            skipped.append({"pane": pane, "error": err})
            append_event(run_dir, "pane_close_failed", pane=pane, error=err)
    meta["state"] = "cleanup-pending" if skipped else "closed"
    save_json(Path(run_dir) / "meta.json", meta)
    return closed, skipped


def git_status_porcelain(cwd):
    return subprocess.run(["git", "-C", cwd, "status", "--porcelain"], capture_output=True, text=True).stdout


def git_toplevel(cwd):
    proc = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError("not a git repository")
    return proc.stdout.strip()


def make_run_id():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def round_info(meta):
    # Keep the cumulative round for existing callers and explicit total limits.
    total = meta.get("round", 1)
    cycle, offset = divmod(total - 1, CYCLE_ROUNDS)
    return {"cycle": cycle + 1, "cycle_round": offset + 1,
            "round": total, "max_rounds": meta.get("max_rounds")}


def round_label(meta):
    info = round_info(meta)
    return f"cycle {info['cycle']}, round {info['cycle_round']}/{CYCLE_ROUNDS}"


def expand_template(meta, run_dir):
    with open(TEMPLATE_PATH) as f:
        text = f.read()
    cwd, scope, task = meta["cwd"], meta["scope"], meta["task"]
    swarm_model = meta["swarm_model"]
    if round_info(meta)["cycle_round"] == 1:
        focus = "Initial review: " if meta["round"] == 1 else "Fresh full review: "
        focus += ("start with `--stat`, then assess the entire current scope against the requirements. "
                  "Report all confirmed blockers together.")
    else:
        focus = ("Follow-up: independently verify each prior blocker, counterevidence and direct effects of the fixes. "
                 "Do not repeat the full review.")
    if meta["prev_run_id"]:
        prev = load_meta(meta["prev_run_id"]) or {}
        findings = run_dir_for(meta["prev_run_id"]) / "findings.md"
        if prev.get("cwd") == cwd and prev.get("scope") == scope and findings.is_file():
            focus += f" Read only the **Blocking** section of `{findings}` for the original claims. Verify each independently."
        elif not task.strip():
            focus += " No prior findings or brief for this scope. Disclose this verification limit."
    values = {
        "RUN_ID": meta["run_id"],
        "NONCE": meta["nonce"],
        "ROUND": round_label(meta),
        "FOCUS": focus,
        "RUN_DIR": str(run_dir),
        "CWD": cwd,
        "SCRIPT": SCRIPT,
        "SCOPE_LABEL": scope or "(uncommitted changes: index, working tree, and untracked files)",
        "DIFF_CMD": f"git -C {cwd} diff {scope}" if scope else f"git -C {cwd} diff HEAD",
        "UNTRACKED": "" if scope else " Include relevant untracked files from `git status --porcelain`.",
        "TASK": f"- Coordinator brief: {task}" if task else "",
        "SWARM": ("You decide whether and how many investigators to use. Review straightforward changes yourself. "
                  "Delegate only distinct questions that could change the verdict. "
                  f"Use `review-swarm` with `model={swarm_model}` for each investigation. "
                  "Verify availability and the variant before dispatch. If unavailable, review "
                  "directly and report the limitation." if swarm_model else
                  "No swarm model configured. Review directly without delegation."),
    }
    for key, val in values.items():
        text = text.replace("{{" + key + "}}", val)
    return text


def resolve_settings(args):
    """The lead picks effort for the scope. Later rounds keep the same settings."""
    config = json.loads(panes.CONFIG_PATH.read_text())
    model, effort = panes.configured_model(config, AGENT)
    swarm_model = config.get("agents", {}).get("swarm", {}).get("model")
    cap = os.environ.get("REVIEW_PANE_MAX_ROUNDS") or None
    if args.prev_run_id:
        prev = load_meta(args.prev_run_id) or {}
        model = prev.get("model") or model
        effort = prev.get("effort") or effort
        cap = prev.get("max_rounds", cap)
        swarm_model = prev.get("swarm_model") or swarm_model
    model = args.model or model
    effort = args.effort or effort
    if args.max_rounds is not None:
        cap = args.max_rounds
    if not effort:
        raise RuntimeError("choose --effort for the review scope: " + ", ".join(EFFORTS))
    if effort not in EFFORTS:
        raise RuntimeError(f"invalid effort {effort!r} — expected one of {', '.join(EFFORTS)}")
    if cap is not None:
        try:
            cap = int(cap)
        except ValueError:
            raise RuntimeError(f"invalid max rounds {cap!r} — expected a positive integer")
        if cap < 1:
            raise RuntimeError(f"invalid max rounds {cap} — expected a positive integer")
    swarm_model = args.swarm_model or swarm_model
    if swarm_model:
        swarm_model = panes.model_label(panes.parse_model(swarm_model, None))
    return model, effort, cap, swarm_model


def next_round(prev_run_id, max_rounds):
    if not prev_run_id:
        return 1
    prev = load_meta(prev_run_id)
    if prev is None:
        raise RuntimeError(f"unknown previous run: {prev_run_id}")
    verdict = load_verdict(prev_run_id)
    if verdict is None:
        raise RuntimeError(f"previous run {prev_run_id} has no verdict yet")
    if verdict["verdict"] == "LGTM":
        raise RuntimeError(f"previous run {prev_run_id} was LGTM — loop is done")
    rnd = prev.get("round", 1) + 1
    if max_rounds is not None and rnd > max_rounds:
        raise RuntimeError(f"round cap reached ({max_rounds}) — report open findings to the user")
    return rnd


def cmd_spawn(args):
    coordinator_session = panes.current_session()
    env = panes.pane_env(coordinator_session)
    backend = panes.backend_for_env(env)

    cwd = args.cwd or git_toplevel(os.getcwd())
    model, effort, max_rounds, swarm_model = resolve_settings(args)
    model_ref = panes.parse_model(model, effort)
    rnd = next_round(args.prev_run_id, max_rounds)

    if not args.scope and not git_status_porcelain(cwd).strip():
        raise RuntimeError("working tree and index are clean — nothing to review")

    run_id = make_run_id()
    nonce = secrets.token_hex(8)
    rd = run_dir_for(run_id)
    rd.mkdir(parents=True, exist_ok=False)
    append_event(rd, "run_dir_created", run_id=run_id)

    meta = {
        "run_id": run_id,
        "nonce": nonce,
        "backend": backend.name,
        "pane_env": env,
        "coordinator_session": coordinator_session,
        "coordinator_pane": backend.coordinator_pane,
        "reviewer_session": None,
        "reviewer_pane": None,
        "cwd": cwd,
        "scope": args.scope,
        "task": args.task,
        "model": model,
        "effort": effort,
        "round": rnd,
        "max_rounds": max_rounds,
        "swarm_model": swarm_model,
        "prev_run_id": args.prev_run_id,
        "created_at": now_iso(),
        "state": "spawning",
    }
    with file_lock(rd / ".verdict.lock") as lock:
        launch_reviewer(args, meta, rd, backend, model_ref, lock.fileno())

    print(json.dumps({
        "run_id": run_id,
        "run_dir": str(rd),
        "backend": backend.name,
        "reviewer_pane": meta["reviewer_pane"],
        "reviewer_session": meta["reviewer_session"],
        "scope": args.scope,
        "model": panes.model_label(model_ref),
        "swarm_model": swarm_model,
        **round_info(meta),
        "next": (
            "END YOUR TURN NOW. Do not wait or poll. The reviewer queues a "
            f"REVIEW_RECORDED message on this session when it records; then run: "
            f"python3 {SCRIPT} pickup --run-id {run_id}"
        ),
    }))
    auto_prune()


def launch_reviewer(args, meta, rd, backend, model_ref, fd):
    run_id, cwd = meta["run_id"], meta["cwd"]
    save_json(rd / "meta.json", meta)

    prompt_file = rd / "reviewer-prompt.expanded.md"
    atomic_write(prompt_file, expand_template(meta, rd))

    try:
        # The session exists server-side before the pane opens; the pane only shows it.
        meta["reviewer_session"] = panes.create_session(
            cwd, f"review:{run_id} ({round_label(meta)})", AGENT, model_ref)
        backend.split_output = (rd / "split.json", fd)
        meta["unresolved_split"] = True
        save_json(rd / "meta.json", meta)
        append_event(rd, "session_created", session=meta["reviewer_session"])
        meta["reviewer_pane"] = panes.open_session_pane(
            backend, f"review:{run_id}", cwd, args.direction, args.ratio, meta["reviewer_session"])
        meta["unresolved_split"] = False
        append_event(rd, "pane_split", pane_id=meta["reviewer_pane"])
        save_json(rd / "meta.json", meta)
        panes.prompt_session(meta["reviewer_session"], prompt_file.read_text(), pass_fds=(fd,))
        append_event(rd, "prompt_sent")
    except (RuntimeError, ValueError, KeyError, OSError) as e:
        meta["state"] = "failed"
        if meta.get("unresolved_split") and not (rd / "split.json").exists():
            meta["unresolved_split"] = False
        if isinstance(e, panes.UnclosedSplit):
            meta["reviewer_pane"] = e.pane_id
            meta["unresolved_split"] = not e.pane_id
            meta["state"] = "cleanup-pending"
        save_json(rd / "meta.json", meta)
        append_event(rd, "spawn_failed", error=str(e))
        if isinstance(e, panes.UnclosedSplit):
            if meta["reviewer_session"]:
                panes.interrupt_session(meta["reviewer_session"])
            hint = cleanup_hint(meta)
            raise RuntimeError(f"{e}; {hint}") from e
        _, skipped = close_reviewer_locked(meta, rd, confirmed=False)
        if skipped:
            raise RuntimeError(f"{e}; retry finish --run-id {run_id} --force after reconnecting") from e
        raise

    meta["state"] = "reviewing"
    save_json(rd / "meta.json", meta)
    append_event(rd, "state_reviewing")


def cmd_record_verdict(args):
    run_id = args.run_id
    rd = run_dir_for(run_id)
    findings_path = rd / "findings.md"
    verdict_path = rd / "verdict.json"
    already_recorded = False
    with file_lock(str(rd / ".verdict.lock")):
        meta = load_meta(run_id)
        if meta is None:
            raise RuntimeError(f"unknown run: {run_id}")
        if not hmac.compare_digest(args.nonce, meta["nonce"]):
            raise RuntimeError("nonce mismatch")
        if verdict_path.exists():
            already_recorded = True
            with open(verdict_path) as f:
                verdict = json.load(f)
        else:
            if args.findings and os.path.exists(args.findings) and os.path.abspath(args.findings) != str(findings_path):
                atomic_write(findings_path, Path(args.findings).read_text())
            verdict = {
                "run_id": run_id,
                "verdict": args.verdict,
                "reason": args.reason,
                "findings_path": str(findings_path) if findings_path.exists() else None,
                "recorded_at": now_iso(),
            }
            save_json(verdict_path, verdict)
            append_event(rd, "verdict_recorded", verdict=args.verdict)
            if meta["state"] in ("reviewing", "spawning"):
                meta["state"] = "reviewed"
                save_json(rd / "meta.json", meta)

    notified = False
    try:
        panes.prompt_session(
            meta["coordinator_session"],
            f"REVIEW_RECORDED {run_id} {verdict['verdict']}. Run: python3 {SCRIPT} pickup --run-id {run_id}")
        notified = True
    except RuntimeError as e:
        append_event(rd, "notify_failed", error=str(e))

    print(json.dumps({**verdict, "already_recorded": already_recorded, "notified": notified}))


def _read_findings(rd):
    path = rd / "findings.md"
    return path.read_text() if path.exists() else ""


def _done(meta, rd, verdict):
    closed, skipped = close_reviewer(meta, rd)
    return {
        "disposition": "done",
        "run_id": meta["run_id"],
        **round_info(meta),
        "verdict": verdict["verdict"],
        "reason": verdict.get("reason", ""),
        "findings": _read_findings(rd),
        "reviewer_session": meta.get("reviewer_session"),
        "closed": closed,
        "skipped": skipped,
    }


def cleanup_hint(meta):
    command = f"finish --run-id {meta['run_id']} --force"
    if meta.get("unresolved_split"):
        return f"only after verifying manual pane cleanup, run {command} --confirm-pane-closed"
    return f"retry {command} after reconnecting"


def _park(meta):
    if meta["state"] in ("failed", "closed", "cleanup-pending"):
        return {"disposition": meta["state"], "run_id": meta["run_id"],
                "hint": cleanup_hint(meta) if meta["state"] == "cleanup-pending" else "no review pending"}
    return {
        "disposition": "park",
        "run_id": meta["run_id"],
        "reviewer_pane": meta.get("reviewer_pane"),
        "hint": "reviewer still working; it queues a message on this session when it records.",
    }


def return_verdict(meta, verdict):
    rd = run_dir_for(meta["run_id"])
    print(json.dumps(_done(meta, rd, verdict)), flush=True)
    if verdict["verdict"] == "LGTM":
        (rd / "collected").touch()


def cmd_wait(args):
    run_id = resolve_run_id(args.run_id)
    meta = load_meta(run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {run_id}")
    deadline = time.monotonic() + args.timeout_ms / 1000
    while True:
        verdict = load_verdict(run_id)
        if verdict:
            try:
                return return_verdict(meta, verdict)
            except RunBusy:
                if time.monotonic() >= deadline:
                    raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(json.dumps(_park(load_meta(run_id))))
            return
        time.sleep(min(0.05 if verdict else 1.0, remaining))


def cmd_pickup(args):
    run_id = resolve_run_id(args.run_id)
    meta = load_meta(run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {run_id}")
    verdict = load_verdict(run_id)
    if verdict is None:
        print(json.dumps(_park(meta)))
        return
    return_verdict(meta, verdict)
    # Output is already returned, so a just-closed LGTM run can go now.
    auto_prune()


def cmd_finish(args):
    meta = load_meta(args.run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {args.run_id}")
    if load_verdict(args.run_id) is None and not args.force:
        raise RuntimeError(f"no verdict recorded for {args.run_id} (use --force to close anyway)")
    if args.confirm_pane_closed and (not args.force or not meta.get("unresolved_split")):
        raise RuntimeError("manual confirmation requires --force and an unresolved split without a pane ID")
    closed, skipped = close_reviewer(meta, run_dir_for(args.run_id), confirmed=args.confirm_pane_closed)
    result = {"closed": closed, "skipped": skipped, "run_id": args.run_id}
    if skipped:
        result["hint"] = cleanup_hint(meta)
    print(json.dumps(result))


def prune_reason(run_dir, now):
    """Why a run dir can be deleted, or None to keep it.

    LGTM once picked up (pane closed); BLOCKED once its verdict is BLOCKED_TTL old;
    failed spawns once they are BLOCKED_TTL old. Pending runs and anything unreadable are kept.
    """
    try:
        meta = load_meta(run_dir.name)
        verdict = load_verdict(run_dir.name)
        if meta is None or meta.get("state") == "cleanup-pending":
            return None
        if verdict is None:
            if meta.get("state") in ("failed", "closed") and now - datetime.fromisoformat(meta["created_at"]) >= BLOCKED_TTL:
                return "failed-expired"
            return None
        if verdict["verdict"] == "LGTM" and meta.get("state") == "closed" and (run_dir / "collected").exists():
            return "lgtm"
        if verdict["verdict"] == "BLOCKED" and now - datetime.fromisoformat(verdict["recorded_at"]) >= BLOCKED_TTL:
            return "blocked-expired"
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def prune_runs(dry_run=False):
    root = root_dir()
    removed = []
    if not root.exists():
        return removed
    now = datetime.now(timezone.utc)
    for d in sorted(root.iterdir()):
        # Only real run dirs directly under root; never follow a symlink out of it.
        if d.is_symlink() or not d.is_dir():
            continue
        if prune_reason(d, now) is None:
            continue
        try:
            with file_lock(d / ".verdict.lock", blocking=False):
                reason = prune_reason(d, now)
                if reason is None:
                    continue
                if not dry_run:
                    shutil.rmtree(d)
                removed.append({"run_id": d.name, "reason": reason})
        except (RunBusy, FileNotFoundError):
            continue
    return removed


def auto_prune():
    # Best-effort housekeeping after spawn/pickup; never fail the command for it.
    try:
        prune_runs()
    except OSError:
        pass


def cmd_prune(args):
    print(json.dumps({"dry_run": args.dry_run, "removed": prune_runs(args.dry_run)}))


def cmd_status(args):
    run_id = resolve_run_id(args.run_id)
    meta = load_meta(run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {run_id}")
    result = {k: v for k, v in meta.items() if k not in ("nonce", "pane_env")}
    result.update(round_info(meta))
    result["verdict"] = load_verdict(run_id)
    result["has_findings"] = (run_dir_for(run_id) / "findings.md").exists()
    print(json.dumps(result))


def cmd_list(args):
    root = root_dir()
    runs = []
    if root.exists():
        for d in root.iterdir():
            meta = panes.load_json(d / "meta.json") if d.is_dir() else None
            if not meta:
                continue
            verdict = load_verdict(d.name)
            runs.append({
                "run_id": meta.get("run_id", d.name),
                "created_at": meta.get("created_at"),
                "state": meta.get("state"),
                **round_info(meta),
                "prev_run_id": meta.get("prev_run_id"),
                "verdict": verdict["verdict"] if verdict else None,
                "reviewer_pane": meta.get("reviewer_pane"),
                "reviewer_session": meta.get("reviewer_session"),
            })
    runs.sort(key=lambda r: r["run_id"], reverse=True)
    print(json.dumps({"runs": runs[:20]}))


def build_parser():
    p = argparse.ArgumentParser(prog="review-pane")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("spawn")
    sp.add_argument("--scope", default="")
    sp.add_argument("--task", default="")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--prev-run-id", help="continue a BLOCKED review; every three rounds start a fresh full review")
    sp.add_argument("--model", metavar="PROVIDER/MODEL", help="override agents.reviewer.model for this review")
    sp.add_argument("--swarm-model", metavar="PROVIDER/MODEL#VARIANT", help="override agents.swarm.model for this review")
    sp.add_argument("--effort", choices=EFFORTS, help="choose for the review scope; later rounds inherit it")
    sp.add_argument("--max-rounds", type=int, help="optional total limit across cycles (default: continue until LGTM)")
    sp.add_argument("--ratio", type=float, default=0.5)
    sp.add_argument("--direction", default="right", choices=["right", "down"])
    sp.set_defaults(func=cmd_spawn)

    rv = sub.add_parser("record-verdict")
    rv.add_argument("--run-id", required=True)
    rv.add_argument("--nonce", required=True)
    rv.add_argument("--verdict", required=True, choices=["LGTM", "BLOCKED"])
    rv.add_argument("--reason", default="")
    rv.add_argument("--findings", default=None)
    rv.set_defaults(func=cmd_record_verdict)

    w = sub.add_parser("wait")
    w.add_argument("--run-id", default=None)
    # Default 0 = never block; the wake-up message is the handoff.
    w.add_argument("--timeout-ms", type=int, default=0)
    w.set_defaults(func=cmd_wait)

    pk = sub.add_parser("pickup")
    pk.add_argument("--run-id", default=None)
    pk.set_defaults(func=cmd_pickup)

    fi = sub.add_parser("finish")
    fi.add_argument("--run-id", required=True)
    fi.add_argument("--force", action="store_true")
    fi.add_argument("--confirm-pane-closed", action="store_true",
                    help="acknowledge verified manual cleanup of an unidentified split")
    fi.set_defaults(func=cmd_finish)

    st = sub.add_parser("status")
    st.add_argument("--run-id", default=None)
    st.set_defaults(func=cmd_status)

    sub.add_parser("list").set_defaults(func=cmd_list)

    pr = sub.add_parser("prune")
    pr.add_argument("--dry-run", action="store_true")
    pr.set_defaults(func=cmd_prune)
    return p


def main():
    args = build_parser().parse_args()
    try:
        args.func(args)
    except Exception as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
