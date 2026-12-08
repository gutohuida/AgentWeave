"""A vault search lists facts first, each pointing at its passage (`spec-turns-get-the-vault-entries-their-document-needs` FR-4, FR-5)."""

from hub import vault

from .test_vault_agent_search import _fact, _private, _search, _source


def test_facts_lead_the_hits(tmp_path) -> None:
    body = "alpha beta gamma " + "filler " * 200
    sources = [_source(tmp_path, f"Long {i}", body) for i in range(3)]
    facts = [
        _fact(tmp_path, "alpha beta rule", sources[0]),
        _fact(tmp_path, "beta gamma rule", sources[1]),
    ]
    answer = _search(tmp_path, "alpha beta gamma")
    ids = [h["id"] for h in answer["hits"]]
    assert set(ids[:2]) == set(facts)
    assert set(ids[2:]) == set(sources)
    assert answer["total"] == 5


def test_no_fact_match_keeps_source_order(tmp_path) -> None:
    a = _source(tmp_path, "Zebra notes", "zebra zebra\n")
    b = _source(tmp_path, "Other", "zebra\n")
    answer = _search(tmp_path, "zebra")
    assert [h["id"] for h in answer["hits"]] == [a, b]
    assert all("citations" not in h for h in answer["hits"])


def test_fact_hit_points_at_each_passage(tmp_path) -> None:
    lines = [f"filler line {n}" for n in range(1, 151)]
    lines[29] = "The thirtieth line states the rule."
    lines[111] = "The line one hundred twelve states another."
    text = "\n".join(lines) + "\n"
    src = _source(tmp_path, "Long doc", text)
    quotes = [lines[29], lines[111]]
    meta = vault.add_fact(
        tmp_path,
        _private(tmp_path),
        claim="Rule statements",
        citations=[
            {"source": src, "quote": q, "line_start": n, "line_end": n}
            for q, n in zip(quotes, (30, 112), strict=True)
        ],
        visibility="tracked",
        made_by={"job": "vault-distillation", "model": "m"},
    )
    hit = _search(tmp_path, "statements")["hits"][0]
    assert hit["id"] == meta["id"]
    assert [(c["line_start"], c["line_end"]) for c in hit["citations"]] == [(30, 30), (112, 112)]
    for c, quote in zip(hit["citations"], quotes, strict=True):
        assert c["source"] == src
        page = vault.read_entry(tmp_path, _private(tmp_path), src, c["offset"])["content"]
        assert page.startswith(quote)
