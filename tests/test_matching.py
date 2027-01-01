"""Checks that readers get what they asked for, and never what they blocked."""

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from lumin.db.models import Article, Preferences, Section, Source, SourceKind, Story, StoryStatus
from lumin.llm import LLMUnavailable, Tokens, UnusableAnswer
from lumin.matching import picker
from lumin.matching.__main__ import preview
from lumin.matching.blocking import is_blocked
from lumin.matching.names import mentions, named_in, with_related, without_repeats
from lumin.matching.picker import SEARCH_PREFIX, Period, pick, rank, shortlist
from lumin.matching.profile import Profile, describe, understand
from lumin.matching.shelf import Candidate, already_sent, load_candidates, load_trends
from lumin.readers import save_profile
from lumin.topics import TOPICS, TREND, listed
from tests.conftest import avoid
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

    def __init__(self, fits=None, avoided=(), default=8, wish=1, skip=(), effort=45):
        self.fits, self.avoided, self.default = fits or {}, avoided, default
        self.wish, self.skip = wish, skip  # one wish for all, or one per headline
        self.effort = effort  # output tokens per story
        self.requests, self.used = [], []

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
        lines = content.split("STORIES:\n")[1].splitlines()
        self.used.append(Tokens(purpose, 1000, self.effort * len(lines)))
        return answer.model_validate({"ratings": ratings})


class InTurn:
    """An AI that answers the first question like the first of these, and so on."""

    def __init__(self, *answers):
        self.answers, self.requests, self.used = list(answers), [], []

    def ask(self, purpose, instructions, content, answer, max_output):
        self.requests.append(content)
        current = self.answers.pop(0)
        given = current.ask(purpose, instructions, content, answer, max_output)
        self.used += current.used
        return given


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
            "avoided": [],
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
        avoided=[avoid("Tesla", "Tesla", "Optimus")],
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
    assert understand("  ", "\r\n", llm) == Profile()
    assert llm.calls == 0


def test_long_descriptions_fit_the_database():
    """Browsers send two characters for every new line."""
    profile = understand("a\r\n" * 700, "b" * 1200, Reading())
    assert len(profile.wants) == len(profile.avoids) == 1000
    assert "\r" not in profile.wants


def test_a_description_that_the_ai_cannot_handle_is_taken_as_it_is():
    """It isn't tried again, because that would use up the AI for everyone else."""
    profile = understand(
        "robot hands, new chips\n", "Elon Musk, tutorials;\nhorse races", Broken(UnusableAnswer())
    )
    assert profile.wishes == profile.interests == ("robot hands", "new chips")
    assert profile.blocked_news_types == ("how-to",)
    assert profile.blocked_terms[:3] == ("Elon Musk", "Musk", "xAI")
    assert profile.blocked_terms[-1] == "horse races"
    with pytest.raises(LLMUnavailable):
        understand("robots", "", Broken(LLMUnavailable()))


def test_blocked_beats_wanted():
    llm = Reading(
        topics=["policy", "chips"],
        companies=["Meta", "Nvidia"],
        news_types=["launch", "research"],
        avoided=[avoid("policy"), avoid("launches"), avoid("meta", "meta")],
    )
    profile = understand("policy, chips, Meta, Nvidia", "policy, launches and meta", llm)
    assert profile.topics == ("chips",)
    assert profile.companies == ("Nvidia",)
    assert profile.news_types == ("research",)
    assert profile.blocked_topics == ("policy",)
    assert profile.blocked_news_types == ("launch", "policy")  # "policy" is both


def test_nothing_is_blocked_unless_the_reader_avoids_something():
    llm = Reading(avoided=[avoid("policy"), avoid("Meta", "Meta")])
    profile = understand("chips", "", llm)
    assert profile.blocked_topics == profile.blocked_news_types == profile.blocked_terms == ()


def blocked_words(avoids, *avoided):
    return understand("", avoids, Reading(avoided=avoided)).blocked_terms


@pytest.mark.parametrize("avoids", ["AI", "news", "nothing", "None", "n/a", "-"])
def test_a_general_word_cannot_block_everything(avoids):
    assert blocked_words(avoids, avoid(avoids, avoids)) == ()


def test_the_ai_may_give_the_meaning_instead_of_the_short_name():
    llm = Reading(topics=["Robotics", "robotics", "gossip"])
    assert understand("robots", "", llm).topics == ("robotics",)


@pytest.mark.parametrize(
    ("thing", "topics", "news_types"),
    [
        ("tutorials", (), ("how-to",)),
        ("Opinion pieces", (), ("analysis",)),
        ("Courses and classes", (), ("course",)),
        ("anything about robots", ("robotics",), ()),
        ("business news", ("business",), ("business",)),
        ("AI research papers", ("research",), ("research",)),
        ("new laws", ("policy",), ("policy",)),
    ],
)
def test_whole_topics_and_kinds_of_news_can_be_blocked(thing, topics, news_types):
    profile = understand("", thing, Reading(avoided=[avoid(thing)]))
    assert (profile.blocked_topics, profile.blocked_news_types) == (topics, news_types)
    assert profile.blocked_terms == ()


@pytest.mark.parametrize(
    "thing", ["stock prices", "funding", "benchmarks", "job losses", "robot dogs", "privacy"]
)
def test_avoiding_a_part_does_not_hide_the_whole_topic(thing):
    """A real mistake: avoiding stock prices hid all news about business."""
    profile = understand("", thing, Reading(avoided=[avoid(thing)]))
    assert profile.blocked_topics == profile.blocked_news_types == ()
    assert profile.blocked_terms == (thing,)


def test_a_topic_is_blocked_even_if_the_ai_takes_its_name_apart():
    parts = [avoid("Chips"), avoid("data centers")]
    profile = understand("", "Chips and data centers\nGoogle", Reading(avoided=parts))
    assert profile.blocked_topics == ("chips",)


@pytest.mark.parametrize(
    "avoided",
    [
        [avoid("Elon Musk's companies", "Tesla", "SpaceX")],
        [avoid("Elon Musk's companies", "billionaire")],
        [avoid("Elon Musk's companies")],
        [avoid("companies of a billionaire")],
        [],
    ],
)
def test_a_name_that_the_reader_wrote_is_blocked_whatever_the_ai_says(avoided):
    """A real mistake: the AI sometimes left out xAI and Grok, and sometimes even Musk."""
    words = blocked_words("Elon Musk's companies", *avoided)
    assert words[:4] == ("Elon Musk", "Musk", "xAI", "Grok")
    assert {"Tesla", "Optimus", "SpaceX", "Neuralink"} < set(words)


def test_the_ai_can_only_add_names_that_lumin_does_not_know():
    """A real mistake: for "Meta", the AI also gave Google's products."""
    words = blocked_words("Meta", avoid("Meta", "Meta AI", "Gemini", "Google Waymo", "Scale AI"))
    assert words == ("Meta", "Llama", "Muse", "Facebook", "Instagram", "WhatsApp", "Scale AI")


@pytest.mark.parametrize(
    ("company", "given", "other_news"),
    [
        ("Elon Musk's companies", "Boring", "AI takes over the boring part of coding"),
        ("Amazon", "Prime", "The prime minister plans a law for AI"),
        ("Microsoft", "Teams", "Small teams build big models"),
        ("Meta", "FAIR", "A judge calls training on books fair use"),
        ("Google", "AI Products", "Ten AI products for the kitchen"),
        ("Tesla", "electric cars", "AI finds free chargers for electric cars"),
    ],
)
def test_the_ai_cannot_add_ordinary_words_as_names(company, given, other_news):
    """A real mistake: for Amazon, it gave "Prime"."""
    words = blocked_words(company, avoid(company, given, "The Boring Company", "iPhone"))
    assert not mentions(other_news, words)
    assert words[-2:] == ("The Boring Company", "iPhone")


@pytest.mark.parametrize(
    ("thing", "given", "blocked"),
    [
        ("ChatGPT tips", ["ChatGPT tips", "ChatGPT tricks"], ("ChatGPT tips", "ChatGPT tricks")),
        ("OpenAI drama", ["OpenAI", "OpenAI drama"], ("OpenAI drama",)),
        ("Tesla stock", ["Tesla", "stock price"], ("Tesla stock",)),
        ("Apple's rumors", ["Apple", "rumors"], ("Apple's rumors",)),
        ("Claude Code", [], ("Claude Code",)),
        ("Microsoft Copilot", ["Microsoft", "Copilot"], ("Copilot",)),
        ("GitHub Copilot", ["GitHub"], ("Copilot",)),
    ],
)
def test_avoiding_a_part_of_a_company_does_not_block_all_of_it(thing, given, blocked):
    """A real mistake: the AI gave "Tesla" for "Tesla stock"."""
    assert blocked_words(thing, avoid(thing, *given)) == blocked


@pytest.mark.parametrize("thing", ["apple", "Apple's products", "any AI news about Apple, please"])
def test_all_of_a_company_is_blocked(thing):
    assert blocked_words(thing, avoid(thing, "Apple", "iPhone")) == ("Apple", "Siri", "iPhone")


def test_a_whole_topic_needs_no_words():
    """A real mistake: avoiding courses also blocked "classes", and so everything world-class."""
    assert blocked_words("courses", avoid("courses", "courses", "classes")) == ()


def test_what_the_ai_cannot_place_is_blocked_in_the_readers_words():
    """A real mistake: "funding rounds" wasn't blocked, and wasn't in the list to check either."""
    words = blocked_words(
        "funding rounds, AI hype", avoid("funding  rounds"), avoid("AI hype", "AI", "news")
    )
    assert words == ("funding rounds", "AI hype")


# ── Names that belong together ──────────────────────────────────────────────


def test_known_names_get_their_usual_spelling():
    assert with_related(["XAI"]) == ["xAI", "Grok"]
    assert with_related(["Sidekick", "chatgpt"]) == ["Sidekick", "ChatGPT"]


def test_a_name_comes_with_what_belongs_to_it():
    assert with_related(["Robots", "xAI", "Grok"]) == ["Robots", "xAI", "Grok"]
    assert with_related(["Tesla", "Siri"]) == ["Tesla", "Optimus", "Autopilot", "Siri"]
    claude = ["Claude", "Opus", "Sonnet", "Haiku", "Fable"]
    assert with_related(["anthropic"]) == ["Anthropic", *claude]
    assert set(with_related(["Musk"])) == set(with_related(["Elon Musk"]))
    assert "Grok" in with_related(["Musk"])


def test_known_names_are_found_in_any_text():
    assert named_in("no openai, please, or zuckerberg's companies") == ["OpenAI", "Zuckerberg"]
    assert named_in("google gemini and tesla, autopilot") == ["Gemini", "Tesla", "Autopilot"]
    assert named_in("metadata and pineapples") == []


def test_words_that_another_one_finds_are_left_out():
    words = ["funding round", "funding", "Funding rounds", "deep fake", "deep-fake", "valuation"]
    assert without_repeats(words) == ["funding", "deep fake", "valuation"]
    names = ["Elon Musk", "Musk", "Tesla", "Tesla stock"]
    assert without_repeats(names) == ["Elon Musk", "Musk", "Tesla"]


def test_settings_survive_being_saved(session):
    subscriber = add_subscriber(session)
    llm = Reading(
        wishes=["robots"],
        interests=["robot hands"],
        topics=["robotics"],
        companies=["Nvidia"],
        news_types=["launch"],
        avoided=[avoid("Tesla", "Tesla"), avoid("regulation"), avoid("opinions")],
        technical="yes",
    )
    read = understand("robots", "Tesla, regulation, opinions", llm)
    profile = replace(read, big_news=False, trends=False)
    save_profile(session, subscriber, profile)
    session.expire_all()
    assert Profile.from_preferences(session.get(Preferences, subscriber.id)) == profile


def test_the_reader_is_told_what_was_understood():
    profile = Profile(
        interests=("robot hands",),
        topics=("chips",),
        blocked_news_types=("launch",),
        blocked_terms=("Tesla",),
        big_news=False,
        trends=False,
    )
    text = "\n".join(describe(profile))
    assert "You want: robot hands, Chips and data centers." in text
    assert "You'll never see: New products and models, Tesla." in text
    assert "Big news outside your interests: off." in text
    assert "Trending in AI: off." in text
    assert "Trending in AI: only what fits you." in describe(Profile())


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
        ("DALL·E draws a cat", "DALL-E"),
        ("Robots learn to walk", "robot"),
        ("(Meta) hires", "Meta"),
        ("A C++ helper", "C++"),
        ("x.AI raises money", "x.ai"),
        ("A lawsuit against a lab", "lawsuits"),
        ("A new funding round", "funding rounds"),
        ("A data breach", "data breaches"),
        ("Cryptocurrencies fall", "cryptocurrency"),
        ("A celebrity speaks", "celebrities"),
        ("One movie, made by AI", "movies"),
        ("An LLM writes", "LLMs"),
        ("Businesses use it", "business"),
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
        ("A larger context window", "Windows"),
        ("A robot arm", "arms"),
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


# ── Answers that leave something out ────────────────────────────────────────


def test_the_ai_is_asked_again_about_a_story_it_skipped():
    stories = [story(1, "Skipped", importance=60), story(2, "Good")]
    llm = InTurn(Rater(skip=["Skipped"]), Rater())
    assert headlines(pick(stories, CHIPS, DAILY, llm)) == ["Skipped", "Good"]
    assert "Skipped" in llm.requests[1]
    assert "Good" not in llm.requests[1]


def test_a_story_that_the_ai_skips_twice_is_not_sent():
    stories = [story(1, "Skipped", importance=90), story(2, "Good")]
    llm = Rater(skip=["Skipped"])
    assert headlines(pick(stories, CHIPS, DAILY, llm)) == ["Good"]
    assert len(llm.requests) == 2


def test_an_answer_that_is_far_too_short_is_asked_for_again():
    """A real one had 21 tokens per story, and missed what other answers to it had found."""
    stories = [story(1, "Good"), story(2, "Poor")]
    careless = Rater({"Good": 2, "Poor": 9}, effort=21)
    llm = InTurn(careless, Rater({"Good": 9, "Poor": 2}))
    assert headlines(pick(stories, CHIPS, DAILY, llm)) == ["Good"]


def test_a_complete_answer_is_not_asked_for_again():
    llm = Rater(effort=34)  # the shortest one that was fine
    pick([story(1), story(2)], CHIPS, DAILY, llm, [trend(3)])
    assert len(llm.requests) == 1


@pytest.mark.parametrize("problem", [LLMUnavailable("limit"), UnusableAnswer("bad JSON")])
def test_half_an_answer_is_better_than_none(problem):
    stories = [story(1, "Skipped"), story(2, "Good")]
    llm = InTurn(Rater(skip=["Skipped"]), Broken(problem))
    picks = pick(stories, CHIPS, DAILY, llm, must_use_ai=True)
    assert headlines(picks) == ["Good"]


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


def test_trends_can_be_turned_off():
    reader = replace(CURIOUS, trends=False)
    for llm in (Rater(), None):
        picks = pick([story(1, importance=80)], reader, DAILY, llm, [trend(2), trend(3)])
        assert Section.TRENDING not in {item.section for item in picks}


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
