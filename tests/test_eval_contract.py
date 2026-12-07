"""Data-contract tests for the fixed 200-case evaluation set (Phase 2).

These tests do not run the pipeline and make no API calls: they only pin the
shape of ``benchmarks/cases_formal_200.json`` and the category/scene distribution
recorded in ``EVALUATION.md``. The benchmark/review runners in ``scripts/`` read
the file directly (``case["id"]``, ``case["task"]["query"]``, ``case.get(
"category")``, ``case.get("scene")`` and the six ``task`` fields), so a silent
case-file edit would otherwise surface only as a failed, expensive evaluation
run — the contract check moves that failure into CI.

``test_contract_detects_tampering`` is the negative test: the validator returning
failure for a deleted case and for a corrupted id is what proves the checks are
not vacuous.
"""
import json
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CASES_PATH = REPO_ROOT / "benchmarks" / "cases_formal_200.json"

EXPECTED_CASE_COUNT = 200
# EVALUATION.md "Fixed evaluation set": 12 categories with these exact counts.
EXPECTED_CATEGORIES = {
    "Frontend": 20,
    "Backend": 28,
    "Database": 24,
    "Infra": 32,
    "AI/ML": 20,
    "CI/CD": 16,
    "Messaging": 8,
    "Observability": 12,
    "Security": 8,
    "Data": 12,
    "Python": 12,
    "Containers": 8,
}
# EVALUATION.md "Scene split": solo 50 / team 50 / enterprise 50 / migration 50.
EXPECTED_SCENES = {"solo": 50, "team": 50, "enterprise": 50, "migration": 50}
# Fields the runners read from each case's nested ``task`` object.
TASK_FIELDS = ("query", "scene_context", "candidate_techs", "constraints",
               "report_format", "language")


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    """Load the case list the same way the benchmark/review runners do."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data["cases"] if isinstance(data, dict) else data


def validate_cases(cases: list[dict]) -> list[str]:
    """Return the shape-contract violations of a case list (empty = valid)."""
    problems: list[str] = []
    if len(cases) != EXPECTED_CASE_COUNT:
        problems.append(
            f"expected {EXPECTED_CASE_COUNT} cases, found {len(cases)}")

    ids = [str(case.get("id") or "") for case in cases]
    duplicates = sorted(cid for cid, n in Counter(ids).items() if cid and n > 1)
    if duplicates:
        problems.append(f"duplicate case ids: {duplicates[:5]}")
    if "" in ids:
        problems.append("a case has an empty id")

    for case in cases:
        cid = str(case.get("id") or "<missing id>")
        if not str(case.get("category") or ""):
            problems.append(f"{cid}: missing category")
        if not str(case.get("scene") or ""):
            problems.append(f"{cid}: missing scene")
        task = case.get("task")
        if not isinstance(task, dict):
            problems.append(f"{cid}: missing task object")
            continue
        for field in TASK_FIELDS:
            value = task.get(field)
            if field in ("candidate_techs", "constraints"):
                if not isinstance(value, list) or not value:
                    problems.append(f"{cid}: task.{field} must be a non-empty list")
            elif not str(value or "").strip():
                problems.append(f"{cid}: task.{field} must be a non-empty string")
        candidates = task.get("candidate_techs")
        if isinstance(candidates, list) and len(candidates) < 2:
            problems.append(f"{cid}: task.candidate_techs needs at least 2 candidates")
    return problems


def validate_distribution(cases: list[dict]) -> list[str]:
    """Return the category/scene distribution violations (empty = valid)."""
    problems: list[str] = []
    categories = Counter(str(case.get("category")) for case in cases)
    if dict(categories) != EXPECTED_CATEGORIES:
        problems.append(
            "category distribution differs from EVALUATION.md: "
            f"expected {EXPECTED_CATEGORIES}, found {dict(categories)}")
    scenes = Counter(str(case.get("scene")) for case in cases)
    if dict(scenes) != EXPECTED_SCENES:
        problems.append(
            "scene distribution differs from EVALUATION.md: "
            f"expected {EXPECTED_SCENES}, found {dict(scenes)}")
    return problems


def _evaluation_md_distribution() -> tuple[dict[str, int], dict[str, int]]:
    """Read the category/scene counts documented in EVALUATION.md.

    The contract is only useful if it also catches the case file and the
    published evaluation document drifting apart, so the expected numbers are
    re-read from the document instead of living only in this test module.
    """
    text = (REPO_ROOT / "EVALUATION.md").read_text(encoding="utf-8")
    category_row = next(
        line for line in text.splitlines() if line.startswith("| Categories |"))
    scene_row = next(
        line for line in text.splitlines() if line.startswith("| Scene split |"))

    categories: dict[str, int] = {}
    for item in category_row.split(":", 1)[1].rsplit("|", 1)[0].split(","):
        name, count = item.strip().rsplit(" ", 1)
        categories[name] = int(count)
    scenes: dict[str, int] = {}
    for item in scene_row.split("|")[2].split("/"):
        name, count = item.strip().rsplit(" ", 1)
        scenes[name] = int(count)
    return categories, scenes


def test_formal_200_cases_shape():
    cases = load_cases()
    # The runners index cases by id and read the nested task; enforce that shape.
    assert len(cases) == EXPECTED_CASE_COUNT
    assert len({case["id"] for case in cases}) == EXPECTED_CASE_COUNT
    assert all(case["task"]["query"] for case in cases)
    assert validate_cases(cases) == []


def test_formal_200_categories_and_scenes():
    cases = load_cases()
    assert len({case["category"] for case in cases}) == 12
    # The case file, EVALUATION.md and the frozen expected counts must agree.
    md_categories, md_scenes = _evaluation_md_distribution()
    assert md_categories == EXPECTED_CATEGORIES
    assert md_scenes == EXPECTED_SCENES
    assert dict(Counter(case["category"] for case in cases)) == md_categories
    assert dict(Counter(case["scene"] for case in cases)) == md_scenes
    assert validate_distribution(cases) == []


def test_contract_detects_tampering(tmp_path):
    cases = load_cases()
    assert validate_cases(cases) == []

    # A deleted case must be caught (copy to a tmp file so the repo file is
    # never touched, and reload through the runner's own loader).
    deleted_path = tmp_path / "cases_deleted.json"
    deleted_path.write_text(
        json.dumps({"cases": cases[:-1]}, ensure_ascii=False), encoding="utf-8")
    assert validate_cases(load_cases(deleted_path))

    # A corrupted (duplicated) id must be caught the same way.
    corrupted = [dict(case) for case in cases]
    corrupted[1] = dict(corrupted[1], id=corrupted[0]["id"])
    corrupted_path = tmp_path / "cases_corrupted.json"
    corrupted_path.write_text(
        json.dumps({"cases": corrupted}, ensure_ascii=False), encoding="utf-8")
    assert validate_cases(load_cases(corrupted_path))
