# Search behaviour

The index answers the same `SearchableText` queries as Plone's
`ZCTextIndex`, with these differences.

## What matches

- **Body**: a word matches when the text holds it as a token. Tokens come
  from Unicode word boundaries (ICU), so English and Japanese text are both
  split into words.
- **Title and description**: a word matches as a token, and also as a part
  of a longer word (`port` finds a title with `report`).
- A query of a single character matches tokens only.
- Text and queries are normalized the same way before they are compared:
  Unicode compatibility forms (full-width and half-width letters), case and
  white space do not matter.
- Sorting stays in the catalog: `sort_on` works as before.
- A range of publication, creation or modification dates (`effective`,
  `created`, `modified`) also narrows what vector and hybrid search look
  among, so a narrow range usually keeps the documents found by meaning
  only; a match of one date is not narrowed
  ([vector.md](vector.md#ranges-of-dates)).

## The query syntax

| Form | Accepted | Notes |
|---|---|---|
| `word other` | yes | both words (AND) |
| `word AND other`, `word OR other` | yes | lower case `and`, `or` and `not` are operators too: `cats and dogs` asks for both words |
| `"two words"` | yes | the words next to each other |
| `word NOT other`, `word -other` | yes | a negation needs a positive word beside it, in an AND |
| `word*` | yes | the `*` is ignored: **no prefix search** |
| `wor?`, `wo*rd`, `*` alone | no | `unsupported_syntax`: no wildcards inside or instead of a word |
| `NOT word` (alone) | no | `parse_error` |
| `word OR NOT other`, `(word OR -other)` | no | `unsupported_syntax`: a negation inside an OR cannot be answered without reading every document |
| an unclosed `"` or `(` | no | `parse_error` |

The add-on sets no limit on the length of a query through the catalog
(the search page among them); `@lancedb-search` takes at most 1,000
characters ([rest-api.md](rest-api.md)).

A query without any word (empty, or only spaces or quotes) returns no
results and reports nothing. A query that is not accepted returns no
results, with its reason (see [reasons.md](reasons.md)). Plone's own index would raise a parse error, and
Plone would then drop the condition and list every document; this index
never does.

## Delays

- **After saving**: the text is written to LanceDB by the indexing worker
  after the transaction that saved it, not in it. A saved document is found
  once the worker has written it, and in other processes once they have
  picked up the new version (see [zeo.md](zeo.md)). A worker with nothing
  to do waits longer between looks, doubling the wait from 1 second up to
  10 seconds, so its wait before it looks again is at most 10 seconds;
  how long the writing takes then depends on the work and the load. With vector
  search on, the worker has one thread: while it embeds a long document,
  the keyword writes of other saves wait (see
  [vector.md](vector.md#turning-it-on)).
- **After editing the text**: the document is out of the search from the
  save until the worker has written its new text. Each save of a text gives
  the document a new body version in the same transaction, and a search
  uses a stored row only when it carries the document's current body
  version: the older text is never found or shown, in any search mode,
  whatever happened to the row. With the worker running, the gap is the
  worker's poll interval plus a fraction of a second; moving or renaming a
  folder of 500 documents took about 4 seconds for keyword search and
  about 13 seconds for vector search in our measurements (synthetic data,
  one machine; the worker's poll interval not included; see
  [compat/edit-to-search.md](compat/edit-to-search.md)). A document whose text keeps failing stays out of the
  search until **Retry failed jobs** writes it (see
  [operations.md](operations.md)).
- **After moving or renaming**: the document is written again, with a
  new body version. Until the worker has written it, it may be found
  neither at its old path nor at its new one; it is never found at both.
- **After changing permissions or the workflow state**: these do not change
  the body version, so the document stays in the search. Who may see a
  document is checked twice, in LanceDB with the roles stored with the
  text, and again in the catalog, which is up to date at once. A document
  that someone may no longer see is hidden immediately; a document that
  someone may now see is found once the worker has written its new roles.
  So making a document private hides it at once, and publishing it waits
  for the worker.

## How a document comes back

A search never uses a stored row of another text than the document's
current one: such a document is out of the search, never found by its
older text. It comes back once its text is written again. What writes it
again:

| What happened | What writes the text again | You |
|---|---|---|
| The document was edited | The worker's next round | Wait |
| Its text could not be read (a failed job) | **Retry failed jobs** (the periodic reconciliation leaves failed jobs alone) | Press it once the cause is fixed |
| An undo or a restored backup, a table taken back, a write lost when the writer stopped | The [periodic reconciliation](operations.md#periodic-reconciliation), a range of the catalog at a time | Wait, or **Index every document again** for all at once |
| The writer found the table behind what it had published | A build of the whole index, which the writer starts | Wait |
| Its vectors are of an older text | The comparison of the vectors, asked at the end of each reconciliation pass and after a table is taken back ([vector.md](vector.md#when-the-documents-table-changes)) | Wait, or **Build the vectors again** |
| Only its permissions changed while an older table was in use | Nothing by itself: its row keeps the older roles (nobody is shown what they may not see, but someone given access does not find it) | **Index every document again** |

A permission change on the current table needs nothing of this: access
taken away hides a document at once, since the catalog checks every
result again, and access given finds it once the worker has written its
new roles (see [Delays](#delays)).

## What the body version does not cover

The body version is set when Plone reindexes a document's text. It cannot
know of a text changed in other ways:

- a text changed without reindexing the document;
- an indexer that copies the text of other objects (their changes do not
  reindex this document);
- an indexer that changes the text with the workflow state;
- edits made by a process that has not loaded this add-on;
- an object whose site cannot be found when it is reindexed.

The version is a random 63-bit number: two versions of a document being
equal by chance is very unlikely, but not impossible.

## When search is not available

When the index cannot answer (not built yet, LanceDB unavailable, a query
it does not accept), every entry point answers **nothing, with a reason**:
it never lists every document instead. How each entry point shows the
reason is in [reasons.md](reasons.md).
