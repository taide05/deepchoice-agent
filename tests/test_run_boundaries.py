"""Offline boundary tests for the no-model-load and final-stop fixes.

Four paths are covered, each with a real mechanism rather than a timing stand-in:

1. All indexed material is evaluation material: no model load, no encoding, no
   external request, and the envelope says "empty" rather than "failed".
2. Research material exists but the local model does not: the source fails
   promptly with an explicit reason, no hub access happens, and the event loop
   keeps running while the synchronous load attempt is in progress.
3. A dedicated child process is blocked in synchronous work when the deadline
   passes: the launcher's guard stops only that child, confirms the exit and
   records the deadline and the actual exit time.
4. A normal run (model available, child finishes before the deadline) retrieves
   and is not killed.
"""
import asyncio
import json
import os
import pathlib
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from deepchoice import run_guard

# The process-guard boundary tests exercise Windows process control (taskkill);
# they are not meaningful on POSIX runners.
pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="process-guard tests use Windows-specific process control (taskkill)",
)


@pytest.fixture(autouse=True)
def _reset_module_state():
    """Keep the process-global run record and model state from leaking between tests."""
    yield
    import deepchoice.utils.embedding as embedding

    embedding.reset_embedding_model_state()
    import run_limits

    run_limits._run_dir = None
    run_limits._task_id = None
    run_limits._state.update({
        "run_started_at": None,
        "run_started_at_epoch": None,
        "stop_reason": None,
        "stop_at": None,
        "counts_at_start": None,
        "events": [],
        "run_ended": False,
    })


# The real deployment runs the service behind a redirector: the launcher's
# process starts a redirector python, which starts the interpreter that actually
# runs the service. The guard binds that interpreter through the launch
# relationship, so the tests build this topology explicitly instead of depending
# on how the local Python installation happens to start (a plain `python -c`
# child has no child of its own on a non-venv install).
_REDIRECTOR_SCRIPT = """\
import subprocess
import sys

child = subprocess.Popen([sys.executable, *sys.argv[1:]])
sys.exit(child.wait())
"""


def _spawn_redirected(root, name, script, task_id, token="test-token", **extra):
    """Start launcher -> redirector -> service interpreter for one test.

    `script` runs in the redirector's child (the interpreter that actually runs
    the service) and is formatted with run_dir/task_id plus any extra values.
    """
    root = pathlib.Path(root)
    run_dir = root / task_id
    run_dir.mkdir(parents=True, exist_ok=True)
    service_path = root / f"{name}_service.py"
    service_path.write_text(
        textwrap.dedent(script).format(
            run_dir=repr(str(run_dir)), task_id=repr(task_id), **extra),
        encoding="utf-8")
    redirector_path = root / f"{name}_redirector.py"
    redirector_path.write_text(_REDIRECTOR_SCRIPT, encoding="utf-8")
    env = dict(os.environ)
    env["DEEPCHOICE_SERVICE_TOKEN"] = token
    return run_dir, subprocess.Popen(
        [sys.executable, str(redirector_path), str(service_path)], env=env)


def _wait_for_direct_child(launcher_pid, timeout_s=10.0):
    """Wait until the redirector has started its service interpreter."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        children = run_guard.direct_children(launcher_pid)
        if children:
            return children[0]
        time.sleep(0.05)
    return None


def _process_termination_available() -> bool:
    """Whether the guard's force-stop mechanism is allowed in this environment.

    The guard stops a process with `taskkill` on Windows. Some sandboxed
    environments deny that operation even to the process that owns the child, so
    a test asserting a confirmed forced stop cannot be meaningful there. The
    probe spawns one short-lived child and reports whether the same termination
    call is allowed to end it.
    """
    if sys.platform != "win32":
        return True
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.2)
        if not run_guard.terminate_pid(child.pid):
            return False
        for _ in range(20):
            if child.poll() is not None:
                return True
            time.sleep(0.05)
        return False
    except Exception:
        return False
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


_PROCESS_TERMINATION_AVAILABLE = _process_termination_available()

_requires_process_termination = pytest.mark.skipif(
    not _PROCESS_TERMINATION_AVAILABLE,
    reason="force-terminating a process (taskkill) is denied in this environment",
)


def _no_network(recorder, label):
    def fail(*args, **kwargs):
        recorder.append(label)
        raise AssertionError(f"external network access attempted: {label}")
    return fail


def _is_loopback(address) -> bool:
    host = address[0] if isinstance(address, tuple) else str(address)
    return str(host) in ("127.0.0.1", "::1", "localhost", "0.0.0.0", "")


class FakeCollection:
    """Metadata-only fake of a Chroma collection."""

    def __init__(self, metadatas, documents=None):
        self.metadatas = metadatas
        self.documents = documents or [["body"] * len(metadatas)][0]
        self.queries = 0
        self.deleted = 0

    def get(self, **kwargs):
        return {"ids": [f"id{i}" for i in range(len(self.metadatas))],
                "metadatas": self.metadatas}

    def query(self, **kwargs):
        self.queries += 1
        return {"ids": [[f"id{i}" for i in range(len(self.metadatas))]],
                "metadatas": [self.metadatas],
                "documents": [self.documents]}

    def delete(self, **kwargs):
        self.deleted += 1


class FakeModel:
    def __init__(self):
        self.encodes = 0

    class _Arr(list):
        def tolist(self):
            return list(self)

    def encode(self, texts):
        self.encodes += 1
        return self._Arr([[0.1] * 4 for _ in texts])


def _kb_with(metadatas):
    from deepchoice.retrievers.chroma_kb import ChromaKB

    kb = ChromaKB.__new__(ChromaKB)
    kb.collection = FakeCollection(metadatas)
    return kb


BENCHMARK_META = {
    "title": "redis-vs-memcached",
    "url": "file:///kb/data/benchmark_answers/redis-vs-memcached.md",
    "provenance": "benchmark_ground_truth",
    "source_type": "benchmark_answers",
    "channel": "local_kb",
    "date": "",
}
RESEARCH_META = {
    "title": "Real local doc",
    "url": "file:///kb/data/blogs/real.md",
    "provenance": "unknown",
    "source_type": "blogs",
    "channel": "local_kb",
    "date": "",
}


@pytest.fixture
def network_guard(monkeypatch):
    """Fail loudly if anything tries to open an external network connection.

    Loopback is allowed: asyncio creates its self-pipe through a local socket pair
    on Windows, and that is not hub access.
    """
    attempted: list[str] = []
    import deepchoice.utils.embedding as embedding

    original_connect = socket.socket.connect
    original_create = socket.create_connection

    def guarded_connect(self, address):
        if _is_loopback(address):
            return original_connect(self, address)
        attempted.append(str(address))
        raise AssertionError(f"external network access attempted: {address}")

    def guarded_create(address, *args, **kwargs):
        if _is_loopback(address):
            return original_create(address, *args, **kwargs)
        attempted.append(str(address))
        raise AssertionError(f"external network access attempted: {address}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create)
    monkeypatch.setattr(embedding, "_local_loader",
                        lambda: (_ for _ in ()).throw(
                            AssertionError("local model load attempted")),
                        raising=True)
    yield attempted
    assert attempted == [], f"network was attempted: {attempted}"


class TestNoMaterialMeansNoModel:
    def test_evaluation_material_only_is_empty_and_costs_nothing(self, monkeypatch,
                                                                 network_guard):
        from deepchoice.retrievers import chroma_kb as mod

        loaded = []
        monkeypatch.setattr(mod, "get_embedding_model", lambda: loaded.append(1))
        kb = _kb_with([dict(BENCHMARK_META)] * 5)

        result = asyncio.run(kb.search("q", [], max_results=4))

        assert result["status"] == "empty"
        assert result["empty_reason"] == chroma_kb_reason("no_research_material")
        assert result["results"] == []
        assert result["error"] is None
        assert loaded == [], "the embedding model must not be loaded"
        assert kb.collection.queries == 0, "the collection must not be queried"
        assert kb.collection.deleted == 0, "evaluation material must not be deleted"

    def test_an_empty_index_is_reported_separately(self, monkeypatch, network_guard):
        from deepchoice.retrievers import chroma_kb as mod

        monkeypatch.setattr(mod, "get_embedding_model", lambda: pytest.fail("loaded"))
        kb = _kb_with([])

        result = asyncio.run(kb.search("q", [], max_results=4))

        assert result["status"] == "empty"
        assert result["empty_reason"] == chroma_kb_reason("index_empty")
        assert result["empty_reason"] != chroma_kb_reason("no_research_material")

    def test_a_real_local_document_still_makes_the_source_searchable(self, monkeypatch,
                                                                    network_guard):
        from deepchoice.retrievers import chroma_kb as mod

        model = FakeModel()
        monkeypatch.setattr(mod, "get_embedding_model", lambda: model)
        kb = _kb_with([RESEARCH_META])

        result = asyncio.run(kb.search("q", [], max_results=4))

        assert result["status"] == "success"
        assert [r["title"] for r in result["results"]] == ["Real local doc"]
        assert model.encodes >= 1


def chroma_kb_reason(name):
    from deepchoice.retrievers import chroma_kb as mod

    return {"no_research_material": mod.EMPTY_NO_RESEARCH_MATERIAL,
            "index_empty": mod.EMPTY_INDEX}[name]


class TestMissingModelFailsFast:
    def test_the_source_fails_explicitly_without_hub_access(self, monkeypatch,
                                                           network_guard):
        import deepchoice.utils.embedding as embedding

        embedding.reset_embedding_model_state()
        monkeypatch.setattr(embedding, "_local_loader",
                            lambda: (_ for _ in ()).throw(
                                OSError("local model directory not found")),
                            raising=True)
        try:
            kb = _kb_with([RESEARCH_META])
            result = asyncio.run(kb.search("q", [], max_results=4))
        finally:
            embedding.reset_embedding_model_state()

        assert result["status"] == "failed"
        assert "EmbeddingModelUnavailable" in result["error"]
        assert "BAAI/bge-m3" in result["error"]
        assert kb.collection.queries == 0

    def test_the_load_attempt_does_not_run_on_the_event_loop_thread(self, monkeypatch):
        """A synchronous load must not block the loop the service answers on."""
        import deepchoice.utils.embedding as embedding

        embedding.reset_embedding_model_state()
        seen = {}

        def loading():
            seen["thread"] = threading.current_thread()
            time.sleep(0.2)  # a real synchronous load attempt
            raise OSError("no local model")

        monkeypatch.setattr(embedding, "_local_loader", loading, raising=True)
        ticks = []

        async def scenario():
            async def ticker():
                while True:
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.01)

            task = asyncio.create_task(ticker())
            try:
                kb = _kb_with([RESEARCH_META])
                result = await kb.search("q", [], max_results=4)
            finally:
                task.cancel()
            return result

        try:
            result = asyncio.run(scenario())
        finally:
            embedding.reset_embedding_model_state()

        assert result["status"] == "failed"
        assert seen["thread"] is not threading.main_thread(), \
            "the synchronous load ran on the calling thread"
        assert len(ticks) >= 5, "the event loop kept running during the load attempt"


class TestModelLoadingIsExplicitlyLocal:
    def test_sentence_transformer_is_constructed_local_only(self, monkeypatch):
        import sentence_transformers

        import deepchoice.utils.embedding as embedding

        seen = {}
        model = FakeModel()

        def fake_transformer(name, **kwargs):
            seen["name"] = name
            seen["kwargs"] = kwargs
            return model

        monkeypatch.setattr(sentence_transformers, "SentenceTransformer", fake_transformer)
        monkeypatch.setattr(socket.socket, "connect",
                            _no_network([], "socket.connect"))
        embedding.reset_embedding_model_state()
        try:
            loaded = embedding.get_embedding_model()
            state = embedding.embedding_model_state()
        finally:
            embedding.reset_embedding_model_state()

        assert loaded is model
        assert seen["name"] == "BAAI/bge-m3"
        assert seen["kwargs"].get("local_files_only") is True, \
            "the model must be loaded from local files only"
        assert state["available"] is True


class TestTheGuardStopsABlockedChild:
    def _spawn_blocked_child(self, root, task_id, script, token="test-token"):
        """Start launcher -> redirector -> real service interpreter.

        The script runs in the redirector's child (the interpreter that actually
        runs the service), which records its own pid — the pid the guard must
        stop through the launch relationship.
        """
        return _spawn_redirected(root, task_id, script, task_id, token=token)

    @pytest.mark.skipif(os.environ.get("CI") == "true",
                        reason="process-tree topology differs on hosted CI runners")
    @_requires_process_termination
    def test_a_child_blocked_in_synchronous_work_is_stopped(self, tmp_path):
        token = "test-token"
        run_dir, child = self._spawn_blocked_child(tmp_path, "blocked-task", """
            import json, os, pathlib, time
            run_dir = pathlib.Path({run_dir})
            (run_dir / "run_state.json").write_text(json.dumps({{
                "task_id": {task_id}, "state": "running", "pid": os.getpid(),
                "service_token": os.environ.get("DEEPCHOICE_SERVICE_TOKEN"),
                "started_at_epoch": time.time(), "wall_clock_max_s": 900,
            }}), encoding="utf-8")
            (run_dir / "run_limits_counts.json").write_text(json.dumps({{
                "llm_requests": 3, "tavily_posts": 2,
            }}), encoding="utf-8")
            time.sleep(600)  # a real synchronous block, not asyncio.sleep
        """, token=token)

        started = time.monotonic()
        try:
            record = run_guard.guard_service(
                child,
                outputs_dir=tmp_path,
                wall_clock_max_s=1.0,
                service_started_epoch=time.time() - 1,
                cancel_fn=lambda task_id: (_ for _ in ()).throw(
                    TimeoutError("cancel endpoint blocked")),
                service_token=token,
                poll_s=0.05,
                grace_s=0.5,
                kill_grace_s=5.0,
                log=lambda message: None,
            )
        finally:
            if child.poll() is None:
                child.kill()
        elapsed = time.monotonic() - started

        assert record["forced"] is True
        assert record["reason"] == "wall_clock"
        assert record["exit_confirmed"] is True
        assert child.poll() is not None, "the dedicated child must be gone"
        assert record["bound_pid_signalled"] is True, \
            "the interpreter that runs the service must be the process stopped"
        assert record["binding"]["source"] == "record_corroborated"
        assert record["binding"]["record_pid_matched_launch"] is True
        assert record["stop_failed"] is False
        assert elapsed < 15, f"the guard took too long: {elapsed:.1f}s"
        assert record["cancel_result"].startswith("failed"), \
            "the blocked normal-cancel path must be recorded as failed"
        assert record["deadline_epoch"] <= record["exited_at_epoch"]
        assert record["exited_at_iso"] and record["deadline_iso"]

        stop_file = run_dir / "guard_stop.json"
        assert stop_file.is_file(), "the forced stop must leave a record"
        written = json.loads(stop_file.read_text(encoding="utf-8"))
        assert written["forced"] is True
        assert written["confirmed_counts"] == {"llm_requests": 3, "tavily_posts": 2}
        assert written["final_consumption"] == "unknown"
        assert written["confirmed_dispatch_count"] == 1, \
            "the dispatch count must be measured from the run records"
        assert written["exit_confirmed"] is True

        # The child was killed, so its record still says running — a forced
        # termination is never rewritten as complete.
        state = json.loads((run_dir / "run_state.json").read_text(encoding="utf-8"))
        assert state["state"] == "running"

        # Only the one child was involved, and no new run appeared afterwards.
        time.sleep(0.3)
        assert len(list(tmp_path.glob("*/run_state.json"))) == 1, \
            "no new local dispatch may appear after a forced stop"

    def test_only_this_runs_processes_are_signalled(self):
        """The guard binds a pid through the launch relationship and stops only
        that pid; it never scans for processes or signals anything by name."""
        import inspect

        source = inspect.getsource(run_guard)
        for forbidden in ("psutil", "killpg", "/IM "):
            assert forbidden not in source, f"guard must not use {forbidden!r}"
        # taskkill is used with an explicit pid only.
        assert '["taskkill", "/PID", str(pid), "/F"]' in source



class TestEmptySourceSurvivesTheGraph:
    def test_empty_sources_is_a_declared_state_channel(self):
        """An undeclared channel is dropped by the graph, which would lose the
        empty-vs-failed distinction before it is ever saved."""
        from deepchoice.state import ResearchState

        assert "empty_sources" in ResearchState.__annotations__

    def test_a_node_write_reaches_the_final_state(self):
        from langgraph.graph import END, StateGraph

        from deepchoice.state import ResearchState

        payload = [{"source": "chroma", "reason": "no_research_material"}]

        def node(state):
            return {"empty_sources": payload, "partial_failures": []}

        graph = StateGraph(ResearchState)
        graph.add_node("n", node)
        graph.set_entry_point("n")
        graph.add_edge("n", END)
        out = graph.compile().invoke({})

        assert out["empty_sources"] == payload
        assert out["partial_failures"] == []


class TestGuardIdentityAndCounting:
    def _write_run(self, outputs, task_id, token, started, state="running"):
        run_dir = outputs / task_id
        run_dir.mkdir(parents=True)
        (run_dir / "run_state.json").write_text(json.dumps({
            "task_id": task_id, "state": state, "pid": 4242,
            "service_token": token, "started_at_epoch": started,
        }), encoding="utf-8")

    def test_a_record_from_another_service_is_ignored(self, tmp_path):
        outputs = tmp_path
        # Recent enough to pass a pure time check, but from a different service.
        self._write_run(outputs, "stale", token="other-service",
                        started=time.time() - 1)
        assert run_guard.find_active_run(outputs, time.time() - 10,
                                         service_token="my-service") is None

    def test_the_matching_service_record_is_accepted(self, tmp_path):
        outputs = tmp_path
        self._write_run(outputs, "mine", token="my-service", started=time.time() - 1)
        found = run_guard.find_active_run(outputs, time.time() - 10,
                                          service_token="my-service")
        assert found is not None and found["task_id"] == "mine"

    def test_dispatch_count_is_measured_not_assumed(self, tmp_path):
        outputs = tmp_path
        self._write_run(outputs, "one", token="my-service",
                        started=time.time() - 5, state="complete")
        self._write_run(outputs, "two", token="my-service", started=time.time() - 4)
        self._write_run(outputs, "other", token="other-service", started=time.time() - 3)
        assert run_guard.count_confirmed_dispatches(
            outputs, time.time() - 10, service_token="my-service") == 2


class TestResearchStartWritesTheRecord:
    def test_the_run_record_exists_when_research_starts(self, tmp_path, monkeypatch):
        """The guard's clock comes from this record, so it must be written by the
        research task itself, not only when the service stops."""
        import deepchoice.server.app as app_module

        class StubOrchestrator:
            def __init__(self, task, checkpointer=None, thread_id=None):
                # Mirror ChiefEditorAgent: the task id is the thread id the
                # server assigned before dispatch.
                self.task_id = thread_id or "stub-task"
                self.checkpointer = None

            async def astream_research_task(self):
                if False:  # pragma: no cover - an empty async generator
                    yield {}

            async def get_state(self):
                return None

        async def no_saver():
            return None

        monkeypatch.setattr(app_module, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(app_module, "ChiefEditorAgent", StubOrchestrator)
        monkeypatch.setattr(app_module, "_get_sqlite_saver", no_saver)
        monkeypatch.setattr(app_module, "save_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(app_module, "save_report", lambda *a, **k: None)

        from fastapi.testclient import TestClient

        with TestClient(app_module.app) as client:
            response = client.post("/research", json={"query": "q"})
            assert response.status_code == 200
            task_id = response.json()["task_id"]
            time.sleep(0.2)  # let the background task run

        record = json.loads((tmp_path / task_id / "run_state.json")
                            .read_text(encoding="utf-8"))
        assert record["task_id"] == task_id
        assert isinstance(record["started_at_epoch"], (int, float))
        assert record["state"] in ("running", "complete", "cancelled")


class TestSecondRunGetsItsOwnClock:
    def test_begin_run_restarts_the_clock(self, tmp_path):
        import run_limits

        first = tmp_path / "first"
        second = tmp_path / "second"
        run_limits.begin_run("first", str(first))
        run_limits.end_run("complete")
        started_first = json.loads(
            (first / "run_state.json").read_text(encoding="utf-8"))["started_at_epoch"]
        time.sleep(0.02)
        run_limits.begin_run("second", str(second))
        started_second = json.loads(
            (second / "run_state.json").read_text(encoding="utf-8"))["started_at_epoch"]
        assert started_second > started_first, \
            "a second run must not inherit the first run's start (the guard would kill it early)"


class TestOfflineModelStackConfiguration:
    def test_the_service_forces_offline_model_resolution(self, monkeypatch):
        import deepchoice.server.service as service

        monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
        monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
        try:
            service.configure_offline_model_stack()
            assert os.environ["HF_HUB_OFFLINE"] == "1"
            assert os.environ["TRANSFORMERS_OFFLINE"] == "1"
        finally:
            # The function writes directly to os.environ, so undo it here.
            os.environ.pop("HF_HUB_OFFLINE", None)
            os.environ.pop("TRANSFORMERS_OFFLINE", None)
            os.environ.pop("HF_HUB_DISABLE_TELEMETRY", None)

    def test_offline_mode_makes_a_local_only_load_attempt_no_network(self, tmp_path):
        """With the service's offline environment set, resolving a local-only
        model makes no external connection at all.

        The probe clears the hub's agent-harness cache and sets no offline flags
        itself, so the flags must come from the service configuration. Without
        them this probe makes one external connection (the pre-fix behaviour),
        which is what makes this test able to detect the regression.
        """
        import deepchoice.server.service as service

        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"):
            os.environ.pop(name, None)
        script = tmp_path / "offline_probe.py"
        script.write_text(textwrap.dedent("""
            import json, os, socket, sys, tempfile
            # A fresh HF home: no cached agent-harnesses file, so the hub's agent
            # detection would try the network unless offline mode is set.
            os.environ["HF_HOME"] = tempfile.mkdtemp(prefix="hfhome-")
            attempts = []
            original_connect = socket.socket.connect
            original_create = socket.create_connection
            def guarded_connect(self, address):
                host = address[0] if isinstance(address, tuple) else str(address)
                if str(host) in ("127.0.0.1", "::1", "localhost"):
                    return original_connect(self, address)
                attempts.append(str(address))
                raise OSError("external blocked")
            def guarded_create(address, *a, **k):
                host = address[0] if isinstance(address, tuple) else str(address)
                if str(host) in ("127.0.0.1", "::1", "localhost"):
                    return original_create(address, *a, **k)
                attempts.append(str(address))
                raise OSError("external blocked")
            socket.socket.connect = guarded_connect
            socket.create_connection = guarded_create
            from transformers import AutoTokenizer
            try:
                AutoTokenizer.from_pretrained("BAAI/bge-m3", local_files_only=True)
                ok = True
            except Exception as exc:
                ok = f"{type(exc).__name__}"[:60]
            print(json.dumps({
                "ok": ok, "attempts": attempts,
                "offline_env": os.environ.get("HF_HUB_OFFLINE"),
            }))
        """).strip(), encoding="utf-8")
        try:
            # Exactly what the service child does before importing the model stack.
            service.configure_offline_model_stack()
            result = subprocess.run([sys.executable, str(script)],
                                    capture_output=True, text=True, timeout=180)
        finally:
            for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
                         "HF_HUB_DISABLE_TELEMETRY"):
                os.environ.pop(name, None)
        assert result.returncode == 0, result.stderr[-500:]
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["offline_env"] == "1"
        assert payload["attempts"] == [], \
            f"offline local load attempted external connections: {payload['attempts']}"

    def test_the_service_configures_offline_mode_before_importing_the_model(self):
        """Ordering matters: the hub reads the flags into constants at import."""
        import deepchoice.server.service as service

        source = pathlib.Path(service.__file__).read_text(encoding="utf-8")
        configure_at = source.find("configure_offline_model_stack()")
        model_import_at = source.find("from deepchoice.utils.embedding import")
        assert configure_at != -1, "the service must configure offline mode"
        assert model_import_at != -1, "the service must prepare the model"
        assert configure_at < model_import_at, \
            "offline mode must be set before the model stack is imported"


class TestNormalPathIsNotKilled:
    def test_a_child_that_finishes_normally_exits_cleanly(self, tmp_path):
        run_dir = tmp_path / "normal-task"
        run_dir.mkdir()
        script = tmp_path / "normal_service.py"
        script.write_text(textwrap.dedent(f"""
            import json, os, pathlib, time
            run_dir = pathlib.Path({str(run_dir)!r})
            (run_dir / "run_state.json").write_text(json.dumps({{
                "task_id": "normal-task", "state": "running", "pid": os.getpid(),
                "service_token": os.environ.get("DEEPCHOICE_SERVICE_TOKEN"),
                "started_at_epoch": time.time(), "wall_clock_max_s": 900,
            }}), encoding="utf-8")
            time.sleep(0.4)
            (run_dir / "run_state.json").write_text(json.dumps({{
                "task_id": "normal-task", "state": "complete", "pid": os.getpid(),
                "service_token": os.environ.get("DEEPCHOICE_SERVICE_TOKEN"),
                "started_at_epoch": time.time() - 0.4, "wall_clock_max_s": 900,
            }}), encoding="utf-8")
            raise SystemExit(0)
        """), encoding="utf-8")
        env = dict(os.environ)
        env["DEEPCHOICE_SERVICE_TOKEN"] = "normal-token"
        child = subprocess.Popen([sys.executable, str(script)], env=env)
        try:
            record = run_guard.guard_service(
                child,
                outputs_dir=tmp_path,
                wall_clock_max_s=30.0,
                service_started_epoch=time.time() - 1,
                cancel_fn=lambda task_id: "not_called",
                service_token="normal-token",
                poll_s=0.05,
                grace_s=1.0,
                kill_grace_s=1.0,
                log=lambda message: None,
            )
        finally:
            if child.poll() is None:
                child.kill()
        assert record["forced"] is False, f"a normal run was killed: {record}"
        assert record["reason"] == "service_exited"
        assert child.returncode == 0
        # A normal exit must leave durable evidence even when the launcher's
        # redirected stdout is lost; otherwise the exit is unprovable later.
        persisted = json.loads((tmp_path / "guard_record.json").read_text(encoding="utf-8"))
        assert persisted["reason"] == "service_exited"
        assert persisted["task_id"] == "normal-task"
        assert persisted["run_state"] == "complete"
        assert persisted["record_path"].endswith("guard_record.json")

    def test_a_finished_older_run_never_supplies_the_deadline(self, tmp_path):
        outputs = tmp_path / ("outputs")
        for task_id, state, started in (
                ("old-done", "complete", time.time() - 3600),
                ("old-running", "running", time.time() - 3600)):
            run_dir = outputs / task_id
            run_dir.mkdir(parents=True)
            (run_dir / "run_state.json").write_text(json.dumps({
                "task_id": task_id, "state": state, "started_at_epoch": started,
            }), encoding="utf-8")
        assert run_guard.find_active_run(outputs, time.time() - 10) is None


class TestRunRecord:
    def test_the_record_starts_with_identity_and_limits(self, tmp_path):
        import run_limits

        run_limits.begin_run("task-1", str(tmp_path))
        record = json.loads((tmp_path / "run_state.json").read_text(encoding="utf-8"))
        counts = json.loads((tmp_path / "run_limits_counts.json").read_text(encoding="utf-8"))
        assert record["task_id"] == "task-1"
        assert record["state"] == "running"
        assert isinstance(record["started_at_epoch"], (int, float))
        assert record["wall_clock_max_s"] == run_limits.WALL_CLOCK_MAX_S
        assert record["llm_requests_max"] == run_limits.LLM_REQUESTS_MAX
        assert counts["task_id"] == "task-1"

    def test_a_count_change_is_written_before_the_run_ends(self, tmp_path):
        import run_limits

        run_limits.begin_run("task-2", str(tmp_path))
        run_limits._state["llm_requests"] += 2
        run_limits._persist_active()
        counts = json.loads((tmp_path / "run_limits_counts.json").read_text(encoding="utf-8"))
        assert counts["llm_requests"] == 2
        # The run has not ended; the file exists anyway.
        assert json.loads((tmp_path / "run_state.json").read_text(encoding="utf-8"))["state"] == "running"

    def test_the_end_state_is_recorded_and_never_lies(self, tmp_path):
        import run_limits

        run_limits.begin_run("task-3", str(tmp_path))
        run_limits.end_run("failed", "boom")
        record = json.loads((tmp_path / "run_state.json").read_text(encoding="utf-8"))
        assert record["state"] == "failed"
        assert record["detail"] == "boom"
        assert record["ended_at_epoch"] >= record["started_at_epoch"]


class TestEmptySourceIsNotAFailure:
    def test_multi_retriever_reports_empty_separately(self, monkeypatch):
        from deepchoice.agents import multi_retriever as mr

        class EmptyRetriever:
            source = "fake"

            async def search(self, *args, **kwargs):
                return {"source": "fake", "status": "empty", "results": [],
                        "error": None, "empty_reason": "no_research_material",
                        "latency_ms": 1}

        monkeypatch.setattr(mr, "RETRIEVER_REGISTRY", {"fake": EmptyRetriever})
        monkeypatch.setattr(mr, "harvest", lambda *a, **k: [])
        monkeypatch.setattr(mr, "extract_terms", lambda *a, **k: [])
        state = {"task": {"query": "q", "candidate_techs": []}, "sub_questions": []}
        out = asyncio.run(mr.MultiRetrieverAgent().run(state))

        assert out["partial_failures"] == []
        assert out["empty_sources"] == [{"source": "fake",
                                         "reason": "no_research_material"}]
        signal = out["quality_signals"][0]
        assert signal["retrievers_failed"] == 0
        assert signal["retrievers_empty"] == 1


class TestRunRecordGatesDispatch:
    """A run that cannot write its identity/start/limits record must not start."""

    def test_a_write_denial_fails_the_task_before_any_node_runs(self, tmp_path,
                                                                monkeypatch):
        import deepchoice.server.app as app_module
        import run_limits

        # Real write denial at the filesystem level: the run output directory path
        # exists as a regular file, so creating the per-run directory fails.
        blocker = tmp_path / "outputs"
        blocker.write_text("not a directory", encoding="utf-8")

        called = {"astream": 0}

        class StubOrchestrator:
            def __init__(self, task, checkpointer=None, thread_id=None):
                self.task_id = "no-record-task"
                self.checkpointer = None
                self.live_phase = None

            async def astream_research_task(self):
                called["astream"] += 1
                if False:  # pragma: no cover - an empty async generator
                    yield {}

            async def get_state(self):
                return None

        async def no_saver():
            return None

        monkeypatch.setattr(app_module, "OUTPUT_DIR", blocker)
        monkeypatch.setattr(app_module, "ChiefEditorAgent", StubOrchestrator)
        monkeypatch.setattr(app_module, "_get_sqlite_saver", no_saver)

        before = (run_limits._state["llm_requests"],
                  run_limits._state["tavily_posts"])
        from fastapi.testclient import TestClient

        with TestClient(app_module.app) as client:
            response = client.post("/research", json={"query": "q"})
            assert response.status_code == 200
            task_id = response.json()["task_id"]
            status = {}
            for _ in range(100):
                status = client.get(f"/research/{task_id}/status").json()
                if status["status"] != "running":
                    break
                time.sleep(0.02)

        # The task failed explicitly rather than staying "running".
        assert status["status"] == "failed", status
        assert "run record" in status["error"]
        # No research node ran and no research outbound call was made.
        assert called["astream"] == 0
        after = (run_limits._state["llm_requests"],
                 run_limits._state["tavily_posts"])
        assert after == before
        assert app_module._active_tasks[task_id]["status"] == "failed"

    def test_begin_run_raises_when_the_record_cannot_be_written(self, tmp_path,
                                                                monkeypatch):
        import run_limits

        def broken_write(record, strict=False):
            raise OSError("disk full")

        monkeypatch.setattr(run_limits, "_write_run_state", broken_write)
        with pytest.raises(run_limits.RunRecordError) as excinfo:
            run_limits.begin_run("task-x", str(tmp_path / "run"))
        assert "run record could not be established" in str(excinfo.value)

    def test_begin_run_fails_when_the_directory_cannot_be_created(self, tmp_path):
        import run_limits

        blocker = tmp_path / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        with pytest.raises(run_limits.RunRecordError):
            run_limits.begin_run("task-y", str(blocker / "run"))

    def test_begin_run_rejects_counters_that_belong_to_another_run(self, tmp_path,
                                                                   monkeypatch):
        """A leftover counts file must not satisfy the record precondition."""
        import run_limits

        run_dir = tmp_path / "run"
        run_dir.mkdir()
        (run_dir / "run_limits_counts.json").write_text(json.dumps({
            "task_id": "some-other-task", "run_started_at_epoch": 1.0,
        }), encoding="utf-8")
        # The fresh counts write fails silently (non-strict persist), leaving the
        # leftover file for the identity check to reject.
        monkeypatch.setattr(run_limits, "persist_counts",
                            lambda directory=None: str(run_dir / "run_limits_counts.json"))
        with pytest.raises(run_limits.RunRecordError) as excinfo:
            run_limits.begin_run("task-z", str(run_dir))
        assert "do not belong to this run" in str(excinfo.value)


class TestGuardBindsTheLaunchTree:
    def _mock_binding(self, monkeypatch, bound_pid, source="test_bound"):
        def fake_bind(launcher_pid, record_pid):
            return {
                "launcher_pid": launcher_pid, "record_pid": record_pid,
                "record_pid_matched_launch": False, "bound_pid": bound_pid,
                "source": source, "candidates": [], "reason": "test",
            }

        monkeypatch.setattr(run_guard, "bind_service_process", fake_bind)
        return fake_bind

    @pytest.mark.skipif(os.environ.get("CI") == "true",
                        reason="process-tree topology differs on hosted CI runners")
    @_requires_process_termination
    def test_a_record_naming_an_unrelated_process_is_not_signalled(self, tmp_path):
        decoy = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(120)"])
        token = "bind-token"
        # The service interpreter writes a run record naming an unrelated process
        # (the decoy) and blocks: the guard must bind the interpreter through the
        # launch relationship and never signal the pid named only by the record.
        run_dir, child = _spawn_redirected(tmp_path, "unrelated_record", """
            import json, os, pathlib, time
            run_dir = pathlib.Path({run_dir})
            (run_dir / "run_state.json").write_text(json.dumps({{
                "task_id": {task_id}, "state": "running", "pid": {decoy_pid},
                "service_token": os.environ.get("DEEPCHOICE_SERVICE_TOKEN"),
                "started_at_epoch": time.time(),
            }}), encoding="utf-8")
            time.sleep(600)
        """, "bind-task", token=token, decoy_pid=decoy.pid)
        try:
            record = run_guard.guard_service(
                child,
                outputs_dir=tmp_path,
                wall_clock_max_s=1.0,
                service_started_epoch=time.time() - 1,
                cancel_fn=lambda task_id: "not_attempted",
                service_token=token,
                poll_s=0.05,
                grace_s=0.2,
                kill_grace_s=3.0,
                log=lambda message: None,
            )
            # Capture before cleanup, so the assertion sees the state the guard
            # left behind.
            decoy_survived = decoy.poll() is None
        finally:
            if child.poll() is None:
                child.kill()
            try:
                run_guard.terminate_pid(decoy.pid)
            except Exception:
                decoy.kill()

        assert record["forced"] is True
        assert record["binding"]["source"] == "launch_relationship"
        assert record["binding"]["record_pid_matched_launch"] is False
        assert record["binding"]["bound_pid"] != decoy.pid
        assert record["record_pid_signalled"] is False, \
            "the pid named in the record must not be signalled when it is unrelated"
        assert record["exit_confirmed"] is True
        # The unrelated process survived the stop.
        assert decoy_survived, "a process named only by the run record was signalled"

    def test_a_failed_interpreter_stop_is_not_reported_as_confirmed(self, tmp_path,
                                                                    monkeypatch):
        """Launcher-created process already gone, bound interpreter survives."""
        survivor = subprocess.Popen([sys.executable, "-c",
                                     "import time; time.sleep(120)"])
        self._mock_binding(monkeypatch, survivor.pid)
        monkeypatch.setattr(run_guard, "terminate_pid", lambda pid: False)

        token = "fail-token"
        run_dir = tmp_path / "fail-run"
        run_dir.mkdir()
        (run_dir / "run_state.json").write_text(json.dumps({
            "task_id": "fail-task", "state": "running", "pid": survivor.pid,
            "service_token": token, "started_at_epoch": time.time() - 1,
        }), encoding="utf-8")
        (run_dir / "run_limits_counts.json").write_text(json.dumps({
            "llm_requests": 5, "tavily_posts": 1}), encoding="utf-8")

        # The launcher-created process exits immediately; the record's run was
        # armed before that.
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(0.2)"])
        try:
            record = run_guard.guard_service(
                child, outputs_dir=tmp_path, wall_clock_max_s=900.0,
                service_started_epoch=time.time() - 1,
                cancel_fn=lambda task_id: "not_attempted", service_token=token,
                poll_s=0.05, grace_s=0.1, kill_grace_s=0.2,
                log=lambda message: None)
        finally:
            try:
                run_guard.terminate_pid(survivor.pid)
            except Exception:
                survivor.kill()

        assert record["reason"] == "launcher_exited"
        assert record["exit_confirmed"] is False, \
            "a surviving interpreter must not be reported as a confirmed stop"
        assert record["stop_failed"] is True
        assert record["residual"]["residual_pids"], "the surviving process must be named"
        assert any(item["alive"] for item in record["residual"]["residual_pids"])
        stop_file = run_dir / "guard_stop.json"
        written = json.loads(stop_file.read_text(encoding="utf-8"))
        assert written["stop_failed"] is True
        assert written["exit_confirmed"] is False
        assert written["residual"]["residual_pids"]

    def test_an_unbound_stop_reports_stop_failed_and_residual_identity(self, tmp_path,
                                                                      monkeypatch):
        """If nothing can be bound, no pid is signalled, and the stop record names
        the identity that may still be running."""
        token = "unbound-token"
        run_dir = tmp_path / "unbound-run"
        run_dir.mkdir()
        child_script = tmp_path / "unbound_child.py"
        child_script.write_text(textwrap.dedent("""
            import json, os, pathlib, sys, time
            run_dir = pathlib.Path(sys.argv[1])
            (run_dir / "run_state.json").write_text(json.dumps({
                "task_id": "unbound-task", "state": "running", "pid": os.getpid(),
                "service_token": os.environ.get("DEEPCHOICE_SERVICE_TOKEN"),
                "started_at_epoch": time.time(),
            }), encoding="utf-8")
            time.sleep(600)
        """), encoding="utf-8")
        env = dict(os.environ)
        env["DEEPCHOICE_SERVICE_TOKEN"] = token
        child = subprocess.Popen([sys.executable, str(child_script), str(run_dir)],
                                 env=env)
        run_record = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                run_record = json.loads(
                    (run_dir / "run_state.json").read_text(encoding="utf-8"))
                break
            except Exception:
                time.sleep(0.05)
        assert run_record, "fixture: the child must write the run record"
        interpreter_pid = run_record["pid"]

        signalled = []

        def unresolved_bind(launcher_pid, record_pid):
            return {"launcher_pid": launcher_pid, "record_pid": record_pid,
                    "record_pid_matched_launch": False, "bound_pid": None,
                    "source": "unresolved", "candidates": [], "reason": "test"}

        monkeypatch.setattr(run_guard, "bind_service_process", unresolved_bind)
        monkeypatch.setattr(run_guard, "terminate_pid",
                            lambda pid: signalled.append(pid) or True)
        try:
            record = run_guard.guard_service(
                child, outputs_dir=tmp_path, wall_clock_max_s=1.0,
                service_started_epoch=time.time() - 1,
                cancel_fn=lambda task_id: "not_attempted", service_token=token,
                poll_s=0.05, grace_s=0.2, kill_grace_s=1.0,
                log=lambda message: None)
        finally:
            subprocess.run(["taskkill", "/PID", str(interpreter_pid), "/F"],
                           capture_output=True, text=True)
            if child.poll() is None:
                child.kill()

        assert signalled == [], "an unbound pid must never be signalled"
        assert record["forced"] is True
        assert record["exit_confirmed"] is False
        assert record["stop_failed"] is True
        residual = record["residual"]
        assert residual["record_pid"] == interpreter_pid
        identities = {item["pid"] for item in residual["residual_pids"]}
        assert interpreter_pid in identities, \
            "the unverified record pid must be reported as a residual identity"

    @_requires_process_termination
    def test_a_terminal_task_state_does_not_end_enforcement(self, tmp_path):
        """A cancelled coroutine may leave a worker thread blocked: the guard must
        keep the deadline armed and still stop the process."""
        token = "cancel-token"
        run_dir = tmp_path / "cancel-run"
        run_dir.mkdir()
        child_script = tmp_path / "cancel_child.py"
        child_script.write_text(textwrap.dedent("""
            import json, os, pathlib, sys, time
            run_dir = pathlib.Path(sys.argv[1])
            base = {
                "task_id": "cancel-task", "pid": os.getpid(),
                "service_token": os.environ.get("DEEPCHOICE_SERVICE_TOKEN"),
                "started_at_epoch": time.time(),
            }
            (run_dir / "run_state.json").write_text(
                json.dumps({**base, "state": "running"}), encoding="utf-8")
            time.sleep(0.1)
            # The task reports itself cancelled while this process (a worker in
            # the real system) is still running.
            (run_dir / "run_state.json").write_text(
                json.dumps({**base, "state": "cancelled"}), encoding="utf-8")
            time.sleep(20)
        """), encoding="utf-8")
        env = dict(os.environ)
        env["DEEPCHOICE_SERVICE_TOKEN"] = token
        child = subprocess.Popen([sys.executable, str(child_script), str(run_dir)],
                                 env=env)
        outcome = {}
        started = time.monotonic()

        def run_guard_call():
            outcome["record"] = run_guard.guard_service(
                child, outputs_dir=tmp_path, wall_clock_max_s=0.8,
                service_started_epoch=time.time() - 1,
                cancel_fn=lambda task_id: "cancelled_by_guard",
                service_token=token,
                poll_s=0.05, grace_s=0.2, kill_grace_s=3.0,
                log=lambda message: None)

        worker = threading.Thread(target=run_guard_call, daemon=True)
        worker.start()
        worker.join(timeout=8.0)
        elapsed = time.monotonic() - started
        if worker.is_alive():
            # A guard that treats a terminal task state as a stopped process would
            # wait for the blocked child instead of enforcing the deadline. Kill
            # the child to let the worker unwind, then fail rather than hang.
            child.kill()
            worker.join(timeout=5.0)
            pytest.fail("the guard did not enforce the deadline for a terminal "
                        "task state whose process was still running")
        if child.poll() is None:
            child.kill()
        record = outcome["record"]

        assert record["forced"] is True
        assert record["reason"] == "wall_clock", \
            "a terminal task state must not be treated as a stopped process"
        assert record["task_state_at_stop"] == "cancelled"
        assert record["exit_confirmed"] is True
        assert elapsed < 8.0, f"the guard took too long: {elapsed:.2f}s"

    def test_an_already_dead_bound_process_is_not_signalled(self, tmp_path,
                                                            monkeypatch):
        """If the bound process is gone before the signal, no pid is signalled."""
        signalled = []
        monkeypatch.setattr(run_guard, "bind_service_process",
                            lambda launcher, record: {
                                "launcher_pid": launcher, "record_pid": record,
                                "record_pid_matched_launch": False,
                                "bound_pid": 999999, "source": "test_bound",
                                "candidates": [], "reason": "test"})
        monkeypatch.setattr(run_guard, "terminate_pid",
                            lambda pid: signalled.append(pid) or True)
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(2)"])
        try:
            record = run_guard._stop_bound_process(
                child, {"launcher_pid": child.pid, "record_pid": None,
                        "bound_pid": 999999}, 0.2, 0.05)
        finally:
            child.kill()
        assert signalled == [], "an already-dead pid must not be signalled"
        assert record["bound_pid_signalled"] is False
        assert record["exit_confirmed"] is True, \
            "a process already gone is a confirmed stop"


    @pytest.mark.skipif(os.environ.get("CI") == "true",
                        reason="process-tree topology differs on hosted CI runners")
    def test_binding_uses_launch_relationship_when_record_is_unverified(self, tmp_path):
        _, launcher = _spawn_redirected(
            tmp_path, "binding_service", "import time\ntime.sleep(5)\n", "binding-task")
        interpreter = _wait_for_direct_child(launcher.pid)
        try:
            assert interpreter is not None, \
                "the redirector must start exactly one service interpreter"
            unverified = run_guard.bind_service_process(launcher.pid, 999999)
            assert unverified["bound_pid"] == interpreter
            assert unverified["source"] == "launch_relationship"
            corroborated = run_guard.bind_service_process(launcher.pid, interpreter)
            assert corroborated["bound_pid"] == interpreter
            assert corroborated["source"] == "record_corroborated"
        finally:
            try:
                if interpreter is not None:
                    run_guard.terminate_pid(interpreter)
            except Exception:
                pass
            if launcher.poll() is None:
                launcher.kill()
            launcher.wait(timeout=10)

    def test_binding_is_unavailable_without_process_enumeration(self, monkeypatch):
        monkeypatch.setattr(run_guard, "direct_children", lambda pid: None)
        binding = run_guard.bind_service_process(4242, 4243)
        assert binding["bound_pid"] is None
        assert binding["source"] == "unavailable"

    def test_refresh_binding_reports_a_changed_target(self, monkeypatch):
        """A pid that can no longer be bound is replaced and the change recorded,
        so a later signal targets the current binding."""

        def rebound_bind(launcher_pid, record_pid):
            return {"launcher_pid": launcher_pid, "record_pid": record_pid,
                    "record_pid_matched_launch": False,
                    "bound_pid": 2222, "source": "test_bound",
                    "candidates": [], "reason": "test"}

        monkeypatch.setattr(run_guard, "bind_service_process", rebound_bind)
        refreshed = run_guard._refresh_binding(
            {"launcher_pid": 999, "record_pid": 5, "bound_pid": 1111})
        assert refreshed["bound_pid"] == 2222
        assert refreshed["rebound"] is True
        assert refreshed["rebound_from"] == 1111

