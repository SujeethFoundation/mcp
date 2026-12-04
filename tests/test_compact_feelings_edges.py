import mcp_server as server

FULL_EDGE = {"id": "permission_to_feel_illustrates_nervous", "subject": "permission_to_feel", "predicate": "illustrates",
             "object": "nervous", "retrieval": {"general_search_expand": False, "search_expansion": "feelings_api_only",
                                                "intent_tags": ["regulation"]}}
GENERAL = {"id": "resume_resource_illustrates_week_3", "subject": "resume_resource", "predicate": "illustrates",
           "object": "week_3"}
V1 = {"classes": [{"id": "nervous", "mood_meter": {"quadrant": "red"}}], "relationships": [GENERAL, FULL_EDGE]}
V2 = {"catalog_version": 2, "classes": V1["classes"], "relationships": [GENERAL],
      "feelings_api_edges": [["permission_to_feel", "nervous"]], "feeling_intents": ["regulation", "recognition"]}


def test_a_v1_catalog_is_unchanged():
    assert server.expand_feelings_edges(V1) is V1


def test_v2_pairs_come_back_as_feelings_only_illustrates_edges():
    data = server.expand_feelings_edges(V2)
    restored = [r for r in data["relationships"] if r["subject"] == "permission_to_feel"]
    assert len(restored) == 1 and restored[0]["predicate"] == "illustrates" and restored[0]["object"] == "nervous"
    assert server.is_feelings_api_only_edge(restored[0])
    assert not server.is_feelings_api_only_edge(GENERAL)
    assert "feelings_api_edges" in data and V2["relationships"] == [GENERAL]   # the input is not mutated


def test_linked_pairs_are_the_same_from_either_catalog():
    assert server.pairs_from_ontology(server.expand_feelings_edges(V2)) == server.pairs_from_ontology(V1)


def test_intents_come_from_the_list_in_v2_and_from_the_edges_in_v1():
    assert server.feeling_intents(V2) == {"regulation", "recognition"}
    assert server.feeling_intents(V1) == {"regulation"}


def test_malformed_pairs_are_dropped():
    data = server.expand_feelings_edges({**V2, "feelings_api_edges": [["a"], ["b", 3], "c", ["d", "e"]]})
    assert [(r["subject"], r["object"]) for r in data["relationships"][1:]] == [("d", "e")]


def test_the_model_packet_lists_the_feeling_intents_only_for_a_feeling_question():
    catalog = {**V2, "classes": [{"id": "nervous", "name": "Nervous", "mood_meter": {"quadrant": "red"}},
                                 {"id": "interviewing", "name": "Interviewing"}]}
    with_feeling = server.compact_ontology_catalog(catalog, {"nervous", "interviewing"})
    without = server.compact_ontology_catalog(catalog, {"interviewing"})
    assert with_feeling["feeling_intents"] == ["recognition", "regulation"]
    assert "feeling_intents" not in without
    assert "`feeling_intents`" in server.ONTOLOGY_RESOLUTION_PROMPT
