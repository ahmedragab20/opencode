#!/usr/bin/env python3
"""worker-pane (opencode): Claude Code's worker-pane with opencode sessions as the workers.

Briefs, acceptance checks, diffs and retries are shared through the dotfiles scripts, so both leads
work the same way. This file sets the models and the backend that talks to the opencode server.

Invoke as: python3 /Users/ahmedragab/.config/opencode/scripts/worker-pane.py <subcommand>
Tests: python3 /Users/ahmedragab/.config/opencode/scripts/test_worker_pane.py
"""

import importlib.util
import json
import os
import time
from pathlib import Path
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


def require_model(ref, cwd):
    """Validate against the worker's location before opening its pane."""
    models = model_catalog(cwd)
    if not models:
        return
    efforts = models.get((ref["providerID"], ref["id"]))
    if efforts is None:
        raise RuntimeError(f"unknown model {ref['providerID']}/{ref['id']} — see `opencode models`")
    if not efforts:
        del ref["variant"]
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
    return f"{ref['providerID']}/{ref['id']}", effort if effort in panes.EFFORTS else "high"


class OpenCode:
    """The backend interface of Claude's panes.py. The worker is an opencode session; its pane only shows it."""
    name = "opencode"

    def __init__(self):
        self.worker = None

    def terminal(self):
        return panes.backend_for_env(panes.pane_env(panes.current_session()))

    def current_session(self):
        return panes.current_session()

    def current_pane(self):
        return self.terminal().coordinator_pane

    def open_pane(self, label, marker, anchor, cwd, direction, ratio, claude_args, prompt):
        try:
            if not self.worker:
                model, effort = (claude_args[claude_args.index(flag) + 1] for flag in ("--model", "--effort"))
                ref = panes.parse_model(model, effort)
                require_model(ref, cwd)
                self.worker = panes.create_session(cwd, label, AGENT, ref)
            terminal = self.terminal()
            terminal.coordinator_pane = anchor
            return panes.open_session_pane(terminal, label, cwd, direction, ratio, self.worker)
        except RuntimeError as e:
            # orchestrate.py finds the run to clear away by the ID in the error.
            raise RuntimeError(f"{e} (clear it with: pickup --run-id {marker.partition('=')[2]} --force)") from e

    def start_agent(self, meta, pane, claude_args, prompt, role, echo, recover):
        rd = core.run_dir_for(meta["run_id"])
        meta.update(worker_session=self.worker, pane_env=self.terminal().env)
        # On disk before the prompt: a quick worker reports while this still runs.
        core.save_json(rd / "meta.json", meta)
        try:
            panes.prompt_session(self.worker, core.read_text(rd / "worker-system.expanded.md"))
        except RuntimeError as e:
            panes.close_session_pane(meta, pane)
            raise RuntimeError(f"{e} (clear it with: {recover})") from e
        # The prompt is only queued. Until its turn starts, the worker would look idle.
        for _ in range(50):
            if self.agent_status(meta, pane) == "working" or (rd / "report.json").exists():
                return True
            time.sleep(0.2)
        return False

    def shows_opencode(self, env, pane):
        """Whether the pane is open and still runs opencode."""
        terminal = panes.backend_for_env(env)
        if terminal.name == "herdr":
            return terminal.run("pane", "process-info", "--pane", pane)[0] == 0
        rc, out, _ = terminal.run("block", "call", "-s", pane, "-b", pane, "process")
        try:
            program = (json.loads(out).get("foreground") or {}).get("argv0") or ""
        except (ValueError, AttributeError):
            program = ""
        return rc == 0 and os.path.basename(program) in ("opencode", "")

    def agent_status(self, meta, pane):
        """working, idle (its turn is over) or None (gone). orchestrate.py asks about a lead with an empty meta."""
        session = meta.get("worker_session")
        # The server runs a session to the end of its turn, even after its pane was closed.
        if session and session in (panes.api("GET", "/api/session/active") or {}):
            return "working"
        return "idle" if self.shows_opencode(meta.get("pane_env") or self.terminal().env, pane) else None

    def shown(self, session):
        """Whether an open pane shows this session right now."""
        try:
            env = panes.pane_env(session)
            return self.shows_opencode(env, panes.backend_for_env(env).coordinator_pane)
        except RuntimeError:
            return False

    def lead_is_open(self, meta):
        """Its pane still runs opencode, on whatever session, or the lead was reopened in another pane."""
        return (self.shows_opencode(meta["pane_env"], meta["coordinator_pane"])
                or self.shown(meta["coordinator_session"]))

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


def adopt(run_id):
    """Make a running worker report to this session instead of the one that started it."""
    meta, lead = core.load_meta(run_id), OpenCode()
    if meta and meta.get("state") in core.ACTIVE_STATES:
        meta.update(coordinator_session=lead.current_session(), coordinator_pane=lead.current_pane(),
                    pane_env=lead.terminal().env)
        core.save_json(core.run_dir_for(run_id) / "meta.json", meta)


def close_run_pane(meta, pane, marker):
    """Returns (closed pane or None, error or None, stopped), as Claude's does."""
    session, stopped = meta.get("worker_session"), []
    if session:
        # Closing the pane doesn't end the session: one that never reported is still running.
        if not (core.run_dir_for(meta["run_id"]) / "report.json").exists():
            panes.interrupt_session(session)
        # Its commands run under the server, not in the pane, and carry the session's ID.
        stopped = stop_pane_processes(None, f"OPENCODE_SESSION_ID={session}")
    if not pane or not meta.get("pane_env"):
        return None, None, stopped
    return (*panes.close_session_pane(meta, pane), stopped)


def model_roles(path):
    config = json.loads(path.read_text())
    return (panes.configured_model(config, AGENT, default_effort="high"),
            panes.configured_model(config, default_effort="high"))


def spawn(args):
    if args.model == "lead":
        args.model, selected_effort = lead_role()
        args.effort = args.effort or selected_effort
    return original_spawn(args)


core.SCRIPT = SCRIPT
core.TEMPLATE_PATH = os.path.join(os.path.dirname(SCRIPT), "worker-prompt.md")
worker, default_lead = model_roles(panes.CONFIG_PATH)
core.DEFAULT_MODEL, core.DEFAULT_EFFORT = worker
core.RETRY_MODEL, core.RETRY_EFFORT = default_lead
core.retry_role = lead_role
original_spawn, core.cmd_spawn = core.cmd_spawn, spawn
core.BACKENDS = {OpenCode.name: OpenCode}
core.detect_backend = OpenCode
core.backend_for = lambda meta: OpenCode()
core.close_run_pane = close_run_pane
core.root_dir = lambda: Path(os.environ.get("WORKER_PANE_HOME") or panes.state_root() / "worker-pane")


def __getattr__(name):
    # orchestrate.py loads this file as a module and reads the shared functions from it.
    return getattr(core, name)


if __name__ == "__main__":
    core.main()
