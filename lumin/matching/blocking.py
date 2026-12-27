"""Keeps blocked subjects away from a reader.

This is plain, exact matching on purpose. It runs before the AI sees anything, so
a wrong AI answer can never bring back something that the reader blocked by name.
"""

import re
from collections.abc import Sequence
from functools import lru_cache

from lumin.matching.profile import Profile
from lumin.matching.shelf import Candidate


def is_blocked(story: Candidate, profile: Profile) -> bool:
    if set(story.topics) & set(profile.blocked_topics):
        return True
    if story.news_type in profile.blocked_news_types:
        return True
    visible = [
        story.headline,
        story.summary,
        story.why_it_matters,
        *story.companies,
        *story.sources,
        *story.original_titles,
    ]
    return mentions("\n".join(visible), profile.blocked_terms)


def mentions(text: str, terms: Sequence[str]) -> bool:
    """Whether the text contains any of the terms as whole words, in any case."""
    return bool(terms) and _pattern(tuple(terms)).search(text) is not None


@lru_cache(maxsize=1024)
def _pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
    choices = []
    for term in terms:
        # A space in a term also matches a hyphen: "deep fake" finds "deep-fake".
        words = [re.escape(word) for word in re.split(r"[\s\-‐‑–]+", term) if word]
        if words:
            choices.append(r"[\s\-‐‑–]*".join(words))
    if not choices:
        return re.compile(r"(?!)")  # matches nothing
    # Also finds plurals and possessives: "robot" finds "robots" and "robot's".
    return re.compile(rf"(?<!\w)(?:{'|'.join(choices)})(?:s|es|['’]s)?(?!\w)", re.IGNORECASE)
