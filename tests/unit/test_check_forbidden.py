"""Tests for scripts/check_forbidden.py.

Only the standard library is used, so these tests run with
``python -m unittest discover -s tests/unit`` before the project environment
exists. Test data that would match the built-in checks (absolute paths,
non-ASCII text) is assembled at run time, so this file itself stays clean.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_forbidden.py"

_spec = importlib.util.spec_from_file_location("check_forbidden", SCRIPT)
assert _spec is not None and _spec.loader is not None
cf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cf  # dataclasses look the module up by name
_spec.loader.exec_module(cf)

SAMPLE = "FORBIDDEN" + "_SAMPLE"
SHORT = "q" + "z"  # a short word, as found inside hashes
ABS_PATH = "/" + "home" + "/" + "someone" + "/" + "work"
NON_ASCII = "caf" + chr(0xE9)


def git(root: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        env={**os.environ, **(env or {})},
    )


class RepoTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        git(self.root, "init", "-q", "-b", "main")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, author: str = "Maintainer <maintainer@example.org>") -> None:
        name, _, mail = author.partition(" <")
        env = {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": mail.rstrip(">"),
            "GIT_COMMITTER_NAME": "Maintainer",
            "GIT_COMMITTER_EMAIL": "maintainer@example.org",
        }
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "test", env=env)

    def hits(
        self, words: str | None = None, allow: str | None = None, history: bool = False
    ) -> list:
        return cf.run(self.root, words, allow, history)


class WordListTests(RepoTestCase):
    def test_word_in_content_is_found(self) -> None:
        self.write("a.txt", f"before {SAMPLE} after\n")
        hits = self.hits(words=SAMPLE)
        self.assertEqual(
            [(h.location, h.line, h.rule) for h in hits], [("a.txt", 1, SAMPLE)]
        )

    def test_default_is_case_insensitive(self) -> None:
        self.write("a.txt", SAMPLE.lower() + "\n")
        self.assertEqual(len(self.hits(words=SAMPLE)), 1)

    def test_case_flag(self) -> None:
        self.write("a.txt", SAMPLE.lower() + "\n")
        self.assertEqual(self.hits(words=f"@c {SAMPLE}"), [])

    def test_short_word_inside_a_hash_needs_word_flag(self) -> None:
        self.write("lock.txt", f"sha256 = 0a{SHORT}9f\n")
        self.assertEqual(len(self.hits(words=SHORT)), 1)
        self.assertEqual(self.hits(words=f"@w {SHORT}"), [])

    def test_word_flag_still_finds_the_word(self) -> None:
        self.write("a.txt", f"see {SHORT}.\n")
        self.assertEqual(len(self.hits(words=f"@w {SHORT}")), 1)

    def test_regex_flag(self) -> None:
        self.write("a.txt", "ticket-123\n")
        self.assertEqual(len(self.hits(words=r"@r ticket-\d+")), 1)

    def test_bad_flag_is_an_error(self) -> None:
        with self.assertRaises(cf.ConfigError):
            cf.parse_words(f"@x {SAMPLE}")


class PathAndHistoryTests(RepoTestCase):
    def test_file_path_is_checked(self) -> None:
        self.write(f"docs/{SAMPLE}.txt", "clean\n")
        hits = self.hits(words=SAMPLE)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].line, 0)

    def test_untracked_but_not_ignored_files_are_checked(self) -> None:
        self.write(".gitignore", "ignored.txt\n")
        self.write("ignored.txt", SAMPLE + "\n")
        self.write("new.txt", SAMPLE + "\n")
        self.assertEqual([h.location for h in self.hits(words=SAMPLE)], ["new.txt"])

    def test_removed_content_is_found_in_history(self) -> None:
        self.write("a.txt", SAMPLE + "\n")
        self.commit()
        (self.root / "a.txt").write_text("clean\n", encoding="utf-8")
        self.commit()
        self.assertEqual(self.hits(words=SAMPLE), [])
        hits = self.hits(words=SAMPLE, history=True)
        self.assertTrue(hits)
        self.assertEqual({h.location for h in hits}, {f"{cf.HISTORY_PATH}/a.txt"})

    def test_history_diff_matches_can_be_allowed_by_file(self) -> None:
        self.write("lock.txt", SAMPLE + "\n")
        self.commit()
        allow = f"lock.txt\t{SAMPLE}\tgenerated\n"
        self.assertEqual(len(self.hits(words=SAMPLE, allow=allow, history=True)), 1)
        allow += f"{cf.HISTORY_PATH}/lock.txt\t{SAMPLE}\tgenerated\n"
        self.assertEqual(self.hits(words=SAMPLE, allow=allow, history=True), [])

    def test_commit_message_is_reported_without_a_file(self) -> None:
        self.write("a.txt", "clean\n")
        git(self.root, "add", "-A")
        git(
            self.root,
            "-c",
            "user.name=M",
            "-c",
            "user.email=m@example.org",
            "commit",
            "-q",
            "-m",
            f"mention {SAMPLE}",
        )
        hits = self.hits(words=SAMPLE, history=True)
        self.assertEqual([h.location for h in hits], [cf.HISTORY_PATH])

    def test_author_mail_is_checked(self) -> None:
        self.write("a.txt", "clean\n")
        self.commit(author=f"Someone <{SAMPLE.lower()}@example.org>")
        self.assertEqual(len(self.hits(words=SAMPLE, history=True)), 1)

    def test_branch_name_is_checked(self) -> None:
        self.write("a.txt", "clean\n")
        self.commit()
        git(self.root, "branch", f"topic-{SAMPLE.lower()}")
        self.assertEqual(len(self.hits(words=SAMPLE, history=True)), 1)


class BuiltinTests(RepoTestCase):
    def test_absolute_path_is_found_without_a_word_list(self) -> None:
        self.write("a.txt", f"cd {ABS_PATH}\n")
        self.assertEqual([h.rule for h in self.hits()], ["abs-path"])

    def test_non_ascii_is_found(self) -> None:
        self.write("a.txt", NON_ASCII + "\n")
        self.assertEqual([h.rule for h in self.hits()], ["non-ascii"])

    def test_binary_files_are_skipped(self) -> None:
        (self.root / "b.bin").write_bytes(b"\0" + NON_ASCII.encode())
        self.assertEqual(self.hits(), [])

    def test_this_repository_layout_is_clean_by_construction(self) -> None:
        # The script and these tests must not trip the built-in checks.
        for path in (SCRIPT, Path(__file__)):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                cf.scan_text(path.name, text, cf.builtin_rules()), [], path.name
            )


class AllowListTests(RepoTestCase):
    def test_allow_entry_suppresses_the_match(self) -> None:
        self.write("data/sample.txt", NON_ASCII + "\n")
        allow = "data/*\tnon-ascii\ttest data in another language\n"
        self.assertEqual(self.hits(allow=allow), [])

    def test_allow_entry_is_specific_to_path_and_rule(self) -> None:
        self.write("other.txt", NON_ASCII + "\n")
        allow = "data/*\tnon-ascii\ttest data in another language\n"
        self.assertEqual(len(self.hits(allow=allow)), 1)

    def test_allow_entry_needs_a_reason(self) -> None:
        with self.assertRaises(cf.ConfigError):
            cf.parse_allow("data/*\tnon-ascii\n")


class MainTests(RepoTestCase):
    def test_exit_codes(self) -> None:
        words = self.root / "words.txt"
        words.write_text(SAMPLE + "\n", encoding="utf-8")
        self.write(".gitignore", "words.txt\n")
        self.write("a.txt", "clean\n")
        argv = ["--root", str(self.root), "--words", str(words)]
        self.assertEqual(cf.main(argv), 0)
        self.write("b.txt", SAMPLE + "\n")
        self.assertEqual(cf.main(argv), 1)
        self.assertEqual(cf.main([*argv, "--allow", str(self.root / "no")]), 2)


CHECKLIST = SCRIPT.parents[1] / ".github" / "release-checklist.md"


def unpacked_commands() -> list[str]:
    """The commands the release checklist gives for an unpacked sdist or
    wheel: the first fenced block of its content checks."""
    text = CHECKLIST.read_text(encoding="utf-8")
    section = text.split("## 1.", 1)[1].split("\n## ", 1)[0]
    block = section.split("```", 2)[1]
    return [line.strip() for line in block.splitlines()[1:] if line.strip()]


class ReleaseChecklistTests(unittest.TestCase):
    def test_the_commands_for_unpacked_files_find_a_match(self) -> None:
        """Followed as written, the checklist's commands check every file of
        an unpacked archive, even with a global ignore file of the user."""
        commands = unpacked_commands()
        self.assertTrue(any("check_forbidden.py" in c for c in commands))
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            unpacked = base / "unpacked"
            (unpacked / "pkg").mkdir(parents=True)
            (unpacked / "pkg" / "notes.txt").write_text(f"x {SAMPLE}\n")
            (base / "words.txt").write_text(f"{SAMPLE}\n")
            (base / "allow.txt").write_text("")
            (base / "ignore").write_text("*.txt\n")
            (base / "gitconfig").write_text(
                f"[core]\n\texcludesFile = {base / 'ignore'}\n"
                "[user]\n\tname = t\n\temail = t@example.org\n"
            )
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(base / "gitconfig"))
            values = {
                "<directory>": str(unpacked),
                "<list>": str(base / "words.txt"),
                "<allow list>": str(base / "allow.txt"),
            }
            results = []
            for command in commands:
                for name, value in values.items():
                    command = command.replace(name, value)
                results.append(
                    subprocess.run(
                        command,
                        shell=True,
                        cwd=SCRIPT.parents[1],
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                )
        *setup, check = results
        for result in setup:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(check.returncode, 1, check.stderr)
        self.assertIn("pkg/notes.txt", check.stdout)


if __name__ == "__main__":
    unittest.main()
