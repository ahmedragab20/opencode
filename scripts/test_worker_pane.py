"""The opencode layer over Claude's worker-pane.py, with the server and the terminal faked."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from threading import Timer
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    read = Path.read_text
    def fixture(path, *args, **kwargs):
        if path == HERE.parent / "opencode.json":
            return json.dumps({"model": "openai/gpt-6.3-astra",
                               "agents": {"worker": {"model": "google-ai-plan/gemini-4-neon#high"}}})
        return read(path, *args, **kwargs)
    with mock.patch.object(Path, "read_text", fixture):
        spec.loader.exec_module(module)
    return module


wp = load("worker-pane")
MODELS = [{"providerID": "google-ai-plan", "id": "gemini-4-neon", "variants": [{"id": "medium"}, {"id": "high"}]},
          {"providerID": "openai", "id": "gpt-6.3-astra", "variants": [{"id": "high"}, {"id": "xhigh"}, {"id": "max"}]},
          {"providerID": "other", "id": "selected", "variants": [{"id": "medium"}, {"id": "high"}]},
          {"providerID": "opencode", "id": "plain", "variants": []}]


class WorkerPane(unittest.TestCase):
    def test_switch_roles(self):
        config = self.repo / "opencode.json"
        config.write_text(json.dumps({"model": "other/lead#xhigh",
                                      "agents": {"worker": {"model": "other/worker#medium"}}}))
        self.assertEqual(wp.model_roles(config), (("other/worker", "medium"), ("other/lead", "xhigh")))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.repo.mkdir()
        (self.repo / "app.txt").write_text("one\n")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True)
        self.sessions, self.prompts, self.interrupted, self.terminal, self.closed = [], [], [], [], set()
        self.lead = None
        env = {"WORKER_PANE_HOME": str(Path(tmp.name) / "runs"), "OPENCODE_SESSION_ID": "ses_lead"}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(wp.panes, "api", self.api),
                      mock.patch.object(wp.panes, "cli", self.cli),
                      mock.patch.object(wp.panes, "pane_env", lambda session: {"REX_BLOCK": f"block:{session}"})):
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("WORKER_PANE_MODEL", "WORKER_PANE_EFFORT", "WORKER_PANE_MAX_ACTIVE"):
            os.environ.pop(name, None)

    def api(self, method, path, body=None, timeout=None):
        if path.startswith("/api/model"):
            return MODELS
        if path == "/api/session":
            self.sessions.append(body)
            return {"id": f"ses_worker{len(self.sessions)}"}
        if path == "/api/session/active":
            return {f"ses_worker{len(self.sessions)}": {}}
        if path == "/api/session/ses_lead" and method == "GET":
            return {"model": self.lead}
        if path.startswith("/api/session/") and method == "GET":
            return {"tokens": {"input": 37, "output": 9, "reasoning": 4, "cache": {"read": 2, "write": 1}},
                    "cost": 0.004, "title": "unrelated session detail"}
        session, action = path.split("/")[-2:]
        if action == "prompt":
            self.prompts.append((session, body))
        elif action == "interrupt":
            self.interrupted.append(session)

    def cli(self, binary, env, *args):
        self.terminal.append(args)
        if args[:2] == ("block", "call") and args[5] in self.closed:
            return 3, "", "no open block"
        return 0, json.dumps({"block_ids": [f"block:ses_worker{len(self.sessions)}"]}), ""

    def run_cmd(self, *args):
        out = io.StringIO()
        with mock.patch("sys.argv", ["worker-pane", *args]), contextlib.redirect_stdout(out):
            with contextlib.suppress(SystemExit):
                wp.core.main()
        return json.loads(out.getvalue())

    def spawn(self, *args):
        return self.run_cmd("spawn", f"--cwd={self.repo}", *args)

    def report(self, run_id, status="DONE"):
        nonce = wp.load_meta(run_id)["nonce"]
        return self.run_cmd("report", f"--run-id={run_id}", f"--nonce={nonce}", f"--status={status}", "--summary=s")

    def test_orchestrated_reports_reach_a_busy_lead(self):
        hint = f"python3 orchestrate.py review --run-id {{run_id}} --cwd {self.repo}"
        runs = [self.spawn("--brief=x", "--orchestrated", f"--pickup-hint={hint}")["run_id"] for _ in range(3)]
        self.assertEqual([body["delivery"] for _, body in self.prompts], ["queue"] * 3)
        self.prompts.clear()

        expected = []
        for run, status in zip(runs, ("DONE", "BLOCKED", "DONE")):
            self.assertTrue(self.report(run, status)["notified"])
            expected.append(("ses_lead", f"WORKER_DONE {run} {status}. Run: {hint.format(run_id=run)}"))
        # Only steer reaches the lead during its current turn.
        self.assertEqual([body["delivery"] for _, body in self.prompts], ["steer"] * 3)
        self.assertEqual([(session, body["text"]) for session, body in self.prompts], expected)

    def test_failed_check_is_retried_on_the_hard_model(self):
        run = self.spawn("--brief=Say two", "--check=grep -q two app.txt")
        self.assertEqual(self.sessions[0]["model"],
                         {"providerID": "google-ai-plan", "id": "gemini-4-neon", "variant": "high"})
        session, prompt = self.prompts.pop()
        self.assertEqual(session, "ses_worker1")
        self.assertIn(f"{wp.SCRIPT} report --run-id {run['run_id']}", prompt["text"])

        (self.repo / "app.txt").write_text("three\n")
        self.assertTrue(self.report(run["run_id"])["notified"])
        session, body = self.prompts.pop()
        self.assertEqual(body["delivery"], "steer")
        self.assertEqual((session, body["text"]), ("ses_lead", f"WORKER_DONE {run['run_id']} DONE. Run: python3 "
                                                  f"{wp.SCRIPT} pickup --run-id {run['run_id']}"))
        done = self.run_cmd("pickup", f"--run-id={run['run_id']}")
        self.assertGreaterEqual(done["usage"].pop("seconds"), 0)
        self.assertEqual(done["usage"], {"cost_usd": 0.004, "tokens": {"input": 37, "output": 9,
                         "reasoning": 4, "cache_read": 2, "cache_write": 1}})
        self.assertEqual((done["check"]["passed"], done["changed_files"], done["closed_pane"]),
                         (False, ["app.txt"], "block:ses_worker1"))
        self.assertIn("+three", Path(done["diff"]).read_text())

        self.spawn(f"--retry-of={run['run_id']}", "--reason=wrong number")
        self.assertEqual(self.sessions[1]["model"],
                         {"providerID": "openai", "id": "gpt-6.3-astra", "variant": "high"})

    def test_forced_pickup_stops_the_session(self):
        run = self.spawn("--brief=x", "--check=true")
        self.assertEqual(self.run_cmd("pickup", f"--run-id={run['run_id']}")["disposition"], "pending")
        self.run_cmd("pickup", f"--run-id={run['run_id']}", "--force")
        self.assertEqual(self.interrupted, ["ses_worker1"])

    def test_switching_lead_between_pickup_and_retry(self):
        run = self.spawn("--brief=x", "--check=test -f missing")
        self.report(run["run_id"])
        self.run_cmd("pickup", f"--run-id={run['run_id']}")
        self.lead = {"providerID": "other", "id": "selected", "variant": "medium"}
        self.spawn(f"--retry-of={run['run_id']}", "--reason=missing file")
        self.assertEqual(self.sessions[-1]["model"], self.lead)
        self.assertEqual(self.sessions[0]["model"]["id"], "gemini-4-neon")

    def test_lead_pane_and_explicit_effort(self):
        self.lead = {"providerID": "other", "id": "selected", "variant": "medium"}
        self.spawn("--brief=x", "--check=test -f app.txt", "--model=lead")
        self.spawn("--brief=y", "--check=test -f app.txt", "--model=lead", "--effort=high")
        self.assertEqual([s["model"] for s in self.sessions], [self.lead, dict(self.lead, variant="high")])

    def test_lead_tiers_follow_the_session_on_each_command(self):
        def invocation():
            orch = load("orchestrate").core
            orch._WP = wp
            return orch

        self.lead = {"providerID": "other", "id": "selected", "variant": "medium"}
        first = invocation()
        self.assertEqual(first.route({"tier": 4}), ("other/selected", "high"))
        self.assertEqual(first.route({"tier": 4, "bumps": 1}), ("other/selected", "high"))
        self.assertEqual(first.route({"tier": 4, "effort": "max"}), ("other/selected", "max"))
        self.assertEqual(first.route({"tier": 4, "model": "openai/gpt-6.3-astra"}), ("openai/gpt-6.3-astra", "xhigh"))
        self.lead = {"providerID": "openai", "id": "gpt-6.3-astra", "variant": "high"}
        second = invocation()
        self.assertEqual(second.route({"tier": 3, "bumps": 1}), ("openai/gpt-6.3-astra", "xhigh"))
        self.assertEqual(second.route({"tier": 4, "bumps": 1}), ("openai/gpt-6.3-astra", "max"))
        self.assertEqual(second.route({"tier": 2}), ("google-ai-plan/gemini-4-neon", "high"))

    def test_a_lead_the_user_closed_is_not_started_again(self):
        run = self.spawn("--brief=x", "--check=true")
        self.prompts.clear()
        self.closed.add("block:ses_lead")
        with mock.patch.object(wp.panes, "pane_env", side_effect=RuntimeError("no live pane")):
            self.assertFalse(self.report(run["run_id"])["notified"])
        self.assertEqual(self.prompts, [])

    def test_unavailable_model_or_effort_opens_nothing(self):
        for args, error in ((("--effort=max",), "gemini-4-neon has no effort 'max', only medium, high"),
                            (("--model=openai/nope",), "unknown model openai/nope — see `opencode models`")):
            self.assertIn(error, self.spawn("--brief=x", "--check=true", *args)["error"])
        self.assertEqual((self.sessions, self.terminal), ([], []))

    def test_model_without_efforts_runs_at_its_default(self):
        self.spawn("--brief=x", "--check=true", "--model=opencode/plain")
        self.assertEqual(self.sessions[0]["model"], {"providerID": "opencode", "id": "plain"})

    def test_worker_cannot_spawn(self):
        self.spawn("--brief=x", "--check=true")
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_worker1"}):
            self.assertIn("workers do not spawn workers", self.spawn("--brief=x", "--check=true")["error"])
            self.assertIn("workers do not spawn workers",
                          self.spawn("--brief=x", "--check=true", "--orchestrated")["error"])

    def test_standalone_panes_still_obey_their_own_limit(self):
        with mock.patch.dict(os.environ, {"WORKER_PANE_MAX_ACTIVE": "1"}):
            self.spawn("--brief=x", "--check=test -f app.txt")
            self.assertIn("cap is 1", self.spawn("--brief=y", "--check=test -f app.txt")["error"])
            self.assertEqual(len(self.sessions), 1)

    def test_orchestrate_finds_what_it_needs(self):
        orch = load("orchestrate").core
        self.assertEqual(orch.WORKER_PANE, wp.SCRIPT)
        orch._WP = wp  # The instance with the fakes, not a second copy.
        self.assertEqual(orch.current_lead(), {"backend": "opencode", "pane": "block:ses_lead", "session": "ses_lead"})
        neon, astra = "google-ai-plan/gemini-4-neon", "openai/gpt-6.3-astra"
        self.assertEqual([orch.route({"tier": tier}) for tier in (1, 2, 3, 4)],
                         [(neon, "medium"), (neon, "high"), (neon, "xhigh"), (astra, "xhigh")])
        self.assertEqual(orch.route({"tier": 2, "effort": "medium"}), (neon, "medium"))
        run = self.spawn("--brief=x", "--check=true")
        with mock.patch.object(wp.panes, "api", lambda *a: {"ses_worker1": {}}):
            self.assertEqual(orch.worker_state(run["run_id"]), "working")

    def test_model_override_reaches_worker_without_changing_defaults(self):
        orch = load("orchestrate").core
        (self.repo / "briefs").mkdir()
        task = {"id": "a", "brief": "test", "check": "true", "paths": ["app.txt"], "effort": "medium"}
        state = {"tasks": {}, "order": [], "run_dir": str(self.repo)}
        for model, variant in (("google-ai-plan/gemini-4-neon", "medium"), ("openai/gpt-6.3-astra", "high")):
            orch.apply_plan(state, {"goal_check": "true", "tasks": [dict(task, model=model, effort=variant)]})
            routed, effort = orch.route(state["tasks"]["a"])
            self.spawn("--brief=test", "--check=true", f"--model={routed}", f"--effort={effort}")
            provider, name = model.split("/")
            self.assertEqual(self.sessions[-1]["model"], {"providerID": provider, "id": name, "variant": variant})
        self.assertEqual(orch.route({"tier": 2}), ("google-ai-plan/gemini-4-neon", "high"))
        for invalid in ("bad model", "x/", "/y", "provider/../model", "p/m#high", "p/m;echo"):
            with self.subTest(model=invalid), self.assertRaises(orch.Fail):
                orch.apply_plan(state, {"tasks": [dict(task, model=invalid)]})

    def test_unavailable_usage_does_not_block_pickup(self):
        run = self.spawn("--brief=x", "--check=true")
        self.report(run["run_id"])
        with mock.patch.object(wp.panes, "api", side_effect=RuntimeError("unavailable")):
            done = self.run_cmd("pickup", f"--run-id={run['run_id']}")
        self.assertEqual(set(done["usage"]), {"seconds"})
        self.assertTrue(done["check"]["passed"])

    def test_watch_reports_a_worker_that_stopped_without_a_report(self):
        orch = load("orchestrate")
        orch.core._WP = wp
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        state = {"repo": "r", "run_dir": f"{home.name}/run", "status": "active", "run_id": "r",
                 "lead": orch.core.current_lead(), "order": ["t1"], "tasks": {"t1": {
                     "id": "t1", "tier": 2, "title": "t", "status": "running",
                     "attempts": [{"run_id": run, "spawned_at": wp.now_iso(), "model": "m", "effort": "high"}]}}}
        Path(state["run_dir"]).mkdir()
        orch.core.save(state)
        args = SimpleNamespace(max_minutes=0.05, interval=0.01)
        out = io.StringIO()
        with (mock.patch.object(orch.core, "resolve", lambda args: state), contextlib.redirect_stdout(out),
              mock.patch.object(wp.panes, "api", lambda *a: {})):
            with self.assertRaises(SystemExit):
                orch.watch(args)
            self.assertIn("left no report", json.loads(out.getvalue())["watch"])

            # Closed: it holds still. Then another session leads: it ends, telling the old lead to stay out.
            self.closed.add("block:ses_lead")
            out.truncate(out.seek(0))
            Timer(0.3, lambda: orch.core.save({**state, "lead": {"session": "ses_new"}})).start()
            started = time.monotonic()
            orch.watch(args)
        self.assertGreater(time.monotonic() - started, 0.25)
        self.assertIn("leave the run alone", json.loads(out.getvalue())["next"][0])

    def test_a_new_lead_gets_the_reports_of_running_workers(self):
        orch = load("orchestrate").core
        orch._WP = wp
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        state = {"lead": orch.current_lead(), "tasks": {"t1": {"status": "running", "attempts": [{"run_id": run}]}}}
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_new"}):
            orch.recover(state)  # The first lead is still on screen.
            self.assertEqual(state["lead"]["session"], "ses_lead")
            self.closed.add("block:ses_lead")
            orch.recover(state)
        self.assertEqual(state["lead"]["session"], "ses_new")
        self.prompts.clear()
        self.report(run)
        self.assertEqual([session for session, _ in self.prompts], ["ses_new"])


if __name__ == "__main__":
    unittest.main()
