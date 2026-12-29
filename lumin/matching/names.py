"""Names that belong together, so blocking a company also blocks its products.

The AI suggests names too, but it sometimes forgets an obvious one, and a forgotten name
means a blocked company gets through. Readers see the full list and can change it.
"""

from collections.abc import Iterable

BELONGS_TO = {
    "openai": ("ChatGPT", "GPT", "Sora", "DALL-E", "Codex"),
    "anthropic": ("Claude", "Opus", "Sonnet", "Haiku"),
    "google": ("Gemini", "DeepMind", "Gemma", "NotebookLM", "Waymo"),
    "alphabet": ("Google",),
    "microsoft": ("Copilot", "Azure", "Bing", "GitHub"),
    "meta": ("Llama", "Muse", "Facebook", "Instagram", "WhatsApp"),
    "facebook": ("Meta",),
    "amazon": ("AWS", "Alexa"),
    "apple": ("Siri",),
    "xai": ("Grok",),
    "tesla": ("Optimus", "Autopilot"),
    "alibaba": ("Qwen",),
    "tencent": ("Hunyuan",),
    "baidu": ("Ernie",),
    "bytedance": ("TikTok", "Doubao"),
    # People, with the companies they run
    "elon musk": ("Musk", "xAI", "Tesla", "SpaceX", "Starlink", "Neuralink", "Twitter"),
    "sam altman": ("Altman", "OpenAI"),
    "mark zuckerberg": ("Zuckerberg", "Meta"),
    "dario amodei": ("Amodei", "Anthropic"),
    "demis hassabis": ("Hassabis", "DeepMind"),
    "jensen huang": ("Nvidia",),
    "satya nadella": ("Nadella", "Microsoft"),
    "sundar pichai": ("Pichai", "Google"),
}


def with_related(terms: Iterable[str]) -> list[str]:
    """The terms, followed by everything that belongs to them."""
    found: dict[str, str] = {}
    waiting = list(terms)
    while waiting:
        term = waiting.pop(0)
        if term.casefold() not in found:
            found[term.casefold()] = term
            waiting += BELONGS_TO.get(term.casefold(), ())
    return list(found.values())
