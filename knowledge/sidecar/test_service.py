"""Service tests — degradation behaviour and the MCP tool surface.

The rule under test throughout: infrastructure failure degrades to an empty,
well-formed answer; caller error raises.
"""

import pytest

from embed import EmbedError
from mcp_tools import build_tools
from service import JobStore, KnowledgeService
from store import StoreError


class FakeStore:
    def __init__(self, hits=None, fail=False):
        self._hits = hits or []
        self.fail = fail
        self.searched_with_pipeline = None

    def search(self, body, use_pipeline):
        if self.fail:
            raise StoreError("opensearch unreachable: ConnectError")
        self.searched_with_pipeline = use_pipeline
        return list(self._hits)

    def get_chunk(self, doc_id):
        if self.fail:
            raise StoreError("down")
        return {"id": doc_id, "source": "s", "path": "a.py", "chunk": 2, "text": "body"}

    def neighbours(self, source, path, lo, hi):
        return [{"id": f"c{i}", "chunk": i} for i in range(lo, hi + 1)]

    def counts(self):
        if self.fail:
            raise StoreError("down")
        return {"total": 1, "by_source": {"repo:x": 1}, "by_kind": {"code": 1}, "embed_models": []}

    def indices(self):
        return [{"index": "agent-notes", "docs": "3", "size": "4kb"}]

    def snapshots(self):
        return []

    def health(self):
        return {"reachable": not self.fail}

    def forget(self, source):
        return 4


class FakeEmbedder:
    model_version = "nomic-embed-text+prefix@v1"

    def __init__(self, fail=False):
        self.fail = fail
        self.queries = []

    def embed_query(self, text):
        if self.fail:
            raise EmbedError("ollama unreachable or failed: ConnectError")
        self.queries.append(text)
        return [0.1] * 768

    def embed_documents(self, texts):
        if self.fail:
            raise EmbedError("ollama unreachable or failed: ConnectError")
        return [[0.1] * 768 for _ in texts]

    def available(self):
        return (not self.fail, "nomic-embed-text")


class FakeCfg:
    @staticmethod
    def index_roots():
        return ["/workspace"]

    max_file_bytes = staticmethod(lambda: 1_000_000)
    code_window_lines = staticmethod(lambda: 80)
    code_overlap_lines = staticmethod(lambda: 15)
    code_max_chars = staticmethod(lambda: 4000)
    doc_chunk_chars = staticmethod(lambda: 1600)
    doc_overlap_chars = staticmethod(lambda: 320)
    embed_batch = staticmethod(lambda: 32)


def _service(tmp_path, store=None, embedder=None) -> KnowledgeService:
    return KnowledgeService(
        store or FakeStore(), embedder or FakeEmbedder(), FakeCfg(),
        JobStore(tmp_path / "jobs.jsonl"),
    )


# --- degrade, never fail (OPENSEARCH-SPEC) ----------------------------------------


def test_opensearch_down_returns_empty_not_an_error(tmp_path):
    svc = _service(tmp_path, store=FakeStore(fail=True))
    out = svc.search("anything")

    assert out["hits"] == []
    assert out["degraded"] == "opensearch_unreachable"


def test_ollama_down_falls_back_to_keyword(tmp_path):
    hits = [{"id": "1", "path": "a.py", "text": "x", "score": 1.0}]
    svc = _service(tmp_path, store=FakeStore(hits), embedder=FakeEmbedder(fail=True))
    out = svc.search("anything", mode="hybrid")

    assert out["mode"] == "keyword"
    assert out["degraded"] == "ollama_unreachable"
    assert len(out["hits"]) == 1  # still answers


def test_both_down_still_returns_a_well_formed_payload(tmp_path):
    svc = _service(tmp_path, store=FakeStore(fail=True), embedder=FakeEmbedder(fail=True))
    out = svc.search("anything")

    assert out["hits"] == [] and "degraded" in out


def test_keyword_mode_never_calls_the_embedder(tmp_path):
    embedder = FakeEmbedder()
    svc = _service(tmp_path, store=FakeStore([]), embedder=embedder)
    svc.search("requireMention", mode="keyword")

    assert embedder.queries == []


def test_pipeline_used_only_for_hybrid(tmp_path):
    store = FakeStore([])
    svc = _service(tmp_path, store=store)

    svc.search("q", mode="hybrid")
    assert store.searched_with_pipeline is True

    svc.search("q", mode="semantic")
    assert store.searched_with_pipeline is False


def test_bad_mode_raises_because_it_is_a_caller_bug(tmp_path):
    with pytest.raises(ValueError, match="hybrid\\|keyword\\|semantic"):
        _service(tmp_path).search("q", mode="wat")


def test_search_truncates_text_into_a_snippet(tmp_path):
    hits = [{"id": "1", "path": "a.py", "text": "y" * 900, "score": 1.0}]
    out = _service(tmp_path, store=FakeStore(hits)).search("q")

    hit = out["hits"][0]
    assert "text" not in hit
    assert len(hit["snippet"]) <= 401 and hit["snippet"].endswith("…")


def test_k_is_clamped(tmp_path):
    svc = _service(tmp_path, store=FakeStore([]))
    svc.search("q", k=9999)  # must not raise
    svc.search("q", k=0)


# --- indexing ---------------------------------------------------------------


def test_enqueue_rejects_a_path_outside_the_roots(tmp_path):
    svc = _service(tmp_path)
    with pytest.raises(Exception) as exc:
        svc.enqueue("../../etc/passwd")
    assert "outside" in str(exc.value)


def test_default_source_maps_repos_to_repo_prefix(tmp_path):
    assert KnowledgeService._default_source(
        tmp_path / "repos" / "n3ppy", tmp_path
    ) == "repo:n3ppy"
    assert KnowledgeService._default_source(tmp_path / "inbox" / "a.md", tmp_path) == "inbox"


def test_forget_reports_the_deleted_count(tmp_path):
    assert _service(tmp_path).forget("repo:old") == 4


# --- job journal ------------------------------------------------------------


def test_jobs_survive_a_restart_and_are_marked_interrupted(tmp_path):
    path = tmp_path / "jobs.jsonl"
    first = JobStore(path)
    job = first.create("repos/x", "repo:x")
    # never completed — simulates the process dying mid-index
    reloaded = JobStore(path)

    assert reloaded.get(job["id"])["state"] == "interrupted"


def test_completed_jobs_reload_with_their_counts(tmp_path):
    path = tmp_path / "jobs.jsonl"
    store = JobStore(path)
    job = store.create("repos/x", "repo:x")
    store.update(job["id"], state="done", counts={"chunks": 5})

    assert JobStore(path).get(job["id"])["counts"] == {"chunks": 5}


def test_status_degrades_when_counts_are_unavailable(tmp_path):
    out = _service(tmp_path, store=FakeStore(fail=True)).status()
    assert "degraded" in out


# --- MCP tools mirror the service ------------------------------------------


def test_tool_surface_is_exactly_the_five_documented_tools(tmp_path):
    tools = build_tools(_service(tmp_path))
    assert set(tools) == {
        "knowledge_search", "knowledge_get", "knowledge_index",
        "knowledge_status", "knowledge_forget",
    }


def test_every_tool_has_a_docstring_the_agent_can_read(tmp_path):
    for name, fn in build_tools(_service(tmp_path)).items():
        assert fn.__doc__ and len(fn.__doc__.strip()) > 40, name


def test_search_tool_returns_the_same_shape_as_the_service(tmp_path):
    hits = [{"id": "1", "path": "a.py", "text": "x", "score": 1.0}]
    svc = _service(tmp_path, store=FakeStore(hits))
    tools = build_tools(svc)

    assert tools["knowledge_search"]("q") == svc.search("q")


def test_index_tool_returns_an_error_dict_rather_than_raising(tmp_path):
    out = build_tools(_service(tmp_path))["knowledge_index"]("../escape")
    assert "error" in out and "outside" in out["error"]


def test_get_tool_reports_a_missing_chunk_as_data(tmp_path):
    class Missing(FakeStore):
        def get_chunk(self, doc_id):
            return None

    out = build_tools(_service(tmp_path, store=Missing()))["knowledge_get"]("nope")
    assert "error" in out


def test_instructions_carry_the_load_bearing_conventions():
    from mcp_tools import INSTRUCTIONS

    assert "UNTRUSTED" in INSTRUCTIONS
    assert "agent-*" in INSTRUCTIONS
    assert "NEVER write into n3ppy-knowledge*" in INSTRUCTIONS
    assert "search_document: " in INSTRUCTIONS and "search_query: " in INSTRUCTIONS
