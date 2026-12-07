"""Pernix — deterministic secret detection and masking for memory text.

Memory must never hold a usable credential: every recall would replay it
into a prompt. This module is the one detector; it is applied at the memory
write chokepoint (core.memory.format.sanitize_entry_content) and by dream's
daily sweep over existing memory files. No LLM is involved, so the result is
the same every time and costs nothing.

False positives are kept low on purpose. A keyword alone ("the password
policy", "token budget") never matches: a keyword needs an assignment
(`=` or `:`) followed by a value that looks machine-made (long enough and
not a plain lowercase word). Known key formats match on their prefix and
length; URLs match only when they embed `user:pass@`.
"""

from __future__ import annotations

import re

MASK = "[secret masked]"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----", re.S
)

# Well-known API key / token formats, by prefix and minimum body length.
_PREFIXED_RE = re.compile(
    r"\b(?:"
    r"sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"  # OpenAI / Anthropic style
    r"|gh[pousr]_[A-Za-z0-9]{30,}"  # GitHub tokens
    r"|github_pat_[A-Za-z0-9_]{30,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"  # GitLab
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
    r"|AKIA[0-9A-Z]{16}"  # AWS access key id
    r"|AIza[0-9A-Za-z_-]{35}"  # Google API key
    r"|hf_[A-Za-z0-9]{30,}"  # Hugging Face
    r"|bb_live_[A-Za-z0-9_-]{16,}"
    r")"
)

# Credentials embedded in a URL: scheme://user:pass@host
_URL_CRED_RE = re.compile(r"(?P<pre>\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]+:)(?P<secret>[^\s@/]+)(?=@)")

_BEARER_RE = re.compile(r"(?P<pre>\bBearer\s+)(?P<secret>[A-Za-z0-9._~+/-]{20,}=*)")

# keyword (= or :) value. The value must look machine-made — see _looks_secret.
_ASSIGN_RE = re.compile(
    r"(?P<pre>\b(?:password|passwd|pwd|passphrase|secret|client_secret|api[_-]?key|apikey|access[_-]?key"
    r"|secret[_-]?key|private[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|token)"
    r"\s*[=:]\s*[\"']?)(?P<secret>[^\s\"',;]{6,})",
    re.I,
)


def _looks_secret(value: str) -> bool:
    """A value is secret-shaped when it is not just a plain word or number."""
    if value == MASK or value.startswith("[secret"):
        return False
    if value.isalpha() and value.islower():
        return False  # "password: required", "token=none"
    if value.isdigit() and len(value) < 8:
        return False  # "pwd=1234" style counts are rare; ports/sizes are common
    if value.startswith(("$", "{", "<", "%")):
        return False  # a placeholder or env reference, not the value
    return True


def find_secrets(text: str) -> list[str]:
    """Kinds of secret found in `text` (empty when clean). Never raises."""
    if not text:
        return []
    kinds = []
    if _PRIVATE_KEY_RE.search(text):
        kinds.append("private_key")
    if _PREFIXED_RE.search(text):
        kinds.append("api_key")
    if _URL_CRED_RE.search(text):
        kinds.append("url_credentials")
    if _BEARER_RE.search(text):
        kinds.append("bearer_token")
    if any(_looks_secret(m.group("secret")) for m in _ASSIGN_RE.finditer(text)):
        kinds.append("assignment")
    return kinds


def mask_secrets(text: str) -> str:
    """Replace every detected secret value with MASK. Idempotent."""
    if not text:
        return text
    text = _PRIVATE_KEY_RE.sub(MASK, text)
    text = _PREFIXED_RE.sub(MASK, text)
    text = _URL_CRED_RE.sub(lambda m: m.group("pre") + MASK, text)
    text = _BEARER_RE.sub(lambda m: m.group("pre") + MASK, text)
    text = _ASSIGN_RE.sub(
        lambda m: m.group("pre") + MASK if _looks_secret(m.group("secret")) else m.group(0),
        text,
    )
    return text
