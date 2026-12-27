"""Domain-blind chat card builders for outbound notifications.

Two wire formats are produced from one neutral :class:`ChatMessage` input:

- Microsoft Teams Adaptive Card (v1.4), accepted by Teams Workflows
  (Power Automate) triggers and by incoming webhooks. The envelope carries
  strictly the top-level keys ``type`` and ``attachments`` so strict
  workflow triggers reject nothing; correlation metadata lives in the card
  footer instead.
- Slack Block Kit with a top-level ``text`` fallback (required for
  mobile/desktop notifications and accessibility), a header, a two-column
  mrkdwn fact grid, and optional summary / actions / context blocks.

The module is deliberately dependency-free (standard library only) and
domain-blind: it must never import a domain app, so platform services
(``core.events``) and domain services (``extras.tasks.webhooks``) can share
it without crossing the architecture layer boundaries. Delivery itself is
not handled here — every outbound call must flow through
``core.http.request_pinned`` at the call site.

Design decisions (owned here, not inherited from any other product):

- ``severity`` renders as a leading ``Severity`` fact in both formats.
  Adaptive Cards have no portable per-card accent color across Workflows
  and incoming webhooks, and Block Kit headers cannot carry color, so a
  fact is the one representation both surfaces honor identically.
- Fact values are stringified, bounded, and (for Slack) mrkdwn-escaped;
  labels are bounded as well. Slack shows at most ``MAX_FACTS_SLACK``
  facts (its two-column grid), Teams at most ``MAX_FACTS_TEAMS``.
- A deep link is rendered only when it validates as an absolute
  ``http(s)`` URL with a hostname (:func:`validate_deep_link`); anything
  else silently drops the action/button instead of emitting a broken card.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

TEAMS_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"
TEAMS_CARD_SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
TEAMS_CARD_VERSION = "1.4"

DEEP_LINK_MAX_LENGTH = 2000
TITLE_MAX_LENGTH = 200
SUMMARY_MAX_LENGTH = 2000
FOOTER_MAX_LENGTH = 500
FACT_LABEL_MAX_LENGTH = 100
FACT_VALUE_MAX_LENGTH = 500
MAX_FACTS_TEAMS = 20

# Slack surface limits (Block Kit): header text 150 chars, section text
# 3000 chars, button label 75 chars, at most 10 fields per section.
SLACK_HEADER_MAX_LENGTH = 150
SLACK_TEXT_MAX_LENGTH = 3000
SLACK_BUTTON_LABEL_MAX_LENGTH = 75
SLACK_FALLBACK_TEXT_MAX_LENGTH = 1000
MAX_FACTS_SLACK = 10

DEFAULT_DEEP_LINK_LABEL = "View in ITAMbox"


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """Neutral notification content shared by every chat adapter.

    ``facts`` accepts a mapping or a sequence of ``(label, value)`` pairs;
    ``None`` values are skipped and everything else is stringified by the
    builders. ``deep_link_url`` is only rendered when it passes
    :func:`validate_deep_link`.
    """

    title: str
    summary: str = ""
    severity: str = ""
    facts: Mapping[str, object] | Sequence[tuple[str, object]] | None = None
    deep_link_url: str | None = None
    deep_link_label: str = DEFAULT_DEEP_LINK_LABEL
    footer: str = ""


def validate_deep_link(url: object) -> str | None:
    """Return ``url`` when it is an absolute http(s) URL with a hostname."""
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate or len(candidate) > DEEP_LINK_MAX_LENGTH:
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"}:
        return None
    if not parts.hostname:
        return None
    return candidate


def escape_slack_mrkdwn(text: object) -> str:
    """Escape the three characters Slack mrkdwn treats as markup."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _bounded(value: object, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fact_pairs(message: ChatMessage, limit: int) -> list[tuple[str, str]]:
    """Normalize ``message.facts`` (plus severity) into bounded label/value pairs."""
    raw = message.facts
    if raw is None:
        items: list[tuple[object, object]] = []
    elif isinstance(raw, Mapping):
        items = list(raw.items())
    else:
        items = [(entry[0], entry[1]) for entry in raw if isinstance(entry, (tuple, list)) and len(entry) == 2]
    pairs: list[tuple[str, str]] = []
    severity = str(message.severity or "").strip()
    if severity:
        pairs.append(("Severity", _bounded(severity, FACT_VALUE_MAX_LENGTH)))
    for label, value in items:
        if value is None:
            continue
        label_text = _bounded(label, FACT_LABEL_MAX_LENGTH).strip()
        if not label_text:
            continue
        value_text = _bounded(value, FACT_VALUE_MAX_LENGTH)
        if not value_text.strip():
            continue
        pairs.append((label_text, value_text))
        if len(pairs) >= limit:
            break
    return pairs[:limit]


def build_teams_adaptive_card(message: ChatMessage) -> dict[str, object]:
    """Build a Teams Adaptive Card v1.4 envelope for ``message``.

    Top-level keys are strictly ``type`` and ``attachments``; the card body
    carries a bold title, an optional subtle summary, a FactSet, and an
    optional muted footer. An ``Action.OpenUrl`` button is added only for a
    validated http(s) deep link.
    """
    body: list[dict[str, object]] = [
        {
            "type": "TextBlock",
            "text": _bounded(message.title, TITLE_MAX_LENGTH),
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        }
    ]
    summary = str(message.summary or "").strip()
    if summary:
        body.append(
            {
                "type": "TextBlock",
                "text": _bounded(summary, SUMMARY_MAX_LENGTH),
                "isSubtle": True,
                "wrap": True,
            }
        )
    facts = _fact_pairs(message, MAX_FACTS_TEAMS)
    if facts:
        body.append(
            {
                "type": "FactSet",
                "facts": [{"title": label, "value": value} for label, value in facts],
            }
        )
    footer = str(message.footer or "").strip()
    if footer:
        body.append(
            {
                "type": "TextBlock",
                "text": _bounded(footer, FOOTER_MAX_LENGTH),
                "isSubtle": True,
                "size": "Small",
                "wrap": True,
            }
        )

    content: dict[str, object] = {
        "$schema": TEAMS_CARD_SCHEMA,
        "type": "AdaptiveCard",
        "version": TEAMS_CARD_VERSION,
        "body": body,
    }
    deep_link = validate_deep_link(message.deep_link_url)
    if deep_link is not None:
        content["actions"] = [
            {
                "type": "Action.OpenUrl",
                "title": _bounded(message.deep_link_label or DEFAULT_DEEP_LINK_LABEL, TITLE_MAX_LENGTH),
                "url": deep_link,
            }
        ]
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": TEAMS_CONTENT_TYPE,
                "contentUrl": None,
                "content": content,
            }
        ],
    }


def build_slack_block_kit(message: ChatMessage) -> dict[str, object]:
    """Build a Slack Block Kit payload for ``message``.

    The top-level ``text`` is the notification fallback. Blocks run in the
    order header, fact grid, summary, actions, context; the fact grid holds
    at most ``MAX_FACTS_SLACK`` mrkdwn-escaped fields and the URL button
    appears only for a validated http(s) deep link.
    """
    title = _bounded(message.title, SLACK_HEADER_MAX_LENGTH)
    summary = str(message.summary or "").strip()

    fallback = title
    if summary:
        fallback = f"{title} — {summary}" if title else summary
    fallback = _bounded(fallback, SLACK_FALLBACK_TEXT_MAX_LENGTH)

    blocks: list[dict[str, object]] = []
    if title:
        # Slack rejects a header with empty text; the fallback text still
        # carries the content when no title was supplied.
        blocks.append({"type": "header", "text": {"type": "plain_text", "text": title}})
    facts = _fact_pairs(message, MAX_FACTS_SLACK)
    if facts:
        blocks.append(
            {
                "type": "section",
                "fields": [
                    {
                        "type": "mrkdwn",
                        "text": f"*{escape_slack_mrkdwn(label)}:*\n{escape_slack_mrkdwn(value)}",
                    }
                    for label, value in facts
                ],
            }
        )
    if summary:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": escape_slack_mrkdwn(_bounded(summary, SLACK_TEXT_MAX_LENGTH)),
                },
            }
        )
    deep_link = validate_deep_link(message.deep_link_url)
    if deep_link is not None:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": _bounded(
                                message.deep_link_label or DEFAULT_DEEP_LINK_LABEL,
                                SLACK_BUTTON_LABEL_MAX_LENGTH,
                            ),
                        },
                        "url": deep_link,
                        "action_id": "itambox_view_object",
                    }
                ],
            }
        )
    footer = str(message.footer or "").strip()
    if footer:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": escape_slack_mrkdwn(_bounded(footer, SLACK_TEXT_MAX_LENGTH)),
                    }
                ],
            }
        )
    payload: dict[str, object] = {"text": fallback}
    if blocks:
        payload["blocks"] = blocks
    return payload
