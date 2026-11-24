Saving a document whose text did not change no longer embeds it again:
each chunk keeps the key of its text and model, and a chunk whose key the
document's own rows already have takes that vector instead of going to the
model or the vector cache. An edit of one sentence embeds only the chunks
it touched. The chunks table gets the key column in place on the first
round after the upgrade; rows made before have no key, so each document is
embedded once more as before.
