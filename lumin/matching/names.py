"""Finds names and keywords in texts, and knows which names belong together.

Blocking a company also blocks its products. The AI suggests names too, but it sometimes
forgets an obvious one, and a forgotten name means a blocked company gets through. Readers
see the full list and can change it.
"""

import re
from collections.abc import Iterable, Sequence
from functools import lru_cache

BELONGS_TO = {
    "OpenAI": ("ChatGPT", "GPT", "Sora", "DALL-E", "Codex"),
    "Anthropic": ("Claude",),
    "Claude": ("Opus", "Sonnet", "Haiku", "Fable"),
    "Google": ("Gemini", "DeepMind", "Gemma", "NotebookLM", "Waymo"),
    "Alphabet": ("Google",),
    "Microsoft": ("Copilot", "Azure", "Bing", "GitHub"),
    "GitHub": ("Copilot",),
    "Meta": ("Llama", "Muse", "Facebook", "Instagram", "WhatsApp"),
    "Facebook": ("Meta",),
    "Amazon": ("AWS", "Alexa"),
    "Apple": ("Siri",),
    "xAI": ("Grok",),
    "SpaceX": ("Starlink",),
    "Tesla": ("Optimus", "Autopilot"),
    "Alibaba": ("Qwen",),
    "Tencent": ("Hunyuan",),
    "Baidu": ("Ernie",),
    "ByteDance": ("TikTok", "Doubao"),
    # People, with the companies they run
    "Elon Musk": ("Musk", "xAI", "Tesla", "SpaceX", "Neuralink", "Twitter"),
    "Sam Altman": ("Altman", "OpenAI"),
    "Mark Zuckerberg": ("Zuckerberg", "Meta"),
    "Dario Amodei": ("Amodei", "Anthropic"),
    "Demis Hassabis": ("Hassabis", "DeepMind"),
    "Jensen Huang": ("Nvidia",),
    "Satya Nadella": ("Nadella", "Microsoft"),
    "Sundar Pichai": ("Pichai", "Google"),
    "Musk": ("Elon Musk",),
    "Elon": ("Elon Musk",),
    "Altman": ("Sam Altman",),
    "Zuckerberg": ("Mark Zuckerberg",),
    "Zuck": ("Mark Zuckerberg",),
    "Amodei": ("Dario Amodei",),
    "Hassabis": ("Demis Hassabis",),
    "Nadella": ("Satya Nadella",),
    "Pichai": ("Sundar Pichai",),
}
KNOWN = {name.casefold(): name for owner in BELONGS_TO for name in (owner, *BELONGS_TO[owner])}

# These don't narrow a subject down. "Anything about robots" is about robots.
FILLERS = frozenset(
    "a about ai all any anything articles every everything new news of on pieces posts related "
    "stories stuff the to with".split()
)
# And these don't narrow a name down. "Google's products" are all of Google.
FILLERS_FOR_NAMES = FILLERS | frozenset(
    "and app apps boss by ceo companies company firm firms founder from her his its lab labs made "
    "maker model models no not nothing or owned owner people please product products run service "
    "services their tool tools".split()
)


def named_in(text: str) -> list[str]:
    """The known names in a text. In "Microsoft Copilot", that's only Copilot."""
    names = [name for name in KNOWN.values() if mentions(text, [name])]
    return [
        name
        for name in names
        if not any(
            mentions(text, [f"{name} {other}"])
            for other in with_related([name])[1:]
            if other in names
        )
    ]


def is_only_names(text: str) -> bool:
    """Whether a text is about known names as a whole, like "Google's products", and not about a
    part of them, like "Google's robots"."""
    rest = _pattern(tuple(KNOWN.values())).sub(" ", text)
    return all(word in FILLERS_FOR_NAMES for word in re.findall(r"\w+", rest.casefold()))


def is_clearly_a_name(text: str) -> bool:
    """Whether it can't be ordinary words: "Boring Company" or "iPhone", but not "Boring"."""
    words = text.split()
    if all(word.casefold() in FILLERS_FOR_NAMES for word in words):
        return False
    return re.search(r"[a-z][A-Z]|\d", text) is not None or (
        len(words) > 1 and all(word[0].isupper() for word in words)
    )


def with_related(terms: Iterable[str]) -> list[str]:
    """The terms, each followed by everything that belongs to it."""
    found: dict[str, str] = {}
    waiting = list(terms)
    while waiting:
        term = waiting.pop(0)
        if term.casefold() not in found:
            name = found[term.casefold()] = KNOWN.get(term.casefold(), term)
            waiting[:0] = BELONGS_TO.get(name, ())
    return list(found.values())


def without_repeats(terms: Iterable[str]) -> list[str]:
    """The terms, minus those that another one finds anyway: "funding" also finds "funding
    round". Known names stay, so that readers see everything they named."""
    kept: list[str] = []
    for term in terms:
        if term.casefold() in KNOWN or not mentions(term, kept):
            kept = [k for k in kept if k.casefold() in KNOWN or not mentions(k, [term])]
            kept.append(term)
    return kept


def mentions(text: str, terms: Sequence[str]) -> bool:
    """Whether the text contains any of the terms as whole words, in any case."""
    return bool(terms) and _pattern(tuple(terms)).search(text) is not None


def is_one_of(text: str, terms: Sequence[str]) -> bool:
    """Whether the text is one of the terms, in singular or plural, and nothing more."""
    return _pattern(tuple(terms)).fullmatch(text) is not None


@lru_cache(maxsize=1024)
def _pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
    choices = []
    for term in terms:
        # A space in a term also matches a hyphen: "deep fake" finds "deep-fake".
        words = [word for word in re.split(r"[\s\-‐‑–·]+", term) if word]
        if words:
            choices.append(
                r"[\s\-‐‑–·]*".join([*map(re.escape, words[:-1]), _one_or_many(words[-1])])
            )
    if not choices:
        return re.compile(r"(?!)")  # matches nothing
    return re.compile(rf"(?<!\w)(?:{'|'.join(choices)})(?!\w)", re.IGNORECASE)


def _one_or_many(word: str) -> str:
    """A pattern for a word in singular and plural: "robot" finds "robots" and "robot's", and
    "lawsuits" finds "lawsuit". Names are never shortened: "Windows" isn't about a window."""
    found = re.escape(word)
    if len(word) > 4 and word.islower():
        found = re.sub(r"(?<=[^aeiou])(y|ies)$", "(?:y|ies?)", found)
        found = re.sub(r"(?<=ch|sh|ss)es$|(?<=x)es$|(?<=[^isu])s$", "", found)
    elif re.fullmatch("[A-Z]{2,}s", word):
        found = found[:-1]  # LLMs
    return found + "(?:s|es|['’]s)?"
