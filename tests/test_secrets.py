"""One rule set for credential-shaped text, shared by the archive scan and the log.

The archive scanner had the rules first. They moved to `ramp/util/secrets.py` because
the log formatter needs them and `ramp.util.log` cannot import the archive without a
cycle. A copy would have passed review and drifted; a test that the two names are one
object cannot.
"""

from __future__ import annotations

import pytest

from ramp.archive import redact as archive_redact
from ramp.util import secrets
from ramp.util.secrets import LITERALS, RULES, add_known, clear_known, mask, might_contain, redact

# One value per rule. Documented example shapes, never real credentials.
FIXTURES: dict[str, str] = {
    "openai_key": "sk-proj-abcdefghijklmnopqrstuvwxyz012345",
    "github_token": "ghp_abcdefghijklmnopqrstuvwxyz1234",
    "aws_access_key": "AKIAIOSFODNN7EXAMPLE",
    "google_key": "AIzaSyD0123456789abcdefghijklmnopqrstuv",
    "slack_token": "xoxb-1234567890-abcdefghij",
    "private_key": "-----BEGIN RSA PRIVATE KEY-----",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "url_credentials": "https://deploy:hunter2hunter2@git.example.com/repo.git",
    "assignment": 'API_KEY = "aVeryLongSecretValue1234"',
}


@pytest.fixture(autouse=True)
def no_known_values():
    clear_known()
    yield
    clear_known()


class TestOneRuleSet:
    def test_the_archive_rules_are_the_same_object(self) -> None:
        assert archive_redact.RULES is RULES
        assert archive_redact.mask is mask

    def test_every_rule_has_a_fixture_and_every_fixture_trips_the_precheck(self) -> None:
        assert set(FIXTURES) == set(RULES)
        for name, sample in FIXTURES.items():
            assert might_contain(sample), f"{name}: the pre-check would skip the regex"

    def test_literals_are_lower_case(self) -> None:
        """`might_contain` lower-cases the text once; an upper-case anchor never fires."""
        assert all(lit == lit.lower() for lit in LITERALS)


class TestRedaction:
    @pytest.mark.parametrize("name,sample", sorted(FIXTURES.items()))
    def test_each_rule_is_masked(self, name: str, sample: str) -> None:
        text = f"before {sample} after"
        out = redact(text)
        assert out != text, name
        assert "before" in out and "after" in out
        # the value itself is gone; only the mask's head and tail may remain
        secret = _secret_of(name, sample)
        assert secret not in out

    def test_secret_free_text_is_returned_as_the_same_object(self) -> None:
        text = "def greet(name):\n    return f'hello {name}'\n" * 500
        assert redact(text) is text

    def test_a_known_value_is_masked_whatever_its_shape(self) -> None:
        add_known(["correct-horse-battery-staple"])
        out = redact("Authorization: correct-horse-battery-staple")
        assert "correct-horse-battery-staple" not in out
        assert out.startswith("Authorization: corr")

    def test_short_known_values_are_ignored(self) -> None:
        add_known(["abc", None, ""])
        assert redact("abc is a prefix of abcdef") == "abc is a prefix of abcdef"

    def test_the_mask_never_contains_the_value(self) -> None:
        for sample in FIXTURES.values():
            assert sample not in mask(sample)
        assert mask("short") == "………"


class TestScan:
    def test_scan_reports_rule_and_mask_only(self) -> None:
        found = secrets.scan(f"x {FIXTURES['github_token']} y")
        assert found == [("github_token", mask(FIXTURES["github_token"]))]

    def test_scan_of_clean_text_is_empty(self) -> None:
        assert secrets.scan("nothing to see") == []


def _secret_of(name: str, sample: str) -> str:
    match = RULES[name].search(sample)
    assert match is not None
    groups = [g for g in match.groups() if g]
    return groups[0] if groups else match.group(0)
