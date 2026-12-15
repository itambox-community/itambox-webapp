"""The gitleaks content allowlist suppresses one reviewed shape and nothing else.

``.gitleaks.toml`` replaces per-finding suppression entries for the seeded
vocabulary keys. An allowlist is only safe if it stays narrow, so this suite
pins both directions:

* the vocabulary-key shape produces no finding under the repository config
  (and does produce one under the stock rules, so the check is not vacuous);
* a synthetic credential in the same file shape is still reported, including one
  that merely starts with an allowed key.

The scanner is a real ``gitleaks`` binary. Set ``ITAMBOX_GITLEAKS_BIN`` to its
path; the default is ``gitleaks`` resolved through ``PATH``. CI installs the
pinned release in the ``secrets`` job of ``security.yml``. Where no binary is
available the scanner tests skip with that reason; the structural tests on the
config file always run.

The synthetic credential is assembled at run time so that no credential-shaped
literal is committed to the repository.
"""

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = REPO_ROOT / ".gitleaks.toml"
BIN_ENV = "ITAMBOX_GITLEAKS_BIN"
DEFAULT_BIN = "gitleaks"

GENERIC_RULE = "generic-api-key"
TIERS = ("bronze", "silver", "gold", "platinum", "titanium")
STOCK_CONFIG = "[extend]\nuseDefault = true\n"

SYNTHETIC_VALUE = "".join(("x9Kq2Vw7", "Lm4Rt8Yb", "3Nc6Hd1F", "p5Gs0Jz4"))


def _gitleaks_binary():
    configured = os.environ.get(BIN_ENV, DEFAULT_BIN)
    return shutil.which(configured)


def _json_lines(values):
    return "".join(f'    {{"key": {json.dumps(value)}, "label": "x"}},\n' for value in values)


def _python_lines(values):
    return "".join(f"    {{'key': {value!r}, 'label': 'x'}},\n" for value in values)


def _tier_keys():
    return [f"80plus_{tier}" for tier in TIERS]


class AllowlistStructureTests(unittest.TestCase):
    """The allowlist may only ever name content shapes, never places."""

    @classmethod
    def setUpClass(cls):
        cls.config = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    def test_the_stock_rules_stay_enabled(self):
        self.assertIs(self.config["extend"]["useDefault"], True)

    def test_there_is_no_global_allowlist_and_no_path_exemption(self):
        self.assertNotIn("allowlist", self.config)
        for allowlist in self.config["allowlists"]:
            for forbidden in ("paths", "commits", "stopwords"):
                self.assertNotIn(forbidden, allowlist)

    def test_every_entry_targets_a_named_rule_and_the_whole_match(self):
        self.assertTrue(self.config["allowlists"])
        for allowlist in self.config["allowlists"]:
            with self.subTest(description=allowlist["description"]):
                self.assertEqual(allowlist["targetRules"], [GENERIC_RULE])
                self.assertEqual(allowlist["regexTarget"], "match")
                self.assertGreaterEqual(len(allowlist["description"]), 20)

    def test_every_regex_is_anchored_at_both_ends_and_names_a_literal(self):
        for allowlist in self.config["allowlists"]:
            for regex in allowlist["regexes"]:
                with self.subTest(regex=regex):
                    self.assertTrue(regex.startswith("^"))
                    self.assertTrue(regex.endswith("$"))
                    for catch_all in (".*", ".+", "\\S+", "\\w+", "[^"):
                        self.assertNotIn(catch_all, regex)


class AllowlistBehaviourTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = _gitleaks_binary()
        if cls.binary is None:
            raise unittest.SkipTest(
                f"gitleaks binary not found: set {BIN_ENV} to its path or put {DEFAULT_BIN!r} on PATH "
                "(CI installs the pinned release in the security workflow's secrets job)"
            )
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.stock_config = Path(cls.scratch.name) / "stock.toml"
        cls.stock_config.write_text(STOCK_CONFIG, encoding="utf-8")

    def _scan(self, files, config):
        with tempfile.TemporaryDirectory(dir=self.scratch.name) as work:
            source = Path(work) / "source"
            for relative, content in files.items():
                target = source / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            report = Path(work) / "report.json"
            completed = subprocess.run(
                [
                    self.binary,
                    "dir",
                    str(source),
                    "--config",
                    str(config),
                    "--report-format",
                    "json",
                    "--report-path",
                    str(report),
                    "--exit-code",
                    "0",
                    "--no-banner",
                    "--no-color",
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            if not report.exists() or not report.read_text(encoding="utf-8").strip():
                return []
            return [
                (finding["RuleID"], Path(finding["File"]).name, finding["Secret"])
                for finding in json.loads(report.read_text(encoding="utf-8"))
            ]

    def _vocabulary_fixture(self):
        return {
            "fixtures/canonical-target.json": "[\n" + _json_lines(_tier_keys()) + "]\n",
            "services/core_vocabulary.py": "TABLE = [\n" + _python_lines(_tier_keys()) + "]\n",
        }

    def test_the_stock_rules_flag_the_vocabulary_shape(self):
        findings = self._scan(self._vocabulary_fixture(), self.stock_config)

        self.assertTrue(findings, "stock rules must flag the fixture, or the allowlist test proves nothing")
        self.assertEqual({rule for rule, _, _ in findings}, {GENERIC_RULE})

    def test_the_vocabulary_key_shape_is_not_reported(self):
        self.assertEqual(self._scan(self._vocabulary_fixture(), CONFIG_PATH), [])

    def test_the_specification_fixture_literals_are_not_reported(self):
        files = {
            "tests/test_provenance.py": (
                'definition = make(\n    library_definition_key="t07-protected-definition",\n)\n'
            ),
            "tests/test_models.py": 'raw_key = "ABCDE-12345-FGHIJ-67890"\n',
        }

        self.assertTrue(self._scan(files, self.stock_config), "stock rules must flag these literals")
        self.assertEqual(self._scan(files, CONFIG_PATH), [])

    def test_a_synthetic_secret_in_the_same_file_shape_is_reported(self):
        files = {
            "fixtures/canonical-target.json": "[\n" + _json_lines([SYNTHETIC_VALUE]) + "]\n",
            "services/core_vocabulary.py": "TABLE = [\n" + _python_lines([SYNTHETIC_VALUE]) + "]\n",
        }

        findings = self._scan(files, CONFIG_PATH)

        self.assertEqual({name for _, name, _ in findings}, {"canonical-target.json", "core_vocabulary.py"})
        self.assertEqual({rule for rule, _, _ in findings}, {GENERIC_RULE})

    def test_a_secret_beside_vocabulary_keys_in_the_same_file_is_still_reported(self):
        content = "[\n" + _json_lines(_tier_keys()) + _json_lines([SYNTHETIC_VALUE]) + "]\n"

        findings = self._scan({"fixtures/canonical-target.json": content}, CONFIG_PATH)

        self.assertEqual([secret for _, _, secret in findings], [SYNTHETIC_VALUE])

    def test_a_credential_that_merely_extends_an_allowed_key_is_reported(self):
        extended = f"80plus_bronze_{SYNTHETIC_VALUE}"
        prefixed = f"{SYNTHETIC_VALUE}_80plus_bronze"
        files = {"fixtures/canonical-target.json": "[\n" + _json_lines([extended, prefixed]) + "]\n"}

        findings = self._scan(files, CONFIG_PATH)

        self.assertEqual(sorted(secret for _, _, secret in findings), sorted([extended, prefixed]))

    def test_the_allowed_literals_are_not_exempt_under_another_key_name(self):
        placeholder = "-".join(("ABCDE", "12345", "FGHIJ", "67890"))
        tier = "_".join(("80plus", "bronze"))
        files = {"settings.py": f"api_token = {json.dumps(placeholder)}\nclient_secret = {json.dumps(tier)}\n"}

        findings = self._scan(files, CONFIG_PATH)

        self.assertEqual({secret for _, _, secret in findings}, {placeholder, tier})


if __name__ == "__main__":
    unittest.main()
