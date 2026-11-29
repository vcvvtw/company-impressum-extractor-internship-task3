import json
import os
import re
import time
from enum import IntEnum
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

MAX_TEXT_CHARS = 8000
HEAD_MARGIN = 100
TAIL_MARGIN = 400
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/chat/completions"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
}

SYSTEM_PROMPT = """\
You extract legally required company information ("Impressum" / "Imprint") from
German-language website text.

Return ONLY a valid JSON object (no markdown fences, no commentary) that parses
with json.loads. The JSON must have exactly these keys:

{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}

Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the
  content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only.
"""

_HEAD_ANCHOR_RE = re.compile(
    r"\b(?:impressum|imprint|angaben\s+gem[äa]ß\s+§\s*5\s*(?:tmg|ddg)|anbieter|diensteanbieter)\b",
    re.IGNORECASE,
)

_TAIL_PATTERNS = [
    re.compile(r"(?:\+49|0049)[\s\-\./()]*\d[\d\s\-\./()]{4,}", re.IGNORECASE),
    re.compile(r"\bDE\s?\d{9}\b", re.IGNORECASE),
    re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"),
    re.compile(r"\b(?:HRB|HRA)\s?\d+\b|\b(?:Registergericht|Amtsgericht)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:Verantwortlich|Vertreten\s+durch|Gesch[äa]ftsf[üu]hrer|Inhaltlich\s+verantwortlich)\b",
        re.IGNORECASE,
    ),
]

_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:"
    r"cookie[\-\s]?(?:einstellungen|hinweis|richtlinie|policy|consent|banner)?|"
    r"alle\s+(?:cookies\s+)?akzeptieren|nur\s+notwendige(?:\s+cookies)?|"
    r"datenschutz(?:erkl[äa]rung|hinweise)?|privacy\s+policy|"
    r"agb|allgemeine\s+gesch[äa]ftsbedingungen|widerrufsbelehrung|"
    r"men[üu]|navigation|zur[üu]ck\s+nach\s+oben|skip\s+to\s+content|"
    r"©\s*\d{4}.*|copyright\s+\d{4}.*|alle\s+rechte\s+vorbehalten|"
    r"deutsch|english|fran[çc]ais|italiano|espa[ñn]ol"
    r")$",
    re.IGNORECASE,
)

_LEGAL_KEYWORD_RE = re.compile(
    r"(?:straße|strasse|str\.|tel|telefon|phone|fax|e-?mail|mail|ust|vat|"
    r"hrb|hra|vertreten|gesch[äa]ftsf[üu]hrer|register|amtsgericht|vorstand|"
    r"inhaber|gbr|gmbh|ag|kg|de\s?\d{9}|\+49|0049|\b\d{5}\b|impressum|imprint)",
    re.IGNORECASE,
)


class CompanyStatus(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


class DeepSeekAPIError(RuntimeError):
    """Raised when the DeepSeek API fails or returns unusable output."""


def load_dotenv(dotenv_path: str = ".env") -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    if not os.path.isfile(dotenv_path):
        return
    with open(dotenv_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def estimate_tokens(text: str) -> int:
    return len(text) // 4


def normalize_url(web: Optional[str]) -> Optional[str]:
    if not web:
        return None
    cleaned = web.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if not parsed.scheme:
        return f"https://{cleaned.lstrip('/')}"
    return cleaned


def find_impressum_url(html: str, base_url: str) -> Optional[str]:
    """Locate the Impressum/Imprint link by visible text first, then by href."""
    soup = BeautifulSoup(html, "lxml")
    anchors = soup.find_all("a", href=True)

    for a in anchors:
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        visible = " ".join(a.get_text(" ", strip=True).split()).lower()
        if visible in ("impressum", "imprint"):
            return urljoin(base_url, href)

    for a in anchors:
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        href_lower = href.lower()
        if "impressum" in href_lower or "imprint" in href_lower:
            return urljoin(base_url, href)

    return None


def extract_visible_text(html: str) -> str:
    """Remove non-content tags and extract clean line-delimited text."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["head", "script", "style", "noscript", "svg", "nav", "header", "footer", "form"]):
        tag.decompose()

    raw_text = soup.get_text(separator="\n")
    lines = []
    for line in raw_text.splitlines():
        normalized = " ".join(line.split())
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _strip_boilerplate_lines(text: str) -> str:
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _BOILERPLATE_LINE_RE.match(stripped):
            continue
        kept.append(stripped)
    return "\n".join(kept)


def _find_first_tail_start(text: str) -> Optional[int]:
    first_start = None
    for pattern in _TAIL_PATTERNS:
        m = pattern.search(text)
        if m and (first_start is None or m.start() < first_start):
            first_start = m.start()
    return first_start


def _find_last_tail_end(text: str) -> Optional[int]:
    last_end = None
    for pattern in _TAIL_PATTERNS:
        for m in pattern.finditer(text):
            if last_end is None or m.end() > last_end:
                last_end = m.end()
    return last_end


def _has_strong_signal(text: str) -> bool:
    return any(p.search(text) is not None for p in _TAIL_PATTERNS)


def _keep_keyword_windows(text: str, max_chars: int, context_lines: int = 2) -> str:
    lines = text.splitlines()
    keep_idx = set()
    for i, line in enumerate(lines):
        if _LEGAL_KEYWORD_RE.search(line):
            for j in range(max(0, i - context_lines), min(len(lines), i + context_lines + 1)):
                keep_idx.add(j)

    if not keep_idx:
        half = max(100, (max_chars - 5) // 2)
        return f"{text[:half]}\n...\n{text[-half:]}"

    selected = "\n".join(lines[i] for i in sorted(keep_idx))
    if len(selected) <= max_chars:
        return selected

    half = max(100, (max_chars - 5) // 2)
    return f"{selected[:half]}\n...\n{selected[-half:]}"


def optimize_impressum_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> Tuple[str, Dict[str, int]]:
    """
    Reduce Impressum page text to the legally relevant block when it exceeds max_chars.
    Returns (optimized_text, stats_dict).
    """
    chars_before = len(text)
    if chars_before <= max_chars:
        return text, {
            "chars_before": chars_before,
            "chars_after": chars_before,
            "tokens_before": estimate_tokens(text),
            "tokens_after": estimate_tokens(text),
        }

    cleaned = _strip_boilerplate_lines(text)
    if len(cleaned) <= max_chars:
        return cleaned, {
            "chars_before": chars_before,
            "chars_after": len(cleaned),
            "tokens_before": estimate_tokens(text),
            "tokens_after": estimate_tokens(cleaned),
        }

    had_head = _HEAD_ANCHOR_RE.search(cleaned) is not None
    had_signal = _has_strong_signal(cleaned)

    first_signal = _find_first_tail_start(cleaned)
    head_matches = list(_HEAD_ANCHOR_RE.finditer(cleaned))
    head_match = None
    if head_matches:
        if first_signal is not None:
            before_signal = [m for m in head_matches if m.start() <= first_signal]
            head_match = before_signal[-1] if before_signal else head_matches[0]
        else:
            head_match = head_matches[0]
    head_start = max(0, head_match.start() - HEAD_MARGIN) if head_match else 0

    last_tail_end = _find_last_tail_end(cleaned)
    tail_end = min(len(cleaned), last_tail_end + TAIL_MARGIN) if last_tail_end is not None else len(cleaned)

    if tail_end <= head_start:
        sandwich = cleaned
    else:
        sandwich = cleaned[head_start:tail_end]

    # Verification: ensure sandwich retained the anchors that existed in cleaned text
    ok_head = (not had_head) or (_HEAD_ANCHOR_RE.search(sandwich) is not None)
    ok_signal = (not had_signal) or _has_strong_signal(sandwich)

    if not (ok_head and ok_signal):
        sandwich = cleaned

    if len(sandwich) > max_chars:
        sandwich = _keep_keyword_windows(sandwich, max_chars=max_chars)

    if len(sandwich) > max_chars:
        half = max(100, (max_chars - 5) // 2)
        sandwich = f"{sandwich[:half]}\n...\n{sandwich[-half:]}"

    return sandwich, {
        "chars_before": chars_before,
        "chars_after": len(sandwich),
        "tokens_before": estimate_tokens(text),
        "tokens_after": estimate_tokens(sandwich),
    }


def extract_impressum_with_deepseek(
    optimized_text: str,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    max_retries: int = 3,
    timeout: int = 60,
) -> Dict[str, Any]:
    """Call DeepSeek chat/completions in JSON mode with retries on empty/invalid JSON."""
    key = api_key or os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise DeepSeekAPIError("DEEPSEEK_API_KEY is not set")

    model_name = model or os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Extract the Impressum data from the text below and return JSON:\n\n{optimized_text}",
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    last_err = None
    for attempt in range(max_retries):
        try:
            resp = requests.post(DEEPSEEK_ENDPOINT, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            raise DeepSeekAPIError(f"DeepSeek request failed: {exc}") from exc

        if resp.status_code >= 400:
            raise DeepSeekAPIError(f"DeepSeek HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            last_err = f"Unexpected DeepSeek response structure: {exc}"
            if attempt + 1 < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise DeepSeekAPIError(last_err) from exc

        if not content or not content.strip():
            last_err = "DeepSeek returned blank JSON content"
            if attempt + 1 < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return {}

        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return parsed
            last_err = "DeepSeek returned non-object JSON"
        except ValueError as exc:
            last_err = f"Invalid JSON from DeepSeek: {exc}"

        if attempt + 1 < max_retries:
            time.sleep(1.5 * (attempt + 1))

    raise DeepSeekAPIError(last_err or "Failed to parse DeepSeek JSON response")


def _clean_field(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def format_postal_address(addr: Any) -> Optional[str]:
    if not isinstance(addr, dict):
        return _clean_field(addr)
    street = _clean_field(addr.get("street"))
    house_no = _clean_field(addr.get("house_no"))
    postcode = _clean_field(addr.get("postcode"))
    city = _clean_field(addr.get("city"))
    country = _clean_field(addr.get("country"))

    line1 = " ".join(p for p in (street, house_no) if p)
    line2 = " ".join(p for p in (postcode, city) if p)
    parts = [p for p in (line1, line2, country) if p]
    return ", ".join(parts) if parts else None


def classify_extraction_result(
    parsed_json: Dict[str, Any],
    fallback_company_name: Optional[str] = None,
) -> Tuple[CompanyStatus, Dict[str, Any]]:
    """Decide CompanyStatus (0, 2, or 3) and map DeepSeek JSON to DB columns."""
    if not isinstance(parsed_json, dict) or not parsed_json:
        return CompanyStatus.PARSING_FAILED, {
            "legal_name": fallback_company_name,
            "postal_address": None,
            "handelsregister": None,
            "vat_number": None,
            "phone": None,
            "email": None,
            "responsible_person": None,
            "raw_json": parsed_json if isinstance(parsed_json, dict) else {},
        }

    addr = parsed_json.get("postal_address")
    addr_dict = addr if isinstance(addr, dict) else {}

    street = _clean_field(addr_dict.get("street"))
    house_no = _clean_field(addr_dict.get("house_no"))
    postcode = _clean_field(addr_dict.get("postcode"))
    city = _clean_field(addr_dict.get("city"))
    country = _clean_field(addr_dict.get("country"))

    company_name = _clean_field(parsed_json.get("company_name"))
    handelsregister = _clean_field(parsed_json.get("handelsregister"))
    vat_number = _clean_field(parsed_json.get("vat_number"))
    phone = _clean_field(parsed_json.get("phone"))
    email = _clean_field(parsed_json.get("email"))
    if email:
        email = email.lower()
    responsible_person = _clean_field(parsed_json.get("responsible_person"))

    any_detected = any(
        v is not None
        for v in (
            company_name,
            street,
            house_no,
            postcode,
            city,
            country,
            handelsregister,
            vat_number,
            phone,
            email,
            responsible_person,
        )
    )

    if not any_detected:
        status = CompanyStatus.PARSING_FAILED
    elif all(v is not None for v in (postcode, city, street, house_no)):
        status = CompanyStatus.OK
    else:
        status = CompanyStatus.ADDRESS_INCOMPLETE

    return status, {
        "legal_name": company_name or fallback_company_name,
        "postal_address": format_postal_address(addr_dict) if addr_dict else _clean_field(addr),
        "handelsregister": handelsregister,
        "vat_number": vat_number,
        "phone": phone,
        "email": email,
        "responsible_person": responsible_person,
        "raw_json": parsed_json,
    }
