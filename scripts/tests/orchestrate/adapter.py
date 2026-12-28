"""Exercise the OpenCode-specific lifecycle using the shared fixture and real subprocesses."""
import contextlib
import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

import test_orchestrate as shared


class Adapter(shared.PaneCase):
    script = "orchestrate.py"
    plan = shared.Orchestrate.plan
    cut_off = shared.Orchestrate.cut_off
    worker_metas = shared.Orchestrate.worker_metas
    work = shared.Orchestrate.work

    def setUp(self):
        super().setUp()
        self.env["ORCHESTRATE_HOME"] = str(self.tmp / "orch")

    def worker(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(shared.SCRIPTS / "worker-pane.py"), *args],
                                env=self.env, cwd=self.repo, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return json.loads(result.stdout)

    def test_parallel_standalone_spawns_reserve_one_slot(self):
        # Both launchers pass the initial admission check before either publishes.
        code = """
import fcntl, os, runpy, sys
from pathlib import Path
_, script, gate, *args = sys.argv
sys.argv = [script, *args]
core = runpy.run_path(script)["core"]
snapshot = core.snapshot_tree
def pause(*args):
    result = snapshot(*args)
    with open(gate) as lock:
        Path(f"{gate}.{os.getpid()}").touch()
        fcntl.flock(lock, fcntl.LOCK_SH)
    return result
core.snapshot_tree = pause
core.main()
"""
        gate = self.tmp / "admission"
        with gate.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            procs = [subprocess.Popen([sys.executable, "-c", code, str(shared.SCRIPTS / "worker-pane.py"),
                                      str(gate), "spawn", "--brief=test", "--check=true", "--max-active=1"],
                                     env=self.env, cwd=self.repo, stdout=subprocess.PIPE, text=True) for _ in range(2)]
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not all(Path(f"{gate}.{p.pid}").exists() for p in procs):
                time.sleep(0.02)
            ready = all(Path(f"{gate}.{p.pid}").exists() for p in procs)
        results = [json.loads(p.communicate(timeout=30)[0]) for p in procs]
        self.assertTrue(ready)
        self.assertEqual(sum(p.returncode == 0 for p in procs), 1)
        error, = [r["error"] for r in results if "error" in r]
        self.assertIn("cap is 1", error)
        self.assertEqual(len(self.worker_metas()), 1)
        self.assertEqual(len(json.loads((self.tmp / "rex.json").read_text())["sessions"]), 1)

    def test_manual_cleanup_unblocks_malformed_split(self):
        self.env["FAKE_MALFORMED_SPLIT"] = "1"
        self.assertIn("uncertain spawn", self.refused("start", self.plan("malformed", {"id": "a"})))
        meta, = self.worker_metas()
        rid = "--run-id=" + meta["run_id"]
        self.assertIn("recovery incomplete", self.refused("status"))
        self.assertIn("confirm-pane-closed", self.worker("pickup", rid, "--force", ok=False)["error"])
        self.confirm_missing_split(rid)
        del self.env["FAKE_MALFORMED_SPLIT"]
        self.run_script("status")
        self.assertEqual(len(self.run_script("spawn")["spawned"]), 1)

    def confirm_missing_split(self, rid):
        server = self.tmp / "rex.json"
        data = json.loads(server.read_text())
        pane, = data["panes"].values()
        pane["closed"] = True
        server.write_text(json.dumps(data))
        self.worker("pickup", rid, "--force", "--confirm-pane-closed")

    def test_prompt_child_keeps_pickup_out_after_launcher_dies(self):
        gate = self.tmp / "hold"
        gate.touch()
        self.env["FAKE_PROMPT_HOLD"] = str(gate)
        try:
            with mock.patch.object(self, "script", "worker-pane.py"):
                self.cut_off("spawn", "--brief=x", "--check=true", when=Path(f"{gate}.reached").exists)
            row, = self.worker("list")["runs"]
            rid = "--run-id=" + row["run_id"]
            self.assertIn("in progress", self.worker("pickup", rid, "--force", ok=False)["error"])
            meta, = self.worker_metas()
            self.assertEqual(meta["state"], "starting")
        finally:
            gate.unlink()
        with (self.tmp / "worker" / row["run_id"] / ".worker.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        def busy():
            return json.loads((self.tmp / "rex.json").read_text())["sessions"][meta["worker_session"]]["busy"]
        self.assertTrue(busy())
        self.assertEqual(self.worker("pickup", rid, "--force")["disposition"], "forced")
        self.assertFalse(busy())
        self.assertEqual(self.worker_metas()[0]["state"], "closed")

    def test_check_keeps_lock_after_pickup_dies(self):
        gate = self.tmp / "check"
        self.env["CHECK_GATE"] = str(gate)
        code = ("import fcntl,os,pathlib; p=pathlib.Path(os.environ['CHECK_GATE']); "
                "f=p.open(); p.with_suffix('.reached').touch(); fcntl.flock(f,fcntl.LOCK_SH); "
                "print('check completed')")
        check = shlex.join([sys.executable, "-c", code])
        run = self.worker("spawn", "--brief=x", "--check="+check)["run_id"]
        self.work(run, {})
        retry = ("spawn", "--retry-of="+run, "--reason=verify")
        with gate.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(self, "script", "worker-pane.py"):
                self.cut_off("pickup", "--run-id="+run, when=gate.with_suffix(".reached").exists)
            self.assertIn("in progress", self.worker("pickup", "--run-id="+run, ok=False)["error"])
            self.assertIn("in progress", self.worker(*retry, ok=False)["error"])
        with (self.tmp / "worker" / run / ".worker.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertIn("incomplete", self.worker(*retry, ok=False)["error"])
        self.assertEqual(self.worker("pickup", "--run-id="+run)["check"]["output"], "check completed")
        self.assertTrue(self.worker(*retry)["prompt_sent"])

    def test_standalone_uncertain_delivery_survives_pickup(self):
        self.env["FAKE_NO_POST"] = "1"
        run = self.worker("spawn", "--brief=x", "--check=true")
        self.assertFalse(run["prompt_sent"])
        rid = "--run-id=" + run["run_id"]
        row, = self.worker("list")["runs"]
        pending = self.worker("pickup", rid)
        self.assertEqual((pending["disposition"], pending["agent_status"]), ("pending", "idle"))
        for item in (row, pending):
            self.assertEqual(item["state"], "delivery-unknown")
            self.assertIn("Do not resend", item["hint"])
        self.worker("pickup", rid, "--force")
        self.assertEqual(self.worker("list")["runs"][0]["state"], "closed")

    def test_handoff_of_interrupted_closed_pickup(self):
        self.run_script("start", self.plan("handoff", {"id": "a"}))
        meta, = self.worker_metas()
        run = meta["run_id"]
        self.work(run, {"a/value": "42"})
        # Durable state after shutdown and before pickup records changes.
        path = self.tmp / "worker" / run / "meta.json"
        closed = json.loads(path.read_text())
        closed.update(state="closed", closed_at=closed["created_at"])
        path.write_text(json.dumps(closed))
        server = self.tmp / "rex.json"
        data = json.loads(server.read_text())
        data["dead"].append("block:lead")
        data["panes"][meta["worker_pane"]]["closed"] = True
        data["sessions"][meta["worker_session"]]["busy"] = False
        server.write_text(json.dumps(data))
        self.env["OPENCODE_SESSION_ID"] = "ses_lead2"
        self.run_script("status")
        self.assertEqual(self.worker_metas()[0]["coordinator_session"], "ses_lead2")
        data["dead"].remove("block:lead")
        server.write_text(json.dumps(data))
        self.env["FAKE_PROBE_ERROR"] = meta["worker_pane"]
        review = self.run_script("review", "--task=a")
        self.assertEqual(review["changed_files"], ["a/value"])
        self.assertEqual(review["worker_claims"]["status"], "DONE")
        self.assertEqual(self.worker_metas()[0]["closed_at"], closed["closed_at"])
        self.assertTrue((path.parent / "pickup-complete").exists())

    def test_interrupted_forced_review(self):
        self.run_script("start", self.plan("forced", {"id": "a"}))
        meta, = self.worker_metas()
        rid = "--run-id=" + meta["run_id"]
        changed = Path(meta["cwd"]) / "a/value"
        changed.parent.mkdir(exist_ok=True)
        changed.write_text("partial work")
        self.worker("pickup", rid, "--force")
        self.assertIn("no report", str(self.run_script("status")["next"]))
        watch = self.run_script("watch", "--max-minutes=0.05", "--interval=0.01", ok=False)
        self.assertIn("no report", watch["watch"])
        self.assertIn("--force", watch["next"][0])
        self.assertEqual(self.worker("pickup", rid)["disposition"], "forced")
        review = self.run_script("review", rid)
        self.assertEqual(review["worker_claims"]["status"], "FORCED")
        self.assertEqual(review["changed_files"], ["a/value"])

    def test_offline_recovery_retains_split_until_status_can_close_it(self):
        self.env["FAKE_NO_POST"] = "1"
        self.run_script("start", self.plan("offline", {"id": "a"}))
        meta, = self.worker_metas()
        # Replay the durable state at the first starting save, before start_agent.
        path = next((self.tmp / "orch").glob("*/state.json"))
        state = json.loads(path.read_text())
        task = state["tasks"]["a"]
        start = task["attempts"].pop()
        task.update(status="planned", spawning={k: start[k] for k in ("n", "base", "model", "effort")})
        path.write_text(json.dumps(state))
        meta.pop("worker_session")
        meta["state"] = "starting"
        rd = self.tmp / "worker" / meta["run_id"]
        (rd / "meta.json").write_text(json.dumps(meta))
        (rd / "delivery-unknown").unlink()
        del self.env["FAKE_NO_POST"]
        self.env["FAKE_PROBE_ERROR"] = meta["worker_pane"]
        self.assertIn("recovery incomplete", self.refused("spawn"))
        self.assertEqual(json.loads(path.read_text())["tasks"]["a"], task)
        self.assertTrue(Path(meta["cwd"]).is_dir())
        self.assertFalse(self.pane(meta["worker_pane"])["closed"])
        del self.env["FAKE_PROBE_ERROR"]
        self.run_script("status")
        self.assertTrue(self.pane(meta["worker_pane"])["closed"])
        self.assertFalse(rd.exists())
        self.assertFalse(Path(meta["cwd"]).exists())
        self.assertEqual(len(self.run_script("spawn")["spawned"]), 1)

    def test_only_launcher_dies_during_split(self):
        self.interrupt_split("FAKE_SPLIT_GATE")

    def test_launcher_dies_after_pane_creation_before_id_returns(self):
        self.interrupt_split("FAKE_CREATED_GATE")

    def test_split_client_dies_before_printing_id(self):
        self.interrupt_split("FAKE_CREATED_GATE", interrupt=True, launcher_alive=True)

    def test_split_client_and_launcher_die_before_printing_id(self):
        self.interrupt_split("FAKE_CREATED_GATE", interrupt=True)

    def test_split_client_exits_nonzero_after_creation(self):
        self.interrupt_split("FAKE_CREATED_GATE", interrupt=True, launcher_alive=True, lost_response=True)

    def interrupt_split(self, phase, interrupt=False, launcher_alive=False, lost_response=False):
        gate = self.tmp / "split"
        parent = Path(f"{gate}.parent")
        self.env[phase] = str(gate)
        failure = "FAKE_LOST_SPLIT" if lost_response else "FAKE_INTERRUPT_SPLIT"
        if interrupt:
            self.env[failure] = "1"
        with gate.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = subprocess.Popen([sys.executable, str(shared.SCRIPTS / self.script), "start",
                                     str(self.plan("interrupted", {"id": "a"}))],
                                    cwd=self.repo, env=self.env, stdout=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 20
            while not parent.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            launcher = int(parent.read_text())
            self.assertEqual(int(subprocess.check_output(["ps", "-o", "ppid=", "-p", str(launcher)])), proc.pid)
            if not launcher_alive:
                os.kill(launcher, signal.SIGKILL)
                out, _ = proc.communicate(timeout=30)
                if phase == "FAKE_CREATED_GATE":
                    meta, = self.worker_metas()
                    result = self.worker("pickup", "--run-id="+meta["run_id"], "--force", ok=False)
                    self.assertIn("in progress", result["error"])
                    self.assertFalse(self.pane("block:fake-1")["closed"])
                    self.assertIn("recovery incomplete", self.refused("status"))
        if launcher_alive:
            out, _ = proc.communicate(timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("uncertain spawn", json.loads(out)["error"])
        meta, = self.worker_metas()
        self.assertEqual(meta["state"], "spawning")
        self.assertTrue(Path(meta["cwd"]).is_dir())
        with (self.tmp / "worker" / meta["run_id"] / ".worker.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        if interrupt or phase == "FAKE_SPLIT_GATE":
            self.assertIn("recovery incomplete", self.refused("status"))
            self.assertTrue(Path(meta["cwd"]).is_dir())
            rid = "--run-id=" + meta["run_id"]
            if interrupt:
                self.assertFalse(self.pane("block:fake-1")["closed"])
                self.confirm_missing_split(rid)
                del self.env[failure]
            else:
                self.assertEqual(json.loads((self.tmp / "rex.json").read_text())["panes"], {})
                self.worker("pickup", rid, "--force", "--confirm-pane-closed")
        self.run_script("status")
        if phase == "FAKE_CREATED_GATE":
            self.assertTrue(self.pane("block:fake-1")["closed"])
        self.assertEqual(self.worker_metas(), [])
        self.assertFalse(Path(meta["cwd"]).exists())
        del self.env[phase]
        self.assertEqual(len(self.run_script("spawn")["spawned"]), 1)

    def test_surviving_launcher_owns_tree_until_published(self):
        gate = self.tmp / "catalog"
        self.env["FAKE_CATALOG_HOLD"] = str(gate)
        with gate.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.cut_off("start", self.plan("held", {"id": "a"}), when=Path(f"{gate}.reached").exists)
            self.assertEqual(self.worker_metas(), [])
            state = json.loads(next((self.tmp / "orch").glob("*/state.json")).read_text())
            @contextlib.contextmanager
            def nonblocking(path):
                with path.open() as launch:
                    fcntl.flock(launch, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    yield
            with (mock.patch.object(shared.orch, "locked", nonblocking),
                  mock.patch.object(shared.orch, "remove_task_tree") as remove,
                  self.assertRaises(BlockingIOError)):
                shared.orch.recover_spawn(state, state["tasks"]["a"])
            remove.assert_not_called()
            recovery = subprocess.Popen([sys.executable, str(shared.SCRIPTS / self.script), "spawn"],
                                        cwd=self.repo, env=self.env, stdout=subprocess.PIPE, text=True)
        out, _ = recovery.communicate(timeout=30)
        self.assertEqual(recovery.returncode, 0, out)
        result = json.loads(out)
        self.assertEqual(result["spawned"], [])
        meta, = self.worker_metas()
        self.assertEqual(result["tasks"][0]["run_id"], meta["run_id"])
        log = next((self.tmp / "orch").glob("*/log.md")).read_text()
        self.assertIn(f"recovered {meta['model']}/{meta['effort']} run {meta['run_id']}", log)
        self.assertTrue(Path(meta["cwd"]).is_dir())

    def test_lost_prompt_reconciles_clean_worktree(self):
        self.env["FAKE_LOST_POST"] = "1"
        self.run_script("start", self.plan("lost", {"id": "a"}))
        meta, = self.worker_metas()
        self.assertEqual(meta["state"], "working")
        self.assertEqual(self.git("-C", meta["cwd"], "status", "--porcelain"), "")
        task, = self.run_script("status")["tasks"]
        self.assertEqual((task["run_id"], task["worker"]), (meta["run_id"], "working"))
        self.assertTrue(Path(meta["cwd"]).is_dir())
        server = self.tmp / "rex.json"
        data = json.loads(server.read_text())
        data["dead"].append("block:lead")
        server.write_text(json.dumps(data))
        self.env["OPENCODE_SESSION_ID"] = "ses_lead2"
        self.run_script("status")
        self.work(meta["run_id"], {"a/value": "42"})
        self.assertEqual(json.loads(server.read_text())["sent"][-1]["to"], "block:lead2")

    def test_live_owner_protects_dirty_tree(self):
        self.run_script("start", self.plan("owner", {"id": "a"}, {"id": "b"}, panes=1))
        meta, = self.worker_metas()
        dirty = Path(meta["cwd"]) / "unfinished"
        dirty.write_text("work in progress")
        path = next((self.tmp / "orch").glob("*/state.json"))
        before = path.read_bytes()
        self.env["OPENCODE_SESSION_ID"] = "ses_lead2"
        self.env["FAKE_PROBE_ERROR"] = "block:lead"
        pickup = ("pickup", "--run-id="+meta["run_id"], "--force")
        self.assertIn("cannot verify", self.worker(*pickup, ok=False)["error"])
        self.assertIn("cannot verify", self.refused("abort", "--discard"))
        self.assertEqual(path.read_bytes(), before)
        del self.env["FAKE_PROBE_ERROR"]
        self.assertIn("owns this worker", self.worker(*pickup, ok=False)["error"])
        self.assertFalse(json.loads((self.tmp / "rex.json").read_text())["panes"][meta["worker_pane"]]["closed"])
        for args in (("reject", "--task=a", "--same-tier", "--reason=test"),
                     ("abort", "--discard"), ("spawn", "--panes=2")):
            self.assertIn("owns this run", self.refused(*args))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(dirty.read_text(), "work in progress")
            self.assertEqual(self.worker_metas(), [meta])
            self.assertTrue(json.loads((self.tmp / "rex.json").read_text())["sessions"][meta["worker_session"]]["busy"])

    def test_pinned_helium_uses_automatic_lead_effort_on_escalation(self):
        model = "google-ai-plan/gemini-helium"
        task = {"id": "a", "tier": 4, "why": "check pinned escalation", "model": model}
        first = self.run_script("start", self.plan("pinned", task))
        self.assertEqual(first["spawned"][0]["model"], model + "/xhigh")
        retry = self.run_script("reject", "--task=a", "--escalate", "--reason=test")
        self.assertEqual(retry["spawned"][0]["model"], model + "/xhigh")
        server = json.loads((self.tmp / "rex.json").read_text())
        self.assertEqual([s["model"]["variant"] for s in server["sessions"].values()], ["xhigh", "xhigh"])

    def test_lead_tier_uses_the_worktree_catalog(self):
        for where, expected in (("worker", "high"), ("caller", "xhigh")):
            self.env["FAKE_SMALL_CATALOG"] = where
            task = {"id": "a", "tier": 4, "why": "exercise lead routing"}
            result = self.run_script("start", self.plan(where, task))
            self.assertEqual(result["tasks"][0]["model"], f"openai/gpt-6.3-astra/{expected}")
            self.assertEqual(result["spawned"][0]["model"], result["tasks"][0]["model"])
            meta, = self.worker_metas()
            server = json.loads((self.tmp / "rex.json").read_text())
            self.assertEqual(server["sessions"][meta["worker_session"]]["model"]["variant"], expected)
            self.assertIn(f"spawn attempt 1 openai/gpt-6.3-astra/{expected} run {meta['run_id']}",
                          Path(result["log"]).read_text())
            self.run_script("abort", "--discard")

    def test_closed_review_survives_standalone_pruning(self):
        self.run_script("start", self.plan("aging", {"id": "a"}))
        meta, = self.worker_metas()
        self.work(meta["run_id"], {"a/value": "42"})
        self.run_script("review", "--task=a")
        path = self.tmp / "worker" / meta["run_id"] / "meta.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), closed_at="2000-01-01T00:00:00+00:00")))
        self.run_script("plan", self.plan("aging", {"id": "b"}))
        self.assertTrue(path.exists())
        self.assertEqual(self.run_script("drop", "--task=a", "--reason=test")["dropped"], "a")

    def test_pending_review_loses_connectivity_on_second_probe(self):
        self.run_script("start", self.plan("offline", {"id": "a"}))
        self.env["FAKE_LOSE_SECOND_PROBE"] = "1"
        result = self.run_script("review", "--task=a")
        self.assertTrue(result["pending"])
        self.assertEqual(result["worker"], "unknown")
        self.assertEqual(result["next"], ["restore connectivity and check status before cleanup"])
        del self.env["FAKE_LOSE_SECOND_PROBE"]
        self.assertEqual(self.run_script("status")["tasks"][0]["worker"], "working")

    def test_closed_pane_does_not_stop_server(self):
        self.run_script("start", self.plan("session", {"id": "a"}, {"id": "b"}, panes=1))
        meta, = self.worker_metas()
        server = self.tmp / "rex.json"
        data = json.loads(server.read_text())
        data["panes"][meta["worker_pane"]]["closed"] = True
        server.write_text(json.dumps(data))
        self.assertEqual(self.run_script("status")["tasks"][0]["worker"], "working")
        result = self.run_script("spawn", "--panes=2")
        self.assertEqual([row["task"] for row in result["spawned"]], ["b"])
        data = json.loads(server.read_text())
        self.assertTrue(data["sessions"][meta["worker_session"]]["busy"])
        self.assertEqual(data["panes"]["block:fake-2"]["anchor"], "block:lead")
        self.run_script("abort", "--discard")
        self.assertFalse(json.loads(server.read_text())["sessions"][meta["worker_session"]]["busy"])

    def test_report_does_not_prove_session_stopped(self):
        self.run_script("start", self.plan("busy", {"id": "a"}))
        meta, = self.worker_metas()
        tree = self.work(meta["run_id"], {"a/value": "42"})
        self.env["FAKE_STILL_RUNNING"] = "1"
        self.assertIn("cannot confirm", self.refused("review", "--task=a"))
        self.assertEqual(self.worker_metas()[0]["state"], "reported")
        self.assertTrue(tree.is_dir())
        self.assertEqual(self.run_script("drop", "--task=a", "--reason=test")["dropped"], "a")
        self.assertFalse(tree.exists())
        self.assertFalse(json.loads((self.tmp / "rex.json").read_text())["sessions"][meta["worker_session"]]["busy"])

    def test_automatic_and_explicit_efforts(self):
        task = {"id": "a", "model": "opencode/plain", "tier": 2}
        result = self.run_script("start", self.plan("variantless", task))
        self.assertEqual(result["tasks"][0]["model"], "opencode/plain/default")
        meta, = self.worker_metas()
        self.assertEqual(meta["effort"], "default")
        self.assertIn("spawn attempt 1 opencode/plain/default run", Path(result["log"]).read_text())
        server = json.loads((self.tmp / "rex.json").read_text())
        self.assertEqual(server["sessions"][meta["worker_session"]]["model"],
                         {"providerID": "opencode", "id": "plain"})
        self.run_script("abort", "--discard")
        failed = self.run_script("start", self.plan("pinned", dict(task, effort="max")))
        self.assertIn("no effort variants", failed["failed"]["error"])
        self.assertNotIn("note", failed["failed"])


if __name__ == "__main__":
    unittest.main()
