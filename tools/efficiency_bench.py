#!/usr/bin/env python3
"""Compare the helper's resource use on synthetic folders, for one source tree at a time.

Everything lives in a new temporary folder: made-up repos, a made-up backup folder and an
isolated state folder on a free port. It never reads real repos, iCloud or RepoHub's own data.
Loops run faster than in the app (see CADENCE) so one run stays near a minute; compare two
versions with the same options rather than reading a single run as the app's real-life cost.
The "unchanged_day" case moves the clock instead: many folders nobody edits, for 24 simulated hours.

    python3 tools/efficiency_bench.py --source /path/to/checkout --output result.json
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

# Every clock runs five times faster than in the app. An older version ignores the names it doesn't know.
SPEED = 5
CADENCE = {"scan_seconds": 30 / SPEED, "cloud_seconds": 5 / SPEED, "verification_seconds": 900 / SPEED,
           "content_check_seconds": 86400 / SPEED,
           "git_seconds": 300 / SPEED, "status_seconds": 300 / SPEED,
           "edited_recheck_seconds": 60 / SPEED, "editing_recheck_seconds": 300 / SPEED}
POLL_SECONDS = 5 / SPEED  # The menu-bar app polls every 5 s.


class RusageV4(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(name, ctypes.c_uint64) for name in (
        "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size",
        "resident_size", "phys_footprint", "proc_start_abstime", "proc_exit_abstime",
        "child_user_time", "child_system_time", "child_pkg_idle_wkups", "child_interrupt_wkups",
        "child_pageins", "child_elapsed_abstime", "diskio_bytesread", "diskio_byteswritten",
        "cpu_time_qos_default", "cpu_time_qos_maintenance", "cpu_time_qos_background",
        "cpu_time_qos_utility", "cpu_time_qos_legacy", "cpu_time_qos_user_initiated",
        "cpu_time_qos_user_interactive", "billed_system_time", "serviced_system_time",
        "logical_writes", "lifetime_max_phys_footprint", "instructions", "cycles",
        "billed_energy", "serviced_energy", "interval_max_phys_footprint", "runnable_time")]


class Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


def usage(pid):
    """What macOS itself accounts to the helper, plus the short-lived tools it ran and reaped."""
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    info = RusageV4()
    if library.proc_pid_rusage(pid, 4, ctypes.byref(info)) != 0:
        raise RuntimeError("Cannot read process usage")
    base = Timebase()
    ctypes.CDLL(None).mach_timebase_info(ctypes.byref(base))
    seconds = lambda ticks: ticks * base.numer / base.denom / 1e9
    return {"helper_cpu": seconds(info.user_time + info.system_time),
            "tools_cpu": seconds(info.child_user_time + info.child_system_time),
            "written": info.logical_writes, "disk_read": info.diskio_bytesread, "footprint": info.phys_footprint,
            "peak": info.lifetime_max_phys_footprint}


def git(repo, *args):
    environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["/usr/bin/git", "-C", str(repo), "-c", "user.name=Bench", "-c", "user.email=bench@example.invalid",
                    *args], check=True, capture_output=True, env=environment)


def build_repos(root, scale):
    """A few large dependency-heavy repos, several small ones, and some binary data."""
    rng = random.Random(7)
    shapes = [("large-app", 18000, 0), ("large-site", 9000, 0), ("media", 60, 6)] + [
        ("small-%d" % n, 300, 0) for n in range(9)]
    for name, files, blobs in shapes:
        repo = root / name
        repo.mkdir(parents=True)
        for number in range(int(files * scale)):
            folder = repo / ("src" if number % 9 == 0 else "node_modules/pkg%d/lib" % (number // 25))
            folder.mkdir(parents=True, exist_ok=True)
            (folder / ("module_%d.js" % number)).write_bytes(rng.randbytes(rng.randrange(200, 5000)).hex().encode())
        for number in range(blobs):
            (repo / ("clip%d.bin" % number)).write_bytes(rng.randbytes(20 * 1024 * 1024))
        (repo / ".gitignore").write_text("node_modules\n*.bin\n")
        git(repo, "init", "-q")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "start")
    for number in range(8):  # Finished worktrees that will be deleted after their first backup.
        repo = root / ("finished-%d" % number)
        repo.mkdir()
        (repo / "notes.txt").write_text("done")


def build_cloud_helper(source, output):
    """The version's own upload adapter, answering "uploaded" for synthetic archives."""
    text = (source / "native/CloudStatus.swift").read_text()
    for field, value in (("ubiquitous", "values.isUbiquitousItem"), ("uploaded", "values.ubiquitousItemIsUploaded")):
        if value not in text:
            raise RuntimeError("Upload adapter changed; update the benchmark")
        text = text.replace('item["%s"] = %s' % (field, value), 'item["%s"] = true' % field)
    script = output.with_suffix(".swift")
    script.write_text(text)
    subprocess.run(["swiftc", "-O", str(script), "-o", str(output)], check=True, capture_output=True)


class Client:
    def __init__(self, port):
        self.base = "http://127.0.0.1:%d" % port
        self.received = 0
        self.stopping = threading.Event()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=30) as response:
            body = response.read()
        self.received += len(body)
        return json.loads(body)

    def post(self, path, payload):
        request = urllib.request.Request(self.base + path, json.dumps(payload).encode(), {
            "Origin": self.base, "Content-Type": "application/json", "X-RepoHub-Token": self.get("/api/session")["token"]})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def poll(self):
        while not self.stopping.wait(POLL_SECONDS):
            try:
                self.get("/api/status")
            except OSError:
                pass


def wait(check, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except OSError:
            pass
        time.sleep(0.25)
    raise RuntimeError("Timed out waiting for " + what)


def tree_bytes(path):
    return sum(item.stat().st_size for item in Path(path).rglob("*") if item.is_file())


DAY_FOLDERS = 40
DAY_STEP = 900  # Quiet scans between two steps read no contents, so one scan stands for thirty.


def unchanged_day(source):
    """Runs in a process of its own: 24 hours of scans and 4-hourly backups of folders nobody edits.

    Counts every byte the helper asks for, because macOS answers many reads from memory and
    its own counter would miss them. The clock is moved; everything else is the real helper code.
    """
    import builtins
    import io
    from datetime import datetime, timezone
    from unittest.mock import patch
    offset, real_time, real_monotonic = [0.0], time.time, time.monotonic
    time.time = lambda: real_time() + offset[0]
    time.monotonic = lambda: real_monotonic() + offset[0]
    counted, real_read, real_open = {"read": 0}, os.read, builtins.open

    def read(descriptor, size):
        block = real_read(descriptor, size)
        counted["read"] += len(block)
        return block

    class CountedFile(io.FileIO):
        def read(self, size=-1):
            block = super().read(size)
            counted["read"] += len(block)
            return block

    def open_counted(file, mode="r", buffering=-1, *rest, **options):
        return CountedFile(file, "r") if mode == "rb" and buffering == 0 else real_open(
            file, mode, buffering, *rest, **options)
    sys.path.insert(0, str(source))
    import repohub
    repohub.utc_now = lambda: datetime.fromtimestamp(time.time(), timezone.utc).isoformat()
    base = Path(tempfile.mkdtemp(prefix="repohub-bench-")).resolve()
    try:
        rng = random.Random(7)
        for number in range(DAY_FOLDERS):
            for name in range(60):
                file = base / ("repos/folder-%02d/part-%d/file-%d" % (number, name % 6, name))
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(rng.randbytes(20000))
        (base / "cloud").mkdir()
        hub = repohub.Hub({"repos_root": str(base / "repos"), "backup_root": str(base / "cloud/Backups"),
                           "state_dir": str(base / "state"), "retention": "latest", "verification_seconds": 900})
        with patch("repohub.power_source", return_value="adapter"), patch("builtins.open", open_counted):
            os.read = read
            hub.backup()
            hub.power = "adapter"
            held = sum(tree_bytes(base / name) for name in ("repos", "cloud"))
            before, checks = usage(os.getpid()), {}
            counted["read"] = 0
            for step in range(1, 86400 // DAY_STEP + 1):
                offset[0] += DAY_STEP
                if step % (4 * 3600 // DAY_STEP) == 0:
                    hub.backup(reason="scheduled")
                hub.scan()
                for row in hub.status["repos"]:
                    if row["verification"].get("state") != "matched":
                        raise RuntimeError("An unchanged folder stopped matching its backup")
                    checks.setdefault(row["id"], set()).add(row["verification"]["checked_at"])
            after = usage(os.getpid())
        return {"folders": DAY_FOLDERS, "source_and_archives_mb": round(held / 1e6, 1),
                "read_mb": round(counted["read"] / 1e6, 1), "times_everything_was_read": round(counted["read"] / held, 2),
                "written_mb": round((after["written"] - before["written"]) / 1e6, 2),
                "cpu_s": round(after["helper_cpu"] - before["helper_cpu"] + after["tools_cpu"] - before["tools_cpu"], 1)}
    finally:
        os.read = real_read
        shutil.rmtree(base, ignore_errors=True)


def day_in_its_own_process(source):
    output = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--source", str(source), "--day-only"],
                            check=True, capture_output=True, text=True).stdout
    return json.loads(output)


def idle_hour(phases, checks_per_hour):
    """An hour in which nobody edits: quiet scans and polls all the time, plus its share of full checks."""
    idle, deep = phases["idle"], phases["deep_check"]
    repeats = 3600 / (idle["seconds"] * SPEED)
    total = lambda *names: round(sum(idle[name] * repeats + deep[name] * checks_per_hour for name in names), 1)
    return {"cpu_s": total("helper_cpu_s", "tools_cpu_s"), "written_mb": total("written_mb"),
            "disk_read_mb": total("disk_read_mb")}


def run(source, scale, idle_seconds, edit_seconds):
    base = Path(tempfile.mkdtemp(prefix="repohub-bench-")).resolve()
    helper = None
    try:
        repos, state, cloud = base / "repos", base / "state", base / "cloud"
        repos.mkdir(); state.mkdir(); cloud.mkdir()
        build_repos(repos, scale)
        build_cloud_helper(source, base / "cloud-status")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = {"repos_root": str(repos), "backup_root": str(cloud / "Backups"), "state_dir": str(state),
                  "retention": "latest", "port": port, "cloud_helper": str(base / "cloud-status"), **CADENCE}
        (base / "config.json").write_text(json.dumps(config))
        log = (base / "helper.log").open("w")
        helper = subprocess.Popen([sys.executable, "-B", str(source / "repohub.py"), "--config", str(base / "config.json")],
                                  stdout=log, stderr=log)
        client = Client(port)
        wait(lambda: client.get("/api/status").get("scanned_at"), 120, "the helper")
        phases, previous = {}, usage(helper.pid)
        diagnostics = state / "diagnostics"

        def finish(name, started):
            nonlocal previous
            now = usage(helper.pid)
            phases[name] = {"seconds": round(time.monotonic() - started, 1),
                            "helper_cpu_s": round(now["helper_cpu"] - previous["helper_cpu"], 2),
                            "tools_cpu_s": round(now["tools_cpu"] - previous["tools_cpu"], 2),
                            "written_mb": round((now["written"] - previous["written"]) / 1e6, 2),
                            "disk_read_mb": round((now["disk_read"] - previous["disk_read"]) / 1e6, 2),
                            "footprint_mb": round(now["footprint"] / 1e6, 1),
                            "peak_so_far_mb": round(now["peak"] / 1e6, 1),
                            "diagnostics_kb": round(tree_bytes(diagnostics) / 1e3, 1),
                            "archives_mb": round(tree_bytes(cloud) / 1e6, 1)}
            previous = now

        started = time.monotonic()
        # The helper's own startup schedule may already be running the first backup.
        wait(lambda: not client.get("/api/status")["backup"].get("running"), 300, "the first backup")
        if any(not row["last_backup"] for row in client.get("/api/status")["repos"]):
            client.post("/api/backup", {})
            time.sleep(1)
            wait(lambda: not client.get("/api/status")["backup"].get("running"), 300, "the requested backup")
        finish("first_backup", started)
        for number in range(8):
            shutil.rmtree(repos / ("finished-%d" % number))
        poller = threading.Thread(target=client.poll, daemon=True)
        poller.start()
        live = lambda: [row for row in client.get("/api/status")["repos"] if not row["name"].startswith("finished-")]
        started = time.monotonic()
        wait(lambda: all(row["verification"].get("state") == "matched" and row["health"]["fresh"] for row in live()),
             120, "every folder to be verified")
        finish("settle", started)

        started = time.monotonic()
        time.sleep(idle_seconds)
        finish("idle", started)

        # Every byte of every folder and archive is read again, as in each full check.
        # Ask right after a quiet scan ends: older versions ignore the request during one.
        scan = client.get("/api/status")["scan_id"]
        wait(lambda: client.get("/api/status")["scan_id"] != scan, 60, "a quiet scan")
        started, before = time.monotonic(), client.get("/api/status")["scanned_at"]
        client.post("/api/scan", {})
        wait(lambda: all(row["verification"].get("checked_at", "") > before for row in live()), 120, "the full check")
        finish("deep_check", started)

        started, number = time.monotonic(), 0
        while time.monotonic() - started < edit_seconds:
            number += 1
            (repos / "large-site/src" / "module_0.js").write_text("edit %d" % number)
            time.sleep(2)
        finish("editing", started)

        started = time.monotonic()
        wait(lambda: client.post("/api/backup", {}), 60, "the backup to start")
        time.sleep(1)
        wait(lambda: not client.get("/api/status")["backup"].get("running"), 300, "the last backup")
        finish("backup_after_edit", started)
        client.stopping.set()
        poller.join()
        result = client.get("/api/status")
        day = day_in_its_own_process(source)
        return {"phases": phases, "unchanged_day": day,
                "one_idle_hour": idle_hour(phases, day["times_everything_was_read"] / 24),
                "problems_reported": len(result["problems"]),
                "folders_listed": len(result["repos"]), "backup_errors": len(result["backup"].get("errors", []))}
    finally:
        if helper:
            helper.terminate()
            helper.wait(30)
        shutil.rmtree(base, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--scale", type=float, default=1.0)
    parser.add_argument("--idle-seconds", type=float, default=20)
    parser.add_argument("--edit-seconds", type=float, default=20)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--day-only", action="store_true", help="only the simulated day without edits")
    args = parser.parse_args()
    if args.day_only:
        print(json.dumps(unchanged_day(args.source.resolve())))
        return
    result = run(args.source.resolve(), args.scale, args.idle_seconds, args.edit_seconds)
    text = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
