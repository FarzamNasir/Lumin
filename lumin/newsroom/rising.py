"""Finds words that several communities suddenly use more than before. No AI.

Asked to read 180 posts and name the trends, the AI missed the clearest ones and tied
unrelated posts together. Counting words finds the leads, and the AI only judges them.
"""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from lumin.matching.names import BELONGS_TO
from lumin.newsroom.signals import Signal

NEWS = "News"  # stories that Lumin already has
MODELS = "Hugging Face"  # its posts are the names of new models

MIN_POSTS = 3
MIN_PLACES = 2
# Twice as common as before is 1, four times is 2.
MIN_RISE, MAX_RISE = 1.0, 4.0
DETAIL_CHARS = 400
# Two terms that share this much of all their posts are the same lead.
SAME_POSTS = 0.5

STOP_WORDS = frozenset(
    "a about across after all an and any are as at based be been before best better between but by "
    "can could day days did do does doing done during faster first for from full get gets getting "
    "got had has have he her his hour hours how i if in into introduces introducing is it its just "
    "last later latest made make makes making may might month months more most my new no not now "
    "of off on one only or other our out over per preview release released releases she should so "
    "some such than that the their them then there these they this those three to today too top "
    "two under up use used using via vs was we week weeks were what when where which while who why "
    "will with without word words would year years you your "
    "ask show tell hn "
    "january february march april june july august september october november december".split()
)
# Companies and their models are always talked about, and new ones reach readers as news. So
# these words never start a lead alone, but "opus safeguards" can.
SIZES = "flash lite max mini nano plus pro small ultra base large"
KNOWN_NAMES = frozenset(
    word
    for name in [*BELONGS_TO, *(n for names in BELONGS_TO.values() for n in names), SIZES]
    for word in name.lower().replace("-", " ").split()
)
# Capitals inside a word can hide another name: MiniSkydive is also about Skydive.
JOINED = re.compile(r"[A-Z][a-z]{3,}")
WORD = re.compile(r"[A-Za-z][A-Za-z0-9.'’]*[A-Za-z0-9]|[.,;:!?()|]")


@dataclass(frozen=True)
class Post:
    """A signal, and the community where it was seen."""

    place: str
    signal: Signal
    source_id: int | None = None  # empty for news


@dataclass(frozen=True)
class Lead:
    """A term that may point to a trend."""

    term: str
    posts: tuple[Post, ...]  # those with the term in their title come first
    score: float


def find_leads(posts: Sequence[Post], past: Sequence[Post], limit: int) -> list[Lead]:
    """The words that rose most in titles, counting in how many places people use them.

    Only titles are compared, because they say what a post is about, and because some places
    have long texts and others none. News can support a lead but never starts one: its
    headlines are full sentences, and outlets all report the same events.
    """
    in_titles: dict[str, list[int]] = defaultdict(list)
    in_texts: dict[str, list[int]] = defaultdict(list)
    for index, post in enumerate(posts):
        title = terms(post.signal.title)
        for term in title:
            in_titles[term].append(index)
        for term in terms(post.signal.detail[:DETAIL_CHARS]) - title:
            in_texts[term].append(index)
    before = Counter(term for post in past for term in terms(post.signal.title))
    talk = sum(1 for post in posts if post.place != NEWS)
    names = KNOWN_NAMES.union(*(terms(post.signal.title) for post in posts if post.place == MODELS))

    leads = []
    for term, titles in in_titles.items():
        naming = [index for index in titles if posts[index].place != NEWS]
        places = {posts[index].place for index in naming}
        if len(places) < MIN_PLACES or len(titles) + len(in_texts[term]) < MIN_POSTS:
            continue
        if all(word in names or any(c.isdigit() for c in word) for word in term.split()):
            continue
        share, past_share = (len(naming) + 1) / (talk + 2), (before[term] + 1) / (len(past) + 2)
        rise = math.log2(share / past_share)
        if rise < MIN_RISE:
            continue
        ordered = tuple(posts[index] for index in [*titles, *in_texts[term]])
        leads.append(Lead(term, ordered, len(places) * min(rise, MAX_RISE)))

    # Of two equal leads, the longer term says more: "kimi k3.2", not "k3.2".
    leads.sort(key=lambda lead: (-lead.score, -len(lead.term), lead.term))
    return _distinct(leads, limit)


def _distinct(leads: Sequence[Lead], limit: int) -> list[Lead]:
    kept: list[tuple[Lead, set[str]]] = []
    for lead in leads:
        if len(kept) == limit:
            break
        links = {post.signal.url for post in lead.posts}
        if all(len(links & other) / len(links | other) < SAME_POSTS for _, other in kept):
            kept.append((lead, links))
    return [lead for lead, _ in kept]


def terms(text: str) -> set[str]:
    """The words of a text and its pairs of neighbours, in a comparable form."""
    found: set[str] = set()
    previous = ""
    for match in WORD.finditer(text.replace("-", " ").replace("_", " ")):
        word = match.group()
        if len(word) == 1 or word.lower() in STOP_WORDS or word.isdigit():
            previous = ""  # a pair never reaches across a comma or a small word
            continue
        stem = _stem(word)
        found.add(stem)
        found.update(_stem(part) for part in JOINED.findall(word))
        if previous:
            found.add(f"{previous} {stem}")
        previous = stem
    return found


def _stem(word: str) -> str:
    """Only plurals are joined. A looped model and an agent loop are different subjects."""
    word = re.sub(r"['’]s?$", "", word.lower())
    if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-2] if word.endswith(("xes", "ches", "shes")) else word[:-1]
    return word
