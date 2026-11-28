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

A query without any word (empty, or only spaces or quotes) returns no
results and reports nothing. A query that is not accepted returns no
results, with its reason (see [reasons.md](reasons.md)). Plone's own index would raise a parse error, and
Plone would then drop the condition and list every document; this index
never does.

## Delays

- **After saving**: the text is written to LanceDB by the indexing worker
  after the transaction that saved it, not in it. A saved document is found
  once the worker has written it, and in other processes once they have
  picked up the new version (see [zeo.md](zeo.md)).
- **After changing permissions**: who may see a document is checked twice,
  in LanceDB with the roles stored with the text, and again in the catalog,
  which is up to date at once. A document that someone may no longer see is
  hidden immediately; a document that someone may now see is found once
  the worker has written its new roles.

## When search is not available

When the index cannot answer (not built yet, LanceDB unavailable, a query
it does not accept), every entry point answers **nothing, with a reason**:
it never lists every document instead. How each entry point shows the
reason is in [reasons.md](reasons.md).
