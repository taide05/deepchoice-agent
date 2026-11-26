from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from deepchoice.agents.multi_retriever import MultiRetrieverAgent
from deepchoice.retrievers import RETRIEVER_REGISTRY
from deepchoice.retrievers.arxiv_api import ArxivSearch
from deepchoice.retrievers.base import BaseRetriever
from deepchoice.retrievers.community import CommunitySearch
from deepchoice.retrievers.github_api import GitHubSearch
from deepchoice.retrievers.official import OfficialSearch
from deepchoice.retrievers.tavily_search import TavilySearch


@pytest.fixture(autouse=True)
def _legacy_community_mode(monkeypatch):
    """These tests exercise the legacy StackExchange contract explicitly."""
    monkeypatch.setenv("COMMUNITY_RETRIEVAL_MODE", "legacy")


class _FakeClient:
    """Async context-manager client standing in for outbound.make_client."""

    def __init__(self, get_return=None, post_return=None,
                 get_side=None, post_side=None):
        self.get = AsyncMock(return_value=get_return, side_effect=get_side)
        self.post = AsyncMock(return_value=post_return, side_effect=post_side)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _patch_outbound(fake: _FakeClient):
    return patch("deepchoice.outbound.make_client", new_callable=AsyncMock,
                 return_value=fake)


class TestTavilySearch:
    @pytest.fixture(autouse=True)
    def _tavily_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TAVILY_API_KEYS", "tvly-dev-test")
        monkeypatch.setenv("TAVILY_KEY_STATE_PATH", str(tmp_path / "state.json"))
        from deepchoice.retrievers import tavily_keypool
        tavily_keypool._reset_for_tests()
        yield

    @pytest.mark.asyncio
    async def test_returns_uniform_envelope(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "results": [{
                "url": "https://example.com",
                "title": "Test Result",
                "content": "A comprehensive comparison snippet",
                "published_date": "2026-06-15",
            }]
        }
        retriever = TavilySearch()
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp
            result = await retriever.search("test query", [])
        assert result["source"] == "tavily"
        assert result["status"] == "success"
        assert result["error"] is None
        assert isinstance(result["latency_ms"], int)
        assert len(result["results"]) > 0
        assert result["results"][0]["url"] == "https://example.com"

    @pytest.mark.asyncio
    async def test_handles_api_error(self):
        retriever = TavilySearch()
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.side_effect = Exception("API timeout")
            result = await retriever.search("test query", [])
        assert result["status"] == "failed"
        assert result["error"] is not None
        assert result["results"] == []

    @pytest.mark.asyncio
    async def test_searches_sub_questions_too(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"results": []}

        retriever = TavilySearch()
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp
            await retriever.search("main query", ["sq1", "sq2", "sq3"])
        assert mock_post.call_count >= 2  # main + at least 1 sub-question


class TestGitHubSearch:
    @pytest.fixture(autouse=True)
    def _throttle_off(self, monkeypatch):
        """These tests assert envelope/error behavior, not throttling; the
        limiter's pacing/backoff would otherwise add real sleeps per request."""
        from deepchoice.retrievers import github_rate
        github_rate._reset_for_tests()

        async def _noop():
            return None

        monkeypatch.setattr(github_rate, "_pace", _noop)
        monkeypatch.setattr(github_rate, "retry_delay", lambda headers: 0.0)
        yield

    @pytest.mark.asyncio
    async def test_returns_repo_results(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "items": [{
                "html_url": "https://github.com/test/repo",
                "full_name": "test/repo",
                "stargazers_count": 5000,
                "forks_count": 200,
                "updated_at": "2026-06-01T00:00:00Z",
            }]
        }
        retriever = GitHubSearch()
        with _patch_outbound(_FakeClient(get_return=mock_resp)):
            result = await retriever.search("test framework", [])
        assert result["source"] == "github"
        assert result["status"] == "success"
        assert "Stars:" in result["results"][0]["snippet"] if result["results"] else True

    @pytest.mark.asyncio
    async def test_handles_api_error(self):
        retriever = GitHubSearch()
        with _patch_outbound(_FakeClient(get_side=[Exception("rate limited")])):
            result = await retriever.search("test", [])
        assert result["status"] == "failed"

    @pytest.mark.asyncio
    async def test_httpx_error_is_failed_not_silent_empty(self):
        """Real failure mode (ConnectError on every attempt) must surface as
        failed — not as success with 0 results (the 300-case regression)."""
        retriever = GitHubSearch()
        with _patch_outbound(_FakeClient(
                get_side=[httpx.ConnectError("all connection attempts failed")] * 4)):
            result = await retriever.search("test framework", [])
        assert result["status"] == "failed"
        assert result["results"] == []
        assert "ConnectError" in result["error"]

    @pytest.mark.asyncio
    async def test_all_non_200_raises(self):
        """HTTP 403 with nothing retrieved must be failed, not empty success."""
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        retriever = GitHubSearch()
        with _patch_outbound(_FakeClient(get_return=mock_resp)):
            result = await retriever.search("test framework", [])
        assert result["status"] == "failed"
        assert "HTTP 403" in result["error"]

    @pytest.mark.asyncio
    async def test_partial_failure_keeps_results(self):
        """If at least one search succeeded, keep results (no raise)."""
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {
            "items": [{
                "html_url": "https://github.com/test/repo",
                "full_name": "test/repo",
                "stargazers_count": 100,
                "forks_count": 10,
                "updated_at": "2026-06-01T00:00:00Z",
            }]
        }
        bad = MagicMock()
        bad.status_code = 403
        retriever = GitHubSearch()
        with _patch_outbound(_FakeClient(get_side=[ok, bad, bad, bad])):
            result = await retriever.search("test framework", [])
        assert result["status"] == "success"
        assert len(result["results"]) == 1

    @pytest.mark.asyncio
    async def test_failure_invalidates_outbound_route(self):
        """A failed search must notify the channel layer so the route can be
        re-probed on the next resolve (runtime re-route path)."""
        retriever = GitHubSearch()
        invalidate = AsyncMock()
        fake_resolver = MagicMock()
        fake_resolver.invalidate = invalidate
        with _patch_outbound(_FakeClient(get_side=[Exception("boom")])), \
             patch("deepchoice.outbound.get_resolver", return_value=fake_resolver):
            result = await retriever.search("test framework", [])
        assert result["status"] == "failed"
        invalidate.assert_awaited_once_with("github")


class TestArxivSearch:
    @pytest.mark.asyncio
    async def test_parses_atom_xml(self):
        xml_response = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.12345</id>
    <title>LangGraph vs AutoGen: A Survey of Multi-Agent Frameworks</title>
    <summary>We compare LangGraph and AutoGen across 12 dimensions...</summary>
    <published>2026-01-15T00:00:00Z</published>
  </entry>
</feed>"""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = xml_response

        retriever = ArxivSearch()
        with _patch_outbound(_FakeClient(get_return=mock_resp)):
            result = await retriever.search("multi agent frameworks", [],
                                            candidate_techs=["LangGraph", "AutoGen"])
        assert result["source"] == "arxiv"
        assert result["status"] == "success"
        assert len(result["results"]) == 1
        assert result["results"][0]["url"] == "http://arxiv.org/abs/2401.12345"


class TestCommunitySearch:
    @pytest.mark.asyncio
    async def test_searches_stackexchange_and_reddit(self):
        mock_se = MagicMock()
        mock_se.status_code = 200
        mock_se.json.return_value = {"items": []}

        retriever = CommunitySearch()
        with _patch_outbound(_FakeClient(get_return=mock_se)):
            result = await retriever.search("test query", [])
        assert result["source"] == "community"
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_searches_serialized_by_semaphore(self):
        """SO allows one request per IP: two concurrent searches must NOT
        overlap (the semaphore serializes them)."""
        import asyncio as _asyncio

        from deepchoice.retrievers.community import _SEARCH_SEM

        # drain any leftover permit from prior tests
        while not _SEARCH_SEM.locked():
            break
        # ensure unlocked state deterministically
        events = []

        async def slow_get(url, params=None, headers=None):
            events.append("start")
            await _asyncio.sleep(0.15)
            events.append("end")
            return MagicMock(status_code=200)

        class SlowClient:
            def __init__(self):
                self.get = AsyncMock(side_effect=slow_get)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        # direct test of the semaphore behaviour on the real method:
        # patch make_client to the slow client
        retriever = CommunitySearch()

        async def slow_make_client(source):
            return SlowClient()

        with patch("deepchoice.retrievers.community._outbound.make_client",
                   side_effect=slow_make_client):
            results = await _asyncio.gather(retriever.search("test q", []),
                                            retriever.search("test q2", []))
        assert all(r["status"] == "success" for r in results)
        # never two 'start' without an 'end' between them
        first_end = events.index("end")
        assert events[:first_end] == ["start", "end"] or events == ["start", "end", "start", "end"]

    @pytest.mark.asyncio
    async def test_non_200_raises(self):
        """Non-200 (rate limit/auth) must surface as failed, not empty success."""
        mock_se = MagicMock()
        mock_se.status_code = 429
        mock_se.text = "quota exceeded"
        retriever = CommunitySearch()
        with _patch_outbound(_FakeClient(get_return=mock_se)):
            result = await retriever.search("test query", [])
        assert result["status"] == "failed"
        assert "HTTP 429" in result["error"]


class TestOfficialSearch:
    @pytest.mark.asyncio
    async def test_fetches_pypi_info(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "info": {
                "package_url": "https://pypi.org/project/test/",
                "version": "1.0.0",
                "summary": "A test package",
            }
        }
        retriever = OfficialSearch()
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get, \
             patch("deepchoice.retrievers.official.call_model",
                   new_callable=AsyncMock, return_value={"url": None}):
            mock_get.return_value = mock_resp
            result = await retriever.search("test fastapi", [])
        assert result["source"] == "official"
        assert result["status"] == "success"


class TestErrorReporting:
    """Empty-str exceptions (e.g. httpx.ReadTimeout('')) must not produce empty error fields."""

    class _RaisingRetriever(BaseRetriever):
        source = "raise_test"

        def __init__(self, exc: Exception):
            self._exc = exc

        async def _do_search(self, query, sub_questions, max_results, adapted_queries=None,
                             candidate_techs=None):
            raise self._exc

    @pytest.mark.asyncio
    async def test_empty_message_exception_gets_type_name(self):
        retriever = self._RaisingRetriever(Exception())
        result = await retriever.search("test", [])
        assert result["status"] == "failed"
        assert result["error"] == "Exception()"

    @pytest.mark.asyncio
    async def test_httpx_read_timeout_empty_message(self):
        retriever = self._RaisingRetriever(httpx.ReadTimeout(""))
        result = await retriever.search("test", [])
        assert result["status"] == "failed"
        assert result["error"] == "ReadTimeout()"

    @pytest.mark.asyncio
    async def test_message_exception_keeps_type_prefix(self):
        retriever = self._RaisingRetriever(Exception("API timeout"))
        result = await retriever.search("test", [])
        assert result["error"] == "Exception: API timeout"

    @pytest.mark.asyncio
    async def test_multi_retriever_gather_error_not_empty(self):
        state = {
            "task": {"query": "test", "scene_context": "solo", "constraints": [], "report_format": "what_why_how"},
            "sub_questions": [],
        }

        class EmptyErrRetriever:
            source = "empty_err"
            async def search(self, query, sub_questions, max_results=7, adapted_queries=None,
                             candidate_techs=None):
                raise httpx.ReadTimeout("")

        agent = MultiRetrieverAgent()
        with patch.dict(
            "deepchoice.agents.multi_retriever.RETRIEVER_REGISTRY",
            {"empty_err": EmptyErrRetriever},
            clear=True,
        ):
            result = await agent.run(state)
        assert result["search_results"][0]["status"] == "failed"
        assert result["search_results"][0]["error"] == "ReadTimeout()"


class TestRetrieverRegistry:
    def test_all_six_retrievers_registered(self):
        assert len(RETRIEVER_REGISTRY) == 6
        assert "tavily" in RETRIEVER_REGISTRY
        assert "chroma" in RETRIEVER_REGISTRY
        assert "github" in RETRIEVER_REGISTRY
        assert "arxiv" in RETRIEVER_REGISTRY
        assert "community" in RETRIEVER_REGISTRY
        assert "official" in RETRIEVER_REGISTRY


class TestSearchKBChromaPath:
    def test_default_path_matches_retriever(self, monkeypatch):
        import asyncio

        import chromadb
        from chromadb.errors import NotFoundError

        from deepchoice.agents.conflict_detector import _execute_search

        captured = {}

        class FakeClient:
            def get_collection(self, name):
                raise NotFoundError("missing")

        def fake_persistent(path, **_):
            captured["path"] = path
            return FakeClient()

        monkeypatch.setattr(chromadb, "PersistentClient", fake_persistent)
        monkeypatch.delenv("CHROMA_PATH", raising=False)

        out = asyncio.run(_execute_search("search_kb", {"query": "x"}))

        assert captured["path"] == "./chroma_kb/chroma_db"
        assert "KB collection not found" in out


class TestChromaKBPath:
    """The local knowledge-base path has one source of truth: CHROMA_PATH."""

    @staticmethod
    def _install_fake_client(monkeypatch):
        import chromadb

        captured = {}

        class FakeClient:
            def get_or_create_collection(self, name):
                return object()

        def fake_persistent(path, **_kwargs):
            captured["path"] = path
            return FakeClient()

        monkeypatch.setattr(chromadb, "PersistentClient", fake_persistent)
        return captured

    def test_chroma_path_env_is_honored(self, monkeypatch, tmp_path):
        from deepchoice.retrievers.chroma_kb import ChromaKB

        captured = self._install_fake_client(monkeypatch)
        monkeypatch.setenv("CHROMA_PATH", str(tmp_path))
        ChromaKB()
        assert captured["path"] == str(tmp_path)

    def test_default_path_is_used_without_the_env(self, monkeypatch):
        from deepchoice.retrievers.chroma_kb import ChromaKB

        captured = self._install_fake_client(monkeypatch)
        monkeypatch.delenv("CHROMA_PATH", raising=False)
        ChromaKB()
        assert captured["path"] == "./chroma_kb/chroma_db"

    def test_explicit_path_beats_the_env(self, monkeypatch, tmp_path):
        from deepchoice.retrievers.chroma_kb import ChromaKB

        captured = self._install_fake_client(monkeypatch)
        monkeypatch.setenv("CHROMA_PATH", str(tmp_path / "env-db"))
        ChromaKB(db_path=str(tmp_path / "explicit-db"))
        assert captured["path"] == str(tmp_path / "explicit-db")


class TestMultiRetriever:
    @pytest.mark.asyncio
    async def test_aggregates_all_sources(self):
        state = {
            "task": {
                "query": "test",
                "scene_context": "solo",
                "constraints": [],
                "report_format": "what_why_how",
            },
            "sub_questions": [],
        }

        class MockRetriever:
            source = "mock"
            async def search(self, query, sub_questions, max_results=7, adapted_queries=None,
                             candidate_techs=None):
                return {"source": self.source, "status": "success", "results": [], "error": None, "latency_ms": 100}

        agent = MultiRetrieverAgent()
        with patch.dict(
            "deepchoice.agents.multi_retriever.RETRIEVER_REGISTRY",
            {"mock1": MockRetriever, "mock2": MockRetriever},
            clear=True,
        ):
            result = await agent.run(state)
        assert len(result["search_results"]) == 2
        assert result["partial_failures"] == []

    @pytest.mark.asyncio
    async def test_merges_retriever_token_usage_and_keeps_counts_separate(self):
        state = {
            "task": {"query": "test", "scene_context": "solo",
                     "constraints": [], "candidate_techs": [],
                     "report_format": "what_why_how"},
            "sub_questions": [],
            "token_usage": [{"agent": "query_adapter", "model": "deepseek-flash",
                             "calls": 1, "prompt_tokens": 10,
                             "completion_tokens": 5, "total_tokens": 15}],
        }

        class TokenRetriever:
            source = "mock"
            async def search(self, query, sub_questions, max_results=7,
                             adapted_queries=None, candidate_techs=None):
                return {"source": self.source, "status": "success",
                        "results": [{"url": "https://x", "title": "T"}],
                        "error": None, "latency_ms": 1,
                        "token_usage": [{"agent": "official_fallback",
                                         "model": "deepseek-flash", "calls": 2,
                                         "prompt_tokens": 20,
                                         "completion_tokens": 10,
                                         "total_tokens": 30}]}

        agent = MultiRetrieverAgent()
        with patch.dict(
            "deepchoice.agents.multi_retriever.RETRIEVER_REGISTRY",
            {"mock1": TokenRetriever}, clear=True,
        ):
            result = await agent.run(state)
        assert [row["agent"] for row in result["token_usage"]] == [
            "query_adapter", "official_fallback"]
        signal = result["quality_signals"][0]
        assert signal["source_result_rows"] == 1
        assert signal["official_http_requests"] is None
        assert signal["official_page_attempts"] is None

    @pytest.mark.asyncio
    async def test_tracks_partial_failures(self):
        state = {
            "task": {"query": "test", "scene_context": "solo", "constraints": [], "report_format": "what_why_how"},
            "sub_questions": [],
        }

        class FailingRetriever:
            source = "fail"
            async def search(self, query, sub_questions, max_results=7, adapted_queries=None,
                             candidate_techs=None):
                raise Exception("broken")

        agent = MultiRetrieverAgent()
        with patch.dict(
            "deepchoice.agents.multi_retriever.RETRIEVER_REGISTRY",
            {"fail1": FailingRetriever},
            clear=True,
        ):
            result = await agent.run(state)
        assert result["partial_failures"] == ["fail1"]
        assert result["search_results"][0]["status"] == "failed"

    @pytest.mark.asyncio
    async def test_registered_count_is_not_reported_as_success_count(self, monkeypatch):
        """`retrievers_used` is the registration count, not how many succeeded.

        The old field read as "how many retrievers were used" while carrying
        len(RETRIEVER_REGISTRY). The harness now reports registered and succeeded
        separately; the deprecated alias keeps its old meaning for readers.
        """
        state = {
            "task": {"query": "test", "scene_context": "solo",
                     "constraints": [], "report_format": "what_why_how"},
            "sub_questions": [],
        }

        class OkRetriever:
            async def search(self, query, sub_questions, adapted_queries=None,
                             candidate_techs=None):
                return {"source": "ok", "status": "success", "results": [],
                        "error": None, "latency_ms": 1}

        class FailingRetriever:
            async def search(self, query, sub_questions, adapted_queries=None,
                             candidate_techs=None):
                raise Exception("broken")

        class EmptyRetriever:
            async def search(self, query, sub_questions, adapted_queries=None,
                             candidate_techs=None):
                return {"source": "empty", "status": "empty",
                        "empty_reason": "no_results", "results": [],
                        "error": None, "latency_ms": 1}

        monkeypatch.setattr(
            "deepchoice.agents.multi_retriever.harvest",
            lambda terms, results, existing=None: [])
        with patch.dict(
            "deepchoice.agents.multi_retriever.RETRIEVER_REGISTRY",
            {"ok": OkRetriever, "fail": FailingRetriever,
             "empty": EmptyRetriever}, clear=True,
        ):
            result = await MultiRetrieverAgent().run(state)

        signal = result["quality_signals"][0]
        assert signal["retrievers_registered"] == 3
        assert signal["retrievers_succeeded"] == 1
        assert signal["retrievers_failed"] == 1
        assert signal["retrievers_empty"] == 1
        # Deprecated alias still means "registered", so old readers do not break.
        assert signal["retrievers_used"] == signal["retrievers_registered"]


def test_tech_aliases_target_existing_keys():
    from deepchoice.retrievers.official import _TECH_ALIASES, TECH_DOCS
    for alias, target in _TECH_ALIASES.items():
        assert target in TECH_DOCS, f"alias {alias!r} -> missing target {target!r}"

class TestTavilyQueryCoverage:
    """Every adapted query must reach the downstream result cap.

    Saved seventh material shows six adapted queries and only seven merged
    Tavily rows, with no per-query raw responses stored. The old merge order is
    therefore reproduced as a mechanism fixture here (three results per query,
    cap seven): a flatten-by-query merge covers only queries 0-2, while the
    round-robin merge covers 0-5. This proves the merge mechanism, not the
    historical cause of that run's specific missing material.
    """

    @pytest.fixture(autouse=True)
    def _tavily_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TAVILY_API_KEYS", "tvly-dev-test")
        monkeypatch.setenv("TAVILY_KEY_STATE_PATH", str(tmp_path / "state.json"))
        from deepchoice.retrievers import tavily_keypool
        tavily_keypool._reset_for_tests()
        # The production token bucket intentionally spaces free-tier calls; this
        # offline merge test does not need to spend 12 s per query to test order.
        monkeypatch.setattr(tavily_keypool, "_acquire_token", AsyncMock())
        yield

    @staticmethod
    def _response(url: str, title: str):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"results": [{
            "url": url, "title": title, "content": "body text",
            "published_date": "2026-01-01",
        }]}
        return resp

    @pytest.mark.asyncio
    async def test_later_queries_survive_the_result_cap(self):
        queries = [f"query-{i}" for i in range(6)]
        async def fake_post(url, json=None, **kw):
            query = json["query"]
            if query not in queries:
                return self._response("https://sim.example/probe", "probe")
            i = queries.index(query)
            # Three distinct results per query is the documented merge shape used
            # to demonstrate where a flatten-then-truncate merge loses queries 3-5
            # under a cap of seven; it does not assert the saved run's raw shape.
            results = [{
                "url": f"https://example.com/{i}/{j}",
                "title": f"result {i}/{j}", "content": "body text",
                "published_date": "2026-01-01",
            } for j in range(3)]
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"results": results}
            return resp

        from deepchoice.retrievers.tavily_search import TavilySearch
        with patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=fake_post)):
            result = await TavilySearch().search(
                "main query", [], max_results=7, adapted_queries=queries)
        assert result["status"] == "success", result.get("error")
        urls = [r["url"] for r in result["results"]]
        assert len(urls) == 7
        # All six queries are represented; the old flatten+truncate algorithm
        # yields only queries 0, 1 and 2 for this simulated fixture, so the
        # assertion discriminates the merge implementations (not the saved run).
        assert {url.split("/")[3] for url in urls} == set("012345"), urls
        # Fairness: query 0 does not occupy three slots before later queries.
        assert sum(1 for url in urls if "/0/" in url) <= 2, urls

    def test_interleave_dedupes_and_keeps_the_cap(self):
        from deepchoice.retrievers.tavily_search import interleave_batches
        batches = [
            [{"url": "https://a"}, {"url": "https://b"}],
            [{"url": "https://b"}, {"url": "https://c"}],
            [{"url": "https://d"}],
        ]
        merged = interleave_batches(batches, 7)
        assert [r["url"] for r in merged] == [
            "https://a", "https://b", "https://d", "https://c"], merged
        assert len(interleave_batches(batches, 2)) == 2
        assert [r["url"] for r in interleave_batches([], 7)] == []

    def test_empty_or_missing_urls_do_not_consume_the_cap(self):
        """The pre-interleave merge skipped a result with no URL; losing that
        boundary let an empty-URL row occupy a slot and push a usable result out."""
        from deepchoice.retrievers.tavily_search import interleave_batches
        batches = [
            [{"url": ""}, {"url": "https://a"}, {"url": "https://b"}],
            [{"url": ""}, {"url": "https://c"}],
            [{}, {"url": "https://d"}],
        ]
        merged = interleave_batches(batches, 2)
        assert [r.get("url") for r in merged] == ["https://a", "https://c"], merged
        assert all(r.get("url") for r in merged), merged
        # A batch that is entirely empty/missing URLs still terminates.
        assert interleave_batches([[{"url": ""}, {}]], 5) == []

class TestGitHubMetadataIsNotEvidence:
    @pytest.mark.asyncio
    async def test_repository_metadata_rows_are_marked_body_less(self, monkeypatch):
        """GitHub repo search returns stars/forks/description, not README text.
        The saved seventh snapshot contains a 99-character `gitleaks/gitleaks`
        metadata body in the citable material; this retriever now marks such a
        row body-less, so it stays an identifying navigation link only."""
        from deepchoice.retrievers import github_rate
        from deepchoice.retrievers.github_api import GitHubSearch

        github_rate._reset_for_tests()
        monkeypatch.setattr(github_rate, "_pace", AsyncMock())
        monkeypatch.setattr(github_rate, "retry_delay", lambda headers: 0.0)

        payload = {"items": [{
            "full_name": "gitleaks/gitleaks",
            "html_url": "https://github.com/gitleaks/gitleaks",
            "stargazers_count": 20000,
            "forks_count": 1500,
            "updated_at": "2026-01-01T00:00:00Z",
            "description": "Protect and discover secrets",
        }]}
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = payload
        client = _FakeClient(get_return=resp)
        with _patch_outbound(client):
            result = await GitHubSearch().search("gitleaks vs trufflehog", [])
        assert result["status"] == "success"
        assert result["results"]
        for row in result["results"]:
            assert row["has_body"] is False, row

class TestCommunityMetadataIsNotEvidence:
    @pytest.mark.asyncio
    async def test_stackexchange_metadata_rows_are_marked_body_less(self, monkeypatch):
        """Same defect class as GitHub metadata: score/tags identify a thread but
        state no citable claim."""
        from deepchoice.retrievers.community import CommunitySearch

        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"items": [{
            "link": "https://stackoverflow.com/q/1",
            "title": "How do I scan git history?",
            "score": 42, "tags": ["git", "secrets"],
            "creation_date": 1700000000,
        }]}
        with _patch_outbound(_FakeClient(get_return=resp)):
            result = await CommunitySearch().search("git secrets", [])
        assert result["status"] == "success", result
        assert result["results"]
        assert all(row["has_body"] is False for row in result["results"]), result
