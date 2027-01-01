"""Finds the stories that are closest to what a reader wants, for a quick preview.

The jobs use a similarity model for this, but it's too heavy for the website. Here, shared
words and topics decide which stories the AI gets to see. The AI makes the real choice.
"""

import math
import re
from collections import Counter
from collections.abc import Sequence

from lumin.matching.profile import Profile
from lumin.matching.shelf import Candidate
from lumin.topics import NEWS_TYPES, TOPICS

LIMIT = 16
ALWAYS = 3  # the most important ones, for broad wishes such as "major news"

COMMON = set(
    "the and for with from that this how what when who why are was not but about into over new "
    "news latest any all more most some their they them its his her our your you want like things "
    "stuff something anything everything related especially interested also very really just only "
    "can could would should will have has get use used using make made".split()
)


def closest(stories: Sequence[Candidate], profile: Profile, limit: int = LIMIT) -> list[Candidate]:
    """The best stories by words, topics and importance. On three days of real news, these had
    13 of the 14 stories that the similarity model puts first."""
    phrases = [_stems(phrase) for phrase in {*profile.asks_for, *profile.interests}]
    stems = [_stems(_about(story)) for story in stories]
    known = Counter(stem for found in stems for stem in found)

    def closeness(place: int) -> float:
        # A word that few stories have says more than one that is everywhere.
        words = (
            sum(math.log(1 + len(stories) / known[stem]) for stem in _shared(phrase, stems[place]))
            for phrase in phrases
        )
        same_topics = len(set(profile.topics) & set(stories[place].topics))
        return max(words, default=0) + 2 * same_topics + stories[place].importance / 25

    by_closeness = sorted(range(len(stories)), key=lambda place: -closeness(place))
    by_importance = sorted(range(len(stories)), key=lambda place: -stories[place].importance)
    chosen = dict.fromkeys([*by_importance[:ALWAYS], *by_closeness])
    return [stories[place] for place in list(chosen)[:limit]]


def _about(story: Candidate) -> str:
    labels = [TOPICS[topic] for topic in story.topics if topic in TOPICS]
    kind = NEWS_TYPES.get(story.news_type, "")
    return " ".join([story.headline, story.summary, *story.companies, *labels, kind])


def _stems(text: str) -> set[str]:
    words = re.findall(r"\w+", text.casefold())
    return {_stem(word) for word in words if len(word) > 2 and word not in COMMON}


def _stem(word: str) -> str:
    """The start of a word, without the most common endings: "robots" and "coding" become
    "robot" and "cod"."""
    for ending in ("ings", "ing", "ies", "ers", "er", "ed", "es", "s", "e", "y"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[: -len(ending)]
    return word


def _shared(asked: set[str], stems: set[str]) -> set[str]:
    """The stems that match one that was asked for: "robot" also matches "robotic"."""
    found = asked & stems
    long = [stem for stem in asked if len(stem) >= 4]
    for stem in stems - found:
        if len(stem) >= 4 and any(stem.startswith(a) or a.startswith(stem) for a in long):
            found.add(stem)
    return found
