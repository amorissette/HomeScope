# HomeScope

Search and analyze U.S. housing market trends with Elasticsearch.

HomeScope turns Redfin's public metro-level housing data into a search engine. Each
metro-month becomes one Elasticsearch document holding the numbers (median sale price,
inventory, days on market, year-over-year changes) plus a short generated text summary
such as *"sharply falling prices (-6.9% year over year); falling inventory (-2.5%);
balanced market; homes selling slowly"*. Plain-language queries are ranked with BM25 and
can be narrowed with metro, state and date filters. Aggregations show how a single market
has trended.

CS 410 Text Information Systems, Fall 2026. Andrew Morissette (ajm43).

## Requirements

| Tool | Version |
|---|---|
| Docker Desktop | any recent version, with about 4 GB of memory available |
| Python | 3.10 or newer |
| Git | any |

Elasticsearch runs locally under the free Basic license; no paid features are used.

## Quick start

```bash
git clone https://github.com/amorissette/HomeScope.git homescope
cd homescope
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

docker compose up -d               # start Elasticsearch on localhost:9200
curl.exe http://localhost:9200     # macOS/Linux: curl; wait until this returns JSON with a version number

python homescope.py download       # Redfin monthly metro data (about 80 MB)
python homescope.py index          # build the "housing" index (about 147,000 documents)
```

To skip the download, or to reproduce the evaluation results exactly, index the included
snapshot of Redfin's November 2026 file instead (146,665 documents):

```bash
python homescope.py index --snapshot
```

## Usage

```bash
# Free-text search, ranked by BM25
python homescope.py search "falling prices rising inventory"

# Filters: metro, state, date range (YYYY-MM), number of results
python homescope.py search "prices falling" --metro "Austin, TX"
python homescope.py search "hot market low inventory" --state TX
python homescope.py search "price drop" --from 2025-01 --to 2025-12 --top 20

# Monthly trend for one metro (date-histogram aggregation)
python homescope.py trends "Austin, TX" --metric median_sale_price
python homescope.py trends "Austin, TX" --metric inventory --months 36
```

Metrics for `trends`: `median_sale_price`, `median_sale_price_yoy`, `inventory`,
`inventory_yoy`, `new_listings`, `median_dom`, `months_of_supply`.

Set `ES_URL` to use an Elasticsearch server other than `http://localhost:9200`.

## How it works

1. **Load.** `download` fetches Redfin's monthly housing market data for all metro
   areas. `index` keeps the non-seasonally-adjusted row for each metro and month, and
   skips months with fewer than 50 homes for sale, where medians are too noisy.
2. **Summarize.** Each row gets a description of its price level, price and inventory
   trends (thresholds: ±1% and ±5% year over year), market balance (months of supply
   under 3 = sellers market, over 6 = buyers market) and selling speed (median days on
   market under 30 = fast, over 60 = slow). The metro name is kept out of the description
   so that places such as *Price, UT* or *Twin Falls, ID* don't match condition words;
   use `--metro` to choose a place.
3. **Index.** Documents store numeric fields plus the description, analyzed four ways:
   default BM25, BM25 with custom parameters (`k1=0.8`, `b=0.3`), a search-time synonym
   analyzer that maps everyday words (*drop*, *hot*, *listings*) onto the description's
   vocabulary (*falling*, *sellers*, *inventory*), and word pairs (shingles) so that
   *falling prices* outranks *falling inventory* for a query about prices.
4. **Search.** A `bool` query combines the text match with `match_phrase`, `term` and
   `range` filters. Ties are broken by newest month first.

## Implementation

All of the code is in `homescope.py` (about 280 lines), in four parts.

**Configuration (top of file)**

| Name | Purpose |
|---|---|
| `COLUMNS`, `NUMERIC` | Redfin CSV columns kept and the field names they become |
| `MIN_INVENTORY` | months with fewer homes for sale (50) are skipped |
| `SNAPSHOT_FILE`, `SNAPSHOT_DOCS` | the included November 2026 data and its document count (146,665) |
| `EVAL_END` | last month covered by the relevance judgments (2026-10); `evaluate` searches up to it |
| `SYNONYMS` | search-time synonym rules (`drop => falling`, `hot => sellers`, ...) |
| `SETTINGS` | index settings: the custom `tuned` BM25 similarity and the analyzers `txt` (stop words + English stemmer), `txt_syn` (adds `synonym_graph`) and `txt_pairs` (adds two-word shingles) |
| `MAPPINGS` | field types: `region` (text, plus a `raw` keyword), `state` (keyword), `month` (date), numeric fields (float), and `summary` with sub-fields `tuned`, `syn` and `pairs` |
| `CONFIGS` | one function per retrieval configuration, each turning query text into an Elasticsearch query |

**Data**

| Function | What it does |
|---|---|
| `load(path)` | reads the CSV with pandas, keeps non-seasonally-adjusted rows with at least 50 homes for sale, converts percents to fractions, pulls the state code out of the metro name, drops duplicates |
| `trend(change)` | turns a year-over-year change into *sharply falling*, *falling*, *flat*, *rising* or *sharply rising* (±1% and ±5%) |
| `summarize(row)` | writes the text description that BM25 searches |
| `to_doc(row)` | builds one Elasticsearch document; the id is `metro\|month`, so rerunning `index` replaces documents instead of duplicating them |

**Search and trends**

| Function | What it does |
|---|---|
| `search(es, text, ...)` | builds a `bool` query: the configuration's text query in `must`, metro, state and date filters in `filter` (filters do not change scores) |
| `trends(es, metro, metric)` | `terms` aggregation on `region.raw`, then a monthly `date_histogram` with an `avg` of the metric |

**Evaluation**

| Function | What it does |
|---|---|
| `run_query(es, q, config)` | runs one test query from `eval/queries.json` under one configuration, limited to months up to `EVAL_END` |
| `judge(es)` | pools the top 10 of every configuration and asks for a 0/1/2 grade for each unjudged result, saving to `eval/qrels.json` |
| `metrics(ranked, rels)` | Precision@10 and nDCG@10 for one query |
| `evaluate(es)` | averages both metrics over all judged queries for each configuration; notes when the index isn't the snapshot |

`main()` defines the command-line interface with `argparse`: subcommands `download`,
`index`, `search`, `trends`, `judge` and `evaluate`. `download` uses only the standard
library; every other command connects to `ES_URL` with the official `elasticsearch`
Python client, and `index` loads documents with `helpers.bulk` (from `data/`, or from
`snapshot/` with `--snapshot`).

## Evaluation

`eval/queries.json` holds 30 test queries, some with metro, state or date filters, each
with its grading criteria. Five retrieval configurations are compared:

| Config | Query |
|---|---|
| `bm25` | match on the description |
| `boosted` | multi-match on metro name (boost 3) and description |
| `tuned` | match on the description with `k1=0.8`, `b=0.3` |
| `synonyms` | match with the synonym search analyzer |
| `pairs` | `synonyms` plus a boost for matching word pairs (default for `search`) |

```bash
python homescope.py index --snapshot   # the data the judgments were made on
python homescope.py evaluate           # Precision@10 and nDCG@10 per configuration
python homescope.py judge              # grade pooled top-10 results 0/1/2 -> eval/qrels.json
```

Relevance judgments in `eval/qrels.json` cover the pooled top 10 results of every
configuration (551 results), each graded 0, 1 or 2 by the query's criteria in
`eval/queries.json`. `judge` grades new pooled results interactively (progress is saved
after every answer; `q` quits). Precision@10 counts grades 1 and 2 as relevant; nDCG@10
uses gains of 2^grade - 1.

**Why the snapshot.** Redfin updates its file every month: it adds a month and also revises
recent months, which can change a description and so its ranking. Results that appear
only in newer data were never judged, and the metrics count them as not relevant, so
scores drop. On Redfin's December 2026 file, for example, 162 of the 1,500 top-10 results
(30 queries × 5 configurations) were unjudged and `pairs` fell to P@10 0.873. The
judgments were made on the November 2026 file, so `index --snapshot` rebuilds exactly that
data, and `evaluate` prints a note when the index holds anything else. `evaluate` also
searches only months up to October 2026 (`EVAL_END`), the last month judged.

Results (146,665 documents from the November 2026 snapshot, 30 queries):

| Config | P@10 | nDCG@10 |
|---|---|---|
| `bm25` | 0.833 | 0.768 |
| `boosted` | 0.677 | 0.573 |
| `tuned` | 0.833 | 0.791 |
| `synonyms` | 0.973 | 0.931 |
| `pairs` | 0.977 | 0.921 |

Synonyms gave the largest gain, because everyday query words (*drop*, *hot*, *up*) do not
appear in the descriptions. Boosting the metro name hurt: place names such as *Price, UT*
matched query words. Lower `b` (less length normalization) slightly improved nDCG. Word
pairs fixed the two queries where direction matters, *falling prices rising inventory*
(nDCG@10 0.62 to 1.00) and *low supply rising prices* (0.57 to 1.00), but lowered three
others where a literal pair favored partial matches, so overall it ties with synonyms.

Because grading follows the same thresholds used to write the descriptions, these numbers
measure how well each configuration maps plain-language queries onto market conditions,
not the accuracy of the thresholds themselves.

To try other BM25 parameters, change `k1` and `b` in `SETTINGS` in `homescope.py`,
then run `index` and `evaluate` again.

## Tests

```bash
python -m pytest
```

The tests cover data filtering, summary generation, query construction, the evaluation
metrics and the snapshot, and do not need a running Elasticsearch server.

## Troubleshooting

| Problem | Fix |
|---|---|
| `curl.exe` (macOS/Linux: `curl`) can't connect to port 9200 | Elasticsearch is still starting; wait a minute and check `docker compose ps` |
| The container stops right away | Give Docker at least 4 GB of memory in Docker Desktop settings |
| Searches return nothing | Run `python homescope.py index` again |
| `evaluate` scores are lower than the table above | The index holds newer Redfin data; run `python homescope.py index --snapshot`, then `evaluate` |
| `trends` says no metro matches | Write the metro as Redfin does, e.g. `"Austin, TX"` |
| `ModuleNotFoundError` | Activate the virtual environment and rerun `pip install -r requirements.txt` |
| Windows PowerShell: `curl` asks a security question instead of printing JSON | Type `curl.exe`; in PowerShell, plain `curl` is an alias for `Invoke-WebRequest` |
| Windows PowerShell: "running scripts is disabled on this system" when activating | Run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`, then activate again |

## Project layout

```
homescope.py         command-line tool: download, index, search, trends, judge, evaluate
docker-compose.yml   single-node Elasticsearch 8.15 for local use
data/                downloaded Redfin data (not committed)
snapshot/            Redfin's November 2026 file, the columns used (3.9 MB, gzipped)
eval/queries.json    evaluation queries and grading criteria
eval/qrels.json      relevance judgments
tests/               unit tests
```

## Data

Housing data from the [Redfin Data Center](https://www.redfin.com/news/data-center/),
provided by Redfin, a national real estate brokerage. `snapshot/redfin_metros_2026-11.csv.gz`
is a subset of Redfin's monthly metro file as published in November 2026: its 10 columns
used here, non-seasonally-adjusted rows only.
