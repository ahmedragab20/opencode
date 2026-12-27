"""Shared plumbing for review-pane.py and worker-pane.py (opencode port).

The lead is an opencode session. Its shell commands run in the background server,
whose environment belongs to whichever pane started it, so the lead's real pane
comes from the pane-registry TUI plugin, keyed by $OPENCODE_SESSION_ID.
Spawned sessions are created and prompted through the opencode server API and
shown in a split herdr/Rex pane with `opencode --session <id>`. Wake-ups go back
to the lead as a queued prompt on its session, not as typed keystrokes.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

EFFORTS = ["low", "medium", "high", "xhigh", "max"]
CONFIG_PATH = Path(__file__).resolve().parents[1] / "opencode.json"


def state_root():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "opencode"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def atomic_write(path, text):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, str(path))


def save_json(path, obj):
    atomic_write(path, json.dumps(obj, indent=2))


def load_json(path):
    if not Path(path).exists():
        return None
    with open(path) as f:
        return json.load(f)


# --- opencode server API -------------------------------------------------------

def opencode_bin():
    # The official installer's binary first: another `opencode` earlier on PATH
    # (e.g. an old Homebrew v1) may not speak the v2 API, or may not run at all.
    pinned = Path.home() / ".opencode" / "bin" / "opencode"
    return str(pinned) if pinned.exists() else (shutil.which("opencode") or "opencode")


def api(method, path, body=None, timeout=30):
    args = [opencode_bin(), "api", method, path]
    if body is not None:
        args += ["-d", json.dumps(body)]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"opencode api {method} {path} timed out")
    if proc.returncode != 0:
        raise RuntimeError(f"opencode api {method} {path} failed (exit {proc.returncode}): "
                           f"{(proc.stdout + proc.stderr).strip()[:500]}")
    out = proc.stdout.strip()
    if not out:
        return None
    payload = json.loads(out)
    return payload.get("data", payload) if isinstance(payload, dict) else payload


def current_session():
    sid = os.environ.get("OPENCODE_SESSION_ID")
    if not sid:
        raise RuntimeError("OPENCODE_SESSION_ID is not set — run this from an opencode session's shell tool")
    return sid


def configured_model(config, agent=None, *, default_effort=None):
    """The global lead or a named agent in opencode.json."""
    ref = config["agents"][agent]["model"] if agent else config["model"]
    model, _, variant = ref.partition("#")
    return model, variant or default_effort


def parse_model(model, effort):
    """Use a full provider/model reference. An explicit effort wins over #variant."""
    ref, _, variant = model.partition("#")
    provider, _, model_id = ref.partition("/")
    if re.search(r"(?<![a-z])opus(?![a-z])", model_id or ref, re.IGNORECASE):
        raise RuntimeError("Opus is disabled. Use the configured role or a different provider/model.")
    if not provider or not model_id:
        raise RuntimeError("expected a full provider/model reference")
    variant = effort or variant or None
    if variant and variant not in EFFORTS:
        raise RuntimeError(f"invalid effort {variant!r} — expected one of {', '.join(EFFORTS)}")
    out = {"providerID": provider, "id": model_id}
    if variant:
        out["variant"] = variant
    return out


def model_label(ref):
    return f"{ref['providerID']}/{ref['id']}" + (f"#{ref['variant']}" if ref.get("variant") else "")


def create_session(cwd, title, agent, model_ref):
    data = api("POST", "/api/session", {
        "title": title,
        "agent": agent,
        "model": model_ref,
        "location": {"directory": cwd},
    })
    return data["id"]


def prompt_session(session_id, text):
    # Async: returns once queued. A busy session runs it after its current turn.
    return api("POST", f"/api/session/{session_id}/prompt", {"text": text, "delivery": "queue"})


def interrupt_session(session_id):
    try:
        api("POST", f"/api/session/{session_id}/interrupt")
        return True
    except RuntimeError:
        return False


# --- panes -------------------------------------------------------------------------

def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def pane_env(session_id):
    """REX_*/HERDR_* vars of the TUI pane currently showing this session."""
    entry = load_json(state_root() / "pane-registry" / f"{session_id}.json")
    if not entry or not pid_alive(entry.get("pid")):
        raise RuntimeError(
            f"no live herdr/Rex pane is showing session {session_id}. Needs the pane-registry plugin "
            "(cli.json → ./pane-registry) and an opencode TUI started inside herdr or Rex; "
            "restart the TUI after installing the plugin.")
    return entry["env"]


def cli(binary, env, *args):
    try:
        proc = subprocess.run([binary, *args], capture_output=True, text=True, env={**os.environ, **env})
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as e:
        return 127, "", str(e)


class Herdr:
    name = "herdr"

    def __init__(self, env):
        self.env = env
        self.coordinator_pane = env["HERDR_PANE_ID"]

    def run(self, *args):
        return cli("herdr", self.env, *args)

    def open_pane(self, label, cwd, direction, ratio, argv):
        rc, out, err = self.run("pane", "split", self.coordinator_pane, "--direction", direction,
                                "--ratio", str(ratio), "--no-focus", "--cwd", cwd)
        pane_id = None
        if rc == 0:
            try:
                pane_id = (json.loads(out).get("result", {}).get("pane") or {}).get("pane_id")
            except (json.JSONDecodeError, AttributeError):
                pane_id = None
        if not pane_id:
            raise RuntimeError(f"pane split failed: {err}")
        self.run("pane", "rename", pane_id, label)
        # Not `agent start --kind opencode`: that resolves `opencode` on PATH, which may
        # be the wrong binary. The herdr TUI plugin still reports the agent's state.
        rc, out, err = self.run("pane", "run", pane_id, shlex.join(argv))
        if rc != 0:
            self.run("pane", "close", pane_id)
            raise RuntimeError(f"pane run failed: {err}")
        return pane_id

    def close_pane(self, pane):
        return self.run("pane", "close", pane)


class Rex:
    name = "rex"

    def __init__(self, env):
        self.env = env
        self.coordinator_pane = env["REX_BLOCK"]
        # Rex sets only REX_BLOCK. A pane's ID also names the session that holds it.
        self.session = env["REX_BLOCK"]

    def run(self, *args):
        return cli("rex", self.env, *args)

    def open_pane(self, label, cwd, direction, ratio, argv):
        rc, out, err = self.run("split", "-s", self.session, "-b", self.coordinator_pane,
                                f"--split={'below' if direction == 'down' else 'right'}",
                                "--ratio", str(round(ratio * 100)), "--focus=false", "-c", cwd,
                                "--label", label, "--json", "--", *argv)
        try:
            return json.loads(out)["block_ids"][0]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            raise RuntimeError(f"pane split failed: {err or out}")

    def close_pane(self, pane):
        # By the pane's own session: the lead's pane may be gone, or in another one.
        return self.run("block", "close", "-s", pane, pane)


def backend_for_env(env):
    # Herdr first: with both set, it was started from a Rex terminal and is the inner one.
    if env.get("HERDR_ENV") == "1" and env.get("HERDR_PANE_ID"):
        return Herdr(env)
    if env.get("REX_BLOCK"):
        return Rex(env)
    raise RuntimeError("the lead's TUI is not inside herdr or Rex")


def open_session_pane(backend, label, cwd, direction, ratio, session_id):
    return backend.open_pane(label, cwd, direction, ratio, [opencode_bin(), "--session", session_id])


def close_session_pane(meta, pane):
    """Close a spawned pane, never the lead's own. Returns (closed_pane | None, error | None)."""
    if not pane or pane == meta.get("coordinator_pane"):
        return None, "protected or missing pane"
    rc, out, err = backend_for_env(meta["pane_env"]).close_pane(pane)
    return (pane, None) if rc == 0 else (None, (err or out).strip())
