"""Where Lumin gets its news.

`trust` runs from 1 to 5. Labs score 5 because they are the original source of
their own announcements, not because their claims are neutral.
"""

from dataclasses import dataclass

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from lumin.db.models import Source, SourceKind

LAB, JOURNALISM, EXPERT = SourceKind.LAB, SourceKind.JOURNALISM, SourceKind.EXPERT
RESEARCH, VIDEO = SourceKind.RESEARCH, SourceKind.VIDEO

YOUTUBE = "https://www.youtube.com/feeds/videos.xml?channel_id="


@dataclass(frozen=True)
class SourceSpec:
    slug: str
    name: str
    kind: SourceKind
    trust: int
    url: str
    fetcher: str = "rss"


SOURCES = [
    # Labs
    SourceSpec("openai", "OpenAI", LAB, 5, "https://openai.com/news/rss.xml"),
    SourceSpec("anthropic", "Anthropic", LAB, 5, "https://www.anthropic.com/sitemap.xml", "sitemap"),
    SourceSpec("deepmind", "Google DeepMind", LAB, 5, "https://deepmind.google/blog/rss.xml"),
    SourceSpec("google-ai", "Google AI", LAB, 5, "https://blog.google/technology/ai/rss/"),
    SourceSpec("google-gemini", "Google Gemini", LAB, 5, "https://blog.google/products/gemini/rss/"),
    SourceSpec("google-research", "Google Research", LAB, 5, "https://research.google/blog/rss/"),
    SourceSpec("mistral", "Mistral", LAB, 5, "https://mistral.ai/rss.xml"),
    SourceSpec("meta", "Meta", LAB, 5, "https://about.fb.com/news/feed/"),
    SourceSpec("microsoft", "Microsoft Research", LAB, 5, "https://www.microsoft.com/en-us/research/feed/"),
    SourceSpec("nvidia", "NVIDIA", LAB, 4, "https://blogs.nvidia.com/feed/"),
    SourceSpec("huggingface", "Hugging Face", LAB, 4, "https://huggingface.co/blog/feed.xml"),
    SourceSpec("github", "GitHub", LAB, 4, "https://github.blog/ai-and-ml/feed/"),
    # Journalism
    SourceSpec("techmeme", "Techmeme", JOURNALISM, 5, "https://www.techmeme.com/feed.xml", "techmeme"),
    SourceSpec("ars", "Ars Technica", JOURNALISM, 4, "https://arstechnica.com/ai/feed/"),
    SourceSpec("mit-tr", "MIT Technology Review", JOURNALISM, 4, "https://www.technologyreview.com/topic/artificial-intelligence/feed"),
    SourceSpec("verge", "The Verge", JOURNALISM, 4, "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    SourceSpec("wired", "Wired", JOURNALISM, 4, "https://www.wired.com/feed/tag/ai/latest/rss"),
    SourceSpec("techcrunch", "TechCrunch", JOURNALISM, 3, "https://techcrunch.com/category/artificial-intelligence/feed/"),
    SourceSpec("decoder", "The Decoder", JOURNALISM, 3, "https://the-decoder.com/feed/"),
    SourceSpec("ieee", "IEEE Spectrum", JOURNALISM, 4, "https://spectrum.ieee.org/feeds/topic/artificial-intelligence.rss"),
    SourceSpec("ieee-robotics", "IEEE Spectrum Robotics", JOURNALISM, 4, "https://spectrum.ieee.org/feeds/topic/robotics.rss"),
    # Experts
    SourceSpec("simon-willison", "Simon Willison", EXPERT, 4, "https://simonwillison.net/atom/everything/"),
    SourceSpec("latent-space", "Latent Space", EXPERT, 4, "https://www.latent.space/feed"),
    SourceSpec("import-ai", "Import AI", EXPERT, 4, "https://importai.substack.com/feed"),
    SourceSpec("interconnects", "Interconnects", EXPERT, 4, "https://www.interconnects.ai/feed"),
    # Research
    SourceSpec("hf-papers", "Hugging Face Daily Papers", RESEARCH, 3, "https://huggingface.co/api/daily_papers?limit=100", "hf_papers"),
    SourceSpec("bair", "Berkeley AI Research", RESEARCH, 4, "https://bair.berkeley.edu/blog/feed.xml"),
    SourceSpec("alignment-forum", "Alignment Forum", RESEARCH, 3, "https://www.alignmentforum.org/feed.xml"),
    # Video
    SourceSpec("two-minute-papers", "Two Minute Papers", VIDEO, 2, YOUTUBE + "UCbfYPyITQ-7l4upoX8nvctg"),
    SourceSpec("3blue1brown", "3Blue1Brown", VIDEO, 3, YOUTUBE + "UCYO_jab_esuFRV4b17AJtAw"),
    SourceSpec("yannic-kilcher", "Yannic Kilcher", VIDEO, 3, YOUTUBE + "UCZHmQk67mSJgfCCTn7xBfew"),
    SourceSpec("ai-explained", "AI Explained", VIDEO, 3, YOUTUBE + "UCNJ1Ymd5yFuUPtn21xtRbbw"),
]  # fmt: skip


def sync_sources(session: Session) -> None:
    """Make the database match the list above. Sources removed here are switched off."""
    for spec in SOURCES:
        values = {
            "name": spec.name,
            "kind": spec.kind,
            "trust": spec.trust,
            "url": spec.url,
            "fetcher": spec.fetcher,
            "enabled": True,
        }
        session.execute(
            insert(Source)
            .values(slug=spec.slug, **values)
            .on_conflict_do_update(index_elements=[Source.slug], set_=values)
        )
    slugs = [spec.slug for spec in SOURCES]
    session.query(Source).filter(Source.slug.not_in(slugs)).update({"enabled": False})
