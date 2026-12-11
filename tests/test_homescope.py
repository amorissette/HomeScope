import math

import pytest

import homescope as hs

HEADER = ["PERIOD BEGIN", "REGION NAME", "IS SEASONALLY ADJUSTED", "MEDIAN SALE PRICE NSA ($)",
          "MEDIAN SALE PRICE NSA YOY (%)", "INVENTORY", "INVENTORY YOY (%)", "NEW LISTINGS",
          "MEDIAN DAYS ON MARKET (DAYS)", "MONTHS OF SUPPLY", "HOMES SOLD"]
ROWS = [
    ["2025-03-01", "Austin, TX metro area", "false", "430000", "-6", "12000", "15", "4000",
     "70", "6.5", "2000"],
    ["2025-03-01", "Austin, TX metro area", "true", "431000", "-6", "12000", "15", "4000",
     "70", "6.5", "2000"],                                         # seasonally adjusted
    ["2025-03-01", "Toledo, OH metro area", "false", "190000", "3", "800", "NA", "NA",
     "25", "2.1", "500"],                                          # missing inventory change
    ["2025-03-01", "Snyder, TX metro area", "false", "150000", "-9", "3", "-50", "1",
     "20", "1.0", "2"],                                            # too small a market
]


@pytest.fixture
def tracker(tmp_path):
    path = tmp_path / "all_metros.csv"
    path.write_text("\n".join(",".join(f'"{c}"' for c in row) for row in [HEADER, *ROWS]))
    return path


def test_trend_thresholds():
    assert [hs.trend(x) for x in (-0.06, -0.02, 0.0, 0.02, 0.06)] == [
        "sharply falling", "falling", "flat", "rising", "sharply rising"]


def test_load_filters_and_cleans(tracker):
    rows = hs.load(tracker)
    assert [r["region"] for r in rows] == ["Austin, TX metro area", "Toledo, OH metro area"]
    assert rows[0]["state_code"] == "TX" and rows[0]["median_sale_price_yoy"] == -0.06
    assert rows[1]["inventory_yoy"] is None


def test_summary_and_doc(tracker):
    austin, toledo = map(hs.to_doc, hs.load(tracker))
    assert austin["_id"] == "Austin, TX metro area|2025-03-01"
    s = austin["summary"]
    assert s.startswith("median sale price $430,000") and "Austin" not in s
    assert hs.describe(austin).startswith("Austin, TX metro area (2025-03): median")
    assert "sharply falling prices (-6.0% year over year)" in s
    assert "sharply rising inventory (+15.0%); 12,000 homes for sale" in s
    assert "buyers market with high inventory" in s and "homes selling slowly" in s
    t = toledo["summary"]
    assert "affordable market" in t and "800 homes for sale" in t and "sellers market" in t
    assert "inventory (" not in t and toledo["inventory_yoy"] is None


def test_metrics():
    p, n = hs.metrics(["a", "b", "c"], {"a": 2, "c": 1, "d": 2}, k=10)
    assert p == pytest.approx(0.2)
    dcg = 3 / math.log2(2) + 1 / math.log2(4)
    ideal = 3 / math.log2(2) + 3 / math.log2(3) + 1 / math.log2(4)
    assert n == pytest.approx(dcg / ideal)
    assert hs.metrics(["a"], {}) == (0.0, 0.0)


class FakeES:
    def search(self, **kwargs):
        self.kwargs = kwargs
        return {"hits": {"hits": []}}


def test_search_builds_filters():
    es = FakeES()
    hs.search(es, "price drop", state="tx", start="2025-01", end="2025-12", top=5,
              metro="Austin, TX")
    q = es.kwargs["query"]["bool"]
    assert es.kwargs["size"] == 5 and es.kwargs["sort"][0] == "_score"
    assert q["must"]["bool"]["should"]["match"]["summary.pairs"]["query"] == "price drop"
    assert q["filter"] == [{"term": {"state": "TX"}}, {"match_phrase": {"region": "Austin, TX"}},
                           {"range": {"month": {"gte": "2025-01", "lte": "2025-12"}}}]
    hs.search(es, "x", config="bm25")
    assert es.kwargs["query"]["bool"] == {"must": {"match": {"summary": "x"}}, "filter": []}


def test_snapshot_matches_documented_count():
    rows = hs.load(hs.SNAPSHOT_FILE)
    assert len(rows) == hs.SNAPSHOT_DOCS
    assert max(r["period_begin"] for r in rows) == f"{hs.EVAL_END}-01"
