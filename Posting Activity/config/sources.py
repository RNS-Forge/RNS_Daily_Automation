from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from config.settings import PROJECT_ROOT


@dataclass(frozen=True)
class SourceSpec:
    name: str
    url: str
    source_type: str = "web"  # web | hn | papers | rss
    priority: int = 10
    enabled: bool = True


DEFAULT_SOURCES: list[SourceSpec] = [
    SourceSpec(
        name="The Rundown AI",
        url="https://www.therundown.ai/",
        source_type="web",
        priority=12,
    ),
    SourceSpec(
        name="TechCrunch AI",
        url="https://techcrunch.com/category/artificial-intelligence/",
        source_type="web",
        priority=12,
    ),
    SourceSpec(
        name="OpenAI News",
        url="https://openai.com/news/",
        source_type="web",
        priority=14,
    ),
    SourceSpec(
        name="Hugging Face Blog",
        url="https://huggingface.co/blog",
        source_type="web",
        priority=14,
    ),
    SourceSpec(
        name="Google DeepMind Blog",
        url="https://deepmind.google/discover/blog/",
        source_type="web",
        priority=14,
    ),
    SourceSpec(
        name="Hacker News",
        url="https://news.ycombinator.com/",
        source_type="hn",
        priority=10,
    ),
    SourceSpec(
        name="Hugging Face Papers",
        url="https://huggingface.co/papers",
        source_type="papers",
        priority=13,
    ),
]


def load_sources() -> list[SourceSpec]:
    """Return default sources merged with optional custom sources in storage/custom_sources.json."""
    sources = list(DEFAULT_SOURCES)
    custom_file: Path = PROJECT_ROOT / "storage" / "custom_sources.json"
    if custom_file.is_file():
        try:
            raw = json.loads(custom_file.read_text(encoding="utf-8"))
            existing_urls = {s.url for s in sources}
            for item in raw:
                url = str(item.get("url", "")).strip()
                if url and url not in existing_urls:
                    sources.append(
                        SourceSpec(
                            name=str(item.get("name", url)),
                            url=url,
                            source_type=str(item.get("source_type", "web")),
                            priority=int(item.get("priority", 10)),
                            enabled=bool(item.get("enabled", True)),
                        )
                    )
        except Exception:
            pass
    return [s for s in sources if s.enabled]
