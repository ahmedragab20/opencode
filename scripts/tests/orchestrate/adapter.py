"""Exercise the OpenCode-specific lifecycle using the shared fixture and real subprocesses."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

import test_orchestrate as shared
from qa_fixture import approve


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

    def test_scratch_cleans_installs_and_temp_on_success_and_failure(self):
        out = self.run_script("start", self.plan("scratch", {"id": "a"}), "--hold")
        head = out["qa"]["head"]
        self.write("app.txt", "local edits")
        script = """
import json, os, sys, tempfile
from pathlib import Path
tmp = Path(tempfile.gettempdir())
Path("node_modules").mkdir()
(tmp / "build").write_text("generated")
report = [os.environ["ORCH_HEAD"], Path("app.txt").read_text(), str(Path.cwd()), str(tmp)]
(Path(os.environ["ORCH_EVIDENCE"]) / "report.json").write_text(json.dumps(report))
sys.exit(int(sys.argv[1]))
"""
        self.env["OPENCODE_SESSION_ID"] = "ses_verifier"
        for code in (0, 7):
            result = self.run_script("scratch", "--head", head, "--", sys.executable, "-c", script, code,
                                     ok=not code)
            self.assertEqual(result["exit"], code)
            report = json.loads((Path(result["evidence"]) / "report.json").read_text())
            self.assertEqual(report[:2], [head, "one\n"])
            for path in report[2:]:
                self.assertFalse(Path(path).exists())
        self.assertIn("stale", self.refused("scratch", "--head", "old", "--", "true"))
        self.assertEqual((self.repo / "app.txt").read_text(), "local edits")
        self.assertNotIn("orch-task/", self.git("branch"))

    def test_killed_scratch_runner_keeps_verifier_live_until_abort_can_clean(self):
        start = self.run_script("start", self.plan("lease", {"id": "a"}), "--hold")
        rd = self.tmp / "orch" / start["run"]
        other = rd / (".scratch-" + "b" * 24)
        other.mkdir()
        (other / "data").touch()
        gate, ready = self.tmp / "gate", self.tmp / "ready"
        script = """
import fcntl, sys
from pathlib import Path
with open(sys.argv[1]) as lock:
    Path(sys.argv[2]).write_text(str(Path.cwd().parent))
    fcntl.flock(lock, fcntl.LOCK_SH)
"""
        with gate.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.cut_off("scratch", "--head", start["qa"]["head"], "--", sys.executable, "-c", script,
                         str(gate), str(ready), when=lambda: ready.exists() and ready.stat().st_size > 0)
            owned = Path(ready.read_text())
            self.assertEqual(owned.parent, rd)
            self.assertIn("still in use", self.refused("abort"))
            self.assertTrue(owned.is_dir())
        # Wait for the surviving verifier's lease to close, with a bounded timeout.
        subprocess.run([sys.executable, "-c", "import fcntl,sys; fcntl.flock(open(sys.argv[1]), fcntl.LOCK_EX)",
                        str(rd / ".scratch.lock")], check=True, timeout=10)
        self.run_script("abort")
        self.assertFalse(owned.exists())
        self.assertFalse(owned.with_suffix(".owned").exists())
        self.assertTrue((other / "data").exists())

    def test_burst_isolation_handoff_and_qa(self):
        tasks = [{"id": k, "phase": k, "check": f"test -s {k}/value"} for k in "abc"]
        start = self.run_script("start", self.plan("burst", *tasks))
        rows = start["tasks"]
        self.assertEqual(len({r["worktree"] for r in rows}), 3)
        for row in rows:
            self.assertEqual(row["branch"], f"orch-task/burst/{row['id']}")
            self.assertEqual(self.git("-C", row["worktree"], "branch", "--show-current").strip(), row["branch"])
        # Release reporting workers and lead commands together, as during a burst of wake-ups.
        gate = threading.Barrier(len(rows) + 8, timeout=30)
        def report(row):
            gate.wait()
            self.work(row["run_id"], {row["id"] + "/value": "ok\n"})
        def jot(i):
            gate.wait()
            return self.run_script("jot", "--todo", f"item {i}")["run"]
        with ThreadPoolExecutor(max_workers=gate.parties) as pool:
            reports = [pool.submit(report, row) for row in rows]
            self.assertEqual(set(pool.map(jot, range(8))), {start["run"]})
            for future in reports:
                future.result()
        watch = self.run_script("watch", "--interval=.1", "--max-minutes=.1")
        self.assertEqual(watch["reports"], [r["run_id"] for r in rows])
        result = self.run_script("jot", "--decision", "keep contracts stable", "--next", "review a")
        self.assertEqual(set(result["jot"]["todos"].values()), {f"item {i}" for i in range(8)})
        server = self.tmp / "rex.json"
        data = json.loads(server.read_text())
        data["dead"].append("block:lead")
        server.write_text(json.dumps(data))
        self.env["OPENCODE_SESSION_ID"] = "ses_lead2"
        self.assertEqual(self.run_script("status")["jot"], result["jot"])
        for row in rows:
            self.run_script("review", "--run-id", row["run_id"])
            self.run_script("accept", "--task", row["id"], "-m", "feat: add value")
        self.assertIn("independent PASS", self.refused("finish"))
        self.assertIn("independent", self.refused("qa", "--task=a", "--result=PASS", "--head",
                      self.git("rev-parse", "HEAD").strip(), "--by=ses_lead", "--evidence=old lead"))
        approve(self.run_script, finish=False)
        self.assertIn("resolved todos", self.refused("finish"))
        for i in result["jot"]["todos"]:
            self.run_script("jot", "--resolve", i)
        self.assertEqual(self.run_script("finish")["qa"]["need_lgtm"], [])
        self.assertIn("keep contracts stable", Path(result["jot"]["path"]).read_text())

    def test_evidence_is_current_and_independent(self):
        self.run_script("start", self.plan("proof", {"id": "a"}), "--hold")
        checks = self.run_script("done", "--task=a")["qa"]
        args = ["qa", "--head", checks["head"], "--evidence", "tested installed CLI"]
        phase = ["--phase=main", "--base", checks["base"], "--model=example/reviewer#max", "--result=LGTM"]
        self.assertIn("PASS", self.refused(*args, *phase, "--by=reviewer"))
        self.assertIn("independent", self.refused(*args, "--task=a", "--by=ses_lead", "--result=PASS"))
        self.run_script(*args, "--task=a", "--by=tester", "--result=PASS")
        self.assertIn("separate", self.refused(*args, *phase, "--by=tester"))
        self.run_script(*args, *phase, "--by=reviewer")
        self.run_script(*args, "--task=a", "--by=tester", "--result=FAIL")
        self.assertIn("independent PASS", self.refused("finish"))
        approve(self.run_script, finish=False)
        self.run_script("plan", self.plan("proof", goal="updated acceptance criteria"))
        self.assertIn("independent PASS", self.refused("finish"))
        approve(self.run_script, finish=False)
        self.write("app.txt", "changed\n")
        self.git("commit", "-qam", "feat: change integration")
        self.assertIn("stale", self.refused(*args, *phase, "--by=reviewer"))
        self.assertIn("independent PASS", self.refused("finish"))
        self.assertEqual(approve(self.run_script)["qa"]["need_pass"], [])

    def test_recover_merge_before_status_save(self):
        out = self.run_script("start", self.plan("merge", {"id": "a", "check": "test -s a/value"}))
        rid = out["spawned"][0]["run_id"]
        tree = self.work(rid, {"a/value": "ok\n"})
        self.run_script("review", "--run-id", rid)
        self.git("-C", str(tree), "commit", "-qm", "feat: value")
        tip = self.git("-C", str(tree), "rev-parse", "HEAD").strip()
        path = next((self.tmp / "orch").glob("*/state.json"))
        state = json.loads(path.read_text())
        state["tasks"]["a"]["candidate"] = {"sha": tip, "run_id": rid}
        path.write_text(json.dumps(state))
        self.assertEqual(self.run_script("status")["tasks"][0]["status"], "review")
        self.git("merge", "--ff-only", tip)
        result = self.run_script("status")
        self.assertEqual(result["tasks"][0]["status"], "merged")
        self.assertFalse(tree.exists())
        self.assertEqual(result["qa"]["need_pass"], ["a"])

    def test_finish_resumes_after_branch_deletion(self):
        self.git("switch", "-qc", "feature")
        self.run_script("start", self.plan("recover", {"id": "a"}), "--hold")
        self.write("app.txt", "updated\n")
        self.git("commit", "-qam", "feat: update")
        self.run_script("done", "--task=a")
        approve(self.run_script, finish=False)
        # Simulate a cleanup error after landing: replace a disposable check log with a directory.
        folder = next((self.tmp / "orch").glob("*/state.json")).parent
        blocker = folder / "extra.check.log"
        blocker.mkdir()
        p = subprocess.run([sys.executable, str(shared.SCRIPTS / self.script), "finish"], cwd=self.repo,
                           env=self.env, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("orch/recover", self.git("branch"))
        landing = self.run_script("status")["landing"]
        self.assertEqual(landing["stage"], "cleanup")
        self.assertIn("landing in progress", self.refused("abort"))
        self.write("app.txt", "later work\n")
        self.git("commit", "-qam", "feat: separate later work")
        newer = self.git("rev-parse", "HEAD").strip()
        blocker.rmdir()
        result = self.run_script("finish")
        self.assertEqual(result["landed"]["branch"], "feature")
        self.assertEqual(result["qa"]["head"], landing["head"])
        self.assertTrue(result["moved_after_landing"])
        self.assertEqual(result["destination_head"], newer)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), newer)
        self.assertEqual((folder / "log.md").read_text().count("## Result"), 1)

    def test_index_change_cancelled_in_worktree_blocks_qa_and_finish(self):
        self.run_script("start", self.plan("dirty", {"id": "a"}), "--hold")
        checks = self.run_script("done", "--task=a")["qa"]
        approve(self.run_script, finish=False)
        self.write("pending.txt", "pending\n")
        self.git("add", "pending.txt")
        (self.repo / "pending.txt").unlink()
        self.assertEqual(self.git("diff", "HEAD"), "")
        self.assertIn("clean tracked", self.refused("qa", "--task=a", "--by=tester", "--result=PASS",
                                                   "--head", checks["head"], "--evidence=retest"))
        self.assertIn("clean tracked", self.refused("finish"))
        self.assertEqual(self.git("show", ":pending.txt"), "pending\n")

    def test_abort_resumes_after_empty_branch_deletion(self):
        result = self.run_script("start", self.plan("empty", {"id": "a"}), "--hold")
        blocker = Path(result["log"]).parent / "extra.check.log"
        blocker.mkdir()
        self.assertIn("progress saved", self.refused("abort"))
        self.assertNotIn("orch/empty", self.git("branch"))
        self.assertEqual(self.run_script("status")["aborting"]["stage"], "cleanup")
        self.assertIn("abort in progress", self.refused("spawn"))
        blocker.rmdir()
        self.assertEqual(self.run_script("abort")["aborted"], result["run"])
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")
        self.assertIn("no active", self.refused("status"))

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
