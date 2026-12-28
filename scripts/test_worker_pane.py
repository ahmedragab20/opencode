"""The opencode layer over Claude's worker-pane.py, with the server and the terminal faked."""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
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
    if name == "orchestrate":
        module.core._WP = wp
    return module


wp = load("worker-pane")
terminal_cli = wp.panes.cli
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
        self.finished = set()
        stop = mock.patch.object(wp, "stop_pane_processes", return_value=[])
        self.stop = stop.start()
        self.addCleanup(stop.stop)
        env = {"WORKER_PANE_HOME": str(Path(tmp.name) / "runs"), "OPENCODE_SESSION_ID": "ses_lead"}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(wp.panes, "api", self.api),
                      mock.patch.object(wp.panes, "cli", self.cli),
                      mock.patch.object(wp.panes, "pane_env", lambda session: {"REX_BLOCK": f"block:{session}"})):
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("WORKER_PANE_MODEL", "WORKER_PANE_EFFORT", "WORKER_PANE_MAX_ACTIVE"):
            os.environ.pop(name, None)

    def api(self, method, path, body=None, timeout=None, *, pass_fds=()):
        if path.startswith("/api/model"):
            return MODELS
        if path == "/api/session":
            self.sessions.append(body)
            return {"id": f"ses_worker{len(self.sessions)}"}
        if path == "/api/session/active":
            return {s: {} for i in range(len(self.sessions))
                    if (s := f"ses_worker{i+1}") not in self.interrupted and s not in self.finished}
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
        elif action == "wait":
            self.finished.add(session)

    def cli(self, binary, env, *args, split_output=None):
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

    def test_orchestrated_reports_request_steer_delivery(self):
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

    def test_retry_waits_for_check_and_includes_its_output(self):
        run = self.spawn("--brief=x", "--check=echo diagnosis && false")["run_id"]
        self.report(run)
        retry = ("--retry-of="+run, "--reason=failed")
        check = wp.core.run_check
        def during_check(*args):
            self.assertEqual(wp.load_meta(run)["state"], "closed")
            self.assertIn("in progress", self.spawn(*retry)["error"])
            self.assertEqual(len(self.sessions), 1)
            return check(*args)
        with mock.patch.object(wp.core, "run_check", side_effect=during_check):
            result = self.run_cmd("pickup", "--run-id="+run)
        self.assertFalse(result["check"]["passed"])
        rd = wp.run_dir_for(self.spawn(*retry)["run_id"])
        self.assertIn("Last lines:\n\n```\ndiagnosis", (rd / "brief.md").read_text())

    def test_interrupted_pickup_still_belongs_to_live_lead(self):
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.report(run)
        with mock.patch.object(wp.core, "run_check", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_cmd("pickup", "--run-id="+run)
        self.assertIn("incomplete", self.spawn("--retry-of="+run, "--reason=failed")["error"])
        with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"):
            self.assertIn("owns this worker", self.run_cmd("pickup", "--run-id="+run)["error"])
        self.assertTrue(self.run_cmd("pickup", "--run-id="+run)["check"]["passed"])

    def test_done_during_interrupt_is_checked_before_retry(self):
        run = self.spawn("--brief=x", "--check=echo verified")["run_id"]
        interrupt = wp.panes.interrupt_session
        def finish(session):
            self.assertTrue(self.report(run)["notified"])
            return interrupt(session)
        with (mock.patch.object(wp.panes, "interrupt_session", side_effect=finish),
              mock.patch.object(wp.core, "run_check", wraps=wp.core.run_check) as check):
            result = self.run_cmd("pickup", "--run-id="+run, "--force")
            self.assertEqual((result["disposition"], result["status"]), ("done", "DONE"))
            self.assertEqual(result["closed_pane"], "block:ses_worker1")
            self.assertEqual(result["check"]["output"], "verified")
            self.assertTrue((wp.run_dir_for(run) / "pickup-complete").exists())
            self.assertEqual(self.run_cmd("pickup", "--run-id="+run)["check"], result["check"])
            check.assert_called_once()
        self.assertEqual(self.interrupted, ["ses_worker1"])

    def test_forced_pickup_stops_the_session(self):
        run = self.spawn("--brief=x", "--check=true")
        self.assertEqual(self.run_cmd("pickup", f"--run-id={run['run_id']}")["disposition"], "pending")
        result = self.run_cmd("pickup", f"--run-id={run['run_id']}", "--force")
        self.assertEqual(result["disposition"], "forced")
        with mock.patch.object(wp, "close_worker") as close:
            replay = self.run_cmd("pickup", f"--run-id={run['run_id']}")
            self.assertEqual(replay["disposition"], "forced")
            close.assert_not_called()
        self.assertEqual(self.interrupted, ["ses_worker1"])
        self.stop.assert_called_once_with(None, "OPENCODE_SESSION_ID=ses_worker1")

    def test_expired_pickup_replay_keeps_its_diff_and_prunes_unlocked_run(self):
        other = self.spawn("--brief=old", "--check=true")["run_id"]
        self.assertEqual(self.run_cmd("pickup", "--run-id="+other, "--force")["disposition"], "forced")
        run = self.spawn("--brief=x", "--check=printf verified")["run_id"]
        (self.repo / "app.txt").write_text("changed by worker\n")
        self.assertTrue(self.report(run)["notified"])
        with mock.patch.object(wp.core, "record_changes", side_effect=RuntimeError("interrupted")):
            self.assertIn("interrupted", self.run_cmd("pickup", "--run-id="+run)["error"])
        for rid in (run, other):
            meta = wp.load_meta(rid)
            self.assertEqual(meta["state"], "closed")
            meta["closed_at"] = "2000-01-01T00:00:00+00:00"
            wp.core.save_json(wp.run_dir_for(rid) / "meta.json", meta)
        with mock.patch.object(wp, "close_worker") as close:
            replay = self.run_cmd("pickup", "--run-id="+run)
            close.assert_not_called()
        self.assertEqual(replay["check"]["output"], "verified")
        self.assertIn("changed by worker", Path(replay["diff"]).read_text())
        self.assertTrue((wp.run_dir_for(run) / "pickup-complete").exists())
        self.assertFalse(wp.run_dir_for(other).exists())

    def test_probe_and_interrupt_errors_preserve_worker(self):
        with mock.patch.object(wp.OpenCode, "agent_status", side_effect=RuntimeError("offline")):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.assertEqual(wp.load_meta(run)["worker_session"], "ses_worker1")
        with mock.patch.object(wp.panes, "interrupt_session", return_value=False):
            self.assertIn("could not interrupt", self.run_cmd("pickup", f"--run-id={run}", "--force")["error"])
        with mock.patch.object(wp.panes, "interrupt_session", return_value=True):
            self.assertIn("cannot confirm", self.run_cmd("pickup", f"--run-id={run}", "--force")["error"])
        self.assertEqual(wp.load_meta(run)["state"], "working")
        orch = load("orchestrate")
        task = {"attempts": [{"run_id": run}]}
        with (mock.patch.dict(orch.original, wp_cli=lambda *args: (1, {"error": "offline"})),
              mock.patch.object(orch.core, "remove_task_tree") as remove, self.assertRaises(orch.core.Fail)):
            orch.core.discard_attempt({}, task, "rejected", "test")
        remove.assert_not_called()
        self.assertEqual(self.run_cmd("pickup", f"--run-id={run}", "--force")["disposition"], "forced")

    def test_force_after_report_and_failed_pane_close(self):
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.report(run)
        busy = (1, "", "busy")
        replies = [busy, (0, "block:ses_worker1\n", ""), busy, (0, "block:lead\n", "")]
        with mock.patch.object(wp.panes, "cli", side_effect=replies) as cli:
            self.assertIn("could not close", self.run_cmd("pickup", f"--run-id={run}", "--force")["error"])
            self.assertEqual(self.interrupted, ["ses_worker1"])
            self.assertEqual(wp.load_meta(run)["state"], "reported")
            self.assertEqual(self.run_cmd("pickup", f"--run-id={run}")["disposition"], "done")
            self.assertEqual([c.args[3] for c in cli.call_args_list], ["close", "ls"] * 2)

    def test_shared_environment_cannot_replace_worker_role(self):
        with mock.patch.dict(os.environ, WORKER_PANE_MODEL="other/selected", WORKER_PANE_EFFORT="medium"):
            run = self.spawn("--brief=x", "--check=true")
        self.assertEqual((run["model"], run["effort"]), wp.worker)

    def test_refused_prompt_has_recovery_instructions(self):
        with mock.patch.object(wp.panes, "prompt_session", side_effect=RuntimeError("not delivered")):
            result = self.spawn("--brief=x", "--check=true")
        self.assertFalse(result["prompt_sent"])
        self.assertIn("Delivery uncertain", result["next"])
        self.assertIn("pickup --run-id "+result["run_id"], result["next"])
        self.assertTrue((wp.run_dir_for(result["run_id"]) / "delivery-unknown").exists())

    def test_pickup_refuses_during_live_launch(self):
        def posting(*args, **kwargs):
            meta, = wp.all_metas()
            refused = self.run_cmd("pickup", "--run-id="+meta["run_id"], "--force")
            self.assertIn("in progress", refused["error"])
            self.assertEqual(self.interrupted, [])
        with mock.patch.object(wp.panes, "prompt_session", side_effect=posting):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.assertEqual(wp.load_meta(run)["state"], "working")
        self.assertEqual(self.run_cmd("pickup", "--run-id="+run, "--force")["disposition"], "forced")

    def test_abandoned_worker_can_be_picked_up(self):
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.closed.add("block:ses_lead")
        with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"):
            self.assertEqual(self.run_cmd("pickup", "--run-id="+run, "--force")["disposition"], "forced")

    def test_interrupted_split_closes_saved_terminal_before_purge(self):
        orch = load("orchestrate").core
        origin = {"REX_BLOCK": "block:lead", "REX_SERVER": "a"}
        with (mock.patch.object(wp.panes, "pane_env", return_value=origin),
              mock.patch.object(wp.OpenCode, "start_agent", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.spawn("--brief=x", "--orchestrated", "--check=true")
        meta, = wp.all_metas()
        self.assertEqual(meta["state"], "starting")
        self.assertEqual(meta["pane_env"], origin)
        self.assertNotIn("worker_session", meta)
        task = dict(id="t1", attempts=[], worktree=str(self.repo),
                    spawning={"base": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()})
        def pickup(*args):
            self.assertEqual(self.run_cmd(*args)["closed_pane"], meta["worker_pane"])
        with (mock.patch.object(orch, "wp_cli", side_effect=pickup),
              mock.patch.object(orch, "remove_task_tree") as remove,
              mock.patch.object(orch, "log"),
              mock.patch.object(wp.panes, "cli", return_value=(0, "", "")) as cli):
            orch.recover_spawn({"run_dir": str(self.repo.parent)}, task)
        cli.assert_called_once_with("rex", origin, "block", "close", "-s", meta["worker_pane"], meta["worker_pane"])
        remove.assert_called_once()
        self.assertEqual(wp.all_metas(), [])

    def test_working_save_excludes_report_writer(self):
        save = wp.core.save_json
        writes = []
        def guarded_save(path, meta):
            if meta.get("state") == "working":
                with (path.parent / ".report.lock").open("a") as lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                writes.append(meta["run_id"])
            save(path, meta)
        with mock.patch.object(wp.core, "save_json", side_effect=guarded_save):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.assertEqual(writes, [run])

    def test_fast_report_between_launch_check_and_save_is_retained(self):
        exists = Path.exists
        notified = []
        def stale_check(path):
            present = exists(path)
            if path.name == "report.json" and not notified and not present:
                notified.append(False)
                meta, = wp.all_metas()
                notified[0] = self.report(meta["run_id"])["notified"]
            return present
        with mock.patch.object(Path, "exists", stale_check):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.assertEqual(notified, [True])
        self.assertEqual(self.prompts[-1][0], "ses_lead")
        self.assertEqual(wp.load_meta(run)["state"], "reported")

    def test_interrupted_post_warns_until_report(self):
        with (mock.patch.object(wp.panes, "prompt_session", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.spawn("--brief=x", "--check=true")
        row, = self.run_cmd("list")["runs"]
        run = row["run_id"]
        self.assertEqual(wp.load_meta(run)["state"], "starting")
        for item in (row, self.run_cmd("pickup", "--run-id="+run)):
            self.assertEqual(item["state"], "delivery-unknown")
            self.assertIn("Do not resend", item["hint"])
        self.report(run)
        self.assertEqual(self.run_cmd("list")["runs"][0]["state"], "reported")

    def test_review_cannot_recover_during_start(self):
        orch = load("orchestrate").core
        home = self.repo.parent / "orch"
        plan = self.repo.parent / "plan.json"
        plan.write_text(json.dumps({"slug": "race", "goal_check": "git diff --check", "tasks": [
            dict(id=k, paths=[k], brief="test", check=f"test -f {k}") for k in "ab"]}))
        def invoke(*args):
            parsed = orch.build_parser().parse_args([*args, "--cwd", str(self.repo)])
            parsed.func(parsed)
        @contextlib.contextmanager
        def nonblocking(path):
            with Path(path).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
        def launch(command, *args):
            if command == "pickup":
                return 0, {"disposition": "done", "status": "DONE"}
            tree = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--cwd=")))
            if tree.name == "b":
                with mock.patch.object(orch, "locked", nonblocking), self.assertRaises(BlockingIOError):
                    invoke("review", "--task=a")
                with mock.patch.object(orch, "locked", nonblocking), self.assertRaises(BlockingIOError):
                    invoke("sweep", "--fix")
            (tree / tree.name).write_text("ok")
            return 0, {"run_id": tree.name}
        with (mock.patch.object(orch, "home", return_value=home), mock.patch.object(orch, "wp_cli", launch),
              mock.patch.object(orch, "emit")):
            invoke("start", "--plan", str(plan))
            invoke("review", "--task=a")
            tasks = orch.active_run(str(self.repo))["tasks"]
            self.assertEqual([tasks[t]["status"] for t in "ab"], ["review", "running"])
            self.assertTrue(Path(tasks["b"]["worktree"]).is_dir())

    def test_foreign_run_refused_before_recovery(self):
        orch = load("orchestrate").core
        home = self.repo.parent / "orch"
        rd = home / "foreign"
        rd.mkdir(parents=True)
        orch.save({"repo": str(self.repo), "status": "active", "run_dir": str(rd),
                   "lead": {"backend": "rex", "session": "block:foreign"}})
        before = (rd / "state.json").read_bytes()
        with mock.patch.object(orch, "home", return_value=home), mock.patch.object(orch, "recover") as recover:
            for cmd in (orch.cmd_status, orch.cmd_reject):
                with self.assertRaisesRegex(orch.Fail, "Claude"):
                    cmd(SimpleNamespace(cwd=str(self.repo), slug=None))
            recover.assert_not_called()
        self.assertEqual((rd / "state.json").read_bytes(), before)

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
            return load("orchestrate").core

        self.lead = {"providerID": "other", "id": "selected", "variant": "medium"}
        first = invocation()
        for bumps in (0, 1):
            model, ceiling = first.route({"tier": 4, "bumps": bumps})
            self.assertEqual(model, "other/selected")
            run = self.spawn("--brief=x", "--check=true", "--model="+model, "--effort="+ceiling,
                             "--automatic-effort", "--lead-tier")
            self.assertEqual(run["effort"], "high")
            self.assertEqual(self.sessions[-1]["model"], dict(self.lead, variant="high"))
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

    def test_automatic_tier_refuses_missing_catalog_or_unordered_variants(self):
        for catalog, error in (({}, "model catalog unavailable; cannot validate the worker model"),
                               ({("other", "model"): ["none", "thinking"]}, "no supported effort at or below xhigh")):
            with mock.patch.object(wp, "model_catalog", return_value=catalog):
                result = self.spawn("--brief=x", "--check=true", "--model=other/model", "--effort=xhigh",
                                    "--automatic-effort", "--lead-tier")
                self.assertEqual(result["error"], error)
        self.assertEqual((self.sessions, self.terminal), ([], []))

    def test_model_without_efforts_runs_at_its_default(self):
        self.assertIn("no effort variants", self.spawn("--brief=x", "--check=true", "--model=opencode/plain",
                                                     "--effort=max")["error"])
        run = self.spawn("--brief=x", "--check=true", "--model=opencode/plain")
        self.assertEqual(wp.load_meta(run["run_id"])["effort"], "default")
        self.assertEqual(self.sessions[0]["model"], {"providerID": "opencode", "id": "plain"})
        run = self.spawn("--brief=x", "--check=true", "--model=opencode/plain#max", "--effort=default")
        self.assertEqual(wp.load_meta(run["run_id"])["effort"], "default")
        self.assertEqual(self.sessions[-1]["model"], {"providerID": "opencode", "id": "plain"})

    def test_exact_variants_outside_tier_order(self):
        catalog = {("opencode-go", "hy4"): ["none", "high"],
                   ("opencode-go", "minimax-m3"): ["none", "thinking"]}
        with mock.patch.object(wp, "model_catalog", return_value=catalog):
            for model, variant in (("hy4", "none"), ("minimax-m3", "thinking")):
                self.lead = {"providerID": "opencode-go", "id": model, "variant": variant}
                run = self.spawn("--brief=x", "--check=true", "--model=lead")
                self.assertEqual(self.sessions[-1]["model"], self.lead)
                self.report(run["run_id"], "BLOCKED")
                self.run_cmd("pickup", "--run-id="+run["run_id"])
                retry = self.spawn("--retry-of="+run["run_id"], "--reason=blocked")
                self.assertEqual(self.sessions[-1]["model"], self.lead)
                self.run_cmd("pickup", "--run-id="+retry["run_id"], "--force")
                explicit = self.spawn("--brief=x", "--check=true", "--model=opencode-go/"+model, "--effort="+variant)
                self.assertEqual(self.sessions[-1]["model"], self.lead)
                self.run_cmd("pickup", "--run-id="+explicit["run_id"], "--force")

    def test_lead_effort_extremes(self):
        for effort in ("minimal", "persistent"):
            self.lead = {"providerID": "other", "id": "selected", "variant": effort}
            with mock.patch.object(wp, "model_catalog", return_value={("other", "selected"): [effort]}):
                run = self.spawn("--brief=x", "--check=true", "--model=lead")
            self.assertEqual(self.sessions[-1]["model"], self.lead)
            self.assertEqual(wp.load_meta(run["run_id"])["effort"], effort)

    def test_escalation_keeps_explicit_choices(self):
        orch = load("orchestrate").core
        model = "openai/gpt-6.3-astra"
        for bumps in (0, 1):
            ref, effort = orch.route(dict(tier=2, model=model, effort="max", bumps=bumps))
            self.spawn("--brief=x", "--check=true", "--model="+ref, "--effort="+effort)
        self.assertEqual(self.sessions[1]["model"], {"providerID": "openai", "id": "gpt-6.3-astra", "variant": "max"})
        self.assertEqual(orch.route(dict(tier=2)), wp.worker)
        self.assertEqual(orch.route(dict(tier=2, bumps=1, model=model)), (model, "xhigh"))
        self.assertEqual(orch.route(dict(tier=2, bumps=1, effort="medium")), (wp.worker[0], "medium"))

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
        def unavailable_usage(method, path, *args, **kwargs):
            if path == "/api/session/ses_worker1":
                raise RuntimeError("unavailable")
            return self.api(method, path, *args, **kwargs)
        with mock.patch.object(wp.panes, "api", side_effect=unavailable_usage):
            done = self.run_cmd("pickup", f"--run-id={run['run_id']}")
        self.assertEqual(set(done["usage"]), {"seconds"})
        self.assertTrue(done["check"]["passed"])

    def watch_fixture(self):
        orch = load("orchestrate")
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
        return orch, run, state, args

    def test_watch_recovers_a_missed_notification(self):
        orch, run, state, args = self.watch_fixture()
        with mock.patch.object(wp.panes, "prompt_session", side_effect=RuntimeError("offline")):
            self.assertFalse(self.report(run)["notified"])
        with mock.patch.object(orch.core, "resolve", return_value=state), contextlib.redirect_stdout(io.StringIO()) as out:
            orch.watch(args)
        self.assertEqual(json.loads(out.getvalue())["next"], [f"review --run-id {run}"])

    def test_reopened_lead_survives_unreachable_old_rex(self):
        orch, run, state, args = self.watch_fixture()
        old = wp.OpenCode().terminal()
        new = {"REX_BLOCK": "block:new", "REX_SERVER": "new"}
        probes = []
        def cli(binary, env, *cmd):
            probes.append(env["REX_BLOCK"])
            if env["REX_BLOCK"] == old.coordinator_pane:
                return 1, "", "unreachable"
            return self.cli(binary, env, *cmd)
        with (mock.patch.object(wp.OpenCode, "terminal", return_value=old),
              mock.patch.object(wp.panes, "pane_env", return_value=new),
              mock.patch.object(wp.panes, "cli", side_effect=cli),
              mock.patch.object(orch.core, "resolve", return_value=state),
              contextlib.redirect_stdout(io.StringIO()) as out):
            self.assertTrue(self.report(run)["notified"])
            orch.watch(args)
        self.assertEqual(probes.count("block:new"), 2)
        self.assertIn(old.coordinator_pane, probes)
        self.assertEqual(json.loads(out.getvalue())["next"], [f"review --run-id {run}"])

    def test_watch_cannot_warn_a_new_attempt(self):
        orch, run, state, args = self.watch_fixture()
        def replace_attempt(observed):
            self.assertEqual(observed, run)
            attempts = state["tasks"]["t1"]["attempts"]
            attempts.append(dict(attempts[-1], run_id="new", warned=1))
            orch.core.save(state)
            return "working"
        with (mock.patch.object(orch.core, "resolve", return_value=state),
              mock.patch.object(orch, "worker_state", side_effect=replace_attempt),
              mock.patch.object(orch.core, "minutes_since", return_value=10000),
              mock.patch.object(orch.time, "sleep", side_effect=StopIteration),
              self.assertRaises(StopIteration)):
            orch.watch(args)
        latest = orch.core.load(state["run_dir"])["tasks"]["t1"]["attempts"][-1]
        self.assertEqual((latest["run_id"], latest["warned"]), ("new", 1))

    def test_unknown_status_then_active_then_reported(self):
        orch, run, state, args = self.watch_fixture()
        with mock.patch.object(wp.panes, "api", side_effect=RuntimeError("offline")):
            self.assertEqual(orch.worker_state(run), "unknown")
            hints = orch.core.view(state)["next"]
            self.assertIn("restore connectivity", hints[0])
            self.assertNotIn("workers are running", str(hints))
            self.assertNotIn("--force", str(hints))
        self.assertEqual(orch.worker_state(run), "working")
        self.report(run)
        self.assertEqual(orch.worker_state(run), "reported")

    def test_no_free_pane_preserves_live_owner(self):
        orch, run, state, args = self.watch_fixture()
        state.update(panes=1, slug="owner")
        state["order"].append("t2")
        state["tasks"]["t2"] = dict(id="t2", title="second", tier=2, deps=[], status="planned", attempts=[])
        orch.core.save(state)
        with (mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"),
              mock.patch.object(orch.core, "resolve", return_value=state), mock.patch.object(orch.core, "emit")):
            with self.assertRaisesRegex(orch.core.Fail, "owns this run"):
                orch.core.cmd_spawn(SimpleNamespace(panes=1, task=None))
        self.assertEqual(orch.core.load(state["run_dir"])["lead"]["session"], "ses_lead")
        self.report(run)
        self.assertEqual(self.prompts[-1][0], "ses_lead")

    def test_watch_reports_a_worker_that_stopped_without_a_report(self):
        orch, run, state, args = self.watch_fixture()
        out = io.StringIO()
        with mock.patch.object(orch.core, "resolve", lambda args: state), contextlib.redirect_stdout(out):
            with mock.patch.object(wp.panes, "api", lambda *a: {}), self.assertRaises(SystemExit):
                orch.watch(args)
            self.assertIn("left no report", json.loads(out.getvalue())["watch"])

            # Closed: it holds still. Then another session leads: it ends, telling the old lead to stay out.
            self.assertTrue(self.report(run)["notified"])
            self.assertEqual(orch.worker_state(run), "reported")
            self.closed.add("block:ses_lead")
            out.truncate(out.seek(0))
            def takeover(_):
                orch.core.save({**state, "lead": {"session": "ses_new"}})
            with mock.patch.object(orch.time, "sleep", side_effect=takeover) as pause:
                orch.watch(args)
            pause.assert_called_once_with(args.interval)
        self.assertIn("leave the run alone", json.loads(out.getvalue())["next"][0])

    def test_unregistered_lead_must_be_inactive_before_takeover(self):
        orch, run, state, _ = self.watch_fixture()
        def registry(session):
            if session == "ses_lead":
                raise RuntimeError("no live pane")
            return {"REX_BLOCK": "block:"+session}
        with (mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"),
              mock.patch.object(wp.panes, "pane_env", side_effect=registry)):
            for active, error in (({"ses_lead": {}}, "owns"), (None, "cannot verify")):
                with mock.patch.object(wp.panes, "api", return_value=active):
                    self.assertIn(error, self.run_cmd("pickup", "--run-id="+run, "--force")["error"])
                    with self.assertRaisesRegex(orch.core.Fail, error):
                        orch.core.recover(state)
                    self.assertEqual(state["lead"]["session"], "ses_lead")
            orch.core.recover(state)
        self.assertEqual(wp.load_meta(run)["coordinator_session"], "ses_new")

    def test_recorded_lead_repairs_partial_handoff(self):
        orch, first, state, _ = self.watch_fixture()
        second = self.spawn("--brief=y", "--check=true")["run_id"]
        state["tasks"]["t2"] = dict(id="t2", status="running", attempts=[{"run_id": second}])
        state["order"].append("t2")
        orch.core.save(state)
        save = wp.core.save_json
        def fail_second(path, meta):
            if meta["run_id"] == second:
                raise OSError("interrupted handoff")
            save(path, meta)
        self.closed.add("block:ses_lead")
        with (mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"),
              mock.patch.object(wp.core, "save_json", side_effect=fail_second),
              self.assertRaisesRegex(orch.core.Fail, "handoff incomplete"),
              orch.core.open_run(state["run_dir"])):
            self.fail("failed handoff must stop the command")
        self.assertEqual(wp.load_meta(first)["coordinator_session"], "ses_new")
        self.assertEqual(wp.load_meta(second)["coordinator_session"], "ses_lead")
        self.closed.clear()
        with orch.core.open_run(state["run_dir"]) as restored:
            self.assertEqual(restored["lead"]["session"], "ses_lead")
        self.assertEqual(wp.load_meta(first)["coordinator_session"], "ses_lead")
        self.assertTrue(self.report(first)["notified"])
        self.assertEqual(self.prompts[-1][0], "ses_lead")
        self.assertEqual(self.run_cmd("pickup", "--run-id="+first)["disposition"], "done")

    def test_handoff_retries_after_pickup_and_preserves_closed_worker(self):
        orch, run, state, _ = self.watch_fixture()
        self.closed.add("block:ses_lead")
        with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"):
            with wp.worker_lock(wp.run_dir_for(run)), self.assertRaisesRegex(orch.core.Fail, "retry status"):
                orch.core.recover(state)
            self.assertEqual(state["lead"]["session"], "ses_lead")
            self.run_cmd("pickup", "--run-id="+run, "--force")
            closed = wp.load_meta(run)
            self.assertEqual(closed["state"], "closed")
            orch.core.recover(state)
            self.assertEqual(state["lead"]["session"], "ses_new")
            self.assertEqual(wp.load_meta(run), closed)
            self.run_cmd("pickup", "--run-id="+run, "--force")
            self.assertEqual(self.interrupted, ["ses_worker1"])

    def test_report_reloads_owner_after_handoff(self):
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        read = wp.core.need_meta
        reads = []
        def handoff(run_id):
            meta = read(run_id)
            reads.append(meta["coordinator_session"])
            if len(reads) == 1:
                with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"):
                    wp.adopt(run)
            return meta
        save = wp.core.save_json
        def guarded_save(path, value):
            with (path.parent / ".report.lock").open("a") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            save(path, value)
        with mock.patch.object(wp.core, "need_meta", side_effect=handoff):
            with mock.patch.object(wp.core, "save_json", side_effect=guarded_save):
                self.assertTrue(self.report(run)["notified"])
        self.assertEqual(reads[0], "ses_lead")
        self.assertEqual(wp.load_meta(run)["coordinator_session"], "ses_new")
        self.assertEqual(self.prompts[-1][0], "ses_new")
        with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"):
            self.assertEqual(self.run_cmd("pickup", "--run-id="+run)["disposition"], "done")

    def test_a_new_lead_gets_the_reports_of_running_workers(self):
        orch = load("orchestrate").core
        run = self.spawn("--brief=x", "--check=true")["run_id"]
        state = {"lead": orch.current_lead(), "tasks": {"t1": {"status": "running", "attempts": [{"run_id": run}]}}}
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_new"}):
            with self.assertRaisesRegex(orch.Fail, "owns this run"):
                orch.recover(state)  # The first lead is still on screen.
            self.assertEqual(state["lead"]["session"], "ses_lead")
            self.closed.add("block:ses_lead")
            orch.recover(state)
        self.assertEqual(state["lead"]["session"], "ses_new")
        self.prompts.clear()
        self.report(run)
        self.assertEqual([session for session, _ in self.prompts], ["ses_new"])

    def test_terminal_snapshot_drops_inherited_selectors(self):
        with (mock.patch.dict(os.environ, REX_SERVER="other", HERDR_SOCKET_PATH="other", HERDR_ENV="1"),
              mock.patch.object(subprocess, "run") as call):
            terminal_cli("rex", {"REX_BLOCK": "block:original"}, "block", "ls")
        env = call.call_args.kwargs["env"]
        self.assertEqual(env["REX_BLOCK"], "block:original")
        self.assertTrue({"REX_SERVER", "HERDR_SOCKET_PATH", "HERDR_ENV"}.isdisjoint(env))

    def test_registry_move_during_split_keeps_original_server(self):
        origin = {"REX_BLOCK": "block:lead", "REX_SERVER": "a"}
        current = {"REX_BLOCK": "block:other", "REX_SERVER": "b"}
        with mock.patch.object(wp.panes, "pane_env", return_value=origin) as registry:
            def split(terminal, *args):
                self.assertEqual(terminal.env, origin)
                registry.return_value = current
                return "block:worker"
            with mock.patch.object(wp.panes, "open_session_pane", side_effect=split):
                run = self.spawn("--brief=x", "--check=true")["run_id"]
            self.assertEqual(wp.load_meta(run)["pane_env"], origin)
            with mock.patch.object(wp.panes, "cli", return_value=(0, "", "")) as cli:
                self.run_cmd("pickup", "--run-id="+run, "--force")
            cli.assert_called_once_with("rex", origin, "block", "close", "-s", "block:worker", "block:worker")

    def test_expansion_after_adoption_uses_only_local_anchors(self):
        origin = {"REX_BLOCK": "block:lead", "REX_SERVER": "a"}
        with mock.patch.object(wp.panes, "pane_env", return_value=origin):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        for pane in ("block:ses_worker1", "block:other"):
            current = {"REX_BLOCK": pane, "REX_SERVER": "b"}
            with (mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"),
                  mock.patch.object(wp.panes, "pane_env", return_value=current)):
                wp.adopt(run)
                next_run = self.spawn("--brief=y", "--orchestrated", "--check=true")["run_id"]
                self.assertEqual(wp.load_meta(next_run)["split_from"], pane)
                self.run_cmd("pickup", "--run-id="+next_run, "--force")

    def test_adoption_keeps_worker_terminal_separate_from_notification_target(self):
        origin = {"HERDR_ENV": "1", "HERDR_PANE_ID": "old", "HERDR_SOCKET_PATH": "socket-a"}
        with mock.patch.object(wp.panes, "pane_env", return_value=origin), \
             mock.patch.object(wp.panes, "open_session_pane", return_value="worker-a"):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"):
            wp.adopt(run)
        meta = wp.load_meta(run)
        self.assertEqual(meta["pane_env"], origin)
        self.assertEqual(meta["coordinator_env"]["REX_BLOCK"], "block:ses_new")
        self.assertTrue(self.report(run)["notified"])
        self.assertEqual(self.prompts[-1][0], "ses_new")
        with (mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_new"),
              mock.patch.object(wp.panes, "cli", return_value=(0, "", "")) as cli):
            self.assertEqual(self.run_cmd("pickup", "--run-id="+run)["closed_pane"], "worker-a")
        cli.assert_called_once_with("herdr", origin, "pane", "close", "worker-a")

    def test_protect_only_the_replacement_leads_own_pane(self):
        for server, expected in (("one", None), ("two", "block:worker")):
            origin = {"REX_BLOCK": "block:lead", "REX_SERVER": "one"}
            with (mock.patch.object(wp.panes, "pane_env", return_value=origin),
                  mock.patch.object(wp.panes, "open_session_pane", return_value="block:worker")):
                run = self.spawn("--brief=x", "--check=true")["run_id"]
            self.report(run)
            new = {"REX_BLOCK": "block:worker", "REX_SERVER": server}
            with mock.patch.object(wp.panes, "pane_env", return_value=new):
                wp.adopt(run)
            with mock.patch.object(wp.panes, "cli", return_value=(0, "", "")) as cli:
                self.assertEqual(self.run_cmd("pickup", "--run-id="+run, "--force")["closed_pane"], expected)
                self.assertEqual(cli.called, expected is not None)

    def test_nonzero_split_with_known_id_is_closed_by_pickup(self):
        first = self.spawn("--brief=x", "--check=true")["run_id"]
        def terminal(binary, env, *args, split_output=None):
            if args[0] != "split":
                return self.cli(binary, env, *args)
            output = '{"block_ids":["block:partial"]}'
            split_output[0].write_text(output)
            return 1, output, "lost connection"
        with mock.patch.object(wp.panes, "cli", side_effect=terminal) as cli:
            failed = self.spawn("--brief=y", "--check=true")
            self.assertIn("cannot confirm closure of block:partial", failed["error"])
            run, = [m["run_id"] for m in wp.all_metas() if m["run_id"] != first]
            self.assertEqual(self.run_cmd("pickup", "--run-id="+run, "--force")["closed_pane"], "block:partial")
            self.assertEqual([call.args[2] for call in cli.call_args_list].count("split"), 1)
            self.assertEqual(cli.call_args.args[-1], "block:partial")

    def test_malformed_success_does_not_split_again_or_discard_receipt(self):
        first = self.spawn("--brief=x", "--check=true")["run_id"]
        anchor = wp.load_meta(first)["worker_pane"]
        for output in ('{"block_ids":"bad"}', ""):
            anchors = []
            def terminal(binary, env, *args, split_output=None):
                if args[:2] == ("block", "call"):
                    return 0, "{}", ""
                anchors.append(args[4])
                split_output[0].write_text(output)
                return 0, output, ""
            with (self.subTest(output=output), mock.patch.object(wp.panes, "cli", side_effect=terminal)):
                failed = self.spawn("--brief=y", "--check=true", "--max-active=3")
                self.assertIn("inspect the terminal", failed["error"])
                self.assertEqual(anchors, [anchor])
                run, = [m["run_id"] for m in wp.all_metas() if m["run_id"] in failed["error"]]
                result = self.run_cmd("pickup", "--run-id="+run, "--force")
                self.assertIn("inspect the terminal", result["error"])
                self.assertEqual((wp.run_dir_for(run) / "split.json").read_text(), output)
                self.assertEqual(wp.load_meta(run)["state"], "spawning")
                result = self.run_cmd("pickup", "--run-id="+run, "--force", "--confirm-pane-closed")
                self.assertEqual(result["disposition"], "forced")
                self.assertTrue(wp.load_meta(run)["manual_pane_cleanup"])
                self.assertEqual(wp.load_meta(run)["state"], "closed")
                self.assertEqual(anchors, [anchor])

    def test_herdr_never_acts_on_echoed_anchor_or_lead(self):
        env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "lead", "HERDR_SOCKET_PATH": "server"}
        with mock.patch.object(wp.panes, "pane_env", return_value=env):
            with mock.patch.object(wp.panes, "open_session_pane", return_value="anchor"):
                self.spawn("--brief=x", "--check=true")
            for echo in ("anchor", "lead"):
                def terminal(binary, snapshot, *args, split_output=None):
                    if args[:2] == ("pane", "process-info"):
                        return 0, "{}", ""
                    self.assertEqual(args[:3], ("pane", "split", "anchor"))
                    out = json.dumps({"result": {"pane": {"pane_id": echo}}})
                    split_output[0].write_text(out)
                    return 0, out, ""
                with self.subTest(echo=echo), mock.patch.object(wp.panes, "cli", side_effect=terminal) as cli:
                    failed = self.spawn("--brief=y", "--check=true")
                    self.assertIn("inspect the terminal", failed["error"])
                    run, = [m["run_id"] for m in wp.all_metas() if m["run_id"] in failed["error"]]
                    pickup = ("pickup", "--run-id="+run, "--force")
                    self.assertIn("inspect the terminal", self.run_cmd(*pickup)["error"])
                    self.assertEqual(self.run_cmd(*pickup, "--confirm-pane-closed")["disposition"], "forced")
                    self.assertEqual([call.args[3] for call in cli.call_args_list], ["process-info", "split"])

    def test_herdr_failed_start_retains_original_split_until_reconnected(self):
        env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "lead", "HERDR_SOCKET_PATH": "server"}
        anchors, closed = [], []
        offline = True
        def terminal(binary, snapshot, *args, split_output=None):
            self.assertEqual((binary, snapshot), ("herdr", env))
            if args[:2] == ("pane", "split"):
                anchors.append(args[2])
                out = json.dumps({"result": {"pane": {"pane_id": "interrupted"}}})
                split_output[0].write_text(out)
                return 0, out, ""
            if args[:2] == ("pane", "close"):
                closed.append(args[2])
            if offline and args[1] in ("run", "close"):
                return 1, "", "offline"
            return 0, "", ""
        with mock.patch.object(wp.panes, "pane_env", return_value=env):
            with mock.patch.object(wp.panes, "open_session_pane", return_value="anchor"):
                first = self.spawn("--brief=x", "--check=true")["run_id"]
            with mock.patch.object(wp.panes, "cli", side_effect=terminal):
                failed = self.spawn("--brief=y", "--check=true")
                self.assertIn("cannot confirm closure", failed["error"])
                self.assertEqual(anchors, ["anchor"])
                run, = [m["run_id"] for m in wp.all_metas() if m["run_id"] != first]
                self.assertIn(run, failed["error"])
                self.assertIn("could not close", self.run_cmd("pickup", "--run-id="+run, "--force")["error"])
                self.assertEqual(wp.load_meta(run)["worker_pane"], "interrupted")
                offline = False
                result = self.run_cmd("pickup", "--run-id="+run, "--force")
                self.assertEqual(result["closed_pane"], "interrupted")
                self.assertEqual(closed, ["interrupted"] * 3)
                self.assertEqual(wp.load_meta(first)["state"], "working")

    def test_herdr_requires_verified_absence(self):
        env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "old", "HERDR_SOCKET_PATH": "server"}
        with (mock.patch.object(wp.panes, "pane_env", return_value=env),
              mock.patch.object(wp.panes, "open_session_pane", return_value="worker")):
            run = self.spawn("--brief=x", "--check=true")["run_id"]
        self.report(run)
        with mock.patch.object(wp.panes, "cli", return_value=(1, "", "offline")):
            self.assertIn("could not close", self.run_cmd("pickup", "--run-id="+run)["error"])
        with mock.patch.object(wp.panes, "cli", return_value=(1, "", '{"error":{"code":"pane_not_found"}}')):
            self.assertEqual(self.run_cmd("pickup", "--run-id="+run)["disposition"], "done")


if __name__ == "__main__":
    unittest.main()
