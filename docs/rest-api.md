# REST API: `@lancedb-search`

A full-text search service with snippets, next to plone.restapi's `@search`
(which keeps working through the replaced index, see
[reasons.md](reasons.md)). It answers the same results as
`portal_catalog(SearchableText=...)` for the same user: authorization,
publication dates and filters are the catalog's.

```
GET /plone/@lancedb-search?q=harbor&b_size=10
Accept: application/json
```

The service is available on any content object; without `path`, it
searches below that object.

Like every plone.restapi service, it needs the permission
`plone.restapi: Use REST API` first. plone.restapi declares it for
managers only; its own profile (`plone.restapi:default`) gives it to
anonymous users. On a site without that profile, `@lancedb-search`,
`@search` and `@querystring-search` answer `401` to everyone but
managers. This add-on neither installs that profile nor changes the
permission; the site's search page (`@@search`) does not need it.

## Arguments

| Argument | Default | Meaning |
|---|---|---|
| `q` | (required) | The query, in the syntax of [search-behaviour.md](search-behaviour.md); at most 1,000 characters. With `mode=vector` it is a sentence and no syntax applies to it (see [vector.md](vector.md#searching)). |
| `mode` | `keyword` | `keyword`, `vector` (by meaning) or `hybrid` (both rankings merged); see [vector.md](vector.md). In `vector` and `hybrid`, `b_start + b_size` is at most 100. |
| `b_start` | 0 | The first result, from 0 to 1,000. |
| `b_size` | 25 | Results per page, from 1 to 100. |
| `snippet` | `1` | `0` or `false` leaves the snippets out. |
| `path` | the object's path | A path below the navigation root, starting with `/`. |
| `path.depth` | (none) | The depth below `path`, as in the catalog. |
| `portal_type`, `review_state`, `Language`, `Subject` | (none) | Catalog filters; may be given more than once. |
| `effective.query`, `effective.range` | (none) | A range of publication dates, as the catalog's `effective` index takes it. See [Dates](#dates). |
| `created.query`, `created.range`, `modified.query`, `modified.range` | (none) | Ranges of the dates a document was made and last changed, as the catalog's `created` and `modified` indexes take them; the same rules as `effective`. See [Dates](#dates). |

### Dates

`effective.query` (and `created.query`, `modified.query`) takes one or two dates in ISO 8601: a date alone
(`2026-11-23`, midnight UTC) or a date and time (`2026-11-23T10:00`,
`2026-11-23T10:00+09:00`). A date and time without a time zone is UTC.
`effective.range` is given once: `min` (from the date on), `max` (up to
the date) or `min:max` (between the smaller and the larger of two dates,
in either order). Without `effective.range` the date must match. The
catalog compares whole minutes: a document published within the same
minute as an end is inside.

Only dates whose years are 1002 to 2498 both as supplied and after
conversion to UTC are accepted. This is a limit
of this service, not of the catalog: the add-on stores dates outside these
years as no date (Plone marks "no date" with such years).

A date that cannot be read or is outside these years, `effective.range`
without `effective.query`,
`effective.range` given twice or without `min` or `max`, and more than two
dates are refused with `400` (`invalid_request`); the same for `created`
and `modified`.

In every mode the range is a condition of the catalog. In `vector` and
`hybrid` it also narrows the chunks LanceDB looks among, so that the
documents of a narrow range are usually found by meaning even when many
documents outside it are nearer. A match of one date is not narrowed that
way; give the date twice with `min:max` instead. Documents can still be
missed, and `truncated` can then be true (see
[vector.md](vector.md#ranges-of-dates) for what it tells, and for how the
search page reads dates).

Coming from plone.restapi's `@search`: the text goes in `q`, not in
`SearchableText`, and only the arguments of the table are accepted. The
other arguments of `@search` (`SearchableText`, `sort_on`,
`metadata_fields` and others) are refused with `400`.

Any other argument is refused with `400`: sorting, the publication dates
a user may see and roles cannot be set by a request. The error names the refused
arguments (not their values).

## Response

```json
{
  "@id": "http://localhost:8080/plone/@lancedb-search?q=harbor&b_size=10",
  "mode": "keyword",
  "b_start": 0,
  "b_size": 10,
  "has_more": false,
  "items_total": 1,
  "truncated": false,
  "items": [
    {
      "@id": "http://localhost:8080/plone/news/harbor-day",
      "@type": "News Item",
      "UID": "4f1a...",
      "title": "Harbor day",
      "description": "",
      "review_state": "published",
      "snippet": {
        "text": "... the harbor opens at nine ...",
        "source": "body",
        "highlights": [[8, 14]],
        "matched": true,
        "omitted_highlights": 0,
        "truncated_highlights": false
      },
      "snippet_unavailable": null
    }
  ]
}
```

- `items_total` counts the results the user may see, after authorization
  and filters. `has_more` is true when results follow this page.
  `truncated` is false in keyword mode: every result is counted. A page
  starting after the 1,000th result cannot be asked for (`b_start` is at
  most 1,000).
- In the modes `vector` and `hybrid`, only the best 100 results are
  ranked: `items_total` is `null`, and `truncated` is true when fewer
  results than asked for could be ranked after authorization. A result
  found by meaning only has an excerpt of the part of its text it was
  found by, without highlights.
- `matched` is false when no word of the query was found in the text, and
  the snippet is the start of the first field that has text. Only the
  first 200,000 characters of `body` are searched for the snippet: a
  document whose match lies further on, with no word of the query in its
  title or description either, is found, but its snippet has
  `matched: false` and shows the start. The excerpt of a result found by
  meaning only is made another way (see above).
  `omitted_highlights` counts the matches of the field that fall outside
  the snippet. `truncated_highlights` is true when the snippet holds more
  matches than are marked (at most 10 are).
- `snippet.text` is plain text, not HTML: escape it before showing it.
  `highlights` are `[start, end)` ranges on it, in Unicode code points.
  `source` names the field the snippet comes from (`title`, `description`
  or `body`). `body` is not the body field of the content but the whole
  text that was indexed (`SearchableText`). The fields are searched in the
  order `body`, `title`, `description`: with Plone's standard
  `SearchableText`, which holds the title and the description too, a word
  found only in the title still gives `source: "body"`. A content type
  with its own `SearchableText` may differ. The 200,000-character limit
  applies to this whole text.
- `snippet` is `null` when it was not asked for (`snippet_unavailable` is
  `not_requested`), or when the stored text cannot be read or used
  (`display_unavailable`). A document whose latest text is not written yet
  is not in the results at all (see
  [search-behaviour.md](search-behaviour.md)).
- A document is listed when the user may access it (Access contents
  information), as in Plone's catalog. Its snippet comes from its text only
  when the user may also view it; otherwise `snippet` is `null` and
  `snippet_unavailable` is `not_viewable`. The title and the description
  are shown either way. Plone's `@search` answers with catalog metadata by
  default; `@lancedb-search` adds a snippet of the text only for documents
  the user may view.
- A document the user may access but not view is still found by the words
  of its text, as in Plone's catalog. To hide the text from search, remove
  Access contents information as well.
- Responses carry `Cache-Control: no-store`: results depend on the user.

## Errors

```json
{"error": {"type": "ServiceUnavailable", "message": "Full-text search is not available.", "reason": "not_built"}}
```

| Status | When | `reason` |
|---|---|---|
| `400` | An argument is missing, unknown or out of range. For unknown arguments, `message` names them (at most 10, each cut at 50 characters with `...`, then how many more there were), never their values; for `SearchableText` it adds `use q for the text`. Otherwise `message` adds why, naming the argument and its limits but never the value given (for example `The search request has an argument that is not accepted: b_size must be an integer from 1 to 100.`); a filter's name is cut at 50 characters the same way | `invalid_request` |
| `400` | The query cannot be used (not with `mode=vector`, which reads no syntax) | `parse_error`, `unsupported_syntax` |
| `501` | The mode is not offered | `vector_not_installed`, `vector_disabled` |
| `503` | The search could not run | the reasons of the kind *availability* in [reasons.md](reasons.md) |

The error body never holds the query, uids or counts.
