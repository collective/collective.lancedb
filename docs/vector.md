# Vector and hybrid search

Keyword search (the default) finds documents that contain the words of the
query. With the extra `[vector]`, the REST service
[`@lancedb-search`](rest-api.md) can also rank documents by how close their
meaning is to the query (`mode=vector`), or merge both rankings
(`mode=hybrid`).

By default only `@lancedb-search` offers these modes. With
`collective.lancedb.site_search_mode` set to `hybrid`, the site's search
page ranks by hybrid search too ([The search page](#the-search-page)).
Live search, collections and `portal_catalog(SearchableText=...)` stay
keyword searches. Results are checked by the catalog in every mode, as in keyword
search: a user sees only what the catalog lets them see.

A site without the extra loses nothing: keyword search works as before,
and the vector modes answer `501` with the reason `vector_not_installed`.

## Quick start

On Plone 6.2:

1. On every host that runs Zope, install the extra:
   `pip install "collective.lancedb[vector]==1.0.0b4" -c https://dist.plone.org/release/<plone version>/constraints.txt`
   (in the same environment as Zope).
2. Set, for every Zope process, `FASTEMBED_CACHE_PATH` (a directory that
   stays, on a volume in a container) and
   `COLLECTIVE_LANCEDB_EMBEDDING_THREADS`. For the threads, start low (1
   or 2) and keep them, with the Zope threads, within the host's CPU
   cores; this is a starting point, not a measured value.
3. Download the model once and copy the directory to every host
   ([Downloading the model](#downloading-the-model)). On a host that must
   not reach the internet, also set `HF_HUB_OFFLINE=1`: the writer then
   loads the files that are there and never downloads.
4. Restart the processes, then turn on vector search: Site Setup,
   **LanceDB search**, `vector_enabled`.
5. Wait until the status page of the writer shows `vector.state` `ready`,
   with `vector.pending` and `vector.failed` at 0.
6. To rank the search page by hybrid too, set `site_search_mode` to
   `hybrid` in the same settings, then restart the readers and send one
   request to each of them: a reader starts loading the model with its
   first request ([Memory and threads](#memory-and-threads)).

## Where it is supported

| Plone | Python | `[vector]` |
|---|---|---|
| 6.2 | 3.13 | Supported; tested in CI with the extra. |
| 6.2 | 3.14 | Supported; tested in CI with the extra. Loading the real model and embedding with it were checked on Python 3.14 (x86_64 Linux). The wheels it needs (onnxruntime among them) are `manylinux_2_28`: glibc 2.28 or newer is required. |
| 6.1 | 3.12 | **Not available.** The extra cannot be installed with Plone 6.1's constraints (they pin `filelock`, which the model download library needs in another version). |
| 6.0 | 3.11 | **Not supported.** The dependencies install, but it is not tested. |

Use `[vector]` on Plone 6.2 only.

## Installing

```
pip install "collective.lancedb[vector]==1.0.0b4" -c https://dist.plone.org/release/<plone version>/constraints.txt
```

The extra adds `fastembed` (`>=0.9.1,<0.10`), which brings `onnxruntime`,
`tokenizers`, `huggingface-hub` and `numpy`. PyTorch is not installed.
The site computes embeddings on the CPU only; a GPU build of
`onnxruntime` is not used there (only the offline build of a
[vector cache](#making-a-cache-from-a-copy) can use a GPU).

Install the extra on every host that runs Zope: the writer embeds the
documents, and every process that answers a vector or hybrid search embeds
the query.

## The model

The default model is `intfloat/multilingual-e5-small`: 384 dimensions, up
to 512 tokens per text, MIT license (as stated on its model card). Another
model of `fastembed`'s built-in list can be configured by its exact name
(see [Settings](#settings)); names differing only in upper and lower case
are refused.

All vectors of a site come from one model. After the model is changed,
vector and hybrid search answer `model_mismatch` and nothing is embedded
until the vectors are built again ([Building the vectors
again](#building-the-vectors-again)).

### Downloading the model

The model files go to the directory named by the environment variable
`FASTEMBED_CACHE_PATH`. Set it on every host, to a directory that stays:
without it, `fastembed` uses a temporary directory, and the model is
downloaded again after it is cleared.

Download the model before it is needed:

```
FASTEMBED_CACHE_PATH=/path/to/models python -m collective.lancedb.embedding.download
```

It takes the model name as an argument (the default model without one),
loads the model once, and prints the model, its revision, its token limit
and the directory. Exit status: 0 when the model is loaded, 1 when it
cannot be fetched or loaded (or the extra is not installed), 2 when the
call is wrong or `FASTEMBED_CACHE_PATH` is not set.

`fastembed` cannot pin a model's revision: it takes the newest one on the
day it downloads. Download once and copy the directory to every host, so
that the writer and the readers use the same files. The status page shows
the revision each process loaded (`vector.model_revision`).

Search processes never download. They load the model from the directory
the first time they answer a vector or hybrid search; that first search
is slower. When the files are not there, the search answers
`embedding_unavailable`, and the process tries the directory again after
10 seconds. The writer loads the model in the background and may download
it; after a failure it tries again after 60 seconds.

## Settings

| Setting | Where | Default | Meaning |
|---|---|---|---|
| `collective.lancedb.vector_enabled` | registry, **LanceDB search** settings | off | Embeds the documents and offers `mode=vector` and `mode=hybrid`. |
| `collective.lancedb.vector_model` | registry, **LanceDB search** settings | `intfloat/multilingual-e5-small` | The embedding model. Checked when saved; in a process without the extra, only the default model is accepted. Changing it needs the vectors to be built again. |
| `COLLECTIVE_LANCEDB_EMBEDDING_THREADS` | environment, every host | not set | The number of threads used to embed, 1 or more. **Not set: nothing is embedded, and vector and hybrid searches answer `embedding_unavailable`.** A value that is not a whole number of at least 1 is a configuration error: the process does not start, as with a misspelt role, and the download command exits with status 2. |
| `collective.lancedb.site_search_mode` | registry, **LanceDB search** settings | `keyword` | `hybrid` ranks the site's search page by hybrid search (see "The search page"). |
| `FASTEMBED_CACHE_PATH` | environment, every host | not set | Where the model files are. |

See also [configuration.md](configuration.md).

## Turning it on


1. Install the extra, set `FASTEMBED_CACHE_PATH` and
   `COLLECTIVE_LANCEDB_EMBEDDING_THREADS` on every host, download the
   model, and restart the processes.
2. Turn on `collective.lancedb.vector_enabled` (Site Setup, **LanceDB
   search**).
3. The indexing worker creates the site's chunks table
   (`chunks__<site key>`), records the model, and embeds every document,
   a few at a time: at most 8 documents or about 64 chunks per round, and
   no new document after 5 seconds of a round. The first document of a
   round is embedded to its end whatever its size; the worker has one
   thread, so other sites, upkeep and keyword writes wait meanwhile.
4. Until every document has been seen once, vector and hybrid searches
   answer `chunks_not_built` (`503`). Keyword search is not affected.

While the first embedding runs, the worker spends part of each round on
it, so saved documents can take longer to reach keyword search too.

To follow the first embedding, read `vector.chunks` on the status page
twice, some tens of minutes apart: the later value minus the earlier one,
divided by the time between them, is the rate in that stretch. It counts the rows of
the chunks table, not the work done, and grows only while new chunks are
written; when it does not grow, it gives no finishing time. Each document
makes its own chunks (an empty text none, a short one one, a long one at
most 256), so the total follows from how long the documents are, not from
their total length divided by a chunk size. The rate depends on
`COLLECTIVE_LANCEDB_EMBEDDING_THREADS`, the CPU cores, the writes to the
table and the size of the data, and can change along the way.
`vector.cursor` only says whether a saved position exists (it can be false
right after a pass starts): read it with `vector.state` and
`vector.scanning`.

Restarting the writer's process does not lose the progress: the state of
the embedding and how far it got are kept in the site's database,
committed each round, and the next writer continues from the last
committed point. Work of the round under way may be checked or done
again. A pass over every document after the table changed, or **Build the
vectors again**, starts from the first document; a restart does not.

A document is split into chunks of sentences that fit the model's token
limit; at most 256 chunks of a document are embedded. With the default
model a chunk has at most 507 tokens (the 512 the model takes, less its
special tokens and the `passage: ` prefix; the model tests check the
number), so the 256 chunks of a document hold at most about 130,000
tokens; how many characters that is depends on the
language and the text. The rest of such a document is not embedded.

### Documents cut at the chunk limit

The status page counts the documents whose chunks are cut that way now
(`vector.truncated_docs`). A document leaves the count when it is embedded
again without a cut, when it is deleted, and when its chunks are removed;
**Build the vectors again** starts the count from zero. When the worker's
transaction is lost after it wrote the chunks (a conflict), the count can
be behind until the next pass over every document (`vector.scanning`)
reaches the document: the pass brings it in line with the chunks it
finds. Nothing is lost for good. On a site whose
vectors were built before this count was kept, it is `null` until the
next **Build the vectors again** (the documents already embedded are not
known to be cut or not).

The status page shows the count only. To list the documents, from a shell
of the site (no role or lease is needed, nothing is written):

```shell
bin/zconsole debug etc/zope.conf
>>> from collective.lancedb.vector.tools import truncated_documents
>>> truncated_documents(app, "/Plone")
[{'uid': '...', 'path': '/Plone/folder/page', 'title': '...'}]
```

Each item has the uid, and the path and title of the document (`None`
when it is not found); never its text. The answer is `None` while the
count is `null`. The worker also logs each document cut, with its uid, at
level info, each time it is embedded: a history, not the documents cut at
present.

## Searching

Ask `@lancedb-search` with `mode=vector` or `mode=hybrid`:

```
GET /plone/@lancedb-search?q=opening+hours+of+the+harbor&mode=hybrid
```

- `b_start + b_size` is at most 100: deeper pages are refused with `400`.
  Ranking always looks at the best 100 results, so going to the next page
  does not change the order.
- **`mode=vector` takes the text as a sentence, not as a query.** It is
  embedded as it was typed (trimmed): `?`, `*`, quotes, parentheses and
  the words `AND`, `OR` and `NOT` have no special meaning, and nothing is
  refused for its syntax. A question such as `opening hours?` is a
  search like any other. No word can be excluded in this mode. A text
  without any letter or digit is refused with `400`.
- **`mode=hybrid` keeps the query syntax of keyword search**, since its
  keyword side answers the query: `AND`, `OR`, phrases and parentheses
  are accepted, and the vector side embeds the words of the query,
  without the operators and quotes. A negation is refused with `400`
  (`unsupported_syntax`), and so is what keyword search refuses, a `?`
  among it.
- A query with more tokens than the model takes is not refused: the
  model's tokenizer cuts it to the model's limit. With the default model
  the beginning is kept (512 tokens, its prefix and special tokens
  included). With another model, the length and which end is kept depend
  on the settings of its tokenizer. In `mode=hybrid`, the keyword side
  still searches the whole query.
- `mode=hybrid` merges the keyword and the vector rankings by reciprocal
  rank fusion (`k = 60`, no weights); equal scores are ordered by uid. A
  document found by one side only keeps its rank from that side. An
  add-on may reorder the fused ranking (see
  [Reordering the hybrid ranking](#reordering-the-hybrid-ranking)).
- `items_total` is `null`: only the best results are ranked, not all.
  `truncated` is `true` when fewer results than asked for could be ranked
  after authorization.
- Snippets: a result the keyword side found has the keyword snippet, with
  highlights. A result only the vector side found has an excerpt around
  its closest chunk, without highlights. That excerpt is `null`
  (`display_unavailable`) when the chunk lies beyond the part of the text
  read for snippets, or when the text cannot be read. The chunks a search
  uses are of the document's current text, the one that is shown. A
  document the user may list but not view has no snippet in any mode
  (`not_viewable`, see [rest-api.md](rest-api.md)).

### Ranges of dates

A range of `effective`, `created` or `modified` (the REST arguments
`effective.query` and `effective.range`, and the same for `created` and
`modified`, or the same indexes in the query of the search page, which
asks for `created`) narrows the chunks LanceDB looks among. Without it, a narrow range could
find no document by meaning: the nearest chunks would all be outside it
and the catalog would drop them. The catalog still checks every result
against the range, as it always did.

LanceDB's range never leaves out a document the catalog returns: its ends
are widened to whole minutes, as the catalog compares them, and a chunk
without a date (a document without one, or one whose date could not be
read) is kept. It is given to LanceDB only when the catalog's index of the
same name is a date index of whole minutes (Plone's), and only for a range
(`min`, `max`, `min:max`), not for a match. Otherwise the catalog applies
the condition alone.

The range narrows the candidates; it does not make room for more of them.
A search takes at most 909 chunks as candidates (up to three rounds of
303 candidates, three times the target of 101 documents; one document may
take many of them), and chunks without a date are kept by the range. When
many of those are nearer to the query than the documents of the range,
some of these can still be missed. A match (`effective.query` without
`effective.range`, and the same for `created` and `modified`) is not
narrowed in LanceDB at all: documents of that
date that are not among the nearest chunks are missed the same way. The
catalog still decides the answer, so no result outside the condition is
shown. `truncated` is true when the candidates ran out of budget before
enough documents were found while more chunks were left; it is not a
proof that nothing was missed when it is false. To narrow by one date,
give it twice with `min:max`
(`effective.query=2026-11-23T10:15&effective.query=2026-11-23T10:15&effective.range=min:max`):
LanceDB then keeps that minute (and the chunks without a date).

Only the dates (and the roles of the user) narrow the chunks in LanceDB.
The other conditions, `path` and the catalog filters such as
`portal_type`, are applied by the catalog after the nearest chunks were
read. A search in a small part of the site, such as a folder with few
documents, may therefore find few documents by meaning alone, or none:
the nearest chunks of the whole site are mostly elsewhere. The keyword
side is not affected: it still finds every keyword match inside the
conditions.

On the search page the dates are read by `DateTime`, as in Plone's own
search: an ISO 8601 value without a time zone (`2010-06-16`,
`2010-06-16T00:00`) is UTC, as in the REST arguments, but a date written
with slashes (`2010/06/16`) is midnight in the server's time zone. For
example,
`@@search?SearchableText=...&effective.query:record:date=2010-06-16&effective.range:record=min`
finds what was published from midnight UTC of that day on; `created` and
`modified` are read the same way.

## The search page

With `collective.lancedb.site_search_mode` set to `hybrid`, the site's
search page (`@@search`) ranks its results like `mode=hybrid`, through the
catalog: the keyword and the vector rankings are made after the
permissions, the publication dates and the other conditions of the page
were applied to their candidates, and merged by reciprocal rank fusion.

- The fused results come first, then the keyword matches that are not
  among them, in keyword order. No keyword match is left out, and the
  result count is that of the catalog: keyword matches plus at most 101
  documents found by meaning alone.
- **A search finds results even where no word matches**, as long as the
  user may see documents near in meaning: a misspelt word or a word that
  appears nowhere still lists the nearest documents, and the count is not
  the number of documents with the words.
- Only results sorted by relevance are ranked this way. Sorting the page
  by date or title gives the keyword results (and their count).
- An add-on may reorder the fused results (see
  [Reordering the hybrid ranking](#reordering-the-hybrid-ranking)); the
  keyword matches that are not among them still follow.
- Live search (the results shown while typing), collections,
  plone.restapi's `@search` and `@querystring-search`, and other add-ons
  that ask the catalog keep the keyword ranking (`@lancedb-search` keeps
  its own `mode`). The results while typing can therefore differ from the
  page.
- When vector search cannot answer (not installed, turned off, vectors not
  built, another model, no embedding threads, a model that cannot be
  loaded, the chunks table unreadable), the page gives the keyword
  results, without any notice. The settings page
  of **LanceDB search** says whether the hybrid ranking is available in
  that process; the status page shows the reason (`vector.search_reason`).
  The status page also shows, for the process that answers it and since
  that process started, how many times the full-text index ranked a
  search by hybrid search (`vector.site_search_answered`, empty results
  included) and how many times it fell back to keywords, by reason
  (`vector.site_search_fallbacks`), for all its sites together.
- The search page's own form never sends a negation: Plone puts the words
  through `munge_search_term`, which quotes `and`, `or` and `not`, drops
  `-` and joins the words with `AND`. A negation makes the ranking fall
  back to the keyword results only when code of your own calls
  `hybrid_query` with a `SearchableText` that holds one.
- An unexpected failure part way through the ranking (for example while
  the candidates are authorized) gives the keyword results too: the log
  says `site search answered by keywords` with the type of the error, and
  `vector.site_search_fallbacks` counts it under `lance_error`. The
  catalog still applies its own conditions and permissions to them. A
  conflict is retried as before, and a body version that cannot be read
  still refuses the search. `@lancedb-search` is not changed: it answers
  in the mode asked for or not at all.
- Each process that answers the search page loads the model at its first
  hybrid search (from local files only), and that search waits for it.
- Plone 6.0 and 6.1 have no `[vector]`: the page keeps the keyword
  ranking.
- When the page asked for the hybrid ranking, this process can give it
  and there is at least one result, the count line says that pages close
  in meaning are included ("12 items, including pages close in meaning",
  translated where a translation exists). The line changes only when the
  page holds Plone's own markup for it; otherwise (a template of the
  site's own of another shape), with no result, when this process cannot
  give the hybrid ranking, or when the page is sorted, it is Plone's
  line. In a language without a translation of the sentence it is shown
  in English: this package translates it into Japanese (its `.mo` files
  are in the wheel), and a `.po` file of another language translates it
  there.

### Ranking your own search view

A search view of your own can ask for the same ranking as the search page
with `collective.lancedb.browser.search.hybrid_query(context, query)`,
called from its `filter_query` on the catalog query it has prepared:

```python
from collective.lancedb.browser.search import hybrid_query
from Products.CMFPlone.browser.search import Search


class MySearch(Search):
    def filter_query(self, query):
        query = super().filter_query(query)
        return query if query is None else hybrid_query(self.context, query)
```

The count line of your own view is not changed: your template says
what it says.

It returns a new query whose `SearchableText` is
`{"query": <text>, "lancedb_mode": "hybrid"}` when all of these hold:
`collective.lancedb.site_search_mode` is `hybrid`, `SearchableText` is a
text with a word in it, the query has no `sort_on` and no `UID`, and the
`SearchableText` index of the catalog is this add-on's. The query given is
not changed. When one of them does not hold, it returns the query given,
the same object. The index uses the mark only when it can give the hybrid
ranking; otherwise the query is answered by keywords, as on the search
page.

### Telling a filter from the form's own values

`collective.lancedb.browser.search.has_visitor_filter(form, index_names,
all_types, defaults=None)` tells whether a search form narrows the search
by a choice of the visitor. The search page uses it for
[`site_search_require_text`](configuration.md#collectivelancedbsite_search_require_text);
a search view of your own can use it the same way:

```python
from collective.lancedb.browser.search import has_visitor_filter

catalog = getToolByName(self.context, "portal_catalog")
narrowed = has_visitor_filter(self.request.form, catalog.indexes(), self.types_list())
```

It is true when the form holds a catalog index other than
`SearchableText` with a value that is not empty and not one of the
form's own values:

| In the form | Counted |
|---|---|
| `SearchableText` | never: it is the words, not a filter (words of spaces only, or empty once Plone has tidied them, such as `-`, are words) |
| `sort_on`, `sort_order`, `b_start`, `b_size`, `advanced_search`, `pt_toggle`, `ajax_load`, `_authenticator`, `facet.*` and every other name that is not a catalog index | no: it is not an index of the catalog. The function keeps no list of names: on a site whose catalog has an index of the same name, that name is counted like any other index |
| an index with no value, an empty string, a string of spaces, a list of those, a record whose `query` is one of those | no |
| `portal_type` with every type of `all_types` (the page's `types_list()`), as a string, a list or a record with a `query` only | no: the form's default |
| `portal_type` with some of the types, or a record with an `operator` | yes |
| `created` whose `query` is not after 1970-01-03 ("ever" in the form is 1970-01-02) or is missing | no: Plone drops it |
| `created` that is not a mapping, or whose `query` cannot be compared with a date | no: it narrows nothing. Plone does not search with it: it drops the one, and raises an error of its own on the other (and Plone's search page cannot render a `created` that is not a mapping at all) |
| `created` after that date | yes |
| `Subject`, `path` and any other index with a value | yes |

`defaults` names what a form of your own sends without a choice of the
visitor, such as a hidden `path` of its section:
`defaults={"path": "/site/section"}`. A value equal to its default is not
counted; a single string and a list of one are the same, empty items
(empty or spaces only) are left out of both, and the other strings are
compared as they are (not trimmed). Another value, a path the
visitor chose, is counted. Defaults never make counted what the table
above does not count.

The form is not validated or repaired: a value that is counted goes to
Plone as it is. A `created` Plone cannot read next to a `Subject` is
counted for the `Subject`, and Plone's error about the `created` stays.

### Explaining a search (Python API)

`collective.lancedb.search.explain.explain_site_search(site, query, rerank=True)`
tells what placed each result of the search page. It runs the catalog
query of the page once (`query` as `@@search` makes it, for example
`{"SearchableText": "plums"}`), as the current user, and returns for each
result its keyword rank and score, its vector rank and distance and its
fused score, with the reason when the page fell back to the keyword
ranking or was refused. Only the results the user was given have values:
nothing is told about documents the user may not see, not even that they
exist.

- **It is heavy.** The page and the limit of the query are left out, so
  the whole answer is explained: a word found in many documents makes many
  brains. It is meant for a screen for managers or for a script, not for
  every visitor's search.
- **The values are for comparing.** They change with the model, the
  tokenizer and the LanceDB version.
- **No screen and no REST.** This package has no page that shows them and
  does not offer them over REST. An add-on may show them on a screen for
  managers; it decides who may open that screen (check a permission such
  as "Manage portal" in its view).
- **Beta.** The function and its fields may still change before 1.0.

The result (`SearchExplanationResult`) has:

| Field | Meaning |
|---|---|
| `mode` | `"hybrid"`, or `"keyword"` (fallen back, or not asked for hybrid) |
| `fallback_reason` | Why a search asked for hybrid was answered by keywords (a reason of [reasons.md](reasons.md)); else `None` |
| `refused_reason` | Why the search was refused (a reason of [reasons.md](reasons.md)); then `items` is empty |
| `items` | One `SearchExplanation` for each result, in the order of the answer |
| `rerank` | What became of the [post-ranking hook](#reordering-the-hybrid-ranking): `applied`, `not_registered`, `disabled`, `error` or `invalid`; `None` for a keyword answer |

Each item (`SearchExplanation`) has:

| Field | Meaning |
|---|---|
| `uid` | The document's UID |
| `final_rank` | Its place in the answer, from 1 |
| `part` | `"fused"` (in the fused ranking), `"keyword_rest"` (a keyword match after it) or `"keyword"` (a keyword answer) |
| `keyword_rank` | Its rank among the keyword matches the user was given, from 1 |
| `rrf_keyword_rank` | Its rank among the keyword hits the fusion used, from 1 |
| `keyword_score` | (ICU words matched, best BM25 score, ngram words matched, best ngram score); BM25 is computed over the whole table, and the two scores are on different scales |
| `vector_rank` | Its rank among the vector hits the fusion used, from 1 |
| `vector_distance` | The distance of its nearest chunk of the current body |
| `fused_score` | Its score in the fused ranking |
| `fused_rank` | Its place in the fused ranking before the hook, from 1 (`"fused"` only) |

A value is `None` when it does not apply. When the answer did not come
from this add-on's index (another index answered, or there was no
full-text search) and has results, the call raises `NotExplained` (a
`ValueError`), as nothing tells how they were placed.

With a post-ranking hook, `final_rank` is the place in the hook's answer
and `fused_rank` the place before it. `fused_score` stays the fusion's
score, so after the hook the answer's order need not follow it.
`rerank=False` leaves the hook out, to compare the two answers. Run from a
script, without a request, the hook is not looked up (`not_registered`):
the order can differ from the one users see on the page.

## Reordering the hybrid ranking

Another add-on can reorder the fused ranking of a hybrid search, for
example by the scores of a reranking model that it calls. It registers an
adapter of the site and the request to
`collective.lancedb.interfaces.IHybridReranker`, best for its own browser
layer, so that it runs only on the sites that installed it:

```xml
<adapter
    for="* my.addon.interfaces.IMyAddonLayer"
    provides="collective.lancedb.interfaces.IHybridReranker"
    factory=".rerank.Reranker"
    />
```

```python
from collective.lancedb.interfaces import RerankCandidate
from collective.lancedb.interfaces import RerankQuery


class Reranker:
    def __init__(self, site, request):
        self.site = site
        self.request = request

    def rerank(
        self, query: RerankQuery, candidates: tuple[RerankCandidate, ...]
    ) -> list[str]:
        # The uids in the new order, best first; score() is your own.
        ranked = sorted(candidates, key=lambda c: -score(query.text, c.brain))
        return [c.uid for c in ranked]
```

Import these names from `collective.lancedb.interfaces` only. Until the
1.0 release the interface may still change; fields may be added.

- **Where it runs:** `@lancedb-search` with `mode=hybrid`, the search page
  set to `hybrid` and `explain_site_search`. Not in `mode=vector`, and not
  in keyword searches (live search, collections, plone.restapi's `@search`
  and the rest).
- **What it is given:** `query.text` is the words as the search was
  asked: the `text` of `@lancedb-search` as received, or, on the search
  page, the searchable text the page gave the catalog, after Plone
  prepared it (`munge_search_term`: for example `"open source" OR plone`
  reaches the hook in Plone's form, not as typed). It is not the text
  that was embedded (the vector side leaves out quotes and operators).
  `candidates` are every fused result, in the fused order, before the
  ranking is cut to 101 (the 100 results a page may reach, and one more
  to tell whether there is a next page): up to 202 documents, so the hook
  may raise one from below. Each has `uid`, `brain` (the catalog
  brain), `fused_rank` (from 1), `fused_score` (the fusion's score, the
  same value explain shows: a hook that combines its own scores with the
  fusion's can tell a result both sides found from one found by a single
  side, which the ranks alone do not show) and `keyword_rank` and
  `vector_rank` (from 1, or `None` when that side did not find it). They
  are the documents the user may find, after the final permission check;
  the hook cannot add others. No text of the documents is given: read the
  brain's metadata, or the object as the user.
- **What it answers:** an iterable of uids (a list, a tuple, a
  generator; not a string). The candidates it leaves out follow in the
  fused order, so an empty answer keeps the fused order. It reorders and
  never removes: on the search page the keyword matches outside the
  fusion still follow, and the count does not change.
- **When it fails:** an exception (also from its factory, or from a
  generator it returns), a missing `rerank` method, or an answer with a
  uid that is not a candidate, a uid twice, an item that is not a string
  or a value that is not an iterable: the whole answer is ignored and the
  fused order is used. The log says
  `hybrid rerank ignored (error; <type>)` or
  `hybrid rerank ignored (invalid; <type>)`, with the type only, and the
  status page counts it (`vector.rerank_ignored`). A `ConflictError` is
  raised, so the request is retried. Nothing is shown to the user.
- **Time:** it runs in the request's thread, and this package does not
  time it out: a Zope thread is busy while it runs. Time out your own
  calls (to another service, for example) and raise when they take too
  long; the fused order is used then.
- **How often:** once for each hybrid ranking: once for each page of
  `@lancedb-search` (each page is ranked from all its candidates again),
  and once for each view of the search page, the next pages and the
  update the page asks for by script included. Words that no document
  contains still run it when the vector side has candidates and the
  fusion is made.
- **Pages:** going from page to page keeps the order only when the hook
  answers the same input with the same order every time and does not
  fail: if it fails on the second page, that page is in the fused order,
  and a document can show twice or not at all. Nothing is cached here;
  keep what your hook needs to remember yourself.
- **Inside the hook:** a catalog search that ranks by hybrid search, made
  by the hook (in its factory, in `rerank` or in a generator it returns),
  is ranked without the hook. Reads and writes in the ZODB, and their
  transaction, are the hook's own.
- **Turning it off:** remove the add-on, or give it a switch of its own.
  This package has no setting for it.
- **What leaves the site:** the hook is given the words and the documents
  the user may find, nothing else. Whether it sends any of it to another
  service, and what, is up to the hook.

## When it cannot answer

The REST vector modes answer with a reason, never with keyword results instead.
When the vector side cannot answer, `mode=hybrid` refuses as a whole; a
client that wants results anyway asks again with `mode=keyword`.

The reasons, in the order they are checked:

| Reason | Status | When | What to do |
|---|---|---|---|
| `vector_not_installed` | `501` | The extra is not installed. | Install `[vector]`. |
| `vector_disabled` | `501` | `vector_enabled` is off. | Turn it on. |
| `chunks_not_built` | `503` | The documents are not embedded yet, or are being embedded again. | Wait. |
| `model_mismatch` | `503` | The vectors were made with another model than the one configured. | Build the vectors again, or configure the model they were made with. |
| `embedding_unavailable` | `503` | This process cannot embed: the number of threads is not set, the model files cannot be loaded, or the model is still loading. | Set `COLLECTIVE_LANCEDB_EMBEDDING_THREADS`, put the model files in `FASTEMBED_CACHE_PATH`. |

The checks of keyword search come first (`not_built`, `lance_unavailable`
and the others of [reasons.md](reasons.md)).

## How soon an edit is found


A saved document reaches keyword search first. It is found by vector
search once the worker has embedded it; until then, vector search does
not find it: the vectors of its previous text carry an older body
version, and no search uses them. Permission changes, workflow changes
and deletions reach the vectors without embedding, and keep the document
in vector search.

Documents saved while vectors cannot be made (the setting is off, the
extra is missing, the number of threads is not set) wait. They are
embedded once it is possible again; the status page counts them
(`vector.pending`).

A process other than the writer, on the same host or another, takes up
the written chunks at its first vector or hybrid search 30 seconds or
more after it last took them up.
There is no stated upper bound from saving to being found: waiting,
failures and pauses add to it.

A document whose embedding failed 5 times is set aside
(`vector.failed`, warning `vectorize_failed`). **Retry failed
embeddings** queues them again; editing such a document also does. So
does a comparison of the vectors with the documents that finds the
document's row holding another body than the one that failed (after
going back to the previous table and forward again, for example); while
the row is the same, the comparison leaves it set aside.

### An edit that leaves the text as it was

Saving a document writes it again, and its vectors are made again. A
chunk whose text did not change takes the vector the document's own row
already has, instead of going to the model or the cache: saving without
a change, or changing only fields outside the searchable text (the dates,
for example), embeds nothing, and an edit of one sentence embeds the
chunks it touched. Each
chunks row carries a key of its text and of the model that made its
vector (the model, its revision, its token limit, prefix, pooling and
file); a vector is taken only from a row of the same document with the
same key. Searches are not changed by it: the new rows get the
document's present permissions, dates and versions, as before.

Adding, deleting, moving, renaming or reordering an item makes Plone
(the subscriber `reindexOnModify` of plone.dexterity) index its folder
again, and changes the folder's `modified`. This add-on takes that as a
new text of the folder, so the folder is embedded again; its text being
the same, the vectors of its chunks are used again and the model is not
called, but only when its rows have a key of the same model and revision
as now: after the model or its revision changed, after **Build the vectors again**, or with a model whose revision
is not known, it is embedded.

It does not help:

- **when the cut of the chunks changed**: a chunk that only moved (text
  added or removed before it, the chunk itself the same) is found by its
  text and used again. But the chunks are cut from the start of the body,
  so a change near the start can change where every later chunk ends;
  chunks whose text changed that way are embedded again.
- **when permissions changed between the write and the vectors**: if the
  worker wrote the edit and, before the document's vectors were made, a
  change of its permissions or of its workflow state was written as a job
  of its own, the vectors of the older body are removed (they must not
  keep the older permissions, nor get the new ones), and the document is
  embedded whole. When the edit and the change reach the worker together,
  they are one job and the vectors are used.
- **for a new document**, and after **Build the vectors again**.
- **with a model whose revision is not known** (`cache.reason` is
  `revision_unknown`): no key is made and nothing is used again.

The worker logs a line `<n> chunk vectors were taken from the documents'
own rows` for the rounds that used some: the status page's cache counts
do not include them.

## The status page

The item `vector` shows, for the process that served the page (the model
is never loaded by the page):

| Key | What it shows |
|---|---|
| `installed`, `enabled`, `threads` | Whether the extra is installed in this process, the setting, the number of threads of this process. |
| `embed_blocker` | Why this process does not embed, if it does not (`vector_not_installed`, `vector_disabled`, `embedding_unavailable`). |
| `search_reason` | What a vector search would answer, if it cannot answer. A model that this process has not loaded yet shows as `embedding_unavailable` here; a search loads it. |
| `model_id` | The configured model. |
| `record` | Whether the site has its record of the vectors (made at install). |
| `state` | `absent` (never turned on), `building` (embedding every document into an empty table), `ready`. |
| `contract`, `contract_check` | The record of the vectors in the table (model, dimension), and `model_mismatch` when they do not fit the configured model. |
| `reset_pending` | Building the vectors again was asked and the table is not emptied yet. |
| `cursor` | Whether a pass over every document is under way. |
| `scanning` | Whether the vectors are being embedded or compared with every document. While `state` is `ready`, vector and hybrid searches answer meanwhile. |
| `chunks` | Rows of the chunks table of vector search (0 before vector search ran once). In a process other than the writer, the rows of the version that process last took up: it takes up a newer one with a vector or hybrid search only, so the count can lag behind the writer's. |
| `index` | The approximate index of the vectors as the table reports it (`index_type`, `distance`, `segments`, `indexed_rows`, `unindexed_rows`), or `null` without one. Its segments are here: `index_segments` of [operations.md](operations.md) counts those of the documents table. |
| `index_due` | **Build the vector index** is due: no index, `state` is `ready` and the table has 30,000 chunks or more (for example after **Build the vectors again**). The warning `vector_index_due` is shown meanwhile, unless the index is being made. |
| `index_building_since` | When the worker took the request to make the index, while it makes it; `null` otherwise. It goes with the action's result, or when a new writer takes the lease (a process that stopped while making it). |
| `pending`, `failed` | Documents waiting to be embedded; documents set aside after failures. Counts only, apart from the keyword queue. |
| `missed`, `backlog_stalled` | A pass over every document is to start with the next round; documents wait while this process cannot embed. |
| `after_apply_failures`, `last_error` | How often the step that follows a keyword write to keep the vectors in line failed (a deletion or a permission update of vectors, or the step itself), and the type of the last error. See [When keeping the vectors in line fails](#when-keeping-the-vectors-in-line-fails). |
| `site_search_answered`, `site_search_fallbacks` | This process, since it started, for all its sites: how many times the full-text index ranked a search of the search page by hybrid search, and how many times it fell back to keywords, by reason. They count the index's work, not pages served or users: a request retried after a conflict can count twice, and calls of `explain_site_search` count too; a search refused before the ranking (an error of the full-text search) or by it (a conflict, a body version that cannot be read) counts in neither; an unexpected exception that escapes the ranking (one it has no reason of its own for) counts under `lance_error`. Without `[vector]`, a site set to hybrid counts its searches under `vector_not_installed`. Behind a load balancer each opening of the page can come from another process: add the counts only of processes you can tell apart, not the values of repeated openings. |
| `rerank_applied`, `rerank_ignored` | This process, since it started, for all its sites: how many times the answer of a [post-ranking hook](#reordering-the-hybrid-ranking) was used, and how many times it was ignored, by reason (`error`, `invalid`). An empty answer counts as used. Searches with no hook, without a request, with the hook left out by `explain_site_search(..., rerank=False)`, and searches made inside the hook count in neither. Calls of `explain_site_search` count too. |
| `truncated_docs` | The documents whose chunks are cut at 256 chunks now, or `null` until the vectors are built again on a site built before the count was kept. See [Documents cut at the chunk limit](#documents-cut-at-the-chunk-limit). |
| `engine_state`, `engine_failure`, `model_revision`, `model_cache_set` | Whether the model is loaded in this process (`not_loaded`, `loading`, `loaded`, `failed`), why loading failed, its revision, whether `FASTEMBED_CACHE_PATH` is set. |
| `cache` | The [vector cache](#the-vector-cache) as this process uses it: `state` (`null` until the worker first looked for the table, then `absent`, `checking`, `active` or `refused`; `ignored` in a process that does not embed), `reason` when it is refused, `rows` of the table when the worker found it (a table changes only while the writer is stopped), the `fingerprint` hash of the model, `used` (hits whose vector was handed to the worker's round; a document the round had no time left for is counted too), `checked` (hits embedded again while the sample was checked), `missed`, `rejected` (rows that were not vectors), all since the process started, and `other_tables`: the cache tables of other fingerprints in the directory. |

Warnings about this host and its settings are shown only while vector
search is on, so a site that searches by keyword only shows none:

| Warning | Meaning |
|---|---|
| `vector_not_installed` | Vector search is on, but this process lacks the extra. |
| `embedding_threads_not_set` | Vector search is on, but `COLLECTIVE_LANCEDB_EMBEDDING_THREADS` is not set: this process neither embeds nor answers vector searches. |
| `model_cache_not_set` | Vector search is on, but `FASTEMBED_CACHE_PATH` is not set. |
| `embedding_unavailable` | Vector search is on, but this process failed to load the model (`engine_failure`). |
| `model_mismatch` | Vector search is on, and the vectors were made with another model: build them again. |

Warnings about the record are shown whenever the site has one:

| Warning | Meaning |
|---|---|
| `vectorize_failed` | Some documents were set aside after failed embeddings: **Retry failed embeddings**. |
| `vector_missed` | A pass over every document is to start: the vectors are compared with the documents again. |
| `vector_backlog_stalled` | Documents wait, but this process cannot embed (vector search is off, or the extra or the thread count is missing). |
| `vector_index_due` | `index_due`: press **Build the vector index** when few documents are being saved. Not shown while the index is being made (`index_building_since`). |

## When keeping the vectors in line fails

After each keyword write, the worker notes which documents are to be
embedded and applies deletions and permission updates to the vectors. A
failure there does not stop the keyword index; it is counted in
`vector.after_apply_failures`. What happens next depends on what failed:

- **A deletion or a permission update of vectors failed.** Every document
  is compared with its vectors again (`vector.missed`), and those that
  differ are embedded again. The same pass removes the vectors of
  documents that are gone, so those of a deleted document do not stay.
  Until then they are never shown, since the document is gone.
  Should removing them keep failing, the pass does not end:
  `vector.scanning` stays true and `vector.after_apply_failures` keeps
  growing; vector and hybrid searches go on answering. `vector.last_error`
  names the error; if it does not go away, **Build the vectors again**.
  The log has a warning that names the type of the error only, never its
  message: `vectors could not be removed after a keyword write
  (<type>); every document is compared with its vectors again`, or
  `permissions of vectors could not be updated after a keyword write
  (<type>); every document is compared with its vectors again`.
- **The step itself failed.** Its notes are undone, and the documents of
  that write wait to be embedded instead (`vector.pending`), the deleted
  and the re-permitted ones included: the worker removes the vectors of
  documents that are gone and writes the others again with their present
  text and permissions. Nothing is skipped because of a later permission
  update.
- **The step failed and the write is not known.** Every document is
  compared with its vectors again (`vector.missed`), as above. The vectors
  of a text written meanwhile belong to an older version of the text and
  are not used by any search; the comparison embeds the present text.
  Vector and hybrid searches go on answering meanwhile.
- **Recording the failure failed too.** The worker gives up that round
  without marking the keyword work as done, and tries it again in the next
  one. While this lasts, the site's keyword index does not advance either.
  The error is in the log and in `worker.last_error` on the status page,
  not under `vector`. This points to a defect, not to a setting: once it
  is removed, the waiting work is written, and **Build the vectors again**
  makes sure of the vectors.

## The approximate index of the vectors

Without an index, a vector search compares the query with every chunk the
user may see, so it takes longer as the table grows. **Build the vector
index** (confirmed) asks the worker to make an approximate index of the
vectors, or to make it again. Searches use it from then on; readers pick it up with their next
refresh of the chunks table.

- It is made only by this action: never on its own, and not below 30,000
  chunks (`below_threshold`), where comparing every chunk is about as
  fast. Press it once the first build of the vectors is done:
  `index_due` marks that first time only (no index yet). Press it again,
  so that the index is trained on the present vectors, when the table has
  grown or changed much, for example after **Index every document again**
  or **Build the vectors again**.
- The worker writes nothing else while it runs (a few seconds for a few
  hundred thousand chunks on synthetic data): press it when few documents
  are edited. Making it takes memory in the worker's process: on
  synthetic data (300,000 chunks of 384 dimensions, one core) it took
  about 2 seconds and raised the process's memory by about 860 MiB at its
  peak ([compat/vector-index.md](compat/vector-index.md)). Measure it on
  your own data before relying on it. It is not made while the vectors
  are built again (`skipped_rebuilding`).
- The result is what the table shows afterwards: `created` or
  `retrained`, `not_committed`, or the type of an error. An `interrupted`
  result does not say whether the index was made: an index shown on the
  status page may be the earlier one. Press the action again when in
  doubt.
- Chunks written after the index are found at once: until the regular
  maintenance adds them to the index (as a new segment, in its first
  step), a search compares them one by one besides the index
  (`vector.index.unindexed_rows`). The maintenance also merges the
  segments; it does not train the index again.
- A search with the index reads a fixed number of the nearest candidates
  it finds, with the distances of the stored vectors, so the pages of a
  search do not change with the page asked for. The approximate index may
  leave out some of the nearest chunks.
- The user's permissions filter the chunks before the index is searched,
  and every result is checked again by the catalog, as without the index.
- An index of another kind or distance (made by another version) is not
  used: every chunk is compared, and the log says so once. Press the
  action to make it again.
- **Build the vectors again** makes the chunks table again without the
  index: press **Build the vector index** again once the vectors are
  built.

## Building the vectors again


**Build the vectors again** (confirmed) empties the chunks table and
embeds every document with the configured model. Use it after changing
the model (`model_mismatch`).

It runs in two rounds of the worker. After the first, the result is
`scheduled` and vector and hybrid searches answer `chunks_not_built`;
after the second, the table is empty and the result is `done`. Then the
documents are embedded as when turning it on. Neither result says that
the vectors are built, and the line next to the button says so ("Last:
received; ..." and "Last: the chunks table was emptied; ..."): the build
is done when `vector.state` is `ready` and `vector.pending` is 0 (look at
`vector.failed` too, see below). A process that cannot embed
(no extra, setting off, threads not set) does not run it; the result
names the reason.

Follow it with `vector.chunks`, as the first embedding (see above):
`worker.rows_written` counts the rows of the documents table only, so the
embedding does not raise it (saves of other documents still do). It is
done when `vector.state` is `ready` and `vector.pending` is 0; when
`vector.failed` is above zero then, some documents are left over: fix the
cause (`vector.last_error`) and press **Retry failed embeddings**.

While a [vector cache](#the-vector-cache) is `active`, the rebuild takes
its vectors too: it does not make every vector with the model. To have
the model make all of them (a cache that turned out wrong, for example),
drop the cache table first and keep it dropped until the rebuild is done.

Turning vector search off keeps the table and the record: turned on
again, it embeds the documents that waited, without starting over.

## The vector cache

Embedding every document takes long on a large site. The vector cache
lets the vectors be made elsewhere, on another machine, from a copy of
the site's LanceDB directory, and brought to the site. It also prepares a
site for a step that embeds every document again (**Index every document
again**, **Go back to the previous table**, **Build the vectors again**).

A cache table maps the sha256 of a chunk's text to the vector of that
text. There is one per model fingerprint (the model, its revision, its
prefix, pooling, file, dimension and token limit) in the LanceDB
directory, shared by the sites of the directory. Before the worker gives
the texts of a round to the model, it looks them up there and embeds only
the texts it does not find. Documents keep their own permissions, dates
and versions: the cache only gives vectors.

Only two explicit steps put rows into the table: **build** and
**import**. The worker never adds its own vectors. A text that changed
after the cache was made is not found and is embedded as before; so is a
document whose body is extracted differently since.

### Making a cache from a copy

The copy needs neither the ZODB nor a running site, only the LanceDB
directory and the model directory:

1. Copy the site's LanceDB directory while the writer is stopped, or from
   a file system snapshot. A directory copied file by file while it is
   written to can lack files.
2. Copy the site's model directory (`FASTEMBED_CACHE_PATH`), so that the
   revision is the same. Install the same versions of this package,
   `fastembed`, `tokenizers`, `lancedb` and `pylance` as the site. The
   fingerprint covers the model only, not how the texts are cut: a cache
   whose texts were cut by another tokenizer is accepted, and then its
   texts may not match the site's at all. Nothing fails; the site embeds
   every text itself (see the hit rate below).
3. Make a small cache first and check it on the site (below), then all of
   it:

   ```shell
   FASTEMBED_CACHE_PATH=/path/to/models \
   COLLECTIVE_LANCEDB_EMBEDDING_THREADS=4 \
   python -m collective.lancedb.vector.cache build /path/to/copy /path/to/cache [--limit 100]
   python -m collective.lancedb.vector.cache export /path/to/cache cache.parquet
   ```

With ONNX Runtime's GPU build, `--provider cuda` embeds on the GPU. Make an
environment of its own for the build, never the one the site runs in:

1. Use a Python that the GPU build has wheels for: `onnxruntime-gpu`
   1.22.0, which was tested here, has wheels for CPython 3.10 to 3.13
   only.
2. Install `collective.lancedb[vector]` (with the site's versions, as
   above).
3. Remove the CPU build that came with it, then install the GPU build:
   `pip uninstall -y onnxruntime` and
   `pip install "onnxruntime-gpu[cuda,cudnn]==1.22.0"`. Both builds install
   the same `onnxruntime` package directory; left side by side, the one
   installed last wins and removing either breaks the other.
4. Check which one is imported and what it offers:
   `python -c "import onnxruntime as o; print(o.__version__, o.get_available_providers())"`
   should name the GPU build's version and `CUDAExecutionProvider`.

The build stops when the model does not get the GPU, since ONNX Runtime
would otherwise fall back to the CPU with only a warning; it prints the
provider it used. A site's own processes always embed on the CPU. In a
synthetic run, the vectors of the GPU and of the CPU differed by a cosine
distance of less than 2e-7, far below what the site's sample check accepts
(1e-4).

`build` reads every documents table of the copy (`--table NAME` reads only
the ones named), cuts the bodies as the worker does and embeds what the
output does not have yet: stopped and started again, it goes on where it
was; run on a newer copy, it embeds only the new texts. It opens the copy
read-only and reads neither `COLLECTIVE_LANCEDB_URI` nor
`COLLECTIVE_LANCEDB_ROLE`. The output must be a new directory or one that
holds cache tables only. An output made with other versions of the
libraries, or on another provider (`cpu`, `cuda`), is refused: build into
a new directory after changing them, also when a small trial on the CPU
is to be followed by the full build on the GPU.
`--model ID` names the model when the site does not use the default; the
fingerprint hash it prints must be the one the site's status page shows.
The package (and so Plone) must be installed, but no site runs.

What `build` prints at the end:

| Line | Meaning |
|---|---|
| `documents`, `texts` | Documents read and the chunk texts cut from them. |
| `embedded` | Texts embedded by this run and written to the output. |
| `already` | Texts whose key the output already had: from an earlier run or an earlier batch of this one. Not a failure. |
| `repeated` | Texts that came twice in one batch (the same text in two documents, or twice in one). Written once. Not a failure. |
| `unreadable_documents` | Documents that could not be cut into chunks. |
| `fingerprint`, `provider` | The fingerprint hash of the model (compare it with the site's `vector.cache.fingerprint`) and `cpu` or `cuda`. |
| `seconds`, `maintenance` | How long the run took, and whether the output table's maintenance finished (`done`). |

`embedded + already + repeated = texts`.

To estimate how long a full build takes, run a small one first (`--limit`
with a few hundred documents) into an output of its own, on the machine and
provider of the full build: `texts / seconds` is the rate, and the texts of
the whole copy divided by it the time. The texts of the whole copy can be
estimated from the documents (`texts / documents` of the small run).

When a build stops, the last line says why. Exit status 2 is a wrong call
or environment (nothing was done); 1 is a build that could not be done or
did not finish:

| Message | Exit | Cause | Next step |
|---|---|---|---|
| `FASTEMBED_CACHE_PATH is not set: ...`, `COLLECTIVE_LANCEDB_EMBEDDING_THREADS is not set`, `not a directory: ...` | 2 | The environment or the copy's path. | Set it and run again. |
| `refused: output_in_source: ...`, `refused: output_is_a_store: ...` | 2 | The output is the copy, inside it, or holds a site's tables. | Use a new directory. |
| `cannot load <model>: the GPU provider is not available (...)` | 1 | `--provider cuda` with ONNX Runtime's CPU build. | Install the GPU build as above, or drop `--provider cuda`. |
| `cannot load <model>: the model did not get the GPU (providers: [...])` | 1 | The GPU build is there, but CUDA could not be used (libraries, driver, no visible GPU). | Check the versions and `get_available_providers()` as above. |
| `cannot load <model>: ...` (other) | 1 | The model's files are not in `FASTEMBED_CACHE_PATH` (the build never downloads), or cannot be read. | Copy the site's model directory and point `FASTEMBED_CACHE_PATH` to it. |
| `refused: the revision of the loaded model is not known` | 1 | The model directory does not say which revision it holds. | Use a model directory fetched by `collective.lancedb.embedding.download` (or the site's). |
| `refused: unreadable: ...` | 1 | The output already holds a table of this name that cannot be read as this model's cache (no fingerprint, or vectors of another width). | Look at the output; build into a new directory. Do not run again on the same output. |
| `refused: fingerprint_mismatch: ...`, `refused: made_differently: ...` | 1 | The output already holds a table of another model, or made by other library versions or another provider. | Build into a new directory. |
| `failed: <error>: ...` | 1 | A table of the copy or of the output could not be read or written. | Check the copy (take it again while the writer is stopped) and the disk. A partial output is kept: running again goes on from it. |
| `failed: no document could be cut into chunks` | 1 | The tokenizer of the model failed on every document. | Check the model directory and the versions. |
| `failed: maintenance interrupted` or `failed: maintenance failed: ...` | 1 | The rows are in, but the output table was not indexed or cleaned up. | Run the same build again: it embeds nothing new and maintains the table. |

Do not run `export` while a build, an import or a drop changes the same
directory.

### Bringing it to the site

Trust a cache file as you trust the code you install: import only a
file from a source you trust (an export of your own site's copy, for
example), carried by a path you trust. There is no web page or REST call
for it: it runs only in a Zope shell or script with the role `writer`.
Then, with the writer stopped:

```shell
COLLECTIVE_LANCEDB_ROLE=writer bin/zconsole debug etc/zope.conf
>>> from collective.lancedb.vector.cache_tools import import_file
>>> import_file(app, "/path/to/cache.parquet")
```

Pass `model_id="..."` when the site does not use the default model.
`import_file` loads the site's model first, to learn its revision: the
shell needs `FASTEMBED_CACHE_PATH` and `COLLECTIVE_LANCEDB_EMBEDDING_THREADS`
as the writer has them, and the memory of a loaded model (as much as the
writer uses for it). `import_file` runs only in a process with the role `writer` (scripts
otherwise use `none`), only on the directory recorded in the ZODB (import
after the add-on is installed and the writer ran once), and takes the
writer lease for the time it runs: `writer_running` means another process
holds the lease. Right after a writer was killed its lease lasts up to 60
seconds; wait and try again. **Not getting `writer_running` does not prove
that the writer is stopped**: a writer that has not served a request yet
holds no lease. Make sure that no writer process runs before the import. On a network file system, follow the rules of
[zeo.md](zeo.md#where-the-writer-runs): this process counts as a writer,
start it after the writer stopped and start the writer after it ended.

A file made by another model, revision or prefix is refused
(`fingerprint_mismatch`); rows that are not a key and a vector are left
out and counted. An import keeps the lease for at most 30 minutes and
then stops: **`stopped: True` is not a failure**. The rows written so far
are kept; a large file may take several runs. It also stops, before it
changes anything more, when it no longer holds the lease. Run it again
with the same file: rows already there are left alone (`present`), the
rest goes in (`inserted`), and the step that indexes them runs at the end.
A stopped import's report says so (`next_step`) and how many rows of the
file it did not read yet (`rows_left`, of `rows_in_file`). `maintenance` says whether that step
finished (`done`), was interrupted, or failed; anything but `done` means:
run the import again. A build reports the same and ends with the exit
status 1 when its maintenance did not finish, or when no document could be
cut into chunks.

After the writer starts, the status page shows `vector.cache.state` as
`null` until the writer has loaded the model with vector search on: it
looks for the table only then, in its first round with the model, and the
state moves to `checking`. `absent` means it looked and found no table of the model's
fingerprint (compare the fingerprint hashes). Before that, what went in
shows elsewhere: the import's report (`table`, `inserted`, `present`) and
the status page's `tables.vector_caches`.

Start the writer and let it embed (turn vector search on, or **Build the
vectors again**). The status page shows `cache.state`:

| State | Meaning |
|---|---|
| `absent` | No cache table for this model's fingerprint. Normal on a site that uses no cache. After an import, compare the fingerprint hash with the one `build` printed. |
| `checking` | 16 hits (at most two per document) are compared with the model's vectors of the same texts, at the end of the worker's round. Until the round in which they pass ends, every hit is embedded by the model and counted in `checked`, so `checked` is usually more than 16. Only chunks whose text the cache holds count; a chunk whose text is not in the cache does not. The unchanged chunks of a document edited since it was embedded take its own vectors (see [An edit that leaves the text as it was](#an-edit-that-leaves-the-text-as-it-was)) and do not count either, so new documents and changed texts fill the sample. A small trial, or a running site where few documents are written again, may stay here until the next whole reindex or rebuild: that is not a failure, and nothing is lost, since every text is embedded by the model. A writer started again begins here afresh. |
| `active` | Hits are used. |
| `refused` | Not used in this process; `reason` says why: `sample_mismatch` (the cached vectors are not this model's: drop the table and import a right one; vectors that came from it while it was `active` in an earlier process stay in the chunks table as long as their text does not change: drop the table, then **Build the vectors again**), `fingerprint_mismatch`, `revision_unknown`, `unreadable`. The documents are embedded as without a cache. |

The share of texts the cache had is about
`(used + checked) / (used + checked + missed)` (all since the process
started); while nothing was counted, there is no share yet. The counts
are this process's only and start again at 0 each time it starts: read
the share before the writer is restarted or replaced. The log keeps
them: a line of `vector cache of <model>` with `used`, `checked`,
`missed` and `rejected` when the cache becomes active or refused, and
when the writer's process stops (for a cache table it found). For
documents that did not change since the copy was taken, it should be
close to 1. A low share can mean that documents changed since the copy,
that the cache covers part of the site only (`--limit`, another copy), or
that the build cut the texts differently from the site: for the last,
compare the versions of the build's environment with the site's (see the
copy's step 2).

A row that is not a vector (empty, a missing or non-numeric element, not
finite) is embedded instead and counted under `rejected`; an import leaves
such rows out. A table or a file whose vectors do not have the width of
its fingerprint is not used.

### Before a step that embeds every document again

These steps embed every document again, also those whose text did not
change (**Index every document again** uses the documents' own vectors for
the chunks whose text did not change, once their rows have the key; see
[An edit that leaves the text as it was](#an-edit-that-leaves-the-text-as-it-was)).
To spare the site that work, make a cache from a copy of the site
as it is now and import it first. The first cache embeds every text on
the other machine; keep its output directory, and the next build there
embeds only the texts that changed. A chunk whose text is not
found in the cache is embedded by the model
and counted in `vector.cache.missed`, which keeps growing while such
texts are written; that is not a fault. Make the cache just before the
step to keep them few.

### Size, and removing a cache

A row takes about `64 + 4 x dimension` bytes: 1,600 bytes with the
default model (about 1,616 bytes per row on disk in a synthetic run, once
old versions were removed). That is about the size of the vectors of the
chunks table again; the vectors of the directory take about twice the
space. Texts of documents that were deleted or changed stay in the table,
so it grows with every newer cache imported. While a cache is imported
and compacted, old and new files lie side by side for a while: leave room
for the table's size once more. The status page's `cache.rows` times the
row size gives an estimate; it says nothing about the files of old
versions. Old versions go after the default retention of the maintenance
(the site's own retention setting does not apply: only the writer reads
the cache table).

To start afresh, or to remove a table that was refused, stop the writer
and drop it, then import again. Drop the table also before importing a
cache that was made again in another environment: an import adds to the
table, and rows made in two ways would be mixed.

```shell
>>> from collective.lancedb.vector.cache_tools import drop
>>> drop(app)                 # the table of the site's model (model_id=...)
>>> drop(app, name="vector_cache__...")   # another fingerprint's table
```

After the model's files changed (a new revision), only **Build the
vectors again** makes the vectors of the chunks table those of the new
revision. The cache table of the old revision is no longer looked up;
drop it. **Delete tables no longer used** does not remove cache tables.

### Handling cache data

Treat the cache table, an exported file and a copy of the directory like
the site's text: vectors can be turned back into text that resembles the
original (embedding inversion), and the keys, hashes of the texts, give
away short or common texts. The cache holds no permissions; the texts of
deleted documents stay in it until it is dropped. The cache table is part
of backups of the directory. A cache whose rows were changed can change
the ranking of results, never what a user may see: permissions come from
the site's own rows. An exported file holds the key and the vector of
every text of the cache table: keep and delete it as the site's content.

The checks of an import and the sample check detect an incompatible file
(another model, rows that are not vectors, vectors that are not this
model's); they do not prove where a file came from or that its rows are
right. The fingerprint, too, is written by whoever made the file, and a
vector outside the sample is not checked: a file whose sampled rows are
right and others wrong passes. When in doubt, drop the cache table and
build the vectors again, keeping it dropped until that is done (see
[Building the vectors again](#building-the-vectors-again)): a vector
taken from a cache stays in the chunks table, and is taken again by
saves that leave its text as it was, until the vectors are built again.

The chunks table holds such keys too (of each chunk's text and the
model): treat a copy of it, even without the documents table, like the
site's text.

## When the documents table changes

- **The end of every whole build** (**Index every document again**,
  **Build the index again from empty**) has the vectors compared with the
  documents again: the build's end deletes the rows of documents the
  catalog no longer has, and the comparison removes their vectors, also
  when the write that deleted them was interrupted. A whole build writes
  every document again, so every document goes through the vector queue
  again (`vector.pending`), also when its text did not change. While the
  [vector cache](#the-vector-cache) is `active`, it answers for the texts
  it holds and the model does not run for them: the wait is the time to
  take the queue through. The model still embeds the texts the cache
  misses, those of the sample while it is `checking`, and all of them
  while it is `refused`. Without a cache, every document is embedded
  again. Meanwhile vector and hybrid searches answer
  from the chunks already there: their permission and date columns are
  those of their last embedding, and every result still goes through the
  catalog's check. A document whose permissions change before it is
  embedded again leaves the vector results until it is. The comparison
  itself reads every document: for 50,000 documents that is about 100
  rounds of the worker (500 documents each). How long a round takes was
  not measured; measure it when vector search is first set up.
- **A rebuild of the documents table** (see
  [operations.md](operations.md#rebuilding-into-a-new-table)) changes
  nothing for the vectors: the rows keep their generations, and no
  document is embedded again.
- **Going back to the previous table** gives the site rows older than the
  vectors. The chunks are then compared with every document again
  (`vector.missed`, then `vector.scanning`):
  - Vector and hybrid searches go on answering meanwhile
    (`vector.state` stays `ready`). Vectors made from a body other than
    the document's present one are not used.
  - The comparison begins when a worker that can embed (extra installed,
    vector search on, thread count set, model loaded) has noticed the
    change.
  - How long: the worker compares 500 documents per round, and embeds
    again only the documents whose rows differ from their chunks (at most
    8 per round, fewer when they are long). The comparison therefore
    takes about the number of documents divided by 500 rounds, plus the
    rounds needed to embed the documents edited since the switch. Seconds
    per round were not measured.
  - Documents edited since the switch are out of the search until their
    rows are written again: by the periodic reconciliation, or at once by
    **Index every document again**.
  - **Run Index every document again only after `vector.scanning` is
    false again.** It writes every document, and each written document
    waits to be embedded; started during the comparison, it makes every
    document be embedded again, and the comparison lasts much longer.
    Until it has run, keyword search answers from the table taken back,
    and the documents edited since the switch are out of the search.
- **A writer host that stopped abruptly** may lose its last writes; the
  same comparison runs then.
- **A writer that was taken over while it was still running** (its lease
  ran out, another host took the work, and the first one goes on for a
  moment) is held back by a check of each write against the document's
  row: on the same documents table, it cannot put older vectors over
  newer ones. This does not cover every overlap:
  - A document can be left with vectors of an older text beside the newer
    ones, or without vectors.
  - If the documents table was replaced meanwhile (a rebuild ended) and
    the earlier writer still works on the table from before, it can
    replace a document's newer vectors by those of the older text, and
    takes that for a proper write.

  Vectors of an older text carry an older body version: no search uses
  them, so such a document is out of vector search, never found by the
  older text. It gets its vectors again with its next edit, or when the
  periodic reconciliation asks for a comparison at the end of its pass.
  After an unusual takeover, make sure the earlier writer has stopped;
  **Build the vectors again** brings every document back at once.

## Memory and threads

Each process that embeds or answers vector searches, including every
process that answers the search page with the hybrid ranking, holds one
copy of the model in memory. A reader starts loading it with its first
request, in the background, when a site's search page is hybrid, and never
downloads it; other readers load it on first use. While it loads, the
search page answers by keywords (`embedding_unavailable` in
`vector.site_search_fallbacks`); a search that comes before the load
starts may load it in its request. After switching the search page to
hybrid, restart the readers and send one request to each, directly, so
that the load starts before people search. A site that uses vector or
hybrid search through `@lancedb-search` only, with the search page on
`keyword`, has no such load: each reader loads the model with its first
vector or hybrid search, and that search waits for it. To have it
loaded before people search, send one small vector or hybrid search to
each reader after it starts, to that process directly rather than
through the load balancer, and check on the status page of
the same process that `vector.engine_state` is `loaded`. Its
size and the time an embedding takes were not measured for this version:
allow memory for the model in each such process and measure it in your
deployment. Choose
`COLLECTIVE_LANCEDB_EMBEDDING_THREADS` per host, next to the Zope
threads. The chunks table is maintained like the documents table, also
after permission changes alone; on the writer's memory and the fragments
of the tables, see [operations.md](operations.md) ("Memory").

## collective.vectorsearch

collective.vectorsearch is another add-on with its own catalog index and
vectors stored on the content. The two do not share catalog indexes,
registry records or page names.

- Using both on one site, and moving from one to the other, were not
  tested: collective.vectorsearch is for Plone 6.0 and 6.1, and this
  add-on's `[vector]` is tested on Plone 6.2 only. Whether both install
  together was not checked either.
- With vectors turned on in both, every text is embedded twice and two
  models are held in memory. This is not recommended.
- In one process, both register their models with `fastembed`. When both
  register a model of the same name, the first registration is used; if
  it differs from this add-on's, this add-on stops vector search and the
  status page says why (`embedding_unavailable`).
