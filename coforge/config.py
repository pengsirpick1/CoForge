import os
from pathlib import Path

from dotenv import dotenv_values


def settings():
    # Never load configuration from a target repository passed via --root.
    path = Path(__file__).resolve().parents[1] / ".env"
    values = dotenv_values(path, encoding="utf-8-sig", interpolate=False)
    return {k: os.environ.get(k) or values.get(k) for k in (
        "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "DEEPSEEK_BASE_URL", "GITHUB_TOKEN"
    ) if os.environ.get(k) or values.get(k)}
