"""HomeScope: search and analyze U.S. housing market trends with Elasticsearch."""
import argparse
import json
import math
import os
import urllib.request
from pathlib import Path

import pandas as pd
from elasticsearch import Elasticsearch, helpers

ES_URL = os.getenv("ES_URL", "http://localhost:9200")
INDEX = "housing"
DATA_URL = ("https://redfin-public-data.s3.us-west-2.amazonaws.com/"
            "redfin_data_center/housing_market/monthly/all_metros.csv")
DATA_FILE = Path("data/all_metros.csv")
# Redfin's November 2026 file (the columns used here, non-seasonally-adjusted rows only).
# The evaluation's relevance judgments were made on this data, so indexing it with
# `index --snapshot` reproduces the documented results exactly.
SNAPSHOT_FILE = Path("snapshot/redfin_metros_2026-11.csv.gz")
SNAPSHOT_DOCS = 146_665
QUERIES, QRELS = Path("eval/queries.json"), Path("eval/qrels.json")
# Last month covered by the relevance judgments. Redfin adds a month to its file every
# month; limiting the evaluation to judged months keeps its results reproducible.
EVAL_END = "2026-10"

# Redfin column -> field name. Percent columns are converted to fractions on load.
COLUMNS = {
    "PERIOD BEGIN": "period_begin",
    "REGION NAME": "region",
    "IS SEASONALLY ADJUSTED": "seasonally_adjusted",
    "MEDIAN SALE PRICE NSA ($)": "median_sale_price",
    "MEDIAN SALE PRICE NSA YOY (%)": "median_sale_price_yoy",
    "INVENTORY": "inventory",
    "INVENTORY YOY (%)": "inventory_yoy",
    "NEW LISTINGS": "new_listings",
    "MEDIAN DAYS ON MARKET (DAYS)": "median_dom",
    "MONTHS OF SUPPLY": "months_of_supply",
}
NUMERIC = list(COLUMNS.values())[3:]
MIN_INVENTORY = 50  # skip tiny markets, where medians and year-over-year changes are noise

# Search-time synonyms: map everyday wording onto the vocabulary used in summaries.
SYNONYMS = [
    "drop, dropping, decline, declining, down, decrease, decreasing, cooling, lower => falling",
    "up, increase, increasing, growth, growing, climbing, higher, appreciation => rising",
    "supply, listings, stock => inventory",
    "hot, competitive, tight => sellers",
    "soft, cold, weak => buyers",
    "quick, quickly => fast",
    "cheap, inexpensive, low cost => affordable",
    "pricey, costly, high priced => expensive",
]

SETTINGS = {
    "similarity": {"tuned": {"type": "BM25", "k1": 0.8, "b": 0.3}},
    "analysis": {
        "filter": {
            "en_stop": {"type": "stop", "stopwords": "_english_"},
            "en_stem": {"type": "stemmer", "language": "english"},
            "syn": {"type": "synonym_graph", "synonyms": SYNONYMS},
            "pairs": {"type": "shingle", "output_unigrams": False},
        },
        "analyzer": {
            "txt": {"tokenizer": "standard", "filter": ["lowercase", "en_stop", "en_stem"]},
            "txt_syn": {"tokenizer": "standard",
                        "filter": ["lowercase", "en_stop", "syn", "en_stem"]},
            "txt_pairs": {"tokenizer": "standard",
                          "filter": ["lowercase", "en_stop", "en_stem", "pairs"]},
        },
    },
}

MAPPINGS = {"properties": {
    "region": {"type": "text", "analyzer": "txt", "fields": {"raw": {"type": "keyword"}}},
    "state": {"type": "keyword"},
    "month": {"type": "date"},
    "summary": {"type": "text", "analyzer": "txt", "fields": {
        "tuned": {"type": "text", "analyzer": "txt", "similarity": "tuned"},
        "syn": {"type": "text", "analyzer": "txt", "search_analyzer": "txt_syn"},
        "pairs": {"type": "text", "analyzer": "txt_pairs"},
    }},
    **{c: {"type": "float"} for c in NUMERIC},
}}

# Retrieval configurations compared in the evaluation.
CONFIGS = {
    "bm25": lambda q: {"match": {"summary": q}},
    "boosted": lambda q: {"multi_match": {"query": q, "fields": ["region^3", "summary"]}},
    "tuned": lambda q: {"match": {"summary.tuned": q}},
    "synonyms": lambda q: {"match": {"summary.syn": q}},
    # Word pairs reward the right direction: "falling prices" beats "falling inventory".
    "pairs": lambda q: {"bool": {"must": {"match": {"summary.syn": q}},
                                 "should": {"match": {"summary.pairs": {"query": q, "boost": 2}}}}},
}


# ---------- data ----------

def trend(change, small=0.01, big=0.05):
    if change <= -big:
        return "sharply falling"
    if change <= -small:
        return "falling"
    if change >= big:
        return "sharply rising"
    return "rising" if change >= small else "flat"


def summarize(r):
    """Describe one metro-month's market in words so BM25 can match plain-language queries.

    The metro name is left out on purpose: place names such as "Price, UT" or "Twin Falls"
    would otherwise match condition words. Use the --metro filter to pick a place.
    """
    price, supply, dom = r["median_sale_price"], r["months_of_supply"], r["median_dom"]
    parts = [f"median sale price ${price:,.0f}"]
    if price < 250_000:
        parts.append("affordable market")
    elif price > 750_000:
        parts.append("expensive market")
    if r["median_sale_price_yoy"] is not None:
        parts.append(f"{trend(r['median_sale_price_yoy'])} prices "
                     f"({r['median_sale_price_yoy']:+.1%} year over year)")
    if r["inventory_yoy"] is not None:
        parts.append(f"{trend(r['inventory_yoy'])} inventory ({r['inventory_yoy']:+.1%})")
    parts.append(f"{r['inventory']:,.0f} homes for sale")
    if supply is not None:
        parts.append("sellers market with low inventory" if supply < 3 else
                     "buyers market with high inventory" if supply > 6 else "balanced market")
    if dom is not None:
        speed = "fast" if dom < 30 else "slowly" if dom > 60 else "at a normal pace"
        parts.append(f"homes selling {speed} (median {dom:.0f} days on market)")
    return "; ".join(parts) + "."


def load(path=DATA_FILE):
    """Read Redfin's monthly metro file, keeping one non-seasonally-adjusted row per metro-month."""
    df = pd.read_csv(path, usecols=list(COLUMNS)).rename(columns=COLUMNS)
    df = df[~df["seasonally_adjusted"].astype(str).str.lower().eq("true")
            & (df["inventory"] >= MIN_INVENTORY)].copy()
    df[["median_sale_price_yoy", "inventory_yoy"]] /= 100
    df["state_code"] = df["region"].str.extract(r", ([A-Z]{2})", expand=False)
    df = df.dropna(subset=["region", "period_begin", "median_sale_price"])
    df = df.astype(object).where(df.notna(), None)
    return df.drop_duplicates(["region", "period_begin"]).to_dict("records")


def to_doc(r):
    return {"_index": INDEX, "_id": f"{r['region']}|{r['period_begin']}",
            "region": r["region"], "state": r["state_code"], "month": r["period_begin"],
            "summary": summarize(r),
            **{c: None if r[c] is None else float(r[c]) for c in NUMERIC}}


# ---------- search ----------

def search(es, text, state=None, start=None, end=None, top=10, config="pairs", metro=None):
    filters = [{"term": {"state": state.upper()}}] if state else []
    if metro:
        filters.append({"match_phrase": {"region": metro}})
    dates = {k: v for k, v in (("gte", start), ("lte", end)) if v}
    if dates:
        filters.append({"range": {"month": dates}})
    query = {"bool": {"must": CONFIGS[config](text), "filter": filters}}
    return es.search(index=INDEX, query=query, size=top, track_scores=True,
                     sort=["_score", {"month": "desc"}])["hits"]["hits"]  # ties: newest first


def trends(es, metro, metric, months=24):
    aggs = {"region": {"terms": {"field": "region.raw", "size": 3}, "aggs": {
        "month": {"date_histogram": {"field": "month", "calendar_interval": "month",
                                     "format": "yyyy-MM"},
                  "aggs": {"value": {"avg": {"field": metric}}}}}}}
    res = es.search(index=INDEX, size=0, query={"match_phrase": {"region": metro}}, aggs=aggs)
    return {b["key"]: [(m["key_as_string"], m["value"]["value"])
                       for m in b["month"]["buckets"]][-months:]
            for b in res["aggregations"]["region"]["buckets"]}


# ---------- evaluation ----------

def metrics(ranked, rels, k=10):
    """Precision@k (grade > 0 counts as relevant) and nDCG@k with graded gains 2^g - 1."""
    dcg = lambda grades: sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(grades))
    gains = [rels.get(d, 0) for d in ranked[:k]]
    ideal = dcg(sorted(rels.values(), reverse=True)[:k])
    return sum(g > 0 for g in gains) / k, dcg(gains) / ideal if ideal else 0.0


def describe(doc):
    return f"{doc['region']} ({doc['month'][:7]}): {doc['summary']}"


def run_query(es, q, config, top=10):
    end = min(q.get("to") or EVAL_END, EVAL_END)
    hits = search(es, q["text"], q.get("state"), q.get("from"), end, top, config,
                  q.get("metro"))
    return [(h["_id"], describe(h["_source"])) for h in hits]


def judge(es):
    """Pool the top 10 from every configuration and grade unjudged results 0, 1 or 2."""
    qrels = json.loads(QRELS.read_text()) if QRELS.exists() else {}
    for q in json.loads(QUERIES.read_text()):
        rels = qrels.setdefault(q["id"], {})
        pool = dict(hit for c in CONFIGS for hit in run_query(es, q, c))
        for doc_id, summary in pool.items():
            if doc_id in rels:
                continue
            print(f"\n[{q['id']}] {q['text']}\n  {summary}")
            answer = input("  grade 0/1/2 (s = skip, q = quit): ").strip().lower()
            if answer == "q":
                return
            if answer in {"0", "1", "2"}:
                rels[doc_id] = int(answer)
                QRELS.write_text(json.dumps(qrels, indent=1))


def evaluate(es):
    qrels = json.loads(QRELS.read_text()) if QRELS.exists() else {}
    judged = [q for q in json.loads(QUERIES.read_text()) if qrels.get(q["id"])]
    if not judged:
        print("No relevance judgments yet: run `python homescope.py judge` first.")
        return
    count = es.count(index=INDEX)["count"]
    if count != SNAPSHOT_DOCS:
        print(f"Note: the index holds {count:,} documents, not the snapshot's {SNAPSHOT_DOCS:,}.\n"
              "Newer Redfin data adds results that were never judged, which lowers the\n"
              "scores. Run `python homescope.py index --snapshot` to reproduce the README.\n")
    print(f"{len(judged)} judged queries\n{'config':<10}{'P@10':>8}{'nDCG@10':>10}")
    for config in CONFIGS:
        scores = [metrics([d for d, _ in run_query(es, q, config)], qrels[q["id"]])
                  for q in judged]
        p, n = (sum(s) / len(scores) for s in zip(*scores))
        print(f"{config:<10}{p:>8.3f}{n:>10.3f}")


# ---------- command line ----------

def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="cmd", required=True)
    sub.add_parser("download", help="download Redfin's monthly metro data")
    i = sub.add_parser("index", help="(re)build the Elasticsearch index")
    i.add_argument("--snapshot", action="store_true",
                   help="index the included November 2026 snapshot instead of the download")
    s = sub.add_parser("search", help="free-text search with optional filters")
    s.add_argument("query")
    s.add_argument("--metro", help='metro name, e.g. "Austin, TX"')
    s.add_argument("--state", help="two-letter state code, e.g. TX")
    s.add_argument("--from", dest="start", help="first month, YYYY-MM")
    s.add_argument("--to", dest="end", help="last month, YYYY-MM")
    s.add_argument("--top", type=int, default=10)
    s.add_argument("--config", choices=CONFIGS, default="pairs")
    t = sub.add_parser("trends", help="monthly values of one metric for a metro")
    t.add_argument("metro", help='e.g. "Austin, TX"')
    t.add_argument("--metric", choices=NUMERIC, default="median_sale_price")
    t.add_argument("--months", type=int, default=24)
    sub.add_parser("judge", help="grade pooled results to build eval/qrels.json")
    sub.add_parser("evaluate", help="compare configurations with P@10 and nDCG@10")
    args = cli.parse_args()

    if args.cmd == "download":
        DATA_FILE.parent.mkdir(exist_ok=True)
        print(f"Downloading {DATA_URL} ...")
        urllib.request.urlretrieve(DATA_URL, DATA_FILE)
        print(f"Saved {DATA_FILE} ({DATA_FILE.stat().st_size / 1e6:.0f} MB)")
        return
    es = Elasticsearch(ES_URL, request_timeout=120)
    if args.cmd == "index":
        path = SNAPSHOT_FILE if args.snapshot else DATA_FILE
        if not path.exists():
            print(f"{path} not found: run `python homescope.py download` first, "
                  "or use `index --snapshot`.")
            return
        es.indices.delete(index=INDEX, ignore_unavailable=True)
        es.indices.create(index=INDEX, settings=SETTINGS, mappings=MAPPINGS)
        ok, _ = helpers.bulk(es, map(to_doc, load(path)), chunk_size=2000)
        es.indices.refresh(index=INDEX)
        print(f"Indexed {ok:,} documents from {path} into '{INDEX}'")
    elif args.cmd == "search":
        hits = search(es, args.query, args.state, args.start, args.end, args.top, args.config,
                      args.metro)
        for i, h in enumerate(hits, 1):
            print(f"{i:>2}. [{h['_score']:.2f}] {describe(h['_source'])}")
        if not hits:
            print("No results.")
    elif args.cmd == "trends":
        results = trends(es, args.metro, args.metric, args.months)
        if not results:
            print(f'No metro matches "{args.metro}". Use the name as Redfin writes it, '
                  'e.g. "Austin, TX".')
        for region, rows in results.items():
            print(f"\n{region}: {args.metric}")
            for month, value in rows:
                print(f"  {month}  {'-' if value is None else f'{value:,.2f}'}")
    elif args.cmd == "judge":
        judge(es)
    else:
        evaluate(es)


if __name__ == "__main__":
    main()
