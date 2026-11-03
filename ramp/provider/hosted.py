"""Hosted providers ramp knows by name, so `waive providers add openrouter` is enough.

A preset is a URL, a wire and the environment variable the vendor's own tools read.
The list is short on purpose: an entry here promises the URL is the right base for the
wire, which is a claim about someone else's service. Anything not listed is one flag
away (`--url`), and the wire defaults to OpenAI-compatible, which is what nearly every
hosted service speaks.
"""

from __future__ import annotations

from dataclasses import dataclass

from ramp.config.schema import ProviderApi


@dataclass(frozen=True, slots=True)
class HostedPreset:
    url: str
    api: ProviderApi
    key_env: str


PRESETS: dict[str, HostedPreset] = {
    "openrouter": HostedPreset("https://openrouter.ai/api", "openai", "OPENROUTER_API_KEY"),
    "openai": HostedPreset("https://api.openai.com", "openai", "OPENAI_API_KEY"),
    "anthropic": HostedPreset("https://api.anthropic.com", "anthropic", "ANTHROPIC_API_KEY"),
    "gemini": HostedPreset(
        "https://generativelanguage.googleapis.com", "gemini", "GEMINI_API_KEY"
    ),
    "deepseek": HostedPreset("https://api.deepseek.com", "openai", "DEEPSEEK_API_KEY"),
    "groq": HostedPreset("https://api.groq.com/openai", "openai", "GROQ_API_KEY"),
    "mistral": HostedPreset("https://api.mistral.ai", "openai", "MISTRAL_API_KEY"),
    "together": HostedPreset("https://api.together.xyz", "openai", "TOGETHER_API_KEY"),
}
