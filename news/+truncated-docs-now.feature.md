`vector.truncated_docs` now counts the documents whose chunks are cut at
256 chunks at present, instead of every cut since the record was made: a
document leaves the count when it is embedded again without a cut, is
deleted or loses its chunks, and **Build the vectors again** starts it from
zero. On a site built before this version it is `null` until the next
**Build the vectors again**. `collective.lancedb.vector.tools.truncated_documents`
lists those documents (uid, path and title, never the text) from a shell.
