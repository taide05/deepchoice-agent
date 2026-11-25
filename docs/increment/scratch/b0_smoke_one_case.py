"""B0 single-case smoke: load shared config like the server, then run ONE case
through the real benchmark runner, with RUNS_DIR redirected to a scratch dir so
no historical benchmark result is overwritten.

The case is the first annotated case, copied to a one-case file. Not part of the
formal 200-case set; this is a credential/cost smoke, not an evaluation run.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRATCH = REPO / "docs" / "increment" / "scratch"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))  # import repo-level `benchmarks` package

from deepchoice.server.env_config import load_environment  # noqa: E402

print(f"load_environment={load_environment()}")

# Sandbox workaround (documented in the B0 report): the workspace copy of the
# local Chroma index (chroma_kb/chroma_db) is not writable for this sandboxed
# process, and ChromaDB opens its SQLite DB read-write at client creation. Point
# the local KB at a fresh, writable scratch index instead. It starts empty, which
# takes the documented "empty index" path (same as many historical runs); no
# historical index content is read, moved or modified.
CHROMA_SCRATCH = SCRATCH / "chroma-smoke"
CHROMA_SCRATCH.mkdir(parents=True, exist_ok=True)
os.environ["CHROMA_PATH"] = str(CHROMA_SCRATCH)

import benchmarks.run_baseline as rb  # noqa: E402
import deepchoice.retrievers.chroma_kb as chroma_kb  # noqa: E402

_orig_chroma_init = chroma_kb.ChromaKB.__init__


def _scratch_chroma_init(self, db_path: str | None = None) -> None:
    _orig_chroma_init(self, db_path=str(CHROMA_SCRATCH))


chroma_kb.ChromaKB.__init__ = _scratch_chroma_init


def main() -> int:
    runs_dir = SCRATCH / "b0-smoke-runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    rb.RUNS_DIR = runs_dir

    annotated = json.loads((REPO / "benchmarks" / "annotated_cases.json").read_text(
        encoding="utf-8"))
    one = annotated[:1]
    case_file = SCRATCH / "b0-smoke-case.json"
    case_file.write_text(json.dumps(one, ensure_ascii=False, indent=1), encoding="utf-8")

    report_path = asyncio.run(rb.run_baseline(
        n_cases=1, verbose=True, cases_file=case_file, concurrency=1))
    print(f"smoke_report_path={report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
