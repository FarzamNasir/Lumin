"""Checks that readers get what they asked for, and never what they blocked."""

import random
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from lumin.db.models import Article, Preferences, Section, Source, SourceKind, Story, StoryStatus
from lumin.llm import LLMUnavailable, UnusableAnswer
from lumin.matching import picker
from lumin.matching.__main__ import preview
from lumin.matching.blocking import is_blocked, mentions
from lumin.matching.names import with_related
from lumin.matching.picker import SEARCH_PREFIX, Period, pick, rank, shortlist
from lumin.matching.profile import Profile, describe, understand
from lumin.matching.shelf import Candidate, already_sent, load_candidates, load_trends
from lumin.topics import TOPICS, TREND, listed
from tests.test_database import SLOT, add_issue, add_subscriber, send

NOW = datetime(2027, 1, 8, 3, tzinfo=UTC)
DAILY = Period(NOW - timedelta(days=1), NOW, limit=6)
WEEKLY = Period(NOW - timedelta(days=7), NOW, limit=10, weekly=True)


def direction(axis: int, similarity: float = 1.0, other: int = 383) -> np.ndarray:
    """A vector with this similarity to the given axis."""
    vector = np.zeros(384, dtype=np.float32)
    vector[other] = (1 - similarity**2) ** 0.5
    vector[axis] = similarity
    return vector


def story(id: int, headline: str = "", **changes) -> Candidate:
    """By default, every story is about something different and nobody's interest."""
    values = {
        "headline": headline or f"Story {id}",
        "url": f"https://example.com/{id}",
        "importance": 50,
        "ready_at": NOW - timedelta(hours=5),
        "embedding": direction(100 + id),
    }
    return Candidate(id=id, **(values | changes))


@pytest.fixture(autouse=True)
def interests(monkeypatch):
    """Interest number n points along axis n, so tests can place stories near it."""
    axes: dict[str, int] = {}

    def embed(texts):
        assert all(text.startswith(SEARCH_PREFIX) for text in texts)
        return np.stack([direction(axes.setdefault(text, len(axes))) for text in texts])

    monkeypatch.setattr(picker, "embed", embed)


class Rater:
    """An AI that rates each story by its headline. Anything not listed gets `default`."""

    def __init__(self, fits=None, avoided=(), default=8, wish=1, skip=()):
        self.fits, self.avoided, self.default = fits or {}, avoided, default
        self.wish, self.skip = wish, skip  # one wish for all, or one per headline
        self.requests = []

    def ask(self, purpose, instructions, content, answer, max_output):
        self.requests.append(content)
        ratings = []
        for line in content.split("STORIES:\n")[1].splitlines():
            number, _, _, headline, _ = line.split(" | ")
            if headline not in self.skip:
                ratings.append(
                    {
                        "number": int(number),
                        "wish": self.wish.get(headline, 0)
                        if isinstance(self.wish, dict)
                        else self.wish,
                        "avoided": "gloom" if headline in self.avoided else "none",
                        "fit": self.fits.get(headline, self.default),
                    }
                )
        return answer.model_validate({"ratings": ratings})


class Broken:
    def __init__(self, problem):
        self.problem = problem

    def ask(self, *_):
        raise self.problem


def headlines(picks, section=None):
    return [item.story.headline for item in picks if section in (None, item.section)]


# ── Understanding a reader ──────────────────────────────────────────────────


class Reading:
    """An AI that reads a description in a scripted way."""

    def __init__(self, **answer):
        self.answer = {
            "wishes": [],
            "interests": [],
            "topics": [],
            "companies": [],
            "news_types": [],
            "blocked_topics": [],
            "blocked_news_types": [],
            "blocked_terms": [],
            "technical": "unspecified",
        } | answer
        self.calls = 0

    def ask(self, purpose, instructions, content, answer, max_output):
        self.calls += 1
        return answer.model_validate(self.answer)


def test_a_description_becomes_settings():
    llm = Reading(
        wishes=["news about robot hands"],
        interests=["robot  hands", "Robot hands"],
        topics=["robotics", "cooking"],
        news_types=["launch", "gossip"],
        blocked_terms=["Tesla", "Optimus"],
        technical="No",
    )
    profile = understand(" robot hands ", "Tesla", llm)
    assert profile.wants == "robot hands"
    assert profile.wishes == profile.asks_for == ("news about robot hands",)
    assert profile.interests == ("Robot hands",)
    assert profile.topics == ("robotics",)  # "cooking" isn't one of our topics
    assert profile.news_types == ("launch",)
    assert profile.blocked_terms == ("Tesla", "Optimus", "Autopilot")
    assert profile.prefers_technical is False
    assert not profile.is_open


def test_an_empty_description_needs_no_ai():
    llm = Reading()
    profile = understand("  ", "", llm, big_news=False)
    assert llm.calls == 0
    assert profile.is_open
    assert profile.big_news is False


def test_blocked_beats_wanted():
    llm = Reading(
        topics=["policy", "chips"],
        companies=["Meta", "Nvidia"],
        news_types=["launch", "research"],
        blocked_topics=["policy"],
        blocked_news_types=["launch", "gossip"],
        blocked_terms=["meta"],
    )
    profile = understand("policy, chips, Meta, Nvidia", "policy and Meta", llm)
    assert profile.topics == ("chips",)
    assert profile.companies == ("Nvidia",)
    assert profile.news_types == ("research",)
    assert profile.blocked_news_types == ("launch",)


def test_nothing_is_blocked_unless_the_reader_avoids_something():
    llm = Reading(blocked_topics=["policy"], blocked_news_types=["launch"], blocked_terms=["Meta"])
    profile = understand("chips", "", llm)
    assert profile.blocked_topics == profile.blocked_news_types == profile.blocked_terms == ()


def test_a_general_word_cannot_block_everything():
    profile = understand("", "AI hype", Reading(blocked_terms=["AI", "news", "AI hype"]))
    assert profile.blocked_terms == ("AI hype",)


def test_blocking_a_name_blocks_what_belongs_to_it():
    """A real mistake: blocking Elon Musk's companies left out Grok."""
    terms = understand("", "Elon Musk", Reading(blocked_terms=["Elon Musk"])).blocked_terms
    assert {"Musk", "xAI", "Grok", "Tesla", "Optimus", "SpaceX"} < set(terms)
    assert with_related(["Robots", "xAI", "Grok"]) == ["Robots", "xAI", "Grok"]


def test_settings_survive_being_saved(session):
    subscriber = add_subscriber(session)
    llm = Reading(
        wishes=["robots"],
        interests=["robot hands"],
        topics=["robotics"],
        companies=["Nvidia"],
        news_types=["launch"],
        blocked_topics=["policy"],
        blocked_news_types=["analysis"],
        blocked_terms=["Tesla"],
        technical="yes",
    )
    profile = understand("robots", "Tesla, policy", llm, big_news=False)
    fields = vars(profile) | {k: list(v) for k, v in vars(profile).items() if type(v) is tuple}
    session.add(Preferences(subscriber_id=subscriber.id, **fields))
    session.flush()
    session.expire_all()
    assert Profile.from_preferences(session.get(Preferences, subscriber.id)) == profile


def test_the_reader_is_told_what_was_understood():
    profile = Profile(
        interests=("robot hands",),
        topics=("chips",),
        blocked_news_types=("launch",),
        blocked_terms=("Tesla",),
        big_news=False,
    )
    text = "\n".join(describe(profile))
    assert "You want: robot hands, Chips and data centers." in text
    assert "You'll never see: New products and models, Tesla." in text
    assert "Big news outside your interests: off." in text


# ── Blocking ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("TESLA opens a factory", "Tesla"),
        ("Tesla's robots", "tesla"),
        ("Tesla’s robots", "Tesla"),
        ("New deep-fake rules", "deep fake"),
        ("New deepfakes appear", "deep fake"),
        ("New deep fake rules", "deep-fake"),
        ("Robots learn to walk", "robot"),
        ("(Meta) hires", "Meta"),
        ("A C++ helper", "C++"),
        ("x.AI raises money", "x.ai"),
    ],
)
def test_blocked_words_are_found(text, term):
    assert mentions(text, [term])


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("A metadata standard", "Meta"),
        ("An alarm sounded", "Arm"),
        ("The crypt was opened", "crypto"),
        ("Nothing here", "Tesla"),
        ("xzAI raises money", "x.ai"),
        ("Anything", "--"),
    ],
)
def test_other_words_are_left_alone(text, term):
    assert not mentions(text, [term])


@pytest.mark.parametrize(
    "changes",
    [
        {"headline": "Tesla shows a robot"},
        {"summary": "Made by Tesla."},
        {"why_it_matters": "It competes with Tesla."},
        {"companies": ("Tesla",)},
        {"sources": ("Tesla",)},
        {"original_titles": ("A robot", "Tesla did it")},
    ],
)
def test_a_blocked_word_is_found_anywhere_in_a_story(changes):
    assert is_blocked(story(1, **changes), Profile(blocked_terms=("Tesla",)))
    assert not is_blocked(story(1, **changes), Profile(blocked_terms=("Nvidia",)))


def test_a_blocked_topic_is_found():
    assert is_blocked(story(1, topics=("chips", "policy")), Profile(blocked_topics=("policy",)))
    assert not is_blocked(story(1, topics=("chips",)), Profile(blocked_topics=("policy",)))


def test_a_blocked_kind_of_news_is_found():
    """A real mistake: a reader who avoids product launches was sent one."""
    no_launches = Profile(blocked_news_types=("launch",))
    assert is_blocked(story(1, news_type="launch"), no_launches)
    assert not is_blocked(story(1, news_type="research"), no_launches)


def random_story(id: int, chance: random.Random) -> Candidate:
    words = ["Tesla", "Optimus", "crypto-coin", *(f"word{number}" for number in range(17))]
    phrase = lambda: " ".join(chance.sample(words, 2))  # noqa: E731
    return story(
        id,
        f"{phrase()} {id}",
        summary=phrase(),
        importance=chance.randint(20, 100),
        topics=tuple(chance.sample(list(TOPICS), 2)),
        companies=(chance.choice(["Tesla", *(f"Company {number}" for number in range(9))]),),
        original_titles=(phrase(),),
        embedding=direction(0, chance.uniform(0.5, 1), other=100 + id),
    )


@pytest.mark.parametrize("llm", [Rater(default=10), Broken(LLMUnavailable("down")), None])
def test_blocked_things_never_appear(llm):
    """Even when the AI loves every story, and even as big news."""
    chance = random.Random(7)  # noqa: S311
    delivered = 0
    for _ in range(150):
        stories = [random_story(id, chance) for id in range(40)]
        profile = Profile(
            interests=("robot hands",),
            topics=tuple(chance.sample(list(TOPICS), 4)),
            companies=("Tesla",),
            blocked_topics=("policy",),
            blocked_terms=("Tesla", "Optimus", "crypto coin"),
        )
        for item in pick(stories, profile, chance.choice([DAILY, WEEKLY]), llm):
            delivered += 1
            seen = repr(item.story).lower() + item.reason.lower()
            assert not any(word in seen for word in ("tesla", "optimus", "crypto"))
            assert "policy" not in item.story.topics
    assert delivered > 500  # otherwise this test would prove nothing


def test_the_ai_never_sees_blocked_stories():
    llm = Rater()
    pick(
        [story(1, "Tesla robot"), story(2, "A chip")], Profile(blocked_terms=("Tesla",)), DAILY, llm
    )
    assert "Tesla robot" not in llm.requests[0]
    assert "A chip" in llm.requests[0]


# ── Ranking ─────────────────────────────────────────────────────────────────


def test_a_specific_interest_finds_its_story():
    """One narrow wish isn't watered down by the reader's other wishes."""
    profile = Profile(interests=("robot hands", "protein folding"))
    stories = [
        story(1, "Proteins", importance=35, embedding=direction(1, 0.9)),
        story(2, "Unrelated", importance=60, embedding=direction(1, 0.6)),
        story(3, "Hands", importance=35, embedding=direction(0, 0.88)),
    ]
    order = [item.story.headline for item in rank(stories, profile, DAILY)]
    assert order == ["Proteins", "Hands", "Unrelated"]


@pytest.mark.parametrize(
    ("profile", "better"),
    [
        (Profile(topics=("chips",)), {"topics": ("chips",)}),
        (Profile(companies=("Nvidia",)), {"companies": ("Nvidia",)}),
        (Profile(companies=("Nvidia",)), {"headline": "Nvidia's new plan"}),
        (Profile(news_types=("launch",)), {"news_type": "launch"}),
        (Profile(topics=("chips",), prefers_technical=False), {"topics": ("chips",)}),
        (Profile(), {"importance": 51}),
        (Profile(), {"ready_at": NOW - timedelta(hours=1)}),
    ],
)
def test_what_moves_a_story_up(profile, better):
    plain = story(
        1, technical=True, topics=("chips",) if profile.prefers_technical is False else ()
    )
    ranked = rank([plain, story(2, **better)], profile, DAILY)
    assert ranked[0].story.id == 2
    assert ranked[0].rank > ranked[1].rank


def test_weekly_issues_favour_importance():
    profile = Profile(topics=("chips",))
    stories = [
        story(1, "Matches", topics=("chips",), importance=40),
        story(2, "Matters", importance=84),
    ]
    assert rank(stories, profile, DAILY)[0].story.headline == "Matches"
    assert rank(stories, profile, WEEKLY)[0].story.headline == "Matters"


def test_weekly_issues_ignore_the_day():
    old, new = NOW - timedelta(days=6), NOW
    ranked = rank([story(1, ready_at=old), story(2, ready_at=new)], Profile(), WEEKLY)
    assert ranked[0].rank == ranked[1].rank


def test_the_shortlist_keeps_close_matches_and_the_top_news():
    profile = Profile(interests=("protein folding",), topics=("chips",))
    common = [story(id, topics=("chips",), importance=40) for id in range(40)]
    small = story(50, "Proteins", importance=5, embedding=direction(0, 0.79))
    top = [story(60 + id, f"Top {id}", importance=74 - id) for id in range(7)]
    listed = [
        item.story.headline for item in shortlist(rank([*common, small, *top], profile, DAILY))
    ]
    assert len(listed) == picker.SHORTLIST + 1 + picker.TOP_NEWS
    assert {"Proteins", "Top 0", "Top 4"} < set(listed)
    assert "Top 5" not in listed


# ── Choosing ────────────────────────────────────────────────────────────────

CHIPS = Profile(wants="chips", wishes=("chips",), topics=("chips",))
CAREFUL = Profile(wants="chips", avoids="gloomy stories", wishes=("chips",), topics=("chips",))


def test_only_good_matches_are_sent():
    llm = Rater({"Good": 6, "Weak": 5})
    picks = pick([story(1, "Good"), story(2, "Weak")], CHIPS, DAILY, llm)
    assert headlines(picks) == ["Good"]
    assert picks[0].reason == "You asked for chips"


def test_a_short_issue_is_better_than_a_padded_one():
    assert pick([story(id) for id in range(20)], CHIPS, DAILY, Rater(default=3)) == []
    assert pick([], CHIPS, DAILY, Rater()) == []


def test_the_best_match_comes_first_and_the_limit_holds():
    stories = [story(id, importance=50) for id in range(12)]
    picks = pick(stories, CHIPS, DAILY, Rater({"Story 7": 10}, default=7))
    assert len(picks) == DAILY.limit
    assert picks[0].story.id == 7
    scores = [item.score for item in picks]
    assert scores == sorted(scores, reverse=True)
    assert all(0 <= score <= 100 for score in scores)


def test_the_same_news_is_not_shown_twice():
    first = story(1, "First", importance=60, embedding=direction(5))
    again = story(2, "Again", importance=55, embedding=direction(5, 0.9))
    other = story(3, "Other", embedding=direction(5, 0.8, other=300))
    assert headlines(pick([first, again, other], CHIPS, DAILY, Rater())) == ["First", "Other"]


def test_big_news_does_not_repeat_a_chosen_story():
    chosen = story(1, "Chosen", importance=80, embedding=direction(5))
    again = story(2, "Again", importance=95, embedding=direction(5, 0.9))
    picks = pick([chosen, again], CHIPS, DAILY, Rater({"Again": 2}))
    assert headlines(picks) == ["Chosen"]


def test_one_company_cannot_fill_an_issue():
    stories = [story(id, companies=("OpenAI",), importance=60) for id in range(5)]
    stories.append(story(9, "Someone else"))
    picks = pick(stories, CHIPS, DAILY, Rater())
    assert len(picks) == picker.MAX_PER_COMPANY + 1
    fan = Profile(wants="OpenAI", companies=("OpenAI",))
    assert len(pick(stories, fan, DAILY, Rater())) == 6


def test_a_story_must_meet_one_of_the_readers_wishes():
    """A real mistake: an investor got safety stories, because those were important."""
    stories = [story(1, "Chip"), story(2, "Off topic", importance=74)]
    for nothing in (0, 9, -1):
        llm = Rater(wish={"Chip": 1, "Off topic": nothing}, default=9)
        assert headlines(pick(stories, CHIPS, DAILY, llm)) == ["Chip"]


def test_an_issue_covers_several_wishes():
    curious = Profile(wants="x", wishes=("models", "laws"))
    models = [story(id, f"Model {id}", importance=60 - id) for id in range(8)]
    llm = Rater(wish={"A law": 2} | {item.headline: 1 for item in models})
    picks = pick([*models, story(9, "A law", importance=30)], curious, DAILY, llm)
    assert "A law" in headlines(picks)
    assert headlines(picks)[0] == "Model 0"
    # But variety never brings in something much worse.
    llm.fits = {"A law": 6} | {item.headline: 10 for item in models}
    picks = pick([*models, story(9, "A law", importance=0)], curious, DAILY, llm)
    assert "A law" not in headlines(picks)


# ── Big news ────────────────────────────────────────────────────────────────

BIG = [story(id, f"Big {id}", importance=75 + id) for id in range(4)]


def test_at_most_two_big_stories_are_added():
    picks = pick([*BIG, story(9, "Nearly", importance=74)], CHIPS, DAILY, Rater(default=2))
    assert headlines(picks, Section.BIG_NEWS) == ["Big 3", "Big 2"]
    assert headlines(picks, Section.PERSONAL) == []


def test_big_news_comes_on_top_of_a_full_issue():
    good = [story(20 + id, f"Good {id}") for id in range(8)]
    fits = {f"Big {id}": 1 for id in range(4)}
    picks = pick([*BIG, *good], CHIPS, DAILY, Rater(fits))
    assert [item.section for item in picks] == [Section.PERSONAL] * 6 + [Section.BIG_NEWS] * 2


def test_big_news_can_be_turned_off():
    off = Profile(wants="chips", topics=("chips",), big_news=False)
    assert pick(BIG, off, DAILY, Rater(default=2)) == []


def test_big_news_the_reader_does_not_want_is_left_out():
    llm = Rater(default=2, avoided=["Big 3"])
    assert headlines(pick(BIG, CAREFUL, DAILY, llm)) == ["Big 2", "Big 1"]


def test_an_avoided_story_is_dropped_however_well_it_fits():
    stories = [story(1, "Bad"), story(2, "Good")]
    assert headlines(pick(stories, CAREFUL, DAILY, Rater(avoided=["Bad"]))) == ["Good"]
    # The AI can't invent something to avoid for a reader who avoids nothing.
    assert len(pick(stories, CHIPS, DAILY, Rater(avoided=["Bad"]))) == 2


def test_a_story_the_ai_skipped_is_not_sent():
    stories = [story(1, "Skipped", importance=90), story(2, "Good")]
    assert headlines(pick(stories, CHIPS, DAILY, Rater(skip=["Skipped"]))) == ["Good"]


# ── Without the AI ──────────────────────────────────────────────────────────

DOWN = [None, Broken(LLMUnavailable("limit")), Broken(UnusableAnswer("bad JSON"))]


@pytest.mark.parametrize("llm", DOWN)
def test_readers_still_get_clear_matches_without_the_ai(llm):
    profile = Profile(wants="x", interests=("loops",), topics=("chips",), companies=("Nvidia",))
    stories = [
        story(1, "Clear", topics=("chips",), embedding=direction(0, 0.8)),
        story(2, "Followed", topics=("chips",), companies=("Nvidia",)),
        story(3, "Only the topic", importance=44, topics=("chips",)),
        story(6, "Loosely", importance=44, topics=("chips",), embedding=direction(0, 0.69)),
        story(7, "Important and on topic", importance=45, topics=("chips",)),
        story(4, "Unrelated"),
        story(5, "Huge", importance=90),
    ]
    picks = pick(stories, profile, DAILY, llm)
    assert set(headlines(picks, Section.PERSONAL)) == {
        "Clear",
        "Followed",
        "Important and on topic",
    }
    assert headlines(picks, Section.BIG_NEWS) == ["Huge"]
    reasons = {item.story.headline: item.reason for item in picks}
    assert reasons["Clear"] == "You're interested in Chips and data centers"
    assert reasons["Followed"] == "You follow Nvidia"


def test_without_the_ai_careful_readers_get_no_uninvited_stories():
    """Nothing can check a wish like "no gloomy stories" then, so big news waits."""
    assert pick(BIG, CAREFUL, DAILY, None) == []
    assert headlines(pick(BIG, CAREFUL, DAILY, Rater(default=2))) == ["Big 3", "Big 2"]


def test_a_reader_without_wishes_gets_the_most_important_news():
    stories = [*BIG, story(9, "Small", importance=44)]
    assert headlines(pick(stories, Profile(), DAILY, None)) == ["Big 3", "Big 2", "Big 1", "Big 0"]


# ── Reasons ─────────────────────────────────────────────────────────────────


def test_a_reason_names_the_readers_own_wish():
    reader = Profile(wants="x", wishes=("new robot models", "laws about chips"))
    llm = Rater(wish={"Robot": 1, "Law": 2})
    picks = pick([story(1, "Robot"), story(2, "Law")], reader, DAILY, llm)
    assert {item.story.headline: item.reason for item in picks} == {
        "Robot": "You asked for new robot models",
        "Law": "You asked for laws about chips",
    }


def test_settings_count_as_wishes_for_a_reader_who_wrote_nothing():
    ticked = Profile(topics=("chips",), companies=("Nvidia",))
    llm = Rater(wish=2)
    [picked] = pick([story(1)], ticked, DAILY, llm)
    assert picked.reason == "You asked for Nvidia"
    assert "1. Chips and data centers\n2. Nvidia" in llm.requests[0]


def test_a_reader_who_asked_for_nothing_is_not_told_that_they_did():
    [picked] = pick([story(1)], Profile(), DAILY, Rater())
    assert picked.reason == "Important AI news"


# ── Trends ──────────────────────────────────────────────────────────────────


def trend(id: int, headline: str = "", **changes) -> Candidate:
    sources = changes.pop("sources", ("X", "GitHub"))
    return story(id, headline or f"Trend {id}", news_type=TREND, sources=sources, **changes)


CURIOUS = Profile(wants="x", wishes=("anything new",))


def test_trends_come_last_and_say_where_people_talk():
    picks = pick([story(1, "Mine"), BIG[3]], CURIOUS, DAILY, Rater({"Big 3": 1}), [trend(2, "T")])
    assert [item.section for item in picks] == [
        Section.PERSONAL,
        Section.BIG_NEWS,
        Section.TRENDING,
    ]
    assert picks[-1].reason == "Talked about on GitHub and X"


def test_the_best_fitting_trends_are_chosen_up_to_a_limit():
    trends = [trend(n, f"T{n}") for n in range(10, 17)]
    llm = Rater({"T10": 4, "T11": 5, "T12": 9, "T13": 6, "T14": 7})
    picks = pick([story(1)], CURIOUS, DAILY, llm, trends)
    assert headlines(picks, Section.TRENDING) == ["T12", "T15", "T16"]
    assert len(headlines(pick([story(1)], CURIOUS, WEEKLY, llm, trends), Section.TRENDING)) == 5
    assert "T10" not in headlines(picks)
    assert "10 | TRENDING" not in llm.requests[0]
    assert "2 | TRENDING | " in llm.requests[0]


def test_trends_alone_never_make_an_issue():
    assert pick([], CURIOUS, DAILY, Rater(), [trend(1)]) == []
    assert pick([story(2, "Poor")], CURIOUS, DAILY, Rater({"Poor": 1}), [trend(1)]) == []


def test_a_trend_does_not_repeat_a_chosen_story():
    same = trend(2, embedding=story(1).embedding)
    assert headlines(pick([story(1)], CURIOUS, DAILY, Rater(), [same])) == ["Story 1"]
    twins = [trend(3), trend(4, embedding=story(3).embedding)]
    assert len(pick([story(1)], CURIOUS, DAILY, Rater(), twins)) == 2


@pytest.mark.parametrize("llm", [Rater(), None])
def test_blocked_trends_never_appear(llm):
    reader = Profile(blocked_topics=("chips",), blocked_terms=("Globex",))
    trends = [
        trend(2, topics=("chips",)),
        trend(3, companies=("Globex",)),
        trend(4, "Loops by Globex"),
        trend(5, original_titles=("Globex loves loops",)),
        trend(6, "Fine"),
    ]
    picks = pick([story(1, importance=80)], reader, DAILY, llm, trends)
    assert headlines(picks, Section.TRENDING) == ["Fine"]


def test_an_avoided_trend_is_dropped():
    llm = Rater(avoided=("Gloomy",))
    picks = pick([story(1)], CAREFUL, DAILY, llm, [trend(2, "Gloomy"), trend(3, "Fine")])
    assert headlines(picks, Section.TRENDING) == ["Fine"]


def test_blocking_the_owner_of_a_place_does_not_hide_every_trend():
    reader = Profile(blocked_terms=tuple(with_related(["Microsoft"])))
    [_, shown] = pick([story(1, importance=80)], reader, DAILY, Rater(), [trend(2)])
    assert shown.reason == "Talked about on X"
    [_, shown] = pick([story(1)], reader, DAILY, Rater(), [trend(2, sources=("GitHub",))])
    assert shown.reason == "Trending in AI"


def test_without_the_ai_only_trends_on_the_readers_topics_are_added():
    reader = Profile(wants="x", topics=("chips",))
    trends = [trend(2, "Mine", topics=("chips",)), trend(3, "Other", topics=("robotics",))]
    mine = story(1, topics=("chips",))
    assert headlines(pick([mine], reader, DAILY, None, trends), Section.TRENDING) == ["Mine"]
    careful = Profile(wants="x", avoids="gloom", topics=("chips",), interests=("loops",))
    close = story(1, topics=("chips",), embedding=direction(0, 0.9))
    assert headlines(pick([close], careful, DAILY, None, trends)) == ["Story 1"]


def test_a_list_reads_like_a_sentence():
    assert listed(["X"]) == "X"
    assert listed(["X", "GitHub", "Reddit"]) == "X, GitHub and Reddit"


# ── Reading the shelf ───────────────────────────────────────────────────────


def save(session, headline, hours_ago, **changes) -> Story:
    values = {
        "headline": headline,
        "url": "https://example.com/a",
        "status": StoryStatus.READY,
        "importance": 50,
        "embedding": direction(3),
        "ready_at": NOW - timedelta(hours=hours_ago),
    }
    saved = Story(**(values | changes))
    session.add(saved)
    session.flush()
    return saved


def load(session, sent=frozenset()):
    return load_candidates(session, DAILY.covers_from, DAILY.covers_until, sent)


def test_only_ready_stories_from_the_period_are_read(session):
    save(session, "Now", 1)
    save(session, "First seen long ago, ready now", 2, first_seen_at=NOW - timedelta(days=9))
    save(session, "Yesterday's", 25)
    save(session, "Too new", -1)
    save(session, "Rejected", 1, status=StoryStatus.REJECTED)
    save(session, "Waiting", 1, status=StoryStatus.NEW, importance=None)
    assert {s.headline for s in load(session)} == {"Now", "First seen long ago, ready now"}


def test_every_story_belongs_to_exactly_one_period(session):
    edge = save(session, "On the edge", 24)
    before = load_candidates(session, DAILY.covers_from - timedelta(days=1), DAILY.covers_from)
    assert [s.id for s in before] == [edge.id]
    assert load(session) == []


def test_a_story_that_became_big_later_is_not_missed(session):
    save(session, "Grew", 40, importance=80)
    save(session, "Long gone", 80, importance=80)
    assert [s.headline for s in load(session)] == ["Grew"]


def test_a_reader_does_not_get_a_story_again(session):
    subscriber, other = add_subscriber(session), add_subscriber(session, email="b@example.com")
    first, second = save(session, "First", 1), save(session, "Second", 1)
    issue = add_issue(session, subscriber, SLOT)
    send(session, issue, first)

    sent = already_sent(session, subscriber.id)
    assert [s.id for s in load(session, sent)] == [second.id]
    assert len(load(session, already_sent(session, other.id))) == 2

    first.revision = 2  # a major development
    session.flush()
    assert len(load(session, sent)) == 2


def test_trends_are_kept_apart_from_news_and_stay_current_for_longer(session):
    save(session, "News", 1)
    save(session, "New", 1, news_type=TREND)
    recent = save(session, "From two days ago", 50, news_type=TREND, importance=60)
    save(session, "Old", 80, news_type=TREND)
    save(session, "Big trend", 30, news_type=TREND, importance=90, embedding=None)
    assert [s.headline for s in load(session)] == ["News"]

    def trends(period, sent=frozenset()):
        found = load_trends(session, period.covers_from, period.covers_until, sent)
        return [t.headline for t in found]

    assert trends(DAILY) == ["From two days ago", "New"]
    assert trends(DAILY, {(recent.id, 1)}) == ["New"]
    assert trends(WEEKLY) == ["From two days ago", "New", "Old"]


def test_a_story_comes_with_its_coverage(session):
    saved = save(session, "A robot", 1, topics=["robotics"], companies=["Acme"], technical=True)
    for number, name in enumerate(("Lab", "Press")):
        source = Source(
            slug=name, name=name, kind=SourceKind.LAB, fetcher="rss", url="https://x.test", trust=5
        )
        session.add(source)
        session.flush()
        for part in range(2):
            session.add(
                Article(
                    source_id=source.id,
                    story_id=saved.id,
                    url=f"https://x.test/{number}/{part}",
                    title=f"{name} {part}",
                )
            )
    session.flush()
    [loaded] = load(session)
    assert loaded.sources == ("Lab", "Press")
    assert set(loaded.original_titles) == {"Lab 0", "Lab 1", "Press 0", "Press 1"}
    assert (loaded.topics, loaded.companies, loaded.technical) == (("robotics",), ("Acme",), True)


def test_the_preview_shows_everything_a_reader_would_see():
    profile = Profile(topics=("chips",))
    stories = [
        story(1, "Mine", summary="A new chip."),
        story(2, "Big", importance=90),
    ]
    text = preview(profile, pick(stories, profile, DAILY, Rater({"Big": 1}), [trend(3)]))
    for expected in (
        "FOR YOU",
        "ALSO BIG IN AI",
        "TRENDING IN AI",
        "Trend 3",
        "Mine",
        "A new chip.",
        "Why you got this: ",
    ):
        assert expected in text
    assert "no email would be sent" in preview(profile, [])
