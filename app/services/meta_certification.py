"""Normalized age classification helpers for `/api/meta/*` (Plan B5).

Maps free-form FR/US certification strings to closed enumerations, preserving
any unmappable raw value in `certFrRaw` / `certUsRaw`, and derives a single
consolidated `minAge` (int) for FlexHubTV's Kids Guard.

Priority for `minAge`:
    1. `isAdult == True` -> always 18 (never relaxed).
    2. `certFr` (French CSA/ARCOM scale)
    3. `certUs` (US MPAA / TV Parental Guidelines)
    4. `certification` (fallback raw string, parsed as FR then US then integer)
"""
from __future__ import annotations

import re
from typing import Optional

VALID_CERT_FR: frozenset[str] = frozenset({"TP", "10", "12", "16", "18"})
VALID_CERT_US: frozenset[str] = frozenset({
    "G", "PG", "PG-13", "R", "NC-17",
    "TV-Y", "TV-Y7", "TV-G", "TV-PG", "TV-14", "TV-MA",
})

_FR_ALIASES: dict[str, str] = {
    "TP": "TP",
    "U": "TP",
    "TOUS PUBLICS": "TP",
    "TOUT PUBLIC": "TP",
    "ALL": "TP",
    "0": "TP",
    "0+": "TP",
    "10": "10",
    "-10": "10",
    "10+": "10",
    "12": "12",
    "-12": "12",
    "12+": "12",
    "16": "16",
    "-16": "16",
    "16+": "16",
    "18": "18",
    "-18": "18",
    "18+": "18",
    "X": "18",
    "XXX": "18",
}

_US_ALIASES: dict[str, str] = {
    "G": "G",
    "PG": "PG",
    "PG-13": "PG-13",
    "PG13": "PG-13",
    "PG 13": "PG-13",
    "R": "R",
    "NC-17": "NC-17",
    "NC17": "NC-17",
    "NC 17": "NC-17",
    "TV-Y": "TV-Y",
    "TVY": "TV-Y",
    "TV Y": "TV-Y",
    "TV-Y7": "TV-Y7",
    "TVY7": "TV-Y7",
    "TV Y7": "TV-Y7",
    "TV-Y7-FV": "TV-Y7",
    "TV-G": "TV-G",
    "TVG": "TV-G",
    "TV G": "TV-G",
    "TV-PG": "TV-PG",
    "TVPG": "TV-PG",
    "TV PG": "TV-PG",
    "TV-14": "TV-14",
    "TV14": "TV-14",
    "TV 14": "TV-14",
    "TV-MA": "TV-MA",
    "TVMA": "TV-MA",
    "TV MA": "TV-MA",
}

_FR_MIN_AGE: dict[str, int] = {
    "TP": 0,
    "10": 10,
    "12": 12,
    "16": 16,
    "18": 18,
}

_US_MIN_AGE: dict[str, int] = {
    "G": 0,
    "TV-Y": 0,
    "TV-G": 0,
    "TV-Y7": 7,
    "PG": 10,
    "TV-PG": 10,
    "PG-13": 13,
    "TV-14": 14,
    "R": 17,
    "TV-MA": 17,
    "NC-17": 18,
}

_SPACE_RE = re.compile(r"\s+")
_AGE_NUM_RE = re.compile(r"^-?(\d{1,2})\+?$")


def _clean_cert(raw: Optional[str]) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    s = _SPACE_RE.sub(" ", raw.strip())
    if not s or s.upper() in ("N/A", "NONE", "NULL"):
        return None
    return s


def normalize_cert_fr(raw: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Return `(normalized_cert_fr, cert_fr_raw)`.

    When *raw* maps to the closed FR scale (`TP`, `10`, `12`, `16`, `18`),
    returns `(mapped, None)`. When *raw* is non-empty but unmappable, returns
    `(None, cleaned_raw)`.
    """
    cleaned = _clean_cert(raw)
    if cleaned is None:
        return None, None
    key = cleaned.upper()
    mapped = _FR_ALIASES.get(key)
    if mapped is not None:
        return mapped, None
    return None, cleaned


def normalize_cert_us(raw: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Return `(normalized_cert_us, cert_us_raw)`.

    When *raw* maps to the closed US scale, returns `(mapped, None)`. When *raw*
    is non-empty but unmappable, returns `(None, cleaned_raw)`.
    """
    cleaned = _clean_cert(raw)
    if cleaned is None:
        return None, None
    key = cleaned.upper()
    mapped = _US_ALIASES.get(key)
    if mapped is not None:
        return mapped, None
    return None, cleaned


def compute_min_age(
    *,
    cert_fr: Optional[str] = None,
    cert_us: Optional[str] = None,
    certification: Optional[str] = None,
    is_adult: Optional[bool] = None,
) -> Optional[int]:
    """Compute consolidated minimum age (priority: isAdult=18 > certFr > certUs > certification)."""
    if is_adult is True:
        return 18

    if cert_fr:
        norm_fr, _ = normalize_cert_fr(cert_fr)
        if norm_fr is not None:
            return _FR_MIN_AGE[norm_fr]

    if cert_us:
        norm_us, _ = normalize_cert_us(cert_us)
        if norm_us is not None:
            return _US_MIN_AGE[norm_us]

    cleaned_cert = _clean_cert(certification)
    if cleaned_cert:
        norm_fr, _ = normalize_cert_fr(cleaned_cert)
        if norm_fr is not None:
            return _FR_MIN_AGE[norm_fr]
        norm_us, _ = normalize_cert_us(cleaned_cert)
        if norm_us is not None:
            return _US_MIN_AGE[norm_us]
        m = _AGE_NUM_RE.fullmatch(cleaned_cert)
        if m:
            age = int(m.group(1))
            if 0 <= age <= 21:
                return age

    return None


def normalize_certifications(
    *,
    raw_cert_fr: Optional[str] = None,
    raw_cert_us: Optional[str] = None,
    raw_certification: Optional[str] = None,
    is_adult: Optional[bool] = None,
) -> dict[str, Optional[str | int]]:
    """Normalize FR/US certifications and compute consolidated `certification` & `minAge`."""
    cert_fr, cert_fr_raw = normalize_cert_fr(raw_cert_fr)
    cert_us, cert_us_raw = normalize_cert_us(raw_cert_us)
    # Consolidated certification keeps priority FR > US > fallback raw certification
    # (preserving normalized values when available, or raw fallback if neither FR/US matched).
    certification = cert_fr or cert_us or _clean_cert(raw_certification) or cert_fr_raw or cert_us_raw
    min_age = compute_min_age(
        cert_fr=cert_fr,
        cert_us=cert_us,
        certification=raw_certification or certification,
        is_adult=is_adult,
    )
    return {
        "certFr": cert_fr,
        "certFrRaw": cert_fr_raw,
        "certUs": cert_us,
        "certUsRaw": cert_us_raw,
        "certification": certification,
        "minAge": min_age,
    }
