"""Ask Git about a folder without letting that folder's own configuration run anything."""
import os
from pathlib import Path
import subprocess
import sys
import time

# A repo's own .git/config could name a command for Git to run (core.fsmonitor runs on every
# status, log.showSignature could run a verifier for a signed commit). Turn those off so looking
# at a repo never runs code from it, and never reach any remote.
SAFETY = ["--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
          "-c", "protocol.allow=never", "-c", "log.showSignature=false"]

GIT = "/usr/bin/git"
TOOLS_SECONDS = 600
tools = {"asked_at": None, "found": False}


def git_works(git=GIT):
    """Whether this Git can run. A Mac without Apple's developer tools has only a placeholder there.

    Running the placeholder makes macOS offer to install the tools, so ask xcode-select, which doesn't.
    """
    if git is None or not Path(git).is_file():
        return False
    if git != GIT or sys.platform != "darwin":
        return True
    if tools["asked_at"] is None or time.monotonic() - tools["asked_at"] > TOOLS_SECONDS:
        answer = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, text=True, timeout=12)
        folder = answer.stdout.strip()
        tools.update(asked_at=time.monotonic(),
                     found=answer.returncode == 0 and bool(folder) and (Path(folder) / "usr/bin/git").is_file())
    return tools["found"]


def run_git(root, *arguments, stdin=None, stay_inside=False):
    """Run one read-only Git command. With stay_inside, Git may not use a repo above root."""
    if not git_works():
        raise FileNotFoundError("Git is not installed on this Mac")
    # Inherited GIT_* variables could point Git somewhere else.
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    # Local only: never fetch the missing objects of a partial clone.
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    if stay_inside:
        environment["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.realpath(root))
    options = {"input": stdin} if stdin is not None else {}
    return subprocess.run([GIT, *SAFETY, "-C", str(root), *arguments], capture_output=True,
                          timeout=12, env=environment, **options)
