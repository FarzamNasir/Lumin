import pytest

from lumin.db.models import SourceKind
from lumin.newsroom import editor
from lumin.newsroom.editor import Draft, plain_characters, unsupported_facts
from lumin.newsroom.scoring import BIG_NEWS, Report, importance

SOURCE = """OpenAI released GPT-6.3 on Tuesday. CEO Sam Altman said it costs $1,200.50 a year,
and that three companies in the U.S. tested it since Sep 28. Accuracy rose from 4.4% to 66%."""


# ── Checking facts ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "summary",
    [
        "OpenAI released GPT-6.3. Sam Altman says it costs $1200.50 a year.",
        "Accuracy rose to 66%, OpenAI’s chief says. It was tested by 3 companies.",
        "Tests in the US were run by three companies.",
        "Three companies have tested it since September 28.",
        "The OpenAI-made model had a CEO-led launch.",
        "Researchers say accuracy rose from 4.4% to 66.0%.",
    ],
)
def test_faithful_summaries_pass(summary):
    assert unsupported_facts(summary, SOURCE) == set()


@pytest.mark.parametrize(
    ("summary", "invented"),
    [
        ("Accuracy rose to 86%.", "86"),
        ("The model beats Claude in tests.", "Claude"),
        ("OpenAI released GPT-7.", "7"),
        ("Tests began in October.", "October"),
        ("It is a Google-backed model.", "Google"),
        ("It was tested by 40 companies.", "40"),
    ],
)
def test_invented_facts_are_caught(summary, invented):
    assert invented in unsupported_facts(summary, SOURCE)


def test_odd_hyphens_and_spaces_are_replaced():
    assert plain_characters("GPT\u20116\u202fnow ") == "GPT-6 now"


# ── Matching answers to stories ─────────────────────────────────────────────


class Scripted:
    """An AI that always gives the same answer."""

    def __init__(self, answer):
        self.answer = answer

    def ask(self, purpose, instructions, content, answer, max_output):
        return answer.model_validate(self.answer)


def summary(number, headline="OpenAI released GPT-6.3", **changes):
    return {
        "number": number,
        "enough_information": True,
        "headline": headline,
        "summary": "It costs $1,200.50 a year.",
        "why_it_matters": "",
    } | changes


DRAFTS = [
    Draft(id=70, title="About cats", description="", sources="Blog", body="Cats are nice."),
    Draft(id=1, title="GPT-6.3", description="", sources="OpenAI", body=SOURCE),
]


def test_answers_are_matched_by_position_not_by_story_id():
    # Story 1 exists, but "number 1" means the first story in the batch.
    result = editor.summarize(DRAFTS, Scripted({"stories": [summary(2)]}))
    assert set(result) == {1}


def test_a_summary_attached_to_the_wrong_story_is_discarded():
    assert editor.summarize(DRAFTS, Scripted({"stories": [summary(1)]})) == {}


@pytest.mark.parametrize(
    "answer",
    [summary(3), summary(0), summary(2, enough_information=False), summary(2, summary=" ")],
)
def test_unusable_summaries_are_ignored(answer):
    assert editor.summarize(DRAFTS, Scripted({"stories": [answer]})) == {}


def test_judgements_are_kept_within_the_known_values():
    answer = {
        "number": 2,
        "about_ai": True,
        "impact": 14,
        "news_type": "gossip",
        "topics": ["agents", "agents", "made-up", "safety", "policy", "chips"],
        "companies": ["OpenAI", " "],
        "technical": False,
    }
    result = editor.judge(DRAFTS, Scripted({"stories": [answer, answer | {"number": 9}]}))
    assert set(result) == {1}
    assert result[1].impact == 10
    assert result[1].news_type == "report"
    assert result[1].topics == ["agents", "safety", "policy"]
    assert result[1].companies == ["OpenAI"]


# ── Scoring ─────────────────────────────────────────────────────────────────

LAB = Report("openai", SourceKind.LAB, 5)
PRESS = [Report(name, SourceKind.JOURNALISM, 4) for name in ("verge", "ars", "wired")]


def test_a_major_launch_with_coverage_is_big_news():
    assert importance(9, [LAB, *PRESS]) >= BIG_NEWS


def test_nobody_gets_big_news_alone_or_by_coverage_alone():
    assert importance(9, [LAB]) < BIG_NEWS
    assert importance(5, [LAB, *PRESS, Report("techmeme", SourceKind.JOURNALISM, 5, 2000)]) < (
        BIG_NEWS
    )


def test_more_evidence_raises_the_score():
    assert importance(6, PRESS[:1]) < importance(6, PRESS[:2]) < importance(6, PRESS)
    assert importance(6, [PRESS[0], PRESS[0]]) == importance(6, PRESS[:1])
    assert importance(6, [Report("verge", SourceKind.JOURNALISM, 4, 900)]) > importance(
        6, PRESS[:1]
    )


def test_one_company_with_several_blogs_counts_once():
    blogs = [Report(name, SourceKind.LAB, 5) for name in ("deepmind", "google-ai", "gemini")]
    assert importance(7, blogs) == importance(7, [LAB])


def test_scores_stay_between_0_and_100():
    everything = [LAB, *PRESS, Report("techmeme", SourceKind.JOURNALISM, 5, 10**6)]
    assert importance(10, everything) == 100
    assert importance(1, [Report("channel", SourceKind.VIDEO, 2)]) >= 0
