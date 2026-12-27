// pane-registry: record which herdr/Rex pane is showing each opencode session.
//
// Shell commands run inside the background server, whose environment belongs to
// whichever pane started the server — not the pane the session is shown in. The
// TUI process does carry the right REX_*/HERDR_* vars, so it writes them to
// <state>/opencode/pane-registry/<sessionID>.json for scripts/review-pane.py and
// scripts/worker-pane.py to look up by $OPENCODE_SESSION_ID.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const KEYS = ["REX_SERVER", "REX_BLOCK", "HERDR_ENV", "HERDR_PANE_ID", "HERDR_SOCKET_PATH"];
const POLL_MS = 250;

function registryDir() {
  const state = process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state");
  return path.join(state, "opencode", "pane-registry");
}

function entryPath(sessionID) {
  return path.join(registryDir(), `${sessionID}.json`);
}

function write(sessionID, env) {
  try {
    fs.mkdirSync(registryDir(), { recursive: true });
    const file = entryPath(sessionID);
    const tmp = `${file}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify({ session_id: sessionID, pid: process.pid, env, updated_at: new Date().toISOString() }));
    fs.renameSync(tmp, file);
  } catch {}
}

function remove(sessionID) {
  // Only drop the entry if this TUI still owns it; another pane may have taken over.
  try {
    const file = entryPath(sessionID);
    if (JSON.parse(fs.readFileSync(file, "utf8")).pid === process.pid) fs.unlinkSync(file);
  } catch {}
}

// OpenCode 2 TUI entry: returns its dispose function.
function setup(api) {
  const env = Object.fromEntries(KEYS.filter((k) => process.env[k]).map((k) => [k, process.env[k]]));
  if (!env.REX_BLOCK && !env.HERDR_PANE_ID) return;

  let current;
  const sync = () => {
    const route = api.ui.router.current();
    const id = route?.type === "session" ? route.sessionID : undefined;
    if (id === current) return;
    if (current) remove(current);
    current = typeof id === "string" && id ? id : undefined;
    if (current) write(current, env);
  };
  sync();
  const poll = setInterval(sync, POLL_MS);
  poll.unref?.();
  return () => {
    clearInterval(poll);
    if (current) remove(current);
  };
}

export default { id: "local.pane-registry", setup };
