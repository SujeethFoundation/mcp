"""The question outcome log: what is stored, what is left out, and that it never gets in the way of a search."""
import os

os.environ.setdefault("MCP_TRUSTED_RANGE_URLS", "none")

import mcp_server as server  # noqa: E402
import outcome_log as ol  # noqa: E402


class FakeTable:
    def __init__(self):
        self.rows, self.fail = {}, False

    def create_entity(self, entity):
        if self.fail:
            raise RuntimeError("down")
        self.rows[(entity["PartitionKey"], entity["RowKey"])] = dict(entity)

    def upsert_entity(self, entity, mode=None):
        self.create_entity(entity)

    def query_entities(self, query, select=None):
        cutoff = int(query.split()[-1])
        return [dict(r) for r in self.rows.values() if r["ts"] < cutoff]

    def delete_entity(self, partition, row):
        self.rows.pop((partition, row), None)


def make(**kwargs):
    rows, counts = FakeTable(), FakeTable()
    kwargs.setdefault("rng", lambda: 0.0)
    log = ol.OutcomeLog("x", "t", 90, table=rows, counts_table=counts, instance_id="a1", **kwargs)
    return log, rows, counts


def drain(log):
    if log._writer is not None:
        log._writer.shutdown(wait=True)
        log._writer = None


def stored(rows):
    return sorted(rows.rows.values(), key=lambda r: r["question"])


def test_redact_removes_what_identifies_a_person():
    text = "email me at jo.smith@school.edu or call (314) 555-0199, see https://x.io/p and id 123456789"
    out = ol.redact(text)
    assert "@" not in out and "555" not in out and "x.io" not in out and "123456789" not in out
    assert "[email]" in out and "[phone]" in out and "[url]" in out


def test_ordinary_numbers_and_words_survive_redaction():
    assert ol.redact("what happens in week 3 of the 6 week program?") == "what happens in week 3 of the 6 week program?"


def test_classify():
    assert ol.classify({"status": "out_of_scope", "out_of_scope": True}) == ol.OUT_OF_SCOPE
    assert ol.classify({"status": "partial", "service_degraded": True, "count": 0}) == ol.SERVICE_ERROR
    assert ol.classify({"status": "completed", "needs_clarification": True, "count": 3}) == ol.LOW_CONFIDENCE
    assert ol.classify({"status": "completed", "count": 0}) == ol.NO_GOOD_RESULTS
    assert ol.classify({"status": "completed", "count": 4}) == ol.CONFIDENT
    # some results survive a partial failure: that is still an answer
    assert ol.classify({"status": "partial", "service_degraded": True, "count": 2}) == ol.CONFIDENT


def test_a_miss_is_stored_redacted_with_its_outcome():
    log, rows, _ = make()
    log.record("Is there a Career Ascent certificate? email me@x.org", ol.OUT_OF_SCOPE, concepts=[], resolved_by="model",
               ontology_version="1.15.5")
    drain(log)
    row = stored(rows)[0]
    assert row["question"] == "is there a career ascent certificate? email [email]"
    assert row["outcome"] == ol.OUT_OF_SCOPE and row["ontology_version"] == "1.15.5" and row["resolved_by"] == "model"
    assert "me@x.org" not in str(row)


def test_confident_answers_are_sampled_but_always_counted():
    log, rows, counts = make(rng=lambda: 0.5)            # 0.5 is above the 0.02 sample rate: not stored
    for _ in range(5):
        log.record("how do I network", ol.CONFIDENT, ontology_version="1.2.3")
    drain(log)
    assert not rows.rows
    log._next_flush = 0.0                                 # flushes are at most once a minute
    log._maybe_flush_counts()
    drain(log)
    (row,) = counts.rows.values()
    assert row["outcome"] == ol.CONFIDENT and row["n"] == 5 and row["RowKey"] == "matched_confident-a1-1.2.3"


def test_a_sampled_confident_answer_is_stored():
    log, rows, _ = make(rng=lambda: 0.0)
    log.record("how do I network", ol.CONFIDENT)
    drain(log)
    assert len(rows.rows) == 1


def test_long_questions_are_not_stored():
    log, rows, _ = make()
    log.record("resume " * 80, ol.OUT_OF_SCOPE)
    drain(log)
    assert not rows.rows and log.stats["too_long"] == 1


def test_a_failing_table_never_raises_and_is_skipped_for_a_while():
    log, rows, _ = make()
    rows.fail = True
    log.record("a question", ol.OUT_OF_SCOPE)
    drain(log)
    log.record("another question", ol.OUT_OF_SCOPE)      # skipped during the cooldown
    drain(log)
    assert log.stats["errors"] == 1 and log.stats["skipped"] == 1 and not rows.rows


def test_the_daily_row_cap_stops_a_flood_but_counts_continue():
    log, rows, _ = make(max_rows_per_day=3)
    for n in range(10):
        log.record(f"question {n}", ol.OUT_OF_SCOPE)
    drain(log)
    assert len(rows.rows) == 3 and log.stats["capped"] == 7
    assert log._counts[(log._today(), ol.OUT_OF_SCOPE, "")] == 10


def test_off_without_storage_or_with_zero_days():
    assert not ol.OutcomeLog("", "t", 90).enabled
    assert not ol.OutcomeLog("x", "t", 0).enabled
    ol.OutcomeLog("", "t", 90).record("anything", ol.OUT_OF_SCOPE)   # does nothing, does not raise


def test_rows_older_than_the_lifetime_are_swept():
    log, rows, counts = make()
    old = {"PartitionKey": "2026-01-01", "RowKey": "x-1", "question": "old", "ts": 1}
    rows.rows[("2026-01-01", "x-1")] = old
    counts.rows[("2026-01-01", "c-1")] = {"PartitionKey": "2026-01-01", "RowKey": "c-1", "ts": 1}
    log._sweep_now()
    assert not rows.rows and not counts.rows


def test_counts_are_kept_per_ontology_version():
    """So a change to the ontology can be seen in the miss rate once its version is live."""
    log, _, counts = make()
    for version, outcome in (("1.2.3", ol.OUT_OF_SCOPE), ("1.2.3", ol.OUT_OF_SCOPE), ("1.2.4", ol.OUT_OF_SCOPE),
                             ("1.2.4", ol.CONFIDENT), ("", ol.SERVICE_ERROR)):
        log.record("a question", outcome, ontology_version=version)
    drain(log)
    log._next_flush = 0.0
    log._maybe_flush_counts()
    drain(log)
    found = {(r["outcome"], r["ontology_version"]): r["n"] for r in counts.rows.values()}
    assert found == {(ol.OUT_OF_SCOPE, "1.2.3"): 2, (ol.OUT_OF_SCOPE, "1.2.4"): 1, (ol.CONFIDENT, "1.2.4"): 1,
                     (ol.SERVICE_ERROR, ""): 1}
    assert len(counts.rows) == 4        # one row each: no two versions or outcomes share a row


def test_the_rows_and_counts_keep_the_shape_the_miner_reads():
    """tools/ontology_miner.py in the ontology repo reads these fields. Changing them here means changing it too."""
    log, rows, counts = make()
    log.record("a question", ol.NO_GOOD_RESULTS, concepts=["networking"], resolved_by="model", ontology_version="1.2.3",
               result_count=0, top_confidence=0.7, domains=["wiki"])
    log.record("another question", ol.OUT_OF_SCOPE)
    drain(log)
    log._next_flush = 0.0
    log._maybe_flush_counts()
    drain(log)
    for row in rows.rows.values():
        keys = set(row)
        assert set(ol.ROW_FIELDS) <= keys <= set(ol.ROW_FIELDS) | set(ol.OPTIONAL_ROW_FIELDS)
        assert row["outcome"] in ol.OUTCOMES and isinstance(row["ts"], int) and isinstance(row["results"], int)
        assert isinstance(row["concepts"], str)            # comma separated ids, never a list
    for row in counts.rows.values():
        assert set(row) == set(ol.COUNT_FIELDS) and isinstance(row["n"], int)
    assert set(ol.MISS_OUTCOMES) <= set(ol.OUTCOMES) and ol.SERVICE_ERROR not in ol.MISS_OUTCOMES
    assert ol.CONFIDENT not in ol.MISS_OUTCOMES


def test_the_logged_concepts_are_the_ones_the_question_matched_not_the_ones_added_to_the_search(monkeypatch):
    log, rows, _ = make()
    monkeypatch.setattr(server, "outcome_log", log)
    resolution = {"concept_matches": [
        {"concept_id": "networking", "source": "ontology_local"},
        {"concept_id": "informational_interview", "source": "ontology_relationship"},
        {"concept_id": "anxiety_framework", "source": "feelings_api"}]}
    response = {"count": 0, "status": "completed",
                "ontology": {"matched_concepts": ["networking", "informational_interview", "anxiety_framework"],
                             "ontology_version": "1.2.3", "domains": ["wiki"]}}
    server._log_outcome("how do I network when nervous", response, resolution, "ontology")
    drain(log)
    (row,) = rows.rows.values()
    assert row["concepts"] == "networking" and row["outcome"] == ol.NO_GOOD_RESULTS and row["resolved_by"] == "ontology"


def test_search_one_logs_an_out_of_scope_question(monkeypatch):
    log, rows, _ = make()
    monkeypatch.setattr(server, "outcome_log", log)
    response = server.search_one("what goes in a vodka tonic?")
    drain(log)
    assert response["status"] == "out_of_scope"
    (row,) = rows.rows.values()
    assert row["outcome"] == ol.OUT_OF_SCOPE and row["question"] == "what goes in a vodka tonic?"


def test_a_logging_failure_does_not_break_the_search(monkeypatch):
    class Broken:
        def record(self, *args, **kwargs):
            raise RuntimeError("boom")
    monkeypatch.setattr(server, "outcome_log", Broken())
    assert server.search_one("what goes in a vodka tonic?")["status"] == "out_of_scope"
