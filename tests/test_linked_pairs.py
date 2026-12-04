import time

import mcp_server as server


class Reply:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


ONTOLOGY = {
    "predicates": [
        {"id": "illustrates", "search_behavior": {"effect": "expand", "weight": 0}},
        {"id": "supports", "search_behavior": {"effect": "boost", "weight": 0.25}},
        {"id": "is_distinct_from", "search_behavior": {"effect": "suppress", "weight": 0.5}},
        {"id": "precedes"},
        {"id": "informs"},
    ],
    "relationships": [
        {"subject": "resume_resource", "predicate": "illustrates", "object": "week_3"},
        {"subject": "networking", "predicate": "supports", "object": "referral"},
        {"subject": "interview_feedback", "predicate": "is_distinct_from", "object": "feedback_survey"},
        {"subject": "week_1", "predicate": "precedes", "object": "week_2"},
        {"subject": "a", "predicate": "informs", "object": "b"},
        {"subject": "c", "predicate": "informs", "object": "d", "search_behavior": {"effect": "boost", "weight": 0.25}},
        {"subject": "e", "predicate": "supports", "object": "f", "search_behavior": {"enabled": False}},
        {"subject": "g", "predicate": "illustrates", "object": "h", "search_behavior": {"effect": "suppress"}},
    ],
}


def reset(monkeypatch, catalog=None):
    monkeypatch.setattr(server, "_linked_pairs", None)
    monkeypatch.setattr(server, "_linked_pairs_catalog", None)
    monkeypatch.setattr(server, "ontology_catalog", lambda: catalog)


def test_expand_and_boost_links_are_one_answer_and_suppress_links_are_not():
    pairs = server.pairs_from_ontology(ONTOLOGY)
    assert frozenset(("resume_resource", "week_3")) in pairs
    assert frozenset(("networking", "referral")) in pairs
    assert frozenset(("interview_feedback", "feedback_survey")) not in pairs
    assert frozenset(("week_1", "week_2")) not in pairs


def test_a_predicate_with_no_effect_is_not_linked_but_a_relationship_can_set_its_own():
    pairs = server.pairs_from_ontology(ONTOLOGY)
    assert frozenset(("a", "b")) not in pairs
    assert frozenset(("c", "d")) in pairs


def test_a_relationship_can_opt_out_or_change_its_effect():
    pairs = server.pairs_from_ontology(ONTOLOGY)
    assert frozenset(("e", "f")) not in pairs
    assert frozenset(("g", "h")) not in pairs


def test_an_older_ontology_without_effects_still_links_illustrates_only():
    old = {"predicates": [{"id": "illustrates"}, {"id": "supports"}], "relationships": [
        {"subject": "x", "predicate": "illustrates", "object": "y"},
        {"subject": "p", "predicate": "supports", "object": "q"}]}
    assert server.pairs_from_ontology(old) == {frozenset(("x", "y"))}


def test_the_pairs_follow_the_catalog_in_use(monkeypatch):
    first = {"classes": [], "relationships": [{"subject": "x", "predicate": "illustrates", "object": "y"}]}
    second = {"classes": [], "relationships": [{"subject": "m", "predicate": "illustrates", "object": "n"}]}
    reset(monkeypatch, first)
    assert server.linked_concept_pairs() == {frozenset(("x", "y"))}
    assert server.linked_concept_pairs() is server.linked_concept_pairs()   # worked out once per catalog
    monkeypatch.setattr(server, "ontology_catalog", lambda: second)
    assert server.linked_concept_pairs() == {frozenset(("m", "n"))}       # a new catalog, new pairs, no download


def test_the_pairs_cost_no_request_of_their_own(monkeypatch):
    reset(monkeypatch, {"classes": [], "relationships": [{"subject": "x", "predicate": "illustrates", "object": "y"}]})
    monkeypatch.setattr(server.requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no request")))
    assert server.linked_concept_pairs() == {frozenset(("x", "y"))}


def test_without_a_catalog_the_last_pairs_or_none(monkeypatch):
    reset(monkeypatch, None)
    assert server.linked_concept_pairs() == set()
    good = {frozenset(("x", "y"))}
    monkeypatch.setattr(server, "_linked_pairs", good)
    assert server.linked_concept_pairs() == good
