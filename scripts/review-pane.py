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
# Built-in defaults. Override per machine with REVIEW_PANE_MODEL / REVIEW_PANE_EFFORT /
# REVIEW_PANE_MAX_ROUNDS, or per loop with spawn's --model / --effort / --max-rounds.
DEFAULT_MODEL = "claude-agent/opus"
DEFAULT_EFFORT = "max"
MAX_ROUNDS = 8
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


@contextlib.contextmanager
def file_lock(path):
    f = open(path, "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield f
    finally:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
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
                  if d.is_dir() and (d / "meta.json").exists() and not (d / "verdict.json").exists()]
    if not candidates:
        raise RuntimeError("no pending run found")
    return sorted(candidates)[-1]


def close_reviewer(meta, run_dir):
    closed, skipped = [], []
    # A reviewer closed before it recorded is still running server-side: stop it.
    if meta.get("reviewer_session") and load_verdict(meta["run_id"]) is None:
        append_event(run_dir, "session_interrupted", ok=panes.interrupt_session(meta["reviewer_session"]))
    pane = meta.get("reviewer_pane")
    if not pane:
        return closed, skipped
    meta["state"] = "closed"
    save_json(Path(run_dir) / "meta.json", meta)
    done, err = panes.close_session_pane(meta, pane)
    if done:
        closed.append(pane)
        append_event(run_dir, "pane_closed", pane=pane)
    else:
        skipped.append({"pane": pane, "error": err})
        append_event(run_dir, "pane_close_failed", pane=pane, error=err)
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


def expand_template(run_id, nonce, run_dir, scope, task, cwd):
    with open(TEMPLATE_PATH) as f:
        text = f.read()
    values = {
        "RUN_ID": run_id,
        "NONCE": nonce,
        "RUN_DIR": str(run_dir),
        "CWD": cwd,
        "SCRIPT": SCRIPT,
        "SCOPE_LABEL": scope or "(uncommitted changes: index, working tree, and untracked files)",
        "DIFF_CMD": f"git -C {cwd} diff {scope}" if scope else f"git -C {cwd} diff HEAD",
        "UNTRACKED": "" if scope else (f"Untracked files are part of the change too: list them with "
                                       f"`git -C {cwd} status --porcelain` and read them in full."),
        "TASK": f"- Extra instructions: {task}\n" if task else "",
    }
    for key, val in values.items():
        text = text.replace("{{" + key + "}}", val)
    return text


def resolve_settings(args):
    """Model, effort and round cap: flag > previous round > REVIEW_PANE_* env > built-in.

    Later rounds inherit from the previous run so one loop keeps one cap and reviewer.
    """
    model = os.environ.get("REVIEW_PANE_MODEL") or DEFAULT_MODEL
    effort = os.environ.get("REVIEW_PANE_EFFORT") or DEFAULT_EFFORT
    cap = os.environ.get("REVIEW_PANE_MAX_ROUNDS") or MAX_ROUNDS
    if args.prev_run_id:
        prev = load_meta(args.prev_run_id) or {}
        model = prev.get("model") or model
        effort = prev.get("effort") or effort
        cap = prev.get("max_rounds") or cap
    model = args.model or model
    effort = args.effort or effort
    if args.max_rounds is not None:
        cap = args.max_rounds
    if effort not in EFFORTS:
        raise RuntimeError(f"invalid effort {effort!r} — expected one of {', '.join(EFFORTS)}")
    try:
        cap = int(cap)
    except ValueError:
        raise RuntimeError(f"invalid max rounds {cap!r} — expected a positive integer")
    if cap < 1:
        raise RuntimeError(f"invalid max rounds {cap} — expected a positive integer")
    return model, effort, cap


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
    if rnd > max_rounds:
        raise RuntimeError(f"round cap reached ({max_rounds}) — report open findings to the user")
    return rnd


def cmd_spawn(args):
    coordinator_session = panes.current_session()
    env = panes.pane_env(coordinator_session)
    backend = panes.backend_for_env(env)

    cwd = args.cwd or git_toplevel(os.getcwd())
    model, effort, max_rounds = resolve_settings(args)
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
        "prev_run_id": args.prev_run_id,
        "created_at": now_iso(),
        "state": "spawning",
    }
    save_json(rd / "meta.json", meta)

    prompt_file = rd / "reviewer-prompt.expanded.md"
    atomic_write(prompt_file, expand_template(run_id, nonce, rd, args.scope, args.task, cwd))

    try:
        # The session exists server-side before the pane opens; the pane only shows it.
        meta["reviewer_session"] = panes.create_session(
            cwd, f"review:{run_id} (round {rnd}/{max_rounds})", AGENT, model_ref)
        append_event(rd, "session_created", session=meta["reviewer_session"])
        meta["reviewer_pane"] = panes.open_session_pane(
            backend, f"review:{run_id}", cwd, args.direction, args.ratio, meta["reviewer_session"])
        append_event(rd, "pane_split", pane_id=meta["reviewer_pane"])
        save_json(rd / "meta.json", meta)
        panes.prompt_session(meta["reviewer_session"], prompt_file.read_text())
        append_event(rd, "prompt_sent")
    except (RuntimeError, ValueError, KeyError) as e:
        meta["state"] = "failed"
        save_json(rd / "meta.json", meta)
        append_event(rd, "spawn_failed", error=str(e))
        if meta["reviewer_session"]:
            panes.interrupt_session(meta["reviewer_session"])
        if meta["reviewer_pane"]:
            panes.close_session_pane(meta, meta["reviewer_pane"])
        raise

    meta["state"] = "reviewing"
    save_json(rd / "meta.json", meta)
    append_event(rd, "state_reviewing")

    print(json.dumps({
        "run_id": run_id,
        "run_dir": str(rd),
        "backend": backend.name,
        "reviewer_pane": meta["reviewer_pane"],
        "reviewer_session": meta["reviewer_session"],
        "scope": args.scope,
        "model": panes.model_label(model_ref),
        "round": rnd,
        "max_rounds": max_rounds,
        "next": (
            "END YOUR TURN NOW. Do not wait or poll. The reviewer queues a "
            f"REVIEW_RECORDED message on this session when it records; then run: "
            f"python3 {SCRIPT} pickup --run-id {run_id}"
        ),
    }))
    auto_prune()


def cmd_record_verdict(args):
    run_id = args.run_id
    meta = load_meta(run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {run_id}")
    if not hmac.compare_digest(args.nonce, meta["nonce"]):
        raise RuntimeError("nonce mismatch")

    rd = run_dir_for(run_id)
    findings_path = rd / "findings.md"
    if args.findings and os.path.exists(args.findings):
        with open(args.findings) as f:
            content = f.read()
        if os.path.abspath(args.findings) != str(findings_path):
            atomic_write(findings_path, content)

    verdict_path = rd / "verdict.json"
    already_recorded = False
    with file_lock(str(rd / ".verdict.lock")):
        if verdict_path.exists():
            already_recorded = True
            with open(verdict_path) as f:
                verdict = json.load(f)
        else:
            verdict = {
                "run_id": run_id,
                "verdict": args.verdict,
                "reason": args.reason,
                "findings_path": str(findings_path) if findings_path.exists() else None,
                "recorded_at": now_iso(),
            }
            save_json(verdict_path, verdict)
            append_event(rd, "verdict_recorded", verdict=args.verdict)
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
        "round": meta.get("round", 1),
        "max_rounds": meta.get("max_rounds", MAX_ROUNDS),
        "verdict": verdict["verdict"],
        "reason": verdict.get("reason", ""),
        "findings": _read_findings(rd),
        "reviewer_session": meta.get("reviewer_session"),
        "closed": closed,
        "skipped": skipped,
    }


def _park(meta):
    return {
        "disposition": "park",
        "run_id": meta["run_id"],
        "reviewer_pane": meta.get("reviewer_pane"),
        "hint": "reviewer still working; it queues a message on this session when it records.",
    }


def cmd_wait(args):
    run_id = resolve_run_id(args.run_id)
    meta = load_meta(run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {run_id}")
    verdict = load_verdict(run_id)
    if verdict is None and args.timeout_ms > 0:
        deadline = time.monotonic() + args.timeout_ms / 1000
        while verdict is None and time.monotonic() < deadline:
            time.sleep(1.0)
            verdict = load_verdict(run_id)
    print(json.dumps(_done(meta, run_dir_for(run_id), verdict) if verdict else _park(meta)))


def cmd_pickup(args):
    run_id = resolve_run_id(args.run_id)
    meta = load_meta(run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {run_id}")
    verdict = load_verdict(run_id)
    if verdict is None:
        print(json.dumps(_park(meta)))
        return
    print(json.dumps(_done(meta, run_dir_for(run_id), verdict)))
    # Output is already returned, so a just-closed LGTM run can go now.
    auto_prune()


def cmd_finish(args):
    meta = load_meta(args.run_id)
    if meta is None:
        raise RuntimeError(f"unknown run: {args.run_id}")
    if load_verdict(args.run_id) is None and not args.force:
        raise RuntimeError(f"no verdict recorded for {args.run_id} (use --force to close anyway)")
    closed, skipped = close_reviewer(meta, run_dir_for(args.run_id))
    print(json.dumps({"closed": closed, "skipped": skipped}))


def prune_reason(run_dir, now):
    """Why a run dir can be deleted, or None to keep it.

    LGTM once picked up (pane closed); BLOCKED once its verdict is BLOCKED_TTL old;
    failed spawns once they are BLOCKED_TTL old. Pending runs and anything unreadable are kept.
    """
    try:
        meta = load_meta(run_dir.name)
        verdict = load_verdict(run_dir.name)
        if meta is None:
            return None
        if verdict is None:
            if meta.get("state") == "failed" and now - datetime.fromisoformat(meta["created_at"]) >= BLOCKED_TTL:
                return "failed-expired"
            return None
        if verdict["verdict"] == "LGTM" and meta.get("state") == "closed":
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
        reason = prune_reason(d, now)
        if reason is None:
            continue
        if not dry_run:
            shutil.rmtree(d)
        removed.append({"run_id": d.name, "reason": reason})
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
                "round": meta.get("round", 1),
                "max_rounds": meta.get("max_rounds", MAX_ROUNDS),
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
    # Continue a review loop: round = previous run's round + 1, capped at the loop's max rounds.
    sp.add_argument("--prev-run-id", default=None)
    # None = inherit (see resolve_settings). --model takes `opus` or `provider/model`.
    sp.add_argument("--model", default=None)
    sp.add_argument("--effort", default=None, choices=EFFORTS)
    sp.add_argument("--max-rounds", type=int, default=None)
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
