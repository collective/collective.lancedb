# Timing gate of the index path

Whether searches through the full-text index answer in time on a site of
50,000 documents, checked before the search features were built on it. The
budget, the data, the queries and the pass lines were fixed before the run;
the probe is `probes/g_timing_gate.py`, the queries are in
`probes/data/timing_queries.json`. The raw result (package versions only,
no paths) is in `raw/g-timing-gate-lancedb-0.41.0+pylance-14.0.2.json`.

## What was measured

- Path 1: `portal_catalog(SearchableText=q)` at the site root.
  Pass: every query of the 30 in 1.0 second or less.
- Path 2: `@lancedb-search` with `b_size=25` and snippets, at the site root
  and on a folder three levels down (the default path).
  Pass: every one of the 60 requests in 1.5 seconds or less.
- Every query runs once to warm up, then five times; the measure is the
  maximum of the five. Anonymous user, one request at a time.
- Queries over 0.3 seconds are reported as a stated limit.

## Environment and data

- CI image (`buildpack-deps:trixie`, pinned by digest), x86_64, Python
  3.13.5, lancedb 0.41.0, pylance 14.0.2, pyarrow 26.0.1, Plone 6.2 (the
  locked series). The probe ran on one core (`taskset -c 0`), with the
  role `writer`, on a local disk. Other, unrelated containers were running
  on the host; tests of this package also ran on the other cores during
  part of the run.
- 50,000 synthetic documents (fixed seed 20261118): title, description and
  body, half English and half Japanese synthetic text, bodies of a median
  of 2,000 characters (log-normal, cut to 200 to 20,000). 30% are private.
  They are spread evenly over 1,000 folders three levels deep (10 x 10 x
  10). The table holds 51,111 rows: the documents, the 1,110 folders and
  the other content of the site.
- Planted words: a rare word per language (about 20 documents each), a
  word in 10% and one in 50% of the documents per language, a word in about
  1% of the titles only, two words that are in no document, and a
  two-word phrase in 20% of the documents of the 10% word.
- The worker built the table, then maintained it once, before the
  queries.
- The probe was tried on a few documents outside the container before the
  recorded run, to check that it runs to the end; those trials are not
  part of the results.

## Result (2026-11-18, code at 53fbc4b)

Outcome: complete, within the budget. **Both paths pass.**

| Stage | Seconds |
|---|---|
| Creating the content in Plone | 6,070 |
| Building the table (worker) | 364 |
| Maintaining the table once | 0.45 |
| Whole run | 6,499 |

Table size on disk: 1,680,430,586 bytes.

Slowest query: 0.143 s on path 1 (query 28), 1.122 s on path 2 (query 18
at the root; its median was 0.117 s).

Times in seconds; "Hits" are the documents the anonymous user may see.
Japanese queries are named by their number; their text is in the query
file.

| # | Query | Hits | Path 1 max (median) | Path 2 root max (median) | Path 2 folder max (median) | Hits in folder |
|---|---|---|---|---|---|---|
| 1 | `quokka` | 17 | 0.017 (0.014) | 0.116 (0.081) | 0.041 (0.037) | 0 |
| 2 | (Japanese, see the query file) | 17 | 0.020 (0.020) | 0.127 (0.119) | 0.064 (0.041) | 0 |
| 3 | `harbor` | 3,552 | 0.043 (0.042) | 0.103 (0.098) | 0.075 (0.073) | 2 |
| 4 | (Japanese, see the query file) | 3,396 | 0.032 (0.031) | 0.103 (0.100) | 0.083 (0.080) | 6 |
| 5 | `river` | 18,003 | 0.079 (0.079) | 0.179 (0.156) | 0.139 (0.137) | 19 |
| 6 | (Japanese, see the query file) | 18,015 | 0.080 (0.079) | 0.158 (0.156) | 0.141 (0.135) | 12 |
| 7 | `quokka harbor` | 0 | 0.032 (0.032) | 0.069 (0.069) | 0.057 (0.055) | 0 |
| 8 | `harbor river` | 2,162 | 0.063 (0.058) | 0.130 (0.125) | 0.104 (0.099) | 1 |
| 9 | (Japanese, see the query file) | 2,051 | 0.059 (0.058) | 0.128 (0.125) | 0.104 (0.102) | 2 |
| 10 | (Japanese, see the query file) | 34 | 0.026 (0.026) | 0.089 (0.086) | 0.053 (0.049) | 0 |
| 11 | (Japanese, see the query file) | 6,596 | 0.068 (0.055) | 0.134 (0.130) | 0.114 (0.113) | 8 |
| 12 | `"harbor river"` | 2,028 | 0.024 (0.024) | 0.099 (0.094) | 0.073 (0.067) | 1 |
| 13 | (Japanese, see the query file) | 683 | 0.022 (0.020) | 0.090 (0.084) | 0.060 (0.056) | 1 |
| 14 | `river -harbor` | 15,841 | 0.094 (0.089) | 0.170 (0.163) | 0.154 (0.149) | 18 |
| 15 | `river AND NOT quokka` | 17,995 | 0.093 (0.091) | 0.181 (0.163) | 0.154 (0.152) | 19 |
| 16 | (Japanese, see the query file) | 15,964 | 0.097 (0.092) | 0.164 (0.163) | 0.148 (0.144) | 10 |
| 17 | `almanac` | 343 | 0.025 (0.024) | 0.093 (0.088) | 0.052 (0.051) | 0 |
| 18 | `almanac river` | 172 | 0.058 (0.054) | 1.122 (0.117) | 0.082 (0.078) | 0 |
| 19 | `xylophonic` | 0 | 0.015 (0.014) | 0.025 (0.020) | 0.037 (0.036) | 0 |
| 20 | (Japanese, see the query file) | 0 | 0.014 (0.014) | 0.020 (0.019) | 0.037 (0.036) | 0 |
| 21 | `quokka*` | 17 | 0.015 (0.014) | 0.071 (0.070) | 0.039 (0.038) | 0 |
| 22 | `harbor* AND river*` | 2,162 | 0.060 (0.058) | 0.140 (0.134) | 0.112 (0.101) | 1 |
| 23 | `"almanac"*` | 343 | 0.026 (0.024) | 0.089 (0.083) | 0.051 (0.049) | 0 |
| 24 | `riv` | 0 | 0.014 (0.013) | 0.020 (0.019) | 0.036 (0.034) | 0 |
| 25 | (Japanese, see the query file) | 0 | 0.008 (0.008) | 0.015 (0.013) | 0.032 (0.017) | 0 |
| 26 | `harbor river quokka` | 0 | 0.063 (0.061) | 0.101 (0.097) | 0.086 (0.071) | 0 |
| 27 | (Japanese, see the query file) | 3,688 | 0.079 (0.078) | 0.156 (0.152) | 0.130 (0.117) | 4 |
| 28 | (Japanese, see the query file) | 26,714 | 0.143 (0.140) | 0.220 (0.217) | 0.222 (0.205) | 24 |
| 29 | `almanac OR quokka` | 360 | 0.036 (0.036) | 0.104 (0.098) | 0.068 (0.055) | 0 |
| 30 | (Japanese, see the query file) | 2 | 0.032 (0.031) | 0.081 (0.072) | 0.056 (0.044) | 0 |

## Stated limit

- One request was over 0.3 seconds: query 18 (`almanac river`) on path 2
  at the site root took 1.122 s in one of its five runs; the other runs
  were near its median of 0.117 s. The run does not say why (the other
  tests on the host are one possible cause; the probe does not record
  them). Every other request of path 2 took 0.222 s or less, and every
  query of path 1 0.143 s or less.

## Not measured

- More than one request at a time, other numbers of documents, other
  hardware, Plone 6.0 and 6.1, a network file system.
- Logged-in users with many groups (the ACL filter grows with them).
- Searches while the worker writes.
