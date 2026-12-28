"""Exercise reviewer selection through the real launcher with a fake terminal and API."""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location("review_pane", Path(__file__).with_name("review-pane.py"))
review = importlib.util.module_from_spec(spec)
with mock.patch.dict(sys.modules):
    # The worker tests also load the Claude backend under the name `panes`.
    sys.modules.pop("panes", None)
    spec.loader.exec_module(review)
open_pane = review.panes.open_session_pane


class ReviewPane(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "opencode.json"
        self.configure("example/reviewer")
        self.api = mock.Mock(return_value={"id": "ses_review"})
        env = {"HOME": str(self.root), "OPENCODE_SESSION_ID": "ses_lead",
               "REVIEW_PANE_MODEL": "legacy/model", "REVIEW_PANE_EFFORT": "max"}
        for patch in (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(review.panes, "CONFIG_PATH", self.config),
                      mock.patch.object(review.panes, "api", self.api),
                      mock.patch.object(review.panes, "pane_env", return_value={"REX_BLOCK": "block:lead"}),
                      mock.patch.object(review.panes, "open_session_pane", return_value="block:review")):
            patch.start()
            self.addCleanup(patch.stop)

    def configure(self, model):
        self.config.write_text(json.dumps({"agents": {"reviewer": {"model": model}}}))

    def spawn(self, *flags):
        args = review.build_parser().parse_args(["spawn", "--scope=HEAD~1..HEAD", f"--cwd={self.root}", *flags])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            review.cmd_spawn(args)
        return json.loads(out.getvalue())

    def finish(self, run, *flags):
        args = review.build_parser().parse_args(["finish", "--run-id="+run, "--force", *flags])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            review.cmd_finish(args)
        return json.loads(out.getvalue())

    def test_unknown_split_needs_manual_confirmation(self):
        with (mock.patch.object(review.panes, "open_session_pane", open_pane),
              mock.patch.object(review.panes, "cli", return_value=(0, "{}", "")) as cli):
            with self.assertRaisesRegex(RuntimeError, "confirm-pane-closed"):
                self.spawn("--effort=high")
            rd, = review.root_dir().iterdir()
            self.assertTrue(self.finish(rd.name)["skipped"])
            self.assertEqual(review.load_meta(rd.name)["state"], "cleanup-pending")
            self.assertFalse(self.finish(rd.name, "--confirm-pane-closed")["skipped"])
            self.assertTrue(review.load_meta(rd.name)["manual_pane_cleanup"])
            self.assertEqual(review.load_meta(rd.name)["state"], "closed")
            cli.assert_called_once()

    def test_interrupt_retried_even_after_late_verdict_without_reclosing_pane(self):
        interrupts = []
        def api(method, path, *args, **kwargs):
            if path.endswith("/prompt"):
                raise RuntimeError("prompt response lost")
            if path.endswith("/interrupt"):
                interrupts.append(path)
                if len(interrupts) == 1:
                    raise RuntimeError("offline")
            return {} if path.endswith("/active") else {"id": "ses_review"}
        self.api.side_effect = api
        with mock.patch.object(review.panes, "cli", return_value=(0, "", "")) as cli:
            with self.assertRaisesRegex(RuntimeError, "retry finish") as error:
                self.spawn("--effort=high")
            rd, = review.root_dir().iterdir()
            self.assertIn(rd.name, str(error.exception))
            meta = review.load_meta(rd.name)
            self.assertTrue(meta["pane_closed"])
            self.assertTrue(meta["interrupt_pending"])
            with contextlib.redirect_stdout(io.StringIO()):
                review.cmd_record_verdict(mock.Mock(run_id=rd.name, nonce=meta["nonce"], findings=None,
                                                    verdict="LGTM", reason="ok"))
            self.assertEqual(review.load_meta(rd.name)["state"], "cleanup-pending")
            self.assertFalse(self.finish(rd.name)["skipped"])
            self.assertEqual(len(interrupts), 2)
            cli.assert_called_once()
            self.assertEqual(review.load_meta(rd.name)["state"], "closed")
            self.assertEqual(review.prune_runs(), [])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                review.cmd_pickup(mock.Mock(run_id=rd.name))
            self.assertEqual(json.loads(out.getvalue())["verdict"], "LGTM")
            self.assertFalse(rd.exists())

    def test_herdr_missing_pane_counts_as_closed_only_after_verified_absence(self):
        origin = {"HERDR_ENV": "1", "HERDR_PANE_ID": "lead", "HERDR_SOCKET_PATH": "original"}
        with mock.patch.object(review.panes, "pane_env", return_value=origin):
            run = self.spawn("--effort=high")["run_id"]
        review.save_json(review.run_dir_for(run) / "verdict.json", {"verdict": "LGTM"})
        with mock.patch.object(review.panes, "cli", return_value=(1, "", "offline")):
            self.assertTrue(self.finish(run)["skipped"])
        with mock.patch.object(review.panes, "cli", return_value=(1, "", '{"error":{"code":"pane_not_found"}}')):
            self.assertEqual(self.finish(run)["closed"], ["block:review"])
        self.assertIsNone(review.prune_reason(review.run_dir_for(run), None))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            review.cmd_wait(mock.Mock(run_id=run, timeout_ms=0))
        self.assertEqual(json.loads(out.getvalue())["verdict"], "LGTM")
        self.assertEqual(review.prune_reason(review.run_dir_for(run), None), "lgtm")

    def test_finish_cannot_race_split_or_prompt(self):
        def check_busy():
            rd, = review.root_dir().iterdir()
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                self.finish(rd.name)
            self.assertEqual(review.load_meta(rd.name)["state"], "spawning")
        def split(*args):
            check_busy()
            return "block:review"
        with (mock.patch.object(review.panes, "open_session_pane", side_effect=split),
              mock.patch.object(review.panes, "prompt_session", side_effect=lambda *a, **kw: check_busy())):
            run = self.spawn("--effort=high")["run_id"]
        self.assertEqual(review.load_meta(run)["state"], "reviewing")

    def test_interrupted_split_needs_receipt_or_verified_manual_cleanup(self):
        for receipt in ("", '{"block_ids":["block:review"]}'):
            def interrupted(backend, *args):
                backend.split_output[0].write_text(receipt)
                raise KeyboardInterrupt
            with (mock.patch.object(review.panes, "open_session_pane", side_effect=interrupted),
                  self.assertRaises(KeyboardInterrupt)):
                self.spawn("--effort=high")
            run = review.resolve_run_id(None)
            with mock.patch.object(review.panes, "cli", return_value=(0, "", "")) as cli:
                result = self.finish(run)
                if receipt:
                    self.assertEqual(result["closed"], ["block:review"])
                    cli.assert_called_once()
                else:
                    self.assertTrue(result["skipped"])
                    self.assertFalse(self.finish(run, "--confirm-pane-closed")["skipped"])
                    cli.assert_not_called()

    def test_finish_protects_lead_that_moved_into_review_pane(self):
        run = self.spawn("--effort=high")["run_id"]
        with (mock.patch.object(review.panes, "pane_env", return_value={"REX_BLOCK": "block:review"}),
              mock.patch.object(review.panes, "cli") as cli):
            self.assertTrue(self.finish(run)["skipped"])
            cli.assert_not_called()

    def test_prompt_client_retains_lock_if_launcher_exits(self):
        inherited = []
        def paused(*args, pass_fds):
            fd, = pass_fds
            inherited.append(os.dup(fd))
            raise KeyboardInterrupt
        with (mock.patch.object(review.panes, "prompt_session", side_effect=paused),
              self.assertRaises(KeyboardInterrupt)):
            self.spawn("--effort=high")
        run = review.resolve_run_id(None)
        try:
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                self.finish(run)
        finally:
            os.close(inherited.pop())
        with mock.patch.object(review.panes, "cli", return_value=(0, "", "")):
            self.assertEqual(self.finish(run)["closed"], ["block:review"])

    def test_verdict_after_forced_closure_survives_until_findings_returned(self):
        run = self.spawn("--effort=high")["run_id"]
        rd = review.run_dir_for(run)
        with mock.patch.object(review.panes, "cli", return_value=(0, "", "")):
            self.finish(run)
        (rd / "findings.md").write_text("late findings")
        with contextlib.redirect_stdout(io.StringIO()):
            review.cmd_record_verdict(mock.Mock(run_id=run, nonce=review.load_meta(run)["nonce"],
                                                findings=None, verdict="LGTM", reason="ok"))
        self.assertEqual(review.prune_runs(), [])
        with mock.patch("builtins.print", side_effect=BrokenPipeError), self.assertRaises(BrokenPipeError):
            review.cmd_pickup(mock.Mock(run_id=run))
        self.assertEqual(review.prune_runs(), [])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            review.cmd_pickup(mock.Mock(run_id=run))
        self.assertEqual(json.loads(out.getvalue())["findings"], "late findings")
        self.assertFalse(rd.exists())

    def test_prune_rechecks_expired_run_after_late_verdict_and_skips_busy_writer(self):
        run = self.spawn("--effort=high")["run_id"]
        rd = review.run_dir_for(run)
        with mock.patch.object(review.panes, "cli", return_value=(0, "", "")):
            self.finish(run)
        meta = review.load_meta(run)
        meta["created_at"] = "2000-01-01T00:00:00+00:00"
        review.save_json(rd / "meta.json", meta)
        with review.file_lock(rd / ".verdict.lock"):
            self.assertEqual(review.prune_runs(), [])
        reason = review.prune_reason
        def interleave(directory, now):
            result = reason(directory, now)
            if result == "failed-expired":
                with contextlib.redirect_stdout(io.StringIO()):
                    review.cmd_record_verdict(mock.Mock(run_id=run, nonce=meta["nonce"], findings=None,
                                                        verdict="LGTM", reason="late"))
            return result
        with mock.patch.object(review, "prune_reason", side_effect=interleave):
            self.assertEqual(review.prune_runs(), [])
        self.assertEqual(review.load_verdict(run)["reason"], "late")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            review.cmd_pickup(mock.Mock(run_id=run))
        self.assertEqual(json.loads(out.getvalue())["reason"], "late")
        self.assertFalse(rd.exists())

    def test_timed_wait_retries_busy_verdict_writer(self):
        run = self.spawn("--effort=high")["run_id"]
        rd = review.run_dir_for(run)
        review.save_json(rd / "verdict.json", {"verdict": "LGTM"})
        with (contextlib.ExitStack() as writer, mock.patch.object(review.panes, "cli", return_value=(0, "", "")),
              mock.patch.object(review.time, "sleep", side_effect=lambda _: writer.close()) as pause,
              contextlib.redirect_stdout(io.StringIO()) as out):
            writer.enter_context(review.file_lock(rd / ".verdict.lock"))
            review.cmd_wait(mock.Mock(run_id=run, timeout_ms=1000))
            pause.assert_called_once()
        self.assertEqual(json.loads(out.getvalue())["verdict"], "LGTM")

    def test_herdr_failed_start_can_finish_after_reconnect(self):
        origin = {"HERDR_ENV": "1", "HERDR_PANE_ID": "lead", "HERDR_SOCKET_PATH": "original"}
        def disconnected(binary, env, *args, split_output=None):
            if args[:2] == ("pane", "split"):
                return 0, json.dumps({"result": {"pane": {"pane_id": "review"}}}), ""
            return 1, "", "offline"
        with (mock.patch.object(review.panes, "pane_env", return_value=origin),
              mock.patch.object(review.panes, "open_session_pane", open_pane),
              mock.patch.object(review.panes, "cli", side_effect=disconnected),
              self.assertRaisesRegex(RuntimeError, "retry finish") as error):
            self.spawn("--effort=high")
        rd, = review.root_dir().iterdir()
        self.assertIn(rd.name, str(error.exception))
        meta = review.load_meta(rd.name)
        self.assertEqual((meta["state"], meta["reviewer_pane"]), ("cleanup-pending", "review"))
        later = review.datetime.fromisoformat(meta["created_at"]) + review.BLOCKED_TTL
        self.assertIsNone(review.prune_reason(rd, later))
        args = review.build_parser().parse_args(["finish", "--run-id="+rd.name, "--force"])
        with (mock.patch.object(review.panes, "cli", return_value=(0, "", "")) as cli,
              contextlib.redirect_stdout(io.StringIO()) as out):
            review.cmd_finish(args)
        cli.assert_called_once_with("herdr", origin, "pane", "close", "review")
        self.assertEqual(json.loads(out.getvalue())["closed"], ["review"])
        self.assertEqual(review.load_meta(rd.name)["state"], "closed")

    def test_scope_effort_and_model_reach_session_and_followup(self):
        first = self.spawn("--effort=medium")
        review.save_json(review.run_dir_for(first["run_id"]) / "verdict.json", {"verdict": "BLOCKED"})
        self.configure("other/new-reviewer")
        second = self.spawn("--prev-run-id", first["run_id"])
        self.assertEqual(second["round"], 2)
        self.spawn("--effort=xhigh")
        created = [c.args[2] for c in self.api.call_args_list if c.args[1] == "/api/session"]
        self.assertEqual([(c["agent"], review.panes.model_label(c["model"])) for c in created],
                         [("reviewer", "example/reviewer#medium"), ("reviewer", "example/reviewer#medium"),
                          ("reviewer", "other/new-reviewer#xhigh")])

    def test_investigators_follow_swarm_config_and_chain_override(self):
        self.config.write_text(json.dumps({"agents": {"reviewer": {"model": "example/reviewer"},
                                                     "swarm": {"model": "example/flash#max"}}}))
        def check(run, expected):
            self.assertEqual(run["model"], "example/reviewer#xhigh")
            self.assertEqual(run["swarm_model"], expected)
            prompt = self.api.call_args.args[2]["text"]
            self.assertIn("`review-swarm`", prompt)
            self.assertIn(f"`model={expected}`", prompt)
        first = self.spawn("--effort=xhigh", "--swarm-model=example/other#xhigh")
        check(first, "example/other#xhigh")
        review.save_json(review.run_dir_for(first["run_id"]) / "verdict.json", {"verdict": "BLOCKED"})
        check(self.spawn("--prev-run-id="+first["run_id"]), "example/other#xhigh")
        check(self.spawn("--effort=xhigh"), "example/flash#max")

    def test_reviewer_chooses_investigations_each_round(self):
        first = self.spawn("--effort=xhigh", "--swarm-model=example/flash#max",
                           "--task=Check ownership and routing.")
        prompt = self.api.call_args.args[2]["text"]
        self.assertIn("Check ownership and routing.", prompt)
        decision = "You are the review lead. After reading the diff, decide the investigator count and assignments"
        self.assertIn(decision, prompt)
        review.save_json(review.run_dir_for(first["run_id"]) / "verdict.json", {"verdict": "BLOCKED"})
        second = self.spawn("--prev-run-id="+first["run_id"], "--task=Verify the recovery fix.")
        prompt = self.api.call_args.args[2]["text"]
        self.assertIn(decision, prompt)
        self.assertIn("Verify the recovery fix.", prompt)
        self.assertNotIn("Check ownership and routing.", prompt)
        self.assertEqual(second["swarm_model"], first["swarm_model"])

    def test_existing_chain_picks_up_new_swarm_default(self):
        first = self.spawn("--effort=high")
        self.assertIn("without delegation", self.api.call_args.args[2]["text"])
        rd = review.run_dir_for(first["run_id"])
        old = review.load_meta(first["run_id"])
        review.save_json(rd / "verdict.json", {"verdict": "BLOCKED"})
        self.config.write_text(json.dumps({"agents": {"reviewer": {"model": "example/reviewer"},
                                                     "swarm": {"model": "example/flash#max"}}}))
        self.assertEqual(self.spawn("--prev-run-id="+first["run_id"])["swarm_model"], "example/flash#max")
        old.pop("swarm_model")
        review.save_json(rd / "meta.json", old)
        self.assertEqual(self.spawn("--prev-run-id="+first["run_id"])["swarm_model"], "example/flash#max")

    def test_extend_blocked_chain_and_enforce_new_limit(self):
        self.assertEqual(self.spawn("--effort=high")["max_rounds"], 16)
        run = self.spawn("--effort=xhigh", "--max-rounds=8")
        for number in range(2, 18):
            review.save_json(review.run_dir_for(run["run_id"]) / "verdict.json", {"verdict": "BLOCKED"})
            flags = ["--prev-run-id", run["run_id"]]
            if number in (9, 17):
                with self.assertRaisesRegex(RuntimeError, "round cap reached"):
                    self.spawn(*flags)
                if number == 17:
                    break
                flags.append("--max-rounds=16")
            run = self.spawn(*flags)
            self.assertEqual((run["round"], run["max_rounds"]), (number, 8 if number <= 8 else 16))

    def test_explicit_override_is_local(self):
        self.assertEqual(self.spawn("--model=other/special", "--effort=low")["model"], "other/special#low")
        self.assertEqual(self.spawn("--effort=max")["model"], "example/reviewer#max")

    def test_missing_effort_and_disabled_models_never_start_a_session(self):
        with self.assertRaisesRegex(RuntimeError, "choose --effort"):
            self.spawn()
        for model in ("opus", "claude-agent/opus", "other/claude-opus-5-5"):
            with self.subTest(model=model), self.assertRaisesRegex(RuntimeError, "Opus is disabled"):
                self.spawn("--effort=high", f"--model={model}")
        self.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
