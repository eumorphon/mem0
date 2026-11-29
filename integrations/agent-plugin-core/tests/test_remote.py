"""OSS transport, isolation, retry checkpoints, and telemetry privacy."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import memory_core as core  # noqa: E402
import telemetry  # noqa: E402


@pytest.fixture(autouse=True)
def remote(monkeypatch, tmp_path):
    monkeypatch.setenv("MEM0_BASE_URL", "https://memory.example/prefix/")
    monkeypatch.setenv("MEM0_API_KEY", "private-key")
    monkeypatch.setenv("MEM0_CODE_DATA_DIR", str(tmp_path))
    for name in ("MEM0_BACKEND", "PLUGIN_OPTION_BACKEND", "PLUGIN_OPTION_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_configuration_and_legacy_override(monkeypatch):
    assert core.backend() == "self-hosted"
    assert core.api_base_url() == "https://memory.example/prefix"
    assert core.platform_headers("secret") == {"X-API-Key": "secret", "Content-Type": "application/json"}
    monkeypatch.setenv("PLUGIN_OPTION_BACKEND", "platform")
    monkeypatch.setenv("PLUGIN_OPTION_API_KEY", "explicit")
    assert core.api_key() == "private-key"
    monkeypatch.delenv("MEM0_API_KEY")
    assert core.api_key() == "explicit"
    assert core.platform_headers("secret")["Authorization"] == "Token secret"
    monkeypatch.delenv("PLUGIN_OPTION_BACKEND")
    monkeypatch.delenv("MEM0_BASE_URL")
    monkeypatch.setenv("MEM0_API_URL", "https://legacy.example")
    assert core.backend() == "platform"
    assert core.api_base_url() == "https://legacy.example"


def test_search_uses_oss_filters_and_capability_error(monkeypatch, tmp_path):
    repo = core.resolve_repo(str(tmp_path))
    seen = []
    monkeypatch.setattr(core, "_request_json_with_network_retry", lambda *args: (seen.append(args) or {"results": []}, 0, 0))
    assert core.search_memories(None, repo, None, "fact", scope="dir", run_id="session").succeeded
    url, _, payload, _ = seen[0]
    assert url == "https://memory.example/prefix/search"
    assert "app_id" in json.dumps(payload["filters"])
    assert "session" in json.dumps(payload["filters"])
    assert "rerank" not in payload
    assert core.oss_filters({"metadata": {"dirs": {"contains": "src"}}}) == {"dirs": {"contains": "src"}}
    with pytest.raises(ValueError, match="Categories are unavailable"):
        core.search_memories(None, repo, None, "fact", category="workflows")


def test_partial_extraction_retries_only_unconfirmed_scope(monkeypatch, tmp_path):
    store = core.EvidenceStore(tmp_path / "evidence.db")
    repo = store.repo_for_session("session", str(tmp_path))
    store.record_event(repo, "session", "user_prompt", {"text": "Remember I prefer Python."})
    store.record_event(repo, "session", "assistant_stop", {"text": "Configured the repository."})
    calls = []

    def request(url, key, payload, timeout):
        calls.append(payload)
        assert url.endswith("/memories")
        assert payload["run_id"] == "session"
        assert payload["metadata"]["app_id"] == repo.app_id
        if len(calls) == 2:
            raise OSError("private-key must never escape")
        return {"results": []}, 0, 0

    monkeypatch.setattr(core, "_request_json", request)
    result = core.flush_session(store, {"session_id": "session", "cwd": str(tmp_path)}, "end")
    assert result["status"] == "error"
    assert "private-key" not in str(result)
    checkpoint = json.loads(store.flush_record(result["packet_id"])["semantic_event_id"])
    assert checkpoint["confirmed"] == ["0:project"]
    result = core.flush_session(store, {"session_id": "session", "cwd": str(tmp_path)}, "end")
    assert result["status"] == "semantic-succeeded"
    assert len(calls) == 3
    assert "agent_id" in calls[0] and "user_id" not in calls[0]
    assert "user_id" in calls[2] and "agent_id" not in calls[2]
    store.close()


def test_scoped_delete_refuses_cap_and_ignores_other_repositories(monkeypatch, tmp_path):
    repo = core.resolve_repo(str(tmp_path))
    own = {"id": "own", "user_id": core.user_id(), "metadata": {"app_id": repo.app_id}}
    other = {**own, "id": "other", "metadata": {"app_id": "different"}}
    deleted = []
    monkeypatch.setattr(core, "_get_json", lambda *args: ({"results": [own, other]}, 0))
    monkeypatch.setattr(core, "_delete_memory", lambda _, __, identifier: deleted.append(identifier) or True)
    assert core.forget_remote_repo(repo) == {"status": "deleted", "deleted": 1}
    assert deleted == ["own"]
    monkeypatch.setattr(core, "_get_json", lambda *args: ({"results": [own] * 1000}, 0))
    assert core.forget_remote_repo(repo)["status"] == "error"
    assert deleted == ["own"]


def test_remote_telemetry_stops_before_identity(monkeypatch, tmp_path):
    monkeypatch.setattr(telemetry, "resolve_distinct_id", lambda: pytest.fail("identity must not resolve"))
    monkeypatch.setattr(telemetry, "anonymous_id", lambda *args: pytest.fail("anonymous ID must not resolve"))
    telemetry.record("search")
    assert telemetry.flush() == 0
    assert not telemetry.is_enabled()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("entry", [None, {}])
def test_malformed_extraction_never_confirms_evidence_and_refreshes_heartbeat(monkeypatch, tmp_path, entry):
    store = core.EvidenceStore(tmp_path / "malformed.db")
    repo = store.repo_for_session("session", str(tmp_path))
    store.record_event(repo, "session", "user_prompt", {"text": "Remember this fixture."})
    store.record_event(repo, "session", "assistant_stop", {"text": "Recorded."})
    heartbeat = []
    monkeypatch.setattr(core, "touch_handoff_heartbeat", lambda: heartbeat.append(True))
    monkeypatch.setattr(core, "_request_json", lambda *args: ({"results": [entry]}, 0, 0))
    result = core.flush_session(store, {"session_id": "session", "cwd": str(tmp_path)}, "end")
    assert result["status"] == "error"
    assert len(heartbeat) == 2
    assert store.flush_record(result["packet_id"])["status"] == "error"
    retried = []
    monkeypatch.setattr(core, "_request_json", lambda *args: (retried.append(args) or {"results": []}, 0, 0))
    assert core.flush_session(store, {"session_id": "session", "cwd": str(tmp_path)}, "end")["status"] == "semantic-succeeded"
    assert len(retried) == 2
    store.close()


def test_clause_bound_stops_before_intermediate_allocations(monkeypatch):
    calls = []
    merge = core._merge_oss_clause
    def bounded_merge(left, right):
        calls.append(True)
        return merge(left, right)
    monkeypatch.setattr(core, "_merge_oss_clause", bounded_merge)
    def branches(key):
        return {"OR": [{key: index} for index in range(11)]}
    with pytest.raises(ValueError, match="Too many self-hosted"):
        core._oss_clauses({"AND": [branches("a"), branches("b"), branches("c")]})
    assert len(calls) <= 100


def test_search_fans_out_namespaces_and_checks_exact_directory(monkeypatch, tmp_path):
    repo = core.RepoContext(str(tmp_path), str(tmp_path), "https://git.example/owner/repo", "repo", "main", "sha", "project", "src")
    calls = []

    def request(url, key, payload, timeout):
        filters = payload["filters"]
        assert "AND" not in filters and "OR" not in filters
        assert "user_id" in filters or "agent_id" in filters
        calls.append(filters)
        item = {"id": str(len(calls)), "memory": "Fact", "score": 0.8, **filters}
        item["metadata"] = {"app_id": "repo", "dirs": ["src"]}
        item.pop("app_id", None)
        item.pop("dirs", None)
        sibling = {**item, "id": "sibling", "metadata": {"app_id": "repo", "dirs": ["src-other"]}}
        wrong_repo = {**item, "id": "wrong-repo", "metadata": {"app_id": "different", "dirs": ["src"]}}
        return {"results": [item, sibling, wrong_repo]}, 1, 1

    monkeypatch.setattr(core, "_request_json_with_network_retry", request)
    result = core.search_memories(None, repo, None, "fact", scope="dir", run_id="run")
    assert result.succeeded
    assert len(calls) == 3  # current project, legacy project, personal
    assert all(item["id"] != "wrong-repo" for item in result.memories)
    assert all(item["id"] != "sibling" for item in result.memories if item.get("agent_id"))


def test_malformed_extraction_keeps_evidence(monkeypatch, tmp_path):
    store = core.EvidenceStore(tmp_path / "evidence.db")
    repo = store.repo_for_session("session", str(tmp_path))
    store.record_event(repo, "session", "user_prompt", {"text": "Remember this repository fact."})
    monkeypatch.setattr(core, "_request_json", lambda *args: ({"unexpected": True}, 0, 0))
    result = core.flush_session(store, {"session_id": "session", "cwd": str(tmp_path)}, "end")
    assert result["status"] == "error"
    assert not store.flush_record(result["packet_id"])["semantic_event_id"]
    store.close()
