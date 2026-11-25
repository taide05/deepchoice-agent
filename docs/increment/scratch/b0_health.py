"""B0 credential smoke: load shared config the way the server does, then run the
benchmark runner's outbound health check (no research case is started).

Run under a shell whose profile sets DEEPCHOICE_ENV_FILE (the documented shared
deployment layout), e.g. a normally-started pwsh. No secret is printed; the
health check reports channel availability only.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))  # import repo-level `benchmarks` package

from deepchoice.server.env_config import load_environment  # noqa: E402

loaded = load_environment()
print(f"load_environment={loaded}")


def main() -> int:
    from benchmarks.run_baseline import run_health_check

    return asyncio.run(run_health_check())


if __name__ == "__main__":
    code = main()
    print(f"health_check_exit={code}")
    sys.exit(code)
