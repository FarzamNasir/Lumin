"""Turns an issue into an email. No AI and no database, so it can't fail in surprising ways.

Headlines, summaries and names come from other people, so everything is escaped.
Email apps support little modern HTML, which is why the layout uses tables.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from html import escape

from lumin.delivery.mailer import Email
from lumin.links import is_web_link, site_of
from lumin.schedule import Frequency
from lumin.topics import listed

FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
MAX_SUBJECT = 90

AI_NOTICE = (
    "Summaries are written by AI from the linked articles, so check the article if it matters."
)

HOW_OFTEN = {
    Frequency.DAILY: "every day",
    Frequency.WEEKDAYS: "on weekdays",
    Frequency.WEEKLY: "once a week",
}


@dataclass(frozen=True)
class Item:
    headline: str
    url: str
    summary: str = ""
    why_it_matters: str = ""
    reason: str = ""


@dataclass(frozen=True)
class IssueContent:
    to: str
    name: str
    day: date  # in the reader's time zone
    frequency: Frequency
    personal: Sequence[Item]
    big: Sequence[Item]
    manage_url: str
    unsubscribe_url: str
    trending: Sequence[Item] = ()


@dataclass(frozen=True)
class _Section:
    title: str
    items: Sequence[Item]
    why: str = "Why it matters"
    short: bool = False  # only the first sentence, because the reader didn't ask for it


def _sections(issue: IssueContent) -> list[_Section]:
    sections = [
        _Section("For you", issue.personal),
        _Section("Also big in AI" if issue.personal else "Big in AI", issue.big, short=True),
        _Section("Trending in AI", issue.trending, why="Why now"),
    ]
    return [section for section in sections if section.items]


def render(issue: IssueContent) -> Email:
    items = [*issue.personal, *issue.big]
    if not items:
        raise ValueError("An issue needs at least one story")
    return Email(
        to=issue.to,
        subject=_subject(issue, items),
        html=_html(issue, items),
        text=_text(issue),
        unsubscribe_url=issue.unsubscribe_url,
    )


def render_quiet_note(issue: IssueContent) -> Email:
    """Sent once when several issues in a row had nothing good enough."""
    message = (
        "Nothing has matched what you asked for well enough lately, so there were no issues. "
        "If you'd like to hear from Lumin more often, you can add a few more interests. "
        "Otherwise there's nothing to do, and your next issue comes as soon as there's good news."
    )
    text = f"{_greeting(issue)}\n\n{message}\n"
    body = (
        paragraph(escape(message), "padding:24px 32px 8px")
        + '<tr><td class="card" style="background:#ffffff;padding:8px 32px 32px">'
        + f'<a href="{escape(issue.manage_url)}" class="link" style="font-family:{FONT};'
        'font-size:15px;font-weight:600;color:#18181b">Change what you get</a></td></tr>'
    )
    return Email(
        to=issue.to,
        subject="It's been quiet for the topics you follow",
        html=_page(issue, "Quiet lately", message, body),
        text=text + _text_footer(issue),
        unsubscribe_url=issue.unsubscribe_url,
    )


# ── Parts ───────────────────────────────────────────────────────────────────


def _subject(issue: IssueContent, items: Sequence[Item]) -> str:
    lead = "Your week in AI: " if issue.frequency is Frequency.WEEKLY else ""
    return shorten(lead + " ".join(items[0].headline.split()), MAX_SUBJECT)


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    whole_words = text[:limit].rsplit(" ", 1)[0]
    return whole_words[: limit - 1].rstrip(" ,;:-") + "…"


def _greeting(issue: IssueContent) -> str:
    return f"Hi {issue.name}," if issue.name else "Hi,"


def _opening(issue: IssueContent) -> str:
    personal, big, trending = len(issue.personal), len(issue.big), len(issue.trending)
    parts = []
    if personal:
        parts.append("1 story for you" if personal == 1 else f"{personal} stories for you")
    if big:
        parts.append("1 big story in AI" if big == 1 else f"{big} big stories in AI")
    if trending:
        parts.append("1 trending topic" if trending == 1 else f"{trending} trending topics")
    period = "this week" if issue.frequency is Frequency.WEEKLY else "today"
    verb = "here is" if personal + big + trending == 1 else "here are"
    return f"{verb} {listed(parts)} {period}."


def _first_sentence(text: str) -> str:
    # A full stop after a capital is usually an abbreviation, as in "U.S. Congress".
    return re.split(r"(?<=[^A-Z][.!?])\s+(?=[A-Z\"“])", text, maxsplit=1)[0]


def paragraph(content: str, padding: str) -> str:
    return (
        f'<tr><td class="card body" style="background:#ffffff;{padding};font-family:{FONT};'
        f'font-size:15px;line-height:23px;color:#3f3f46">{content}</td></tr>'
    )


def _heading(text: str) -> str:
    return (
        f'<tr><td class="card muted" style="background:#ffffff;padding:28px 32px 0">'
        f'<h2 style="margin:0;font-family:{FONT};font-size:12px;font-weight:700;'
        f'letter-spacing:1.2px;color:#71717a;text-transform:uppercase">{escape(text)}</h2></td></tr>'
    )


def _story(item: Item, section: _Section) -> str:
    short = section.short
    url = escape(item.url if is_web_link(item.url) else "")
    size = "16px;line-height:22px" if short else "18px;line-height:25px"
    parts = [
        f'<h3 style="margin:0;font-family:{FONT};font-size:{size};font-weight:650">'
        f'<a href="{url}" class="title" style="color:#18181b;text-decoration:none">'
        f"{escape(item.headline)}</a></h3>"
    ]
    summary = _first_sentence(item.summary) if short else item.summary
    if summary:
        parts.append(
            f'<p class="body" style="margin:8px 0 0;font-family:{FONT};font-size:15px;'
            f'line-height:23px;color:#3f3f46">{escape(summary)}</p>'
        )
    if item.why_it_matters and not short:
        parts.append(
            f'<p class="body" style="margin:8px 0 0;font-family:{FONT};font-size:15px;'
            f'line-height:23px;color:#3f3f46"><strong class="title" style="color:#18181b">'
            f"{section.why}:</strong> {escape(item.why_it_matters)}</p>"
        )
    details = [
        f'<a href="{url}" class="link" style="color:#18181b;font-weight:600">'
        f"Read on {escape(site_of(item.url))}</a>"
    ]
    if item.reason and not short:
        details.append(escape(item.reason))
    parts.append(
        f'<p class="muted" style="margin:10px 0 0;font-family:{FONT};font-size:13px;'
        f'line-height:19px;color:#71717a">{" &nbsp;·&nbsp; ".join(details)}</p>'
    )
    line = "" if item is section.items[-1] else "border-bottom:1px solid #e4e4e7"
    return (
        '<tr><td class="card" style="background:#ffffff;padding:0 32px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td class="line" style="padding:20px 0;{line}">'
        f"{''.join(parts)}</td></tr></table></td></tr>"
    )


def _html(issue: IssueContent, items: Sequence[Item]) -> str:
    greeting = f'<strong class="title" style="color:#18181b">{escape(_greeting(issue))}</strong>'
    body = [paragraph(f"{greeting} {escape(_opening(issue))}", "padding:24px 32px 0")]
    for section in _sections(issue):
        body.append(_heading(section.title))
        body += [_story(item, section) for item in section.items]
    title = "Your week in AI" if issue.frequency is Frequency.WEEKLY else "Your AI news"
    preview = " · ".join(item.headline for item in items[1:4]) or items[0].summary
    return _page(issue, title, preview, "".join(body), f"<br>{AI_NOTICE}")


def _page(issue: IssueContent, title: str, preview: str, body: str, notice: str = "") -> str:
    manage, leave = escape(issue.manage_url), escape(issue.unsubscribe_url)
    footer = f"""You get this {HOW_OFTEN[issue.frequency]}.
<a href="{manage}" style="color:#fafafa">Change what you get</a> &nbsp;·&nbsp;
<a href="{leave}" style="color:#fafafa">Unsubscribe</a>{notice}"""
    return frame(title, f"{issue.day:%A, %B} {issue.day.day}", preview, body, footer)


def frame(title: str, subtitle: str, preview: str, body: str, footer: str) -> str:
    """The look that all of Lumin's emails share. `body` and `footer` are HTML."""
    under_title = (
        f'<p style="margin:4px 0 0;font-family:{FONT};font-size:14px;color:#a1a1aa">'
        f"{escape(subtitle)}</p>"
        if subtitle
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>{escape(title)}</title>
<style>
@media (max-width:600px) {{ .page td {{ padding-left:20px !important; \
padding-right:20px !important }} .page td td {{ padding-left:0 !important; \
padding-right:0 !important }} }}
@media (prefers-color-scheme:dark) {{
.back {{ background:#09090b !important }}
.card {{ background:#18181b !important }}
.title, .link {{ color:#fafafa !important }}
.body {{ color:#d4d4d8 !important }}
.muted, .muted h2 {{ color:#a1a1aa !important }}
.line {{ border-color:#3f3f46 !important }}
.button {{ background:#fafafa !important; color:#18181b !important }}
}}
</style>
</head>
<body class="back" style="margin:0;padding:0;background:#f4f4f5">
<div style="display:none;max-height:0;overflow:hidden">{escape(shorten(preview, 140))}</div>
<table role="presentation" class="back" width="100%" cellpadding="0" cellspacing="0" \
style="background:#f4f4f5"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" class="page" width="600" cellpadding="0" cellspacing="0" \
style="width:100%;max-width:600px">
<tr><td style="background:#09090b;border-radius:12px 12px 0 0;padding:26px 32px">
<p style="margin:0;font-family:{FONT};font-size:12px;font-weight:700;letter-spacing:1.6px;\
color:#a1a1aa">LUMIN</p>
<h1 style="margin:6px 0 0;font-family:{FONT};font-size:24px;line-height:30px;font-weight:650;\
color:#fafafa">{escape(title)}</h1>
{under_title}
</td></tr>
{body}
<tr><td style="background:#09090b;border-radius:0 0 12px 12px;padding:22px 32px;\
font-family:{FONT};font-size:13px;line-height:20px;color:#a1a1aa">
{footer}
</td></tr>
</table>
</td></tr></table>
</body>
</html>"""


def _text(issue: IssueContent) -> str:
    lines = [f"{_greeting(issue)} {_opening(issue)}", ""]
    for section in _sections(issue):
        lines += [section.title.upper(), ""]
        for item in section.items:
            lines.append(item.headline)
            if item.summary:
                lines.append(_first_sentence(item.summary) if section.short else item.summary)
            if item.why_it_matters and not section.short:
                lines.append(f"{section.why}: {item.why_it_matters}")
            if item.reason and not section.short:
                lines.append(f"({item.reason})")
            lines += [item.url, ""]
    return "\n".join(lines) + _text_footer(issue) + AI_NOTICE + "\n"


def _text_footer(issue: IssueContent) -> str:
    return (
        f"\n--\nYou get this {HOW_OFTEN[issue.frequency]}.\n"
        f"Change what you get: {issue.manage_url}\nUnsubscribe: {issue.unsubscribe_url}\n"
    )
