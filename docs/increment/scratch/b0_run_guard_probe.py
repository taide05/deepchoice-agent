"""B0 follow-up: root-cause probe for the 4 Windows-only run_guard test failures.

Distinguishes (a) interpreter-topology assumptions (plain python vs redirector
with a service child) from (b) sandbox restrictions on taskkill/pipes.

Read-only w.r.t. product code; spawns short-lived local processes only.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))

from deepchoice import run_guard  # noqa: E402

NO_PIPE = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
WORK = REPO / "docs" / "increment" / "scratch" / "b0-probe-tmp"


def probe_children() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], **NO_PIPE)
    try:
        time.sleep(0.4)
        children = run_guard.direct_children(child.pid)
        print(f"[children] plain python child -> direct_children={children}")
    finally:
        child.kill()
        child.wait()

    work = WORK / "children"
    work.mkdir(parents=True, exist_ok=True)
    service = work / "service.py"
    service.write_text("import time; time.sleep(10)\n", encoding="utf-8")
    redirector = work / "redirector.py"
    redirector.write_text(
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, sys.argv[1]])\n"
        "p.wait()\n",
        encoding="utf-8")
    launcher = subprocess.Popen([sys.executable, str(redirector), str(service)], **NO_PIPE)
    try:
        time.sleep(0.8)
        children = run_guard.direct_children(launcher.pid)
        print(f"[children] redirector launcher -> direct_children={children}")
    finally:
        launcher.kill()
        launcher.wait()


def probe_taskkill() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **NO_PIPE)
    pid = child.pid
    assert run_guard._pid_alive(pid), "target should be alive before kill"
    # What the product currently does (capture_output=True creates pipes).
    try:
        result = subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                capture_output=True, text=True, timeout=10)
        print(f"[taskkill] capture_output=True -> returncode={result.returncode} "
              f"stdout_len={len(result.stdout)} alive_after={run_guard._pid_alive(pid)}")
    except Exception as exc:  # noqa: BLE001
        print(f"[taskkill] capture_output=True -> raised {type(exc).__name__}: {exc}")
    if child.poll() is None:
        child.kill()
        child.wait()

    # Same command without pipes (fire-and-forget: only the return code matters).
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **NO_PIPE)
    pid = child.pid
    try:
        result = subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=10)
        time.sleep(0.3)
        print(f"[taskkill] DEVNULL stdio -> returncode={result.returncode} "
              f"alive_after={run_guard._pid_alive(pid)}")
    except Exception as exc:  # noqa: BLE001
        print(f"[taskkill] DEVNULL stdio -> raised {type(exc).__name__}: {exc}")
    if child.poll() is None:
        child.kill()
        child.wait()

    # The product helper as-is.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **NO_PIPE)
    pid = child.pid
    try:
        ok = run_guard.terminate_pid(pid)
        time.sleep(0.3)
        print(f"[terminate_pid] ok={ok} alive_after={run_guard._pid_alive(pid)}")
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


if __name__ == "__main__":
    probe_children()
    probe_taskkill()
    print("probe done")
