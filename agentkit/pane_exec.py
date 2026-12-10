"""Runs in the implementer's Rex pane (agentkit/panes.py): reads the launch file (command, environment, working
directory; it may carry credentials, so it is private to the user and removed at once), records this process's
pid so the pipeline can end the session, and becomes the command. Standard library only: it runs under -I."""

import json
import os
import sys

spec = sys.argv[1]
with open(spec) as f:
    d = json.load(f)
os.unlink(spec)
with open(d["pidfile"], "w") as f:
    f.write(str(os.getpid()))
os.chdir(d["cwd"])
os.execvpe(d["cmd"][0], d["cmd"], d["env"])
