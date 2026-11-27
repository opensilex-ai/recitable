"""Exact synthetic fixtures for every tool-output redaction shape."""

from __future__ import annotations

import unittest

from memsync.evolve.redact import redact


class RedactTest(unittest.TestCase):
    def test_shape_fixtures(self) -> None:
        fixtures = (
            ("secret", "bad sk-abcdefghijklmnop1234 here", "bad [redacted:secret] here"),
            ("bearer", "use Bearer fake.token123 now", "use [redacted:bearer] now"),
            ("authorization", "Authorization: Basic fake123\nnext", "[redacted:authorization]\nnext"),
            ("url-userinfo", "https://fake:fakepass@example.invalid/x", "https://[redacted:url-userinfo]example.invalid/x"),
            ("credential-pair", "bad password=fakepass now", "bad [redacted:credential-pair] now"),
            ("env-secret", "export SERVICE_TOKEN=fake-value\nnext", "[redacted:env-secret]\nnext"),
            ("long-token", "bad " + "Ab12" * 8 + " here", "bad [redacted:long-token] here"),
        )
        for shape, source, expected in fixtures:
            with self.subTest(shape=shape):
                self.assertEqual(redact(source), (expected, (shape,)))

    def test_clean_text_and_long_english_word(self) -> None:
        for text in ("all tests passed", "abcdefghijklmnopqrstuvwxyzabcdefghijklmn"):
            self.assertEqual(redact(text), (text, ()))

    def test_credential_spellings_and_separators(self) -> None:
        for name in ("password", "TOKEN", "Secret", "API_KEY"):
            for separator in ("=", ":"):
                source = f"failed {name}{separator}fake123 rest"
                self.assertEqual(
                    redact(source),
                    ("failed [redacted:credential-pair] rest", ("credential-pair",)),
                )
        self.assertEqual(
            redact('failed token="fake123" rest'),
            ("failed [redacted:credential-pair] rest", ("credential-pair",)),
        )

    def test_environment_name_contains_sensitive_word(self) -> None:
        for name in ("API_KEY", "MY_TOKEN_VALUE", "secret_config", "PASSWORD_BACKUP"):
            source = f"{name}=fake123\nnext"
            self.assertEqual(redact(source), ("[redacted:env-secret]\nnext", ("env-secret",)))

    def test_hex_runs_and_digit_requirement(self) -> None:
        for value in ("a" * 32, "1" * 32, "abcdef12" * 4):
            self.assertEqual(redact(value), ("[redacted:long-token]", ("long-token",)))
        self.assertEqual(redact("G" * 40), ("G" * 40, ()))
        self.assertEqual(redact("Ab12" * 7), ("Ab12" * 7, ()))

    def test_record_secret_variants(self) -> None:
        for value in (
            "ghp_" + "a" * 20,
            "github_pat_" + "a" * 20,
            "AKIA" + "1" * 16,
            "-----BEGIN",
            "xoxb-" + "a" * 10,
        ):
            self.assertEqual(redact(value), ("[redacted:secret]", ("secret",)))

    def test_enclosing_shapes_and_distinct_sorted_labels(self) -> None:
        self.assertEqual(
            redact("Authorization: Bearer sk-abcdefghijklmnop1234\n"
                   "then token=fake123 and Bearer fake456"),
            ("[redacted:authorization]\n"
             "then [redacted:credential-pair] and [redacted:bearer]",
             ("authorization", "bearer", "credential-pair")),
        )

    def test_replacement_markers_are_not_rescanned(self) -> None:
        source = "use token=fake123 then token=fake456"
        expected = "use [redacted:credential-pair] then [redacted:credential-pair]"
        self.assertEqual(redact(source), (expected, ("credential-pair",)))
        self.assertEqual(redact(expected), (expected, ()))


class LinearTime(unittest.TestCase):
    def test_a_megabyte_line_without_newlines_is_redacted_quickly(self) -> None:
        import time
        for text in ("A" * 1_000_000 + "=value", ("ab1" * 400_000)[:1_000_000], "x" * 1_000_000):
            started = time.monotonic()
            redact(text)
            self.assertLess(time.monotonic() - started, 5.0)


if __name__ == "__main__":
    unittest.main()
