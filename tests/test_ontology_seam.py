"""The seam between MCP and the ontology app: one conditional request per refresh, off the question's path."""
import threading
import time

import mcp_server as server


class Reply:
    def __init__(self, data=None, status=200, etag=None):
        self.data, self.status_code = data, status
        self.headers = {"ETag": etag} if etag else {}

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


V2 = {"ontology_version": "2", "catalog_version": 2, "classes": [{"id": "a"}], "relationships": [],
      "domains": [{"domain": "sujeeth.org", "search_enabled": True, "associated_concepts": ["a"]}],
      "quick_links": [{"id": "q", "title": "Q", "url": "https://x", "concepts": ["a"]}]}


def fresh(monkeypatch, handler):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append((url, dict(headers or {})))
        return handler(url, headers or {})

    monkeypatch.setattr(server.requests, "get", fake_get)
    monkeypatch.setattr(server, "ONTOLOGY_CATALOG_ENABLED", True)
    monkeypatch.setattr(server, "_ontology_catalog", None)
    monkeypatch.setattr(server, "_ontology_catalog_loaded_at", None)
    monkeypatch.setattr(server, "_catalog_refreshing", False)
    return calls


def due(monkeypatch):
    monkeypatch.setattr(server, "_ontology_catalog_loaded_at", time.monotonic() - server.ONTOLOGY_CATALOG_REFRESH_SECONDS - 1)
    monkeypatch.setattr(server, "_catalog_attempted_at", None)


def test_a_v2_catalog_is_one_request(monkeypatch):
    calls = fresh(monkeypatch, lambda url, h: Reply(V2, etag='"e1"'))
    catalog = server.ontology_catalog()
    assert [u for u, _ in calls] == [server.ONTOLOGY_CATALOG_URL]
    assert catalog["domains"] == V2["domains"] and catalog["quick_links"] == V2["quick_links"]
    assert catalog["_etag"] == '"e1"'


def test_an_unchanged_catalog_is_a_304_and_kept(monkeypatch):
    calls = fresh(monkeypatch, lambda url, h: Reply(status=304) if h.get("If-None-Match") == '"e1"' else Reply(V2, etag='"e1"'))
    first = server.ontology_catalog()
    due(monkeypatch)
    second = server.ontology_catalog()
    assert second is first and calls[1][1]["If-None-Match"] == '"e1"' and len(calls) == 2
    assert server._catalog_is_fresh(time.monotonic())


def test_a_changed_catalog_replaces_the_old_one(monkeypatch):
    replies = iter([Reply(V2, etag='"e1"'), Reply({**V2, "ontology_version": "3"}, etag='"e2"')])
    fresh(monkeypatch, lambda url, h: next(replies))
    server.ontology_catalog()
    due(monkeypatch)
    assert server.ontology_catalog()["ontology_version"] == "3"


def test_a_304_for_an_older_catalog_still_asks_for_domains_and_links(monkeypatch):
    v1 = {k: v for k, v in V2.items() if k not in ("domains", "quick_links")}
    domains_url = f"{server.ONTOLOGY_URL}/api/ontology/domains?search_enabled=true"
    links_url = f"{server.ONTOLOGY_URL}/api/ontology/quick-links"

    def handler(url, h):
        if url == domains_url:
            return Reply({"domains": [{"domain": "sujeeth.org", "associated_concepts": ["a"]}]})
        if url == links_url:
            return Reply({"quick_links": []})
        return Reply(status=304) if h.get("If-None-Match") else Reply(v1, etag='"e1"')

    calls = fresh(monkeypatch, handler)
    server.ontology_catalog()
    due(monkeypatch)
    catalog = server.ontology_catalog()
    assert [u for u, _ in calls].count(domains_url) == 2 and catalog["domains"][0]["domain"] == "sujeeth.org"


def test_a_due_refresh_runs_in_the_background_and_the_question_does_not_wait(monkeypatch):
    gate = threading.Event()
    replies = {"n": 0}

    def handler(url, h):
        replies["n"] += 1
        if replies["n"] > 1:
            gate.wait(5)   # the ontology app is slow this time
            return Reply({**V2, "ontology_version": "3"}, etag='"e2"')
        return Reply(V2, etag='"e1"')

    fresh(monkeypatch, handler)
    first = server.ontology_catalog()
    monkeypatch.setattr(server, "ONTOLOGY_BACKGROUND_REFRESH", True)
    due(monkeypatch)
    began = time.monotonic()
    assert server.ontology_catalog() is first and server.ontology_catalog() is first
    assert time.monotonic() - began < 1   # neither question waited on the slow call
    gate.set()
    for _ in range(50):
        if server._ontology_catalog["ontology_version"] == "3":
            break
        time.sleep(0.02)
    assert server._ontology_catalog["ontology_version"] == "3" and replies["n"] == 2   # one refresh, not one per question


def test_questions_waiting_on_a_failed_first_load_do_not_repeat_it(monkeypatch):
    started, release = threading.Event(), threading.Event()
    count = {"n": 0}

    def handler(url, h):
        count["n"] += 1
        started.set()
        release.wait(5)
        raise RuntimeError("down")

    fresh(monkeypatch, handler)
    monkeypatch.setattr(server, "ONTOLOGY_CATALOG_ENABLED", False)   # one source, so one call per load
    results = []
    first = threading.Thread(target=lambda: results.append(server.ontology_catalog()))
    first.start()
    started.wait(5)
    others = [threading.Thread(target=lambda: results.append(server.ontology_catalog())) for _ in range(4)]
    for t in others:
        t.start()
    time.sleep(0.1)
    release.set()
    for t in [first, *others]:
        t.join(5)
    assert results == [None] * 5 and count["n"] == 1


def test_the_plan_cache_is_tied_to_the_catalog_etag():
    a = server._ontology_plan_cache_key("q", {"ontology_version": "1", "_etag": '"e1"'})
    b = server._ontology_plan_cache_key("q", {"ontology_version": "1", "_etag": '"e2"'})
    c = server._ontology_plan_cache_key("q", {"ontology_version": "1"})
    assert a != b and c[1] == "1"


def test_a_feeling_query_that_repeats_a_topic_query_keeps_the_feelings_seat():
    catalog = {"ontology_version": "t", "classes": [
        {"id": "interviewing", "name": "Interviewing"}, {"id": "nervous", "name": "Nervous", "mood_meter": {"quadrant": "red"}}],
        "relationships": [], "domains": []}
    result = {"matched_concepts": ["interviewing"], "related_concepts": [], "feelings": ["nervous"], "intent": None,
              "topic_queries": ["managing nervousness before an interview", "interview preparation", "mock interview practice"],
              "feeling_query": "managing nervousness before an interview", "needs_clarification": False,
              "suggested_question": None}
    plan = server.validate_ontology_plan(result, "I feel nervous before my interview", catalog)
    planned = plan["resolution"]["query_plan"]
    assert planned["feeling_query"] == "managing nervousness before an interview"
    assert "managing nervousness before an interview" not in [q.casefold() for q in planned["topic_queries"]]
    assert plan["queries"].count("managing nervousness before an interview") == 1
