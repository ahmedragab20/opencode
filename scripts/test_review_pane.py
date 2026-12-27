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
