#!/usr/bin/env python3
"""Check the repository for content that must not be published.

The script looks for:

* words from a word list that is kept outside the repository (``--words``),
* built-in patterns that are never wanted in this repository: absolute paths
  of a personal or mounted directory, and non-ASCII text (the repository is
  written in English).

It checks file contents, file paths and, with ``--history``, the whole git
history: diffs, commit messages, author and committer identities, and branch
and tag names.

Matches that are expected can be listed in an allow list (``--allow``), each
with a reason. There are no built-in exceptions.

Word list format (one entry per line, ``#`` starts a comment line)::

    plain text          substring, case-insensitive
    @w text             whole word only
    @c text             case-sensitive
    @r regex            regular expression
    @wc text            flags can be combined

Allow list format (tab-separated, one entry per line)::

    <path glob>\t<rule>\t<reason>

``<rule>`` is a word list entry exactly as written (without the flags) or a
built-in rule name (``abs-path``, ``non-ascii``). The path glob is matched
against repository paths. In the history, diff lines use the pseudo path
``<history>/<path>`` and everything else uses ``<history>``.

The output contains the matched text, so keep it out of public places (CI
logs, pull requests, commit messages).

Only the standard library is used, so the script runs before the project
environment exists.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

HISTORY_PATH = "<history>"

# Built from fragments so that this file does not match its own patterns.
_SEP = "/"
_ABS_PATH_RE = re.compile(
    "(?:"
    + _SEP
    + "home"
    + _SEP
    + r"[^/\s]+"
    + _SEP
    + "|"
    + _SEP
    + "Users"
    + _SEP
    + r"[^/\s]+"
    + _SEP
    + "|"
    + _SEP
    + "mnt"
    + _SEP
    + ")"
)
_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern[str]


@dataclass(frozen=True)
class Allow:
    path_glob: str
    rule: str
    reason: str


@dataclass(frozen=True)
class Hit:
    location: str
    line: int
    rule: str
    text: str

    def format(self) -> str:
        return f"{self.location}:{self.line}: [{self.rule}] {self.text}"


class ConfigError(Exception):
    pass


def builtin_rules() -> list[Rule]:
    return [Rule("abs-path", _ABS_PATH_RE), Rule("non-ascii", _NON_ASCII_RE)]


def parse_words(text: str) -> list[Rule]:
    rules: list[Rule] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        flags = ""
        if line.startswith("@"):
            head, _, rest = line.partition(" ")
            flags = head[1:]
            line = rest.strip()
            unknown = set(flags) - set("wcr")
            if unknown or not line:
                raise ConfigError(f"word list line {number}: bad entry")
        body = line if "r" in flags else re.escape(line)
        if "w" in flags:
            body = rf"(?<!\w)(?:{body})(?!\w)"
        options = 0 if "c" in flags else re.IGNORECASE
        try:
            pattern = re.compile(body, options)
        except re.error as exc:
            raise ConfigError(f"word list line {number}: {exc}") from None
        rules.append(Rule(line, pattern))
    return rules


def parse_allow(text: str) -> list[Allow]:
    entries: list[Allow] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) != 3 or not all(p.strip() for p in parts):
            raise ConfigError(
                f"allow list line {number}: expected <path glob>, <rule> and "
                "<reason> separated by tabs"
            )
        entries.append(Allow(*(p.strip() for p in parts)))
    return entries


def is_allowed(hit: Hit, allows: list[Allow]) -> bool:
    return any(
        a.rule == hit.rule and fnmatch.fnmatchcase(hit.location, a.path_glob)
        for a in allows
    )


def scan_text(location: str, text: str, rules: list[Rule]) -> list[Hit]:
    hits: list[Hit] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for rule in rules:
            if rule.pattern.search(line):
                hits.append(Hit(location, number, rule.name, line.strip()[:200]))
    return hits


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return result.stdout.decode("utf-8", errors="replace")


def tracked_files(root: Path) -> list[str]:
    out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted({p for p in out.split("\0") if p})


def read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except (FileNotFoundError, IsADirectoryError):
        return None
    if b"\0" in data:
        return None  # binary file
    return data.decode("utf-8", errors="replace")


def scan_worktree(root: Path, rules: list[Rule]) -> list[Hit]:
    hits: list[Hit] = []
    for rel in tracked_files(root):
        hits.extend(
            Hit(rel, 0, h.rule, f"(path) {h.text}") for h in scan_text(rel, rel, rules)
        )
        text = read_text(root / rel)
        if text is not None:
            hits.extend(scan_text(rel, text, rules))
    return hits


def scan_history(root: Path, rules: list[Rule]) -> list[Hit]:
    """Check the whole history.

    Lines of a diff are reported as ``<history>/<path of the changed file>``
    so that the allow list can name the file; everything else (messages,
    identities, ref names) is reported as ``<history>``.
    """
    log = git(
        root,
        "log",
        "--all",
        "-p",
        "--no-color",
        "--format=commit %H%nauthor %an <%ae>%ncommitter %cn <%ce>%n%n%B",
    )
    hits: list[Hit] = []
    location = HISTORY_PATH
    for number, line in enumerate(log.splitlines(), start=1):
        if line.startswith("commit "):
            location = HISTORY_PATH
        elif line.startswith("diff --git "):
            path = line.rsplit(" b/", 1)[-1]
            location = f"{HISTORY_PATH}/{path}"
        for hit in scan_text(location, line, rules):
            hits.append(Hit(hit.location, number, hit.rule, hit.text))
    refs = git(root, "for-each-ref", "--format=%(refname)")
    return hits + scan_text(HISTORY_PATH, refs, rules)


def run(
    root: Path,
    words_text: str | None,
    allow_text: str | None,
    history: bool,
) -> list[Hit]:
    rules = builtin_rules()
    if words_text is not None:
        rules += parse_words(words_text)
    allows = parse_allow(allow_text) if allow_text is not None else []
    hits = scan_worktree(root, rules)
    if history:
        hits += scan_history(root, rules)
    return [h for h in hits if not is_allowed(h, allows)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--words", type=Path, help="word list (kept outside)")
    parser.add_argument("--allow", type=Path, help="allow list (kept outside)")
    parser.add_argument(
        "--history", action="store_true", help="also check the git history"
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)

    try:
        words = args.words.read_text(encoding="utf-8") if args.words else None
        allow = args.allow.read_text(encoding="utf-8") if args.allow else None
        hits = run(args.root, words, allow, args.history)
    except (OSError, ConfigError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    for hit in hits:
        print(hit.format())
    print(f"{len(hits)} match(es)", file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
