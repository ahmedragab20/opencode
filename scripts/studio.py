#!/usr/bin/python3 -IB
"""Run the local OpenDesign checkout with Node 24; isolate the MCP transport."""
import os
from pathlib import Path
import resource
import sys


home = Path.home()
projects = home / "Ragab/Projects"
studio = projects / "open-design"
library = home / "studio"
versions = home / ".nvm/versions/node"
node = max(
    (p for p in versions.glob("v24.*/bin/node") if p.parents[1].name[1:].replace(".", "").isdigit()),
    key=lambda p: tuple(map(int, p.parents[1].name[1:].split("."))),
    default=None,
)
if not node:
    sys.exit("OpenDesign needs Node 24 installed through nvm.")

env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
args = [str(node), "--no-warnings"]
if sys.argv[1:] != ["--mcp"]:
    cli = sys.argv[1:]
    commands = {"folder", "status", "stop", "desktop", "serve", "list",
                "save", "submit", "open", "inspect", "snapshot", "review", "handoff", "feedback"}
    if cli in (["--help"], ["-h"]):
        print("studio            Launch or focus the desktop canvas\n"
              "studio <folder>   Open an existing board folder (grant access once in Studio)\n"
              "studio folder     Find or create the current project's folder under ~/studio\n"
              "studio desktop --project  Open the current project's folder\n"
              "studio demo       Open the Fieldnotes sample\n"
              "studio status     Check the local app\n"
              "studio stop       Stop the desktop and its local services\n", flush=True)
        cli = ["--help"]
    if not cli:
        cli = ["desktop"]
    elif cli == ["demo"]:
        cli = ["desktop", "--dir", str(studio / "studio/example")]
    elif len(cli) == 1 and cli[0] not in commands and not cli[0].startswith("-") and Path(cli[0]).is_dir():
        cli = ["desktop", "--dir", str(Path(cli[0]).absolute())]
    if cli[0] in ("desktop", "status", "stop", "submit", "open"):
        data = studio / ".tmp" / "canvas-studio"
        if data.is_symlink() or data.parent.is_symlink():
            sys.exit("Studio's dedicated local profile must not be a symlink.")
        env["OD_DATA_DIR"] = str(data)
    os.execve(node, [*args, str(studio / "apps/daemon/bin/od.mjs"), "studio", *cli], env)

# The stdio helper can read its own source and numbered snapshots. It cannot
# open draft HTML, feedback files, credentials, sockets or child processes.
os.chdir(studio)
for limit, value in ((resource.RLIMIT_CPU, 120), (resource.RLIMIT_CORE, 0),
                     (resource.RLIMIT_NOFILE, 128), (resource.RLIMIT_FSIZE, 0)):
    resource.setrlimit(limit, (value, value))
profile = f'''(version 1)
(allow default)
(deny file-write* network* process-exec process-fork mach-lookup)
(deny file-read* (subpath "/Users") (subpath "/Volumes") (subpath "/private")
    (subpath "/Library") (subpath "/opt") (subpath "/usr/local"))
(allow process-exec (literal "{node}"))
(allow file-read-metadata)
(allow file-read*
    (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share")
    (subpath "/private/var/db/dyld") (subpath "/private/var/db/timezone")
    (literal "/private/etc/localtime") (literal "/dev/null") (literal "/dev/urandom")
    (literal "/dev/random") (literal "/dev/dtracehelper") (literal "{node}")
     (literal "{studio}/package.json") (literal "{studio}/apps/web/src/studio/review.html")
     (literal "{studio}/apps/web/src/studio/chrome.css")
     (regex #"^{studio}/studio/(bridge|local|publish|runtime|storage|worker)[.]ts$")
     (regex #"^{projects}/.+/[.]studio(/v[1-9][0-9]*[.]json)?$")
     (regex #"^{library}/[^./][^/]*/[.]studio(/v[1-9][0-9]*[.]json)?$"))
(allow file-map-executable (literal "{node}") (subpath "/System") (subpath "/usr/lib"))
(allow file-write* (literal "/dev/null"))
(allow mach-lookup (global-name "com.apple.system.logger") (global-name "com.apple.system.notification_center"))'''
sandbox = "/usr/bin/sandbox-exec"
os.execve(sandbox, [sandbox, "-p", profile, *args, "--max-old-space-size=256", "--permission",
                     f"--allow-fs-read={projects}", f"--allow-fs-read={library}",
                     str(studio / "studio/bridge.ts")], env)
