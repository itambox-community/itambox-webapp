"""Unit tests for the domain-blind chat card builders (#1259 PR 3)."""

from django.test import SimpleTestCase

from core.chat_adapters import (
    DEFAULT_DEEP_LINK_LABEL,
    MAX_FACTS_SLACK,
    MAX_FACTS_TEAMS,
    SLACK_BUTTON_LABEL_MAX_LENGTH,
    SLACK_HEADER_MAX_LENGTH,
    ChatMessage,
    build_slack_block_kit,
    build_teams_adaptive_card,
    escape_slack_mrkdwn,
    validate_deep_link,
)


def _message(**overrides):
    base = {
        "title": "Event: update on asset (ID: 42)",
        "summary": "AST-00042 — ThinkPad X1 Carbon",
        "severity": "warning",
        "facts": [("Model", "assets.asset"), ("Action", "update")],
        "deep_link_url": "https://itam.example.com/assets/42/",
        "footer": "Event 7 · 2026-12-26T22:00:00+00:00",
    }
    base.update(overrides)
    return ChatMessage(**base)


class ValidateDeepLinkTests(SimpleTestCase):
    def test_accepts_absolute_http_and_https_urls(self):
        self.assertEqual(
            validate_deep_link("https://itam.example.com/assets/42/"), "https://itam.example.com/assets/42/"
        )
        self.assertEqual(validate_deep_link("http://itam.example.com/x"), "http://itam.example.com/x")
        self.assertEqual(validate_deep_link("  https://itam.example.com/x  "), "https://itam.example.com/x")

    def test_rejects_non_http_schemes_and_broken_urls(self):
        for candidate in (
            None,
            42,
            "",
            "   ",
            "ftp://itam.example.com/x",
            "javascript:alert(1)",
            "/assets/42/",
            "//evil.example/x",
            "https://",
            "https:///path-only",
            "not a url",
            "https://itam.example.com/" + "x" * 2000,
        ):
            with self.subTest(candidate=str(candidate)[:40]):
                self.assertIsNone(validate_deep_link(candidate))


class EscapeSlackMrkdwnTests(SimpleTestCase):
    def test_escapes_the_three_markup_characters(self):
        self.assertEqual(escape_slack_mrkdwn("a & b < c > d"), "a &amp; b &lt; c &gt; d")

    def test_ampersand_is_escaped_first(self):
        # Escaping & last would double-escape the entities introduced for < and >.
        self.assertEqual(escape_slack_mrkdwn("<a>"), "&lt;a&gt;")
        self.assertNotIn("&amp;lt", escape_slack_mrkdwn("<a>"))


class TeamsAdaptiveCardTests(SimpleTestCase):
    def test_envelope_top_level_keys_are_strictly_type_and_attachments(self):
        payload = build_teams_adaptive_card(_message())
        self.assertEqual(set(payload), {"type", "attachments"})
        self.assertEqual(payload["type"], "message")
        attachment = payload["attachments"][0]
        self.assertEqual(attachment["contentType"], "application/vnd.microsoft.card.adaptive")
        self.assertIsNone(attachment["contentUrl"])
        card = attachment["content"]
        self.assertEqual(card["$schema"], "http://adaptivecards.io/schemas/adaptive-card.json")
        self.assertEqual(card["type"], "AdaptiveCard")
        self.assertEqual(card["version"], "1.4")

    def test_body_carries_title_summary_factset_and_footer(self):
        card = build_teams_adaptive_card(_message())["attachments"][0]["content"]
        body = card["body"]
        self.assertEqual(body[0]["type"], "TextBlock")
        self.assertEqual(body[0]["weight"], "Bolder")
        self.assertEqual(body[0]["text"], "Event: update on asset (ID: 42)")
        self.assertEqual(body[1]["type"], "TextBlock")
        self.assertTrue(body[1]["isSubtle"])
        self.assertEqual(body[1]["text"], "AST-00042 — ThinkPad X1 Carbon")
        fact_set = next(block for block in body if block["type"] == "FactSet")
        facts = {fact["title"]: fact["value"] for fact in fact_set["facts"]}
        # Severity renders as a leading fact in both formats.
        self.assertEqual(facts["Severity"], "warning")
        self.assertEqual(facts["Model"], "assets.asset")
        self.assertEqual(facts["Action"], "update")
        footer = body[-1]
        self.assertEqual(footer["type"], "TextBlock")
        self.assertTrue(footer["isSubtle"])
        self.assertIn("Event 7", footer["text"])

    def test_open_url_action_only_for_validated_deep_link(self):
        card = build_teams_adaptive_card(_message())["attachments"][0]["content"]
        self.assertEqual(
            card["actions"],
            [
                {
                    "type": "Action.OpenUrl",
                    "title": DEFAULT_DEEP_LINK_LABEL,
                    "url": "https://itam.example.com/assets/42/",
                }
            ],
        )
        for bad_url in ("ftp://itam.example.com/x", "/relative", "javascript:alert(1)", None):
            with self.subTest(bad_url=bad_url):
                card = build_teams_adaptive_card(_message(deep_link_url=bad_url))["attachments"][0]["content"]
                self.assertNotIn("actions", card)

    def test_optional_blocks_are_omitted_when_empty(self):
        card = build_teams_adaptive_card(ChatMessage(title="T"))["attachments"][0]["content"]
        self.assertEqual(len(card["body"]), 1)
        self.assertNotIn("actions", card)

    def test_facts_are_capped_and_none_values_skipped(self):
        facts = [(f"F{index}", f"v{index}") for index in range(40)]
        facts.append(("Skip", None))
        card = build_teams_adaptive_card(_message(facts=facts, severity=""))["attachments"][0]["content"]
        fact_set = next(block for block in card["body"] if block["type"] == "FactSet")
        self.assertEqual(len(fact_set["facts"]), MAX_FACTS_TEAMS)
        titles = [fact["title"] for fact in fact_set["facts"]]
        self.assertNotIn("Skip", titles)

    def test_mapping_facts_and_malformed_entries_are_handled(self):
        card = build_teams_adaptive_card(_message(facts={"Model": "assets.asset", "Gone": None}, severity=""))[
            "attachments"
        ][0]["content"]
        fact_set = next(block for block in card["body"] if block["type"] == "FactSet")
        self.assertEqual(fact_set["facts"], [{"title": "Model", "value": "assets.asset"}])
        # Malformed sequence entries never crash the builder.
        card = build_teams_adaptive_card(_message(facts=["ab", ("only-one",), ("ok", "v")], severity=""))[
            "attachments"
        ][0]["content"]
        fact_set = next(block for block in card["body"] if block["type"] == "FactSet")
        self.assertEqual(fact_set["facts"], [{"title": "ok", "value": "v"}])

    def test_long_strings_are_bounded(self):
        card = build_teams_adaptive_card(
            ChatMessage(title="t" * 500, summary="s" * 5000, footer="f" * 5000, facts=[("K", "v" * 5000)])
        )["attachments"][0]["content"]
        rendered = str(card)
        self.assertLess(len(card["body"][0]["text"]), 500)
        self.assertLess(len(card["body"][-1]["text"]), 5000)
        fact_set = next(block for block in card["body"] if block["type"] == "FactSet")
        self.assertLessEqual(len(fact_set["facts"][0]["value"]), 500)
        self.assertIn("…", rendered)


class SlackBlockKitTests(SimpleTestCase):
    def test_text_fallback_and_block_order(self):
        payload = build_slack_block_kit(_message())
        self.assertEqual(payload["text"], "Event: update on asset (ID: 42) — AST-00042 — ThinkPad X1 Carbon")
        block_types = [block["type"] for block in payload["blocks"]]
        self.assertEqual(block_types, ["header", "section", "section", "actions", "context"])

    def test_header_is_truncated_to_slack_limit(self):
        payload = build_slack_block_kit(ChatMessage(title="t" * 500))
        header = payload["blocks"][0]
        self.assertEqual(header["type"], "header")
        self.assertLessEqual(len(header["text"]["text"]), SLACK_HEADER_MAX_LENGTH)
        self.assertTrue(header["text"]["text"].endswith("…"))

    def test_fact_fields_are_escaped_and_capped(self):
        facts = [(f"F{index}", "v") for index in range(40)]
        payload = build_slack_block_kit(_message(facts=facts, severity=""))
        fields_section = next(block for block in payload["blocks"] if "fields" in block)
        self.assertEqual(len(fields_section["fields"]), MAX_FACTS_SLACK)
        payload = build_slack_block_kit(_message(facts=[("A&B", "<x>")], severity=""))
        fields_section = next(block for block in payload["blocks"] if "fields" in block)
        self.assertEqual(fields_section["fields"][0]["text"], "*A&amp;B:*\n&lt;x&gt;")

    def test_summary_section_is_escaped(self):
        payload = build_slack_block_kit(_message(summary="a <b> & c"))
        summary_section = [block for block in payload["blocks"] if block["type"] == "section"][-1]
        self.assertEqual(summary_section["text"]["text"], "a &lt;b&gt; &amp; c")

    def test_actions_button_only_for_validated_deep_link(self):
        payload = build_slack_block_kit(_message())
        actions = next(block for block in payload["blocks"] if block["type"] == "actions")
        button = actions["elements"][0]
        self.assertEqual(button["type"], "button")
        self.assertEqual(button["url"], "https://itam.example.com/assets/42/")
        self.assertEqual(button["text"]["text"], DEFAULT_DEEP_LINK_LABEL)
        payload = build_slack_block_kit(_message(deep_link_url="ftp://x.example/y"))
        self.assertNotIn("actions", [block["type"] for block in payload["blocks"]])

    def test_button_label_is_truncated_to_slack_limit(self):
        payload = build_slack_block_kit(_message(deep_link_label="L" * 200))
        actions = next(block for block in payload["blocks"] if block["type"] == "actions")
        self.assertLessEqual(len(actions["elements"][0]["text"]["text"]), SLACK_BUTTON_LABEL_MAX_LENGTH)

    def test_empty_title_skips_header_and_empty_message_omits_blocks(self):
        payload = build_slack_block_kit(ChatMessage(title="", summary="body"))
        self.assertNotIn("header", [block["type"] for block in payload["blocks"]])
        self.assertEqual(payload["text"], "body")
        payload = build_slack_block_kit(ChatMessage(title=""))
        self.assertNotIn("blocks", payload)
        self.assertEqual(payload["text"], "")

    def test_context_footer_is_escaped(self):
        payload = build_slack_block_kit(_message(footer="a <b>"))
        context = payload["blocks"][-1]
        self.assertEqual(context["type"], "context")
        self.assertEqual(context["elements"][0]["text"], "a &lt;b&gt;")

    def test_severity_renders_as_leading_fact(self):
        payload = build_slack_block_kit(_message(facts=[("Model", "assets.asset")]))
        fields_section = next(block for block in payload["blocks"] if "fields" in block)
        self.assertTrue(fields_section["fields"][0]["text"].startswith("*Severity:*"))
