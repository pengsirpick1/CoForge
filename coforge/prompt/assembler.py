"""Build model-facing system prompts from ordered, traceable sections."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re


_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class PromptSection:
    """One ordered prompt contribution and its audit metadata."""

    name: str
    content: str
    source: str
    version: str = "1"
    cacheable: bool = True
    scope: str = "global"
    injection: str = "system"

    def __post_init__(self):
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("prompt section name is invalid")
        for field in ("content", "source", "version"):
            if not isinstance(getattr(self, field), str):
                raise TypeError(f"prompt section {field} must be a string")
        if not isinstance(self.cacheable, bool):
            raise TypeError("prompt section cacheable must be a bool")
        if not isinstance(self.scope, str) or not self.scope:
            raise ValueError("prompt section scope must be non-empty")
        if not isinstance(self.injection, str) or not self.injection:
            raise ValueError("prompt section injection must be non-empty")


@dataclass(frozen=True)
class PromptSnapshot:
    """Rendered prompt plus boundary and provenance metadata."""

    sections: tuple[PromptSection, ...]
    text: str
    cache_boundary: int
    static_text: str
    dynamic_text: str
    static_fingerprint: str
    dynamic_fingerprint: str
    cache_hit: bool

    @property
    def cache_key(self):
        return self.static_fingerprint

    @property
    def provenance(self):
        return tuple({
            "name": section.name,
            "source": section.source,
            "version": section.version,
            "cacheable": section.cacheable,
            "scope": section.scope,
            "injection": section.injection,
        } for section in self.sections)

    def report(self):
        return {
            "sections": list(self.provenance),
            "cache_boundary": self.cache_boundary,
            "cache_key": self.cache_key,
            "static_fingerprint": self.static_fingerprint,
            "dynamic_fingerprint": self.dynamic_fingerprint,
            "cache_hit": self.cache_hit,
        }


class PromptAssembler:
    """Assemble ordered sections while reusing the stable prompt prefix."""

    def __init__(self, separator="\n"):
        if not isinstance(separator, str) or not separator:
            raise ValueError("prompt separator must be non-empty")
        self.separator = separator
        self._static_cache = {}

    def assemble(self, sections):
        sections = tuple(sections)
        if not sections:
            raise ValueError("at least one prompt section is required")
        names = [section.name for section in sections]
        if len(names) != len(set(names)):
            raise ValueError("prompt section names must be unique")
        boundary = next((i for i, section in enumerate(sections) if not section.cacheable), len(sections))
        if any(section.cacheable for section in sections[boundary:]):
            raise ValueError("cacheable sections must precede dynamic sections")

        static_sections = sections[:boundary]
        dynamic_sections = sections[boundary:]
        static_fingerprint = _digest([
            (section.name, section.source, section.version, section.scope,
             section.injection, section.content)
            for section in static_sections
        ])
        dynamic_fingerprint = _digest([
            (section.name, section.source, section.version, section.scope,
             section.injection, section.content)
            for section in dynamic_sections
        ])
        cached = self._static_cache.get(static_fingerprint)
        if cached is None:
            static_text = self.separator.join(section.content for section in static_sections)
            self._static_cache[static_fingerprint] = static_text
            cache_hit = False
        else:
            static_text = cached
            cache_hit = True
        dynamic_text = self.separator.join(section.content for section in dynamic_sections)
        text = self.separator.join(part for part in (static_text, dynamic_text) if part)
        return PromptSnapshot(sections, text, boundary, static_text, dynamic_text,
                              static_fingerprint, dynamic_fingerprint, cache_hit)

    def clear(self):
        self._static_cache.clear()
