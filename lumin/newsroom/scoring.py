"""How important a story is, from 0 to 100.

The AI's judgement counts most, but no single signal decides. An AI can
overrate a gimmick, outlets can all cover a silly story, and votes often
reward outrage.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass

from lumin.db.models import SourceKind

# Stories at or above this can appear in the shared "Big news" section.
BIG_NEWS = 75
# Stories below this keep their original headline and get no AI summary.
WORTH_SUMMARIZING = 28


@dataclass(frozen=True)
class Report:
    """One source's coverage of a story."""

    source: str
    kind: SourceKind
    trust: int
    votes: int | None = None


def importance(impact: int, reports: Sequence[Report]) -> int:
    # Labs count as one outlet, because one company can post the same news on several blogs.
    outlets = {
        "lab" if report.kind is SourceKind.LAB else report.source: report for report in reports
    }
    votes = max((report.votes or 0 for report in reports), default=0)

    score = impact * 7.5
    score += min(15, 7 * math.log2(max(len(outlets), 1)))
    if any(report.kind is SourceKind.LAB for report in outlets.values()):
        score += 4  # the original announcement, not second-hand
    if "techmeme" in outlets:
        score += 3  # chosen by human editors
    if votes >= 100:
        score += min(6, 2 * math.log10(votes))
    if max((report.trust for report in outlets.values()), default=0) <= 2:
        score -= 5
    return max(0, min(100, round(score)))
