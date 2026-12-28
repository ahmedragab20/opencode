#!/usr/bin/env python3
"""worker-pane (opencode): Claude Code's worker-pane with opencode sessions as the workers.

Briefs, acceptance checks, diffs and retries are shared through the dotfiles scripts, so both leads
work the same way. This file sets the models and the backend that talks to the opencode server.

Invoke as: python3 /Users/ahmedragab/.config/opencode/scripts/worker-pane.py <subcommand>
Tests: python3 /Users/ahmedragab/.config/opencode/scripts/test_worker_pane.py
"""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shutil
import subprocess
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

SCRIPT = os.path.abspath(__file__)
AGENT = "worker"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Loading it also puts Claude's own `panes` in sys.modules, so this folder's gets another name.
core = load("claude_worker_pane", Path.home() / "dotfiles/ai/claude/scripts/worker-pane.py")
from panes import stop_pane_processes  # noqa: E402
panes = load("opencode_panes", Path(SCRIPT).with_name("panes.py"))


def model_catalog(cwd):
    path = f"/api/model?location%5Bdirectory%5D={quote(cwd, safe='')}"
    for _ in range(10):
        models = {(m["providerID"], m["id"]): [v["id"] for v in m.get("variants") or []]
                  for m in panes.api("GET", path) or []}
        if models:
            return models
        time.sleep(0.5)  # The list is empty while the server opens a folder for the first time.
    return {}


def require_model(ref, cwd, *, explicit=True, lead_tier=False):
    """Validate against the worker's location before opening its pane."""
    models = model_catalog(cwd)
    if not models:
        raise RuntimeError("model catalog unavailable; cannot validate the worker model")
    efforts = models.get((ref["providerID"], ref["id"]))
    if efforts is None:
        raise RuntimeError(f"unknown model {ref['providerID']}/{ref['id']} — see `opencode models`")
    if not efforts and not explicit:
        ref.pop("variant", None)
    elif not efforts:
        raise RuntimeError(f"{ref['id']} has no effort variants")
    elif lead_tier and not explicit:
        levels = panes.ORDERED_EFFORTS[:panes.ORDERED_EFFORTS.index(ref["variant"]) + 1]
        selected = next((v for v in reversed(levels) if v in efforts), None)
        if not selected:
            raise RuntimeError(f"no supported effort at or below {ref['variant']}")
        ref["variant"] = selected
    elif ref["variant"] not in efforts:
        raise RuntimeError(f"{ref['id']} has no effort {ref['variant']!r}, only {', '.join(efforts)}")


def session_info(session):
    if session:
        try:
            data = panes.api("GET", f"/api/session/{quote(session, safe='')}", timeout=5)
            if isinstance(data, dict):
                return data
        except (RuntimeError, ValueError, OSError):
            pass
    return {}


def lead_role():
    """Read the model selected with /models in this session, including after a takeover."""
    ref = session_info(os.environ.get("OPENCODE_SESSION_ID")).get("model")
    if not isinstance(ref, dict) or not all(isinstance(ref.get(k), str) and ref[k] for k in ("providerID", "id")):
        return default_lead
    effort = ref.get("variant")
    return f"{ref['providerID']}/{ref['id']}", effort or "high"


terminal_id = panes.terminal_id


class OpenCode:
    """The backend interface of Claude's panes.py. The worker is an opencode session; its pane only shows it."""
    name = "opencode"

    def __init__(self):
        self.worker = None
        self.env = None

    def terminal(self):
        # One registry snapshot per launch, from anchor selection through pickup metadata.
        if self.env is None:
            self.env = panes.pane_env(self.current_session())
        return panes.backend_for_env(self.env)

    def current_session(self):
        return panes.current_session()

    def current_pane(self):
        return self.terminal().coordinator_pane

    def open_pane(self, label, marker, anchor, cwd, direction, ratio, claude_args, prompt):
        try:
            if anchor != self.current_pane() and not self.shows_opencode(self.env, anchor):
                # The shared launcher can safely retry the lead before a split.
                raise RuntimeError("worker anchor is no longer open")
            if not self.worker:
                model, effort = (claude_args[claude_args.index(flag) + 1] for flag in ("--model", "--effort"))
                ref = panes.parse_model(model, None if effort == "default" else effort)
                self.worker = panes.create_session(cwd, label, AGENT, ref)
            terminal = self.terminal()
            terminal.coordinator_pane = anchor
            terminal.split_output = (self.split_path, self.launch_fd)
            return panes.open_session_pane(terminal, label, cwd, direction, ratio, self.worker)
        except panes.UnclosedSplit as e:
            # Shared launch retries RuntimeError on a second anchor. Preserve
            # the original receipt instead until forced pickup can close it.
            if not e.pane_id:
                core.atomic_write(self.split_path.parent / "unresolved-split", str(e))
                raise OSError(f"{e}; retained split response at {self.split_path}; only after verifying manual "
                              f"closure, run pickup --run-id {self.split_path.parent.name} --force --confirm-pane-closed") from e
            raise OSError(f"{e}; retry pickup --run-id {marker.partition('=')[2]} --force") from e
        except RuntimeError as e:
            # orchestrate.py finds the run to clear away by the ID in the error.
            raise RuntimeError(f"{e} (clear it with: pickup --run-id {marker.partition('=')[2]} --force)") from e

    def start_agent(self, meta, pane, claude_args, prompt, role, echo, recover):
        rd = core.run_dir_for(meta["run_id"])
        meta.update(worker_session=self.worker)
        # On disk before the prompt: a quick worker reports while this still runs.
        core.save_json(rd / "meta.json", meta)
        core.atomic_write(rd / "delivery-unknown", "Prompt delivery unconfirmed\n")
        try:
            panes.prompt_session(self.worker, core.read_text(rd / "worker-system.expanded.md"),
                                 pass_fds=(self.launch_fd,))
        except (RuntimeError, OSError, ValueError):
            # The server may already be executing the prompt. Keep an active
            # handle for adoption and pickup instead of a prunable failed run.
            return False
        # The prompt is only queued. Until its turn starts, the worker would look idle.
        for _ in range(50):
            try:
                active = self.agent_status(meta, pane)
            except (RuntimeError, OSError, ValueError):
                # The server accepted the prompt. Keep this attempt and its worktree.
                return True
            if active == "working" or (rd / "report.json").exists():
                return True
            time.sleep(0.2)
        return False

    def shows_opencode(self, env, pane):
        """Whether the pane is open and still runs opencode."""
        terminal = panes.backend_for_env(env)
        args = (("pane", "process-info", "--pane", pane) if terminal.name == "herdr"
                else ("block", "call", "-s", pane, "-b", pane, "process"))
        rc, out, err = terminal.run(*args)
        if rc:
            if panes.pane_absent(terminal, pane, err or out):
                return False
            raise RuntimeError(f"cannot verify terminal pane {pane}; check the connection")
        if terminal.name == "herdr":
            return True
        try:
            program = (json.loads(out).get("foreground") or {}).get("argv0") or ""
        except (ValueError, AttributeError):
            raise RuntimeError(f"invalid terminal response for {pane}")
        return os.path.basename(program) in ("opencode", "")

    def agent_status(self, meta, pane):
        """working, idle (its turn is over) or None (gone). orchestrate.py asks about a lead with an empty meta."""
        session = meta.get("worker_session")
        # The server runs a session to the end of its turn, even after its pane was closed.
        if session:
            active = panes.api("GET", "/api/session/active")
            if not isinstance(active, dict):
                raise RuntimeError("worker activity is unknown")
            if session in active:
                return "working"
        return "idle" if self.shows_opencode(meta.get("pane_env") or self.terminal().env, pane) else None

    def shown(self, session):
        """Whether an open pane shows this session right now."""
        try:
            env = panes.pane_env(session)
        except RuntimeError:
            return False
        return self.shows_opencode(env, panes.backend_for_env(env).coordinator_pane)

    def owner_live(self, session):
        # Navigating away removes the TUI entry while a lead can still be executing.
        if self.shown(session):
            return True
        active = panes.api("GET", "/api/session/active")
        if not isinstance(active, dict):
            raise RuntimeError("cannot verify the previous lead's activity")
        return session in active

    def lead_is_open(self, meta):
        """Its pane still runs opencode, on whatever session, or the lead was reopened in another pane."""
        try:
            if self.shows_opencode(meta.get("coordinator_env", meta["pane_env"]), meta["coordinator_pane"]):
                return True
        except (RuntimeError, OSError, ValueError):
            # An unreachable old server says nothing about the current TUI.
            pass
        return self.shown(meta["coordinator_session"])

    def notify(self, meta, text):
        try:
            # A prompt would restart a lead the user closed, out of sight and maybe beside its replacement.
            if not self.lead_is_open(meta):
                return 1, "", "the lead's pane is gone"
            # Queue waits for the lead's turn to end, even when it's working on this run.
            panes.prompt_session(meta["coordinator_session"], text, delivery="steer")
        except RuntimeError as e:
            return 1, "", str(e)
        return 0, "", ""

    def usage(self, meta):
        """Keep only the session's counters. Missing billing data cannot block pickup."""
        data = session_info(meta.get("worker_session"))
        result = {}
        if isinstance(data.get("cost"), (int, float)):
            result["cost_usd"] = data["cost"]
        tokens = data.get("tokens")
        if isinstance(tokens, dict):
            values = {key: tokens.get(key) for key in ("input", "output", "reasoning")}
            if isinstance(tokens.get("cache"), dict):
                values.update({f"cache_{key}": tokens["cache"].get(key) for key in ("read", "write")})
            result["tokens"] = {k: v for k, v in values.items() if isinstance(v, (int, float))}
        return result


def require_coordinator(backend, max_active):
    session = backend.current_session()
    active = [m for m in core.all_metas() if m["state"] in core.ACTIVE_STATES]
    if any(m.get("worker_session") == session for m in active):
        raise RuntimeError("this session is a worker — workers do not spawn workers")
    owned = [m for m in active if m.get("coordinator_session") == session]
    if max_active is not None and len(owned) >= max_active:
        raise RuntimeError(f"{len(owned)} workers already active, cap is {max_active} — pick one up first")
    # Count all owned sessions against the cap, but split only on this server.
    server = terminal_id(backend.terminal().env)
    return [m for m in owned if m.get("pane_env") and terminal_id(m["pane_env"]) == server]


@contextlib.contextmanager
def report_lock(rd):
    # Reporting must remain possible while launch holds the worker lock.
    with (rd / ".report.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def report(args):
    core.need_meta(args.run_id)
    with report_lock(core.run_dir_for(args.run_id)):
        if core.need_meta(args.run_id)["state"] == "closed":
            raise RuntimeError("worker already closed")
        original_report(args)


def adopt(*run_ids):
    """Acquire every worker before changing the destination of any reports."""
    lead = OpenCode()
    with contextlib.ExitStack() as locks:
        for run_id in sorted(run_ids):
            locks.enter_context(worker_lock(core.run_dir_for(run_id)))
        for run_id in sorted(run_ids):
            locks.enter_context(report_lock(core.run_dir_for(run_id)))
        for run_id in run_ids:
            meta = core.need_meta(run_id)
            if (core.run_dir_for(run_id) / "pickup-complete").exists():
                continue
            meta.setdefault("original_coordinator", meta["coordinator_pane"])
            meta.update(coordinator_session=lead.current_session(), coordinator_pane=lead.current_pane(),
                        coordinator_env=lead.terminal().env)
            core.save_json(core.run_dir_for(run_id) / "meta.json", meta)


def command_result(command, args):
    """Read a shared CLI command's single JSON result before displaying it."""
    with contextlib.redirect_stdout(io.StringIO()) as output:
        command(args)
    return json.loads(output.getvalue())


def annotate_delivery(row):
    rd = core.run_dir_for(row["run_id"])
    if (rd / "report.json").exists() or not (rd / "delivery-unknown").exists():
        return
    meta = core.load_meta(row["run_id"])
    if meta and meta["state"] != "closed":
        row["state"] = "delivery-unknown"
        row["hint"] = (f"Delivery uncertain. Inspect the worker pane and check {core.pickup_command(meta)} "
                       "before retrying. Do not resend the prompt.")


def list_runs(args):
    result = command_result(original_list, args)
    for row in result["runs"]:
        meta = core.load_meta(row["run_id"]) or {}
        row["mine"] = bool(meta and meta.get("coordinator_session") == os.getenv("OPENCODE_SESSION_ID"))
        annotate_delivery(row)
    print(json.dumps(result))


class WorkerBusy(RuntimeError):
    pass


@contextlib.contextmanager
def worker_lock(rd):
    # Closing our descriptor releases the lock only when the POST child has
    # also exited. Explicit LOCK_UN would release it for both processes.
    with (rd / ".worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WorkerBusy("worker launch or pickup in progress; retry pickup when it finishes")
        yield lock.fileno()


def pickup(args):
    core.need_meta(args.run_id)
    with worker_lock(core.run_dir_for(args.run_id)) as fd:
        # Only the shared check runner uses this module's Popen. Leave the
        # terminal and server clients' subprocess module untouched.
        previous = core.subprocess
        core.subprocess = SimpleNamespace(**vars(subprocess))
        core.subprocess.Popen = partial(subprocess.Popen, pass_fds=(fd,))
        try:
            pickup_locked(args)
        finally:
            core.subprocess = previous


def pickup_locked(args):
    # Replay an interrupted pickup from durable metadata. A closed pane ID
    # may already belong to another session, so never stop it a second time.
    meta = core.need_meta(args.run_id)
    owner = meta["coordinator_session"]
    complete = core.run_dir_for(args.run_id) / "pickup-complete"
    if owner != panes.current_session() and not complete.exists():
        if OpenCode().owner_live(owner):
            raise RuntimeError("another OpenCode session owns this worker; pick it up there")
    if args.confirm_pane_closed and (not args.force or meta["state"] != "spawning"
                                     or meta.get("worker_pane") or meta.get("worker_session")):
        raise RuntimeError("manual confirmation requires --force and an unresolved split without a pane ID")
    if meta["state"] == "closed":
        args.force = True
    def close(meta, rd):
        if meta["state"] == "closed":
            return None, []
        return close_worker(meta, rd, force=args.force, confirmed=args.confirm_pane_closed)
    previous = core.close_worker
    core.close_worker = close
    try:
        result = command_result(original_pickup, args)
        # Forced shutdown can race a final report after the shared pickup's
        # first read. Closure excludes further reports, so replay once now.
        if result["disposition"] == "forced" and (complete.parent / "report.json").exists():
            shutdown = result
            result = command_result(original_pickup, args)
            result["closed_pane"] = shutdown["closed_pane"]
            result["stopped"] = shutdown["stopped"]
        if result["disposition"] == "pending":
            annotate_delivery(result)
        else:
            core.atomic_write(complete, "Pickup complete\n")
        print(json.dumps(result))
    finally:
        core.close_worker = previous


def close_worker(meta, rd, *, force=False, confirmed=False):
    """Publish closed only after the server confirms the worker stopped."""
    pane = meta.get("worker_pane")
    split = rd / "split.json"
    if not pane and meta["state"] == "spawning" and ((rd / "unresolved-split").exists()
                                                     or split.exists()):
        try:
            output = split.read_text(errors="replace") if split.exists() else ""
            pane = panes.split_id(panes.backend_for_env(meta["pane_env"]), output, meta.get("split_from"))
        except panes.UnclosedSplit as error:
            if not confirmed:
                raise RuntimeError(f"{error}; only after verifying manual closure, run pickup "
                                   f"--run-id {meta['run_id']} --force --confirm-pane-closed") from error
            meta["manual_pane_cleanup"] = True
        else:
            meta["worker_pane"] = pane
            core.save_json(rd / "meta.json", meta)
    if pane and not meta.get("pane_env"):
        raise RuntimeError("cannot verify worker pane server; keeping the run for recovery")
    session, stopped = meta.get("worker_session"), []
    if session:
        if force:
            if not panes.interrupt_session(session):
                raise RuntimeError(f"could not interrupt {session}; keep the worker and worktree")
        else:
            # report.json is durable before the reporting turn returns.
            panes.api("POST", f"/api/experimental/session/{session}/wait", timeout=15)
        active = panes.api("GET", "/api/session/active")
        if not isinstance(active, dict) or session in active:
            raise RuntimeError(f"cannot confirm {session} stopped; retry pickup before cleanup")
        # Its commands run under the server, not in the pane, and carry the session's ID.
        stopped = stop_pane_processes(None, f"OPENCODE_SESSION_ID={session}")
    closed = None
    if pane and meta.get("pane_env"):
        env = meta["pane_env"]
        current = meta.get("coordinator_env", env)
        original = meta.get("original_coordinator", meta["coordinator_pane"])
        protected = pane == original or (pane == meta["coordinator_pane"] and terminal_id(env) == terminal_id(current))
        # The lead may have moved into the worker's TUI since the last report.
        if not protected and not panes.live_coordinator(env, pane):
            closed, error = panes.close_session_pane(dict(meta, coordinator_pane=original), pane)
            if error is not None:
                raise RuntimeError(f"could not close {pane}; retry pickup: {error}")
    with report_lock(rd):
        meta.update(state="closed", closed_at=core.now_iso())
        core.save_json(rd / "meta.json", meta)
    return closed, stopped


def model_roles(path):
    config = json.loads(path.read_text())
    return (panes.configured_model(config, AGENT, default_effort="high"),
            panes.configured_model(config, default_effort="high"))


def launch_worker(args):
    # The shared launcher allocates the run ID. Lock before it publishes
    # the first handle and keep the lock through its final metadata write.
    backend = OpenCode()
    save, detect = core.save_json, core.detect_backend
    with contextlib.ExitStack() as stack:
        def publish(path, meta):
            if meta.get("state") == "spawning":
                backend.launch_fd = stack.enter_context(worker_lock(path.parent))
                backend.split_path = path.parent / "split.json"
                meta["pane_env"] = backend.env
                # Snapshots can take time. Recheck the cap and publish the
                # reservation together, before creating a server session.
                root = core.root_dir()
                with root.with_name(f".{root.name}.admission.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if not args.orchestrated:
                        try:
                            require_coordinator(backend, core.resolve_max_active(args.max_active))
                        except RuntimeError:
                            # This launch alone created the unpublished snapshot.
                            shutil.rmtree(path.parent)
                            raise
                    save(path, meta)
                return
            elif meta.get("state") == "working":
                with report_lock(path.parent):
                    if not (path.parent / "report.json").exists():
                        save(path, meta)
                return
            save(path, meta)
        core.save_json, core.detect_backend = publish, lambda: backend
        try:
            return command_result(original_spawn, args)
        finally:
            core.save_json, core.detect_backend = save, detect


def spawn(args):
    if not args.retry_of:
        return spawn_locked(args)
    core.need_meta(args.retry_of)
    rd = core.run_dir_for(args.retry_of)
    with worker_lock(rd):
        if not (rd / "pickup-complete").exists():
            raise RuntimeError("previous pickup incomplete; finish pickup before retrying")
        return spawn_locked(args)


def spawn_locked(args):
    # Resolve before the shared launcher records metadata or consults Claude's environment.
    explicit = not args.automatic_effort and (args.effort is not None or "#" in (args.model or ""))
    model, effort = lead_role() if args.retry_of or args.model == "lead" else worker
    if args.model and args.model != "lead":
        model = args.model
    previous = core.previous_attempt(args.retry_of) if args.retry_of else {}
    cwd = os.path.abspath(args.cwd or previous.get("cwd") or os.getcwd())
    if args.effort == "default":
        ref = panes.parse_model(model.partition("#")[0], None)
        if model_catalog(cwd).get((ref["providerID"], ref["id"])) != []:
            raise RuntimeError("default effort requires a model without variants")
    else:
        ref = panes.parse_model(model, args.effort or (None if "#" in model else effort))
        require_model(ref, cwd, explicit=explicit, lead_tier=args.lead_tier)
    args.model = model.partition("#")[0]
    args.effort = ref.get("variant", "default")
    result = launch_worker(args)
    if result["prompt_sent"]:
        (core.run_dir_for(result["run_id"]) / "delivery-unknown").unlink(missing_ok=True)
    else:
        annotate_delivery(result)
        if "hint" in result:
            result["next"] = result.pop("hint")
    print(json.dumps(result))


def prune_runs():
    # The orchestrator owns retention until finish/abort, including long reviews.
    all_metas = core.all_metas

    def unlocked_runs():
        for meta in all_metas():
            if meta.get("pickup_hint") or meta.get("state") not in ("closed", "failed"):
                continue
            try:
                # Keep the lock through the shared pruner's TTL check and removal.
                with worker_lock(core.run_dir_for(meta["run_id"])):
                    current = core.load_meta(meta["run_id"])
                    if current and not current.get("pickup_hint"):
                        yield current
            except (WorkerBusy, OSError):
                continue

    core.all_metas = unlocked_runs
    try:
        original_prune()
    finally:
        core.all_metas = all_metas


def build_parser():
    parser = original_parser()
    commands = next(action for action in parser._actions if action.dest == "command").choices
    commands["pickup"].add_argument("--confirm-pane-closed", action="store_true",
                                    help="acknowledge verified manual cleanup of an unidentified split")
    spawn_parser = commands["spawn"]
    spawn_parser.add_argument("--automatic-effort", action="store_true", help="use the model default if variantless")
    spawn_parser.add_argument("--lead-tier", action="store_true", help="choose the highest effort within the tier")
    return parser


core.SCRIPT = SCRIPT
core.TEMPLATE_PATH = os.path.join(os.path.dirname(SCRIPT), "worker-prompt.md")
worker, default_lead = model_roles(panes.CONFIG_PATH)
core.DEFAULT_MODEL, core.DEFAULT_EFFORT = worker
core.EFFORTS = panes.EFFORTS + ["default"]
core.RETRY_MODEL, core.RETRY_EFFORT = default_lead
core.retry_role = lead_role
original_spawn, core.cmd_spawn = core.cmd_spawn, spawn
original_report, core.cmd_report = core.cmd_report, report
original_parser, core.build_parser = core.build_parser, build_parser
original_pickup, core.cmd_pickup = core.cmd_pickup, pickup
original_list, core.cmd_list = core.cmd_list, list_runs
original_prune, core.prune_runs = core.prune_runs, prune_runs
core.BACKENDS = {OpenCode.name: OpenCode}
core.detect_backend = OpenCode
core.require_coordinator = require_coordinator
core.backend_for = lambda meta: OpenCode()
core.close_worker = close_worker
core.root_dir = lambda: Path(os.environ.get("WORKER_PANE_HOME") or panes.state_root() / "worker-pane")


def __getattr__(name):
    # orchestrate.py loads this file as a module and reads the shared functions from it.
    return getattr(core, name)


if __name__ == "__main__":
    core.main()
