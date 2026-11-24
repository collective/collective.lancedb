`@lancedb-search` says in the `400` message why a request was refused
(for example `b_size must be an integer from 1 to 100`), not only that an
argument is not accepted. The message names the argument and its limits,
never the value given; `reason` stays `invalid_request`.
