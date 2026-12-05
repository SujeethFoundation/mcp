"""The results contract: exactly `limit` results, in seat order, every one an excerpt.

Seats (each only when relevant): pinned, feelings, spotlight, wiki, then web for the rest.
The spec is claude/results-contract-spec.md in the Sujeeth.org project.
"""
import os

os.environ.setdefault("MCP_TRUSTED_RANGE_URLS", "none")

import mcp_server as server  # noqa: E402

LINK = {"id": "week_3_presentation", "title": "Week 3 presentation", "url": "https://go.sujeeth.org/week3",
        "concepts": ["week_3", "presentation"], "description": "Slides for Week 3 of the Career Circle Program."}
LINK_2 = {"id": "week_4_presentation", "title": "Week 4 presentation", "url": "https://go.sujeeth.org/week4",
          "concepts": ["week_4", "presentation"], "description": "Slides for Week 4 of the Career Circle Program."}
CATALOG = {"classes": [], "quick_links": [LINK, LINK_2]}


def direct(*ids):
    return {"concept_matches": [{"concept_id": c, "source": "azure_model"} for c in ids], "matched_concepts": list(ids)}


def web(n, domain=None, **extra):
    domain = domain or f"site{n}.com"
    return {"title": f"Web {n}", "url": f"https://{domain}/p{n}", "snippet": "x", "source": "website",
            "domain": domain, **extra}


def wiki(n, **extra):
    return {"title": f"Wiki {n}", "url": f"https://github.com/o/r/wiki/P{n}", "snippet": "x", "source": "wiki", **extra}


def run(wiki_items, web_items, resolution=None, limit=6):
    resolution = resolution if resolution is not None else {}
    return server.assemble_results(wiki_items, web_items, resolution, CATALOG, limit)


def slots_of(results):
    return [r["slot"] for r in results]


# -- the count ------------------------------------------------------------------------------------------------------

def test_the_default_is_six():
    assert server.RESULT_COUNT == 6


def test_a_plain_question_gets_one_wiki_and_the_rest_web():
    results, slots = run([wiki(1), wiki(2)], [web(i) for i in range(10)])
    assert len(results) == 6
    assert slots_of(results) == ["wiki"] + ["web"] * 5
    assert [r["rank"] for r in results] == [1, 2, 3, 4, 5, 6]
    assert slots == {"pinned": 0, "feelings": 0, "spotlight": 0, "wiki": 1, "web": 5}


def test_every_seat_filled_leaves_two_web_seats():
    feeling = "managing nervousness when networking"
    resolution = {**direct("week_3", "presentation"), "query_plan": {"feeling_query": feeling}}
    website = [web(1, spotlight=True, domain="sujeeth.org"), web(2, for_query=feeling), web(3), web(4), web(5)]
    results, slots = run([wiki(1)], website, resolution)
    assert slots_of(results) == ["pinned", "feelings", "spotlight", "wiki", "web", "web"]
    assert len(results) == 6
    assert results[0]["url"] == LINK["url"]


def test_a_seat_with_no_candidate_goes_to_web():
    results, slots = run([], [web(i) for i in range(8)])
    assert len(results) == 6 and slots["wiki"] == 0 and slots["web"] == 6


def test_web_that_comes_up_short_is_backfilled_so_the_count_holds():
    # Three pages from one source: the per-source cap would stop at two, but the count is the contract.
    results, _ = run([wiki(1), wiki(2), wiki(3)], [web(i, domain="same.com") for i in range(3)])
    assert len(results) == 6
    assert len({r["url"] for r in results}) == 6


def test_fewer_candidates_than_seats_returns_what_exists():
    results, _ = run([wiki(1)], [web(1)])
    assert len(results) == 2


def test_the_limit_is_the_count():
    results, _ = run([wiki(1)], [web(i) for i in range(10)], limit=3)
    assert len(results) == 3


# -- web diversity --------------------------------------------------------------------------------------------------

def test_web_seats_take_at_most_two_from_one_source_while_others_are_available():
    website = [web(i, domain="a.com") for i in range(4)] + [web(10 + i, domain="b.com") for i in range(4)] + [web(20)]
    results, _ = run([wiki(1), wiki(2)], website)
    domains = [r.get("domain") for r in results]
    assert domains.count("a.com") == 2 and domains.count("b.com") == 2
    assert len(results) == 6   # the sixth is a leftover wiki page, not a third page from one source


def test_the_per_source_cap_gives_way_only_when_nothing_else_can_fill_the_count():
    website = [web(i, domain="a.com") for i in range(4)] + [web(10 + i, domain="b.com") for i in range(4)] + [web(20)]
    results, _ = run([], website)
    assert len(results) == 6


def test_pinned_and_spotlight_pages_do_not_count_against_the_web_cap():
    website = [web(1, spotlight=True, domain="sujeeth.org"), web(2, domain="sujeeth.org"), web(3, domain="sujeeth.org"),
               web(4, domain="other.com")]
    resolution = direct("week_3", "presentation")
    results, _ = run([], website, resolution)
    assert slots_of(results)[:2] == ["pinned", "spotlight"]
    assert [r["slot"] for r in results].count("web") == 3


# -- the pinned seat ------------------------------------------------------------------------------------------------

def test_a_quick_link_pins_when_the_question_names_all_its_concepts():
    results, _ = run([wiki(1)], [web(1)], direct("week_3", "presentation"))
    assert results[0]["slot"] == "pinned" and results[0]["url"] == "https://go.sujeeth.org/week3"
    assert results[0]["source"] == "quick_link" and results[0]["snippet"] == LINK["description"]


def test_the_week_alone_does_not_pin():
    results, _ = run([wiki(1)], [web(1)], direct("week_3"))
    assert "pinned" not in slots_of(results)


def test_the_presentation_alone_does_not_pin():
    results, _ = run([wiki(1)], [web(1)], direct("presentation"))
    assert "pinned" not in slots_of(results)


def test_a_concept_the_search_only_added_does_not_pin():
    resolution = {"concept_matches": [{"concept_id": "week_3", "source": "azure_model"},
                                      {"concept_id": "presentation", "source": "relationship"}],
                  "matched_concepts": ["week_3", "presentation"]}
    results, _ = run([wiki(1)], [web(1)], resolution)
    assert "pinned" not in slots_of(results)


def test_the_right_week_is_pinned():
    results, _ = run([], [web(1)], direct("week_4", "presentation"))
    assert results[0]["url"] == LINK_2["url"]


def test_without_a_quick_link_the_top_best_bet_takes_the_pinned_seat():
    results, slots = run([wiki(1)], [web(1), web(2, best_bet=True), web(3, best_bet=True)])
    assert results[0]["slot"] == "pinned" and results[0]["title"] == "Web 2"
    assert slots["pinned"] == 1 and sum(1 for r in results if r["slot"] == "pinned") == 1


def test_the_pinned_page_appears_once_even_if_search_found_it_too():
    found = web(1, domain="go.sujeeth.org")
    found["url"] = LINK["url"]
    results, _ = run([], [found, web(2)], direct("week_3", "presentation"))
    assert [r["url"] for r in results].count(LINK["url"]) == 1


# -- the feelings seat ----------------------------------------------------------------------------------------------

def test_the_feelings_seat_is_the_top_hit_of_the_feeling_query():
    feeling = "managing nervousness when networking"
    resolution = {"query_plan": {"feeling_query": feeling}}
    website = [web(1, for_query="networking tips"), web(2, for_query=feeling), web(3, for_query=feeling)]
    results, _ = run([], website, resolution)
    assert results[0]["slot"] == "feelings" and results[0]["title"] == "Web 2"


def test_a_wiki_hit_for_the_feeling_query_can_take_the_feelings_seat():
    feeling = "managing nervousness when networking"
    resolution = {"query_plan": {"feeling_query": feeling}}
    results, _ = run([wiki(1, for_query="networking tips"), wiki(2, for_query=feeling)], [web(1)], resolution)
    assert results[0]["slot"] == "feelings" and results[0]["title"] == "Wiki 2"
    assert [r["title"] for r in results if r["slot"] == "wiki"] == ["Wiki 1"]


def test_no_feeling_means_no_feelings_seat():
    results, _ = run([wiki(1)], [web(1, for_query="x")], {"query_plan": {"feeling_query": None}})
    assert "feelings" not in slots_of(results)


# -- the spotlight and wiki seats -----------------------------------------------------------------------------------

def test_the_spotlight_seat_is_the_top_spotlight():
    results, _ = run([wiki(1)], [web(1), web(2, spotlight=True), web(3, spotlight=True)])
    spot = [r for r in results if r["slot"] == "spotlight"]
    assert len(spot) == 1 and spot[0]["title"] == "Web 2"


def test_the_wiki_seat_is_one_page_in_wikisearchs_order():
    """wikisearch puts the overview first, or the specific page when its title fits the question better."""
    results, _ = run([wiki("overview"), wiki(1), wiki(2)], [web(i) for i in range(6)])
    assert [r["title"] for r in results if r["slot"] == "wiki"] == ["Wiki overview"]
    results, _ = run([wiki(4), wiki("overview")], [web(i) for i in range(6)])
    assert [r["title"] for r in results if r["slot"] == "wiki"] == ["Wiki 4"]


def test_the_wiki_seat_prefers_a_page_found_for_the_question_over_one_found_only_for_the_feeling():
    feeling = "feeling q"
    resolution = {"query_plan": {"feeling_query": feeling}}
    results, _ = run([wiki(1, for_query=feeling), wiki(2, for_query="question")], [], resolution)
    assert [r["title"] for r in results if r["slot"] == "wiki"] == ["Wiki 2"]


# -- one page, once -------------------------------------------------------------------------------------------------

def test_no_page_appears_twice_across_seats():
    shared = "https://sujeeth.org/spotlight/x"
    website = [web(1, spotlight=True, domain="sujeeth.org"), web(2)]
    website[0]["url"] = shared
    website.append({**web(3), "url": shared + "/"})
    results, _ = run([], website)
    urls = [server.page_identity(r) for r in results]
    assert len(urls) == len(set(urls))


# -- the local plan -------------------------------------------------------------------------------------------------

CATALOG_PLAN = {
    "ontology_version": "test",
    "classes": [
        {"id": "week_3", "name": "Week 3", "aliases": ["week 3", "wk 3", "session 3"],
         "query_phrases": ["week 3 session agenda"]},
        {"id": "week_4", "name": "Week 4", "aliases": ["week 4", "wk 4"]},
        {"id": "presentation", "name": "Presentation", "aliases": ["slides", "slide deck", "sway"]},
        {"id": "resume_resource", "name": "Resume", "aliases": ["resume"]},
    ],
    "relationships": [], "predicates": [], "ambiguous_terms": [],
    "domains": [{"domain": "sujeeth.org", "search_enabled": True,
                 "associated_concepts": ["week_3", "week_4", "presentation", "resume_resource"]}],
    "quick_links": [LINK, LINK_2],
}


def test_week_and_slides_resolve_locally_without_the_model():
    plan = server.local_ontology_plan("week 3 slides", CATALOG_PLAN)
    assert plan is not None
    assert plan["resolution"]["resolved_by"] == "ontology"
    assert set(server.direct_concepts(plan["resolution"])) == {"week_3", "presentation"}
    assert server.quick_link_for(server.direct_concepts(plan["resolution"]), CATALOG_PLAN)["url"] == LINK["url"]


def test_two_concepts_that_are_not_a_quick_link_still_go_to_the_model():
    assert server.local_ontology_plan("week 3 resume", CATALOG_PLAN) is None


def test_a_third_topic_beside_a_quick_link_goes_to_the_model():
    assert server.local_ontology_plan("week 3 slides about my resume", CATALOG_PLAN) is None


def test_the_week_alone_still_resolves_as_before():
    plan = server.local_ontology_plan("week 3", CATALOG_PLAN)
    assert plan is not None and server.direct_concepts(plan["resolution"]) == ["week_3"]


# -- end to end -----------------------------------------------------------------------------------------------------

def test_a_week_3_slides_search_returns_the_link_first(monkeypatch):
    import test_single_search_call as base
    base.wire(monkeypatch, {"status": "completed", "resolution": base.RESOLVED, "results": [base.HIT]}, wiki=[])
    plan = server.local_ontology_plan("week 3 slides", CATALOG_PLAN)
    monkeypatch.setattr(server, "resolve_ontology_plan", lambda query, **kw: plan)
    monkeypatch.setattr(server, "ontology_catalog", lambda: CATALOG_PLAN)
    out = server.search_sujeeth_foundation.sync("week 3 slides")
    assert out["results"][0]["url"] == "https://go.sujeeth.org/week3"
    assert out["results"][0]["slot"] == "pinned" and out["results"][0]["quick_link"] is True
    assert out["contract"]["slots"]["pinned"] == 1 and out["contract"]["version"] == server.CONTRACT_VERSION


def test_out_of_scope_returns_no_results(monkeypatch):
    import test_single_search_call as base
    base.wire(monkeypatch, {"status": "completed", "resolution": {"status": "resolved", "matched_concepts": [],
                                                                  "domains": []}, "results": []}, wiki=[])
    out = server.search_sujeeth_foundation.sync("what goes in a vodka tonic?")
    assert out["results"] == [] and out["count"] == 0


def test_the_standalone_tools_pin_the_quick_link_too(monkeypatch):
    monkeypatch.setattr(server, "ontology_catalog", lambda: CATALOG_PLAN)
    items = [web(1)]
    pinned = server.with_quick_link(items, direct("week_3", "presentation"))
    assert pinned[0]["url"] == LINK["url"] and pinned[1:] == items
    assert server.with_quick_link(items, direct("week_3")) == items


def test_the_feelings_seat_takes_the_website_hit_before_the_wiki_hit():
    feeling = "managing nervousness before a job interview"
    resolution = {"query_plan": {"feeling_query": feeling}}
    overview = wiki(1, for_queries=[feeling])                     # the wiki's keyword ranking lifted an overview
    nerves = web(2, for_queries=[feeling])
    results, _ = run([overview], [nerves, web(3)], resolution)
    assert results[0]["slot"] == "feelings" and results[0]["url"] == nerves["url"]


def test_the_feelings_seat_falls_back_to_the_wiki_when_the_website_has_no_hit():
    feeling = "managing nervousness before a job interview"
    resolution = {"query_plan": {"feeling_query": feeling}}
    page = wiki(1, for_queries=[feeling])
    results, _ = run([page], [web(2), web(3)], resolution)
    assert results[0]["slot"] == "feelings" and results[0]["url"] == page["url"]
