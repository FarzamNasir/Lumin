"""The topics and news types Lumin understands.

The newsroom tags every story with these, and readers choose from the same list.
Changing a key means updating stored stories, so prefer changing only the text.
"""

from collections.abc import Sequence

TOPICS = {
    "language-models": "Language models",
    "open-models": "Open models",
    "agents": "AI agents",
    "coding": "AI for coding",
    "developer-tools": "Developer tools and infrastructure",
    "creative": "Image, video and audio AI",
    "robotics": "Robotics",
    "chips": "Chips and data centers",
    "research": "Research breakthroughs",
    "safety": "AI safety and alignment",
    "security": "Security and privacy",
    "policy": "Policy, law and regulation",
    "business": "Business and industry",
    "work": "Work and jobs",
    "health-science": "Health and science",
    "everyday-ai": "Everyday AI tools and apps",
    "society": "Society, ethics and education",
}

NEWS_TYPES = {
    "launch": "New products and models",
    "research": "Research and papers",
    "how-to": "Tutorials and how-tos",
    "course": "Courses and classes",
    "business": "Business and funding",
    "policy": "Policy and legal",
    "analysis": "Analysis and opinion",
    "report": "News reports",
}

# Not a kind of news. The newsroom gives it to subjects that people are talking about.
TREND = "trend"


def listed(names: Sequence[str]) -> str:
    """One readable phrase: "X, GitHub and Reddit"."""
    *others, last = names
    return f"{', '.join(others)} and {last}" if others else last
