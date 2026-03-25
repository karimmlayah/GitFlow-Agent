from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class SecretDetectionResult:
    hits: list[str]


_SECRET_PATTERNS: Final[list[tuple[str, str]]] = [
    ("openai_style_api_key", r"\bsk-[A-Za-z0-9]{10,}\b"),
    ("groq_style_key", r"\bgsk_[A-Za-z0-9]{10,}\b"),
    ("gitlab_pat", r"\bglpat-[A-Za-z0-9_\-]{8,}\b"),
    ("aws_access_key_id", r"\bAKIA[0-9A-Z]{16}\b"),
    ("private_key_pem", r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----"),
    ("certificate_pem", r"-----BEGIN CERTIFICATE-----"),
    ("credentials_json", r"\bcredentials.*\.json\b"),
    ("service_account_json", r"\bservice-account.*\.json\b"),
]


def detect_secrets(*, text: str) -> SecretDetectionResult:
    """
    Heuristic secret detector for diffs/patches.
    Returns labels only (no false claim of real secrets).
    """
    hits: list[str] = []
    if not text:
        return SecretDetectionResult(hits=hits)

    for label, pattern in _SECRET_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            hits.append(label)
    return SecretDetectionResult(hits=sorted(set(hits)))

