"""Keeps blocked subjects away from a reader.

This is plain, exact matching on purpose. It runs before the AI sees anything, so
a wrong AI answer can never bring back something that the reader blocked by name.
"""

from lumin.matching.names import mentions
from lumin.matching.profile import Profile
from lumin.matching.shelf import Candidate
from lumin.topics import TREND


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
        *story.original_titles,
    ]
    # An outlet wrote its story. But a trend isn't about the places that talk about it, or
    # blocking Microsoft would hide everything that is discussed on GitHub.
    if story.news_type != TREND:
        visible += story.sources
    return mentions("\n".join(visible), profile.blocked_terms)
