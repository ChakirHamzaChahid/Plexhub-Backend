import datetime as _dt
import re
import unicodedata


_LEADING_PIPE_RE = re.compile(r"^\|[^|]+\|\s*")
_LEADING_BRACK_RE = re.compile(r"^\[[^\]]+\]\s*")
# Country/language prefix: exactly 2 uppercase letters followed by " - " (FR, NF, SC, EN, ...)
_COUNTRY_PREFIX_RE = re.compile(r"^[A-Z]{2}\s*-\s*")
# Trailing brackets carry quality/audio info: "[FHD MULTi-SUBAR]", "[VOSTFR]", "[4K]", ...
_TRAIL_BRACKET_RE = re.compile(r"\s*\[[^\]]*\]\s*$")
# Trailing quality keyword as a separate word: " LQ", " HQ", " FHD", ...
# VFR/VFI/VFB cover French restored / Internet / Belgian dubs that the older
# IPTV providers add as a trailing tag.
_TRAIL_QUALITY_RE = re.compile(
    r"\s+(?:LQ|HQ|FHD|UHD|HD|SD|4K|VF|VFF|VFQ|VFR|VFI|VFB|VOSTFR|VOST|MULTI)\s*$",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\((\d{4})\)\s*$")
# Year in parentheses anywhere in the string (used by parse_title_year_and_suffix
# where qualifier suffixes may sit AFTER the year, e.g. "Les Experts (2000) (US)").
_YEAR_ANYWHERE_RE = re.compile(r"\((\d{4})\)")
# Any single-level parenthesized fragment — for extracting qualifier suffixes
# once the year has been pulled out.
_PAREN_FRAGMENT_RE = re.compile(r"\(([^()]+)\)")


def _strip_trailing_junk(title: str) -> str:
    """Strip trailing brackets and quality keywords until stable."""
    prev = None
    while prev != title:
        prev = title
        title = _TRAIL_BRACKET_RE.sub("", title).rstrip()
        title = _TRAIL_QUALITY_RE.sub("", title).rstrip()
    return title


def normalize_for_sorting(title: str) -> str:
    """
    Match Android StringNormalizer.normalizeForSorting().
    Strips leading articles, removes diacritics, strips punctuation, collapses
    whitespace and lowercases — so fuzzy matching compares on letters/digits only.
    """
    # Remove leading articles
    lower = title.lower()
    for article in [
        "the ", "a ", "an ",
        "le ", "la ", "les ", "l'",
        "un ", "une ", "des ",
    ]:
        if lower.startswith(article):
            title = title[len(article):]
            break

    # Normalize unicode (remove accents)
    nfkd = unicodedata.normalize("NFKD", title)
    stripped = "".join(c for c in nfkd if not unicodedata.combining(c))

    # NEW: drop everything but letters/digits/space (matches Kotlin [^\p{L}\p{N}\s])
    s = stripped.lower().replace("_", " ")
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ── Hardened title cleaner (sync entry point) ──────────────────────────────
# Quality / language / release tags stripped ANYWHERE (case-insensitive, whole
# word). Order matters in the regex: longer alternatives first (WEB-DL > WEB).
_QUALITY_TAGS = (
    # FHD sits before HD so the longer alternative wins. It was present in
    # `_TRAIL_QUALITY_RE` (the older parser) but missing here, so `clean_title`
    # shipped "The Captain FHD" to TMDB and got `no_candidates` every time.
    "2160P", "1080P", "720P", "576P", "480P", "4K", "FHD", "UHD", "HDLIGHT", "HDR", "HD", "SD",
    "HQ", "LQ", "X264", "X265", "H264", "H265", "HEVC", "WEB-DL", "WEBRIP", "WEB",
    "BLURAY", "BRRIP", "BDRIP", "DVDRIP", "AAC", "EAC3", "FLAC", "AC3", "DTS", "MULTI",
    "TRUEFRENCH", "SUBFRENCH", "VOSTFR", "VOST", "VFF", "VFQ", "VFI", "VFB", "VOF",
    "VFF2", "VF2", "VF", "VO", "FANSUB",
)
_QUALITY_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(t) for t in _QUALITY_TAGS) + r")\b",
    re.IGNORECASE,
)
# Leading language/country prefix followed by a separator: "Fr - ", "FRA - ",
# "VOSTFR - ", "VF | ", "FR_ ", "NF: " … (case-insensitive, may be stacked).
_LANG_PREFIX_TOKENS = (
    "VOSTFR", "VOST", "MULTI", "TRUEFRENCH", "VFF", "VFQ", "VFI", "VFB", "VF",
    "VO", "FR", "FRA", "EN", "US", "UK", "NF", "SC", "AR", "PL", "DE", "ES", "IT",
)
# A separator makes the prefix unambiguous, so the WHOLE token list applies
# and the trailing space is optional ("FR|Les Visiteurs" is as much a prefix
# as "FR | Les Visiteurs", and "FR_ XXx" uses "_").
_LANG_PREFIX_RE = re.compile(
    r"^\s*(?:" + "|".join(_LANG_PREFIX_TOKENS) + r")\s*[-|:/\[_]\s*",
    re.IGNORECASE,
)

# Tokens safe to strip when followed by nothing but a SPACE ("FR Les
# Châtiments" — 213 such titles in the real catalogue). Deliberately a SUBSET
# of `_LANG_PREFIX_TOKENS`: every excluded token starts a genuine title, and
# without a separator there is nothing left to tell them apart —
#   "US Marshals", "IT Chapter Two", "UK 18", "EN route", "SC Fantasy"
# would all lose their first word. The survivors here are release/language
# markers that never open a real title.
_SPACE_PREFIX_TOKENS = (
    "VOSTFR", "VOST", "TRUEFRENCH", "MULTI", "VFF", "VFQ", "VFI", "VFB",
    "VF", "VO", "FR", "FRA",
)
_SPACE_PREFIX_RE = re.compile(
    r"^\s*(?:" + "|".join(_SPACE_PREFIX_TOKENS) + r")\s+(?=\S)",
)
# Generic all-caps 2-4 letter code prefix ("DE - ", "ZX | ") — case-sensitive
# so it never eats a real lowercase title word.
#
# `:` is NOT a separator here: it is ordinary title punctuation after an
# acronym, and accepting it turned "NCIS: Los Angeles" into "Los Angeles"
# (4 such rows in the real catalogue). Language tokens keep `:` above, where
# the closed token list makes it safe.
_CAPS_PREFIX_RE = re.compile(r"^\s*[A-Z]{2,4}\s*[-|]\s+")
# Uppercase language/section prefix with pipe, e.g. "TAMIL| Pattas", "MALAYALAM| ...".
#
# CLOSED list on purpose. The former generic `[A-Z]{2,14}\|` ate the first
# word of any upper-case title written with a pipe ("SHERLOCK | The
# Abominable Bride" became "The Abominable Bride", "CHERNOBYL | ..." lost
# its name), and the fixed-point loop in `clean_title` then kept going.
# Only panel section markers that never open a real title are stripped;
# 2-4 letter codes are still covered by `_CAPS_PREFIX_RE` (unchanged).
_LONG_PIPE_PREFIX_TOKENS = (
    # languages / regions used as panel sections
    "TAMIL", "MALAYALAM", "TELUGU", "HINDI", "KANNADA", "BENGALI", "PUNJABI",
    "MARATHI", "URDU", "ARABIC", "ARABE", "TURKISH", "TURC", "PERSIAN",
    "KURDISH", "GERMAN", "SPANISH", "ITALIAN", "FRENCH", "FRANCAIS", "ENGLISH",
    "PORTUGAL", "BRAZIL", "LATINO", "POLISH", "DUTCH", "RUSSIAN", "ALBANIA",
    "KOREAN", "JAPAN", "CHINESE", "AFRICA", "NORDIC", "ROMANIA", "GREEK",
    "VOSTFR", "TRUEFRENCH", "MULTI",
    # providers / catalogue sections
    "NETFLIX", "DISNEY", "AMAZON", "PRIME", "APPLE", "CANAL", "STARZ",
    "SHOWTIME", "PARAMOUNT", "PEACOCK",
)
_LONG_PIPE_PREFIX_RE = re.compile(
    r"^\s*(?:" + "|".join(sorted(_LONG_PIPE_PREFIX_TOKENS, key=len, reverse=True))
    + r")\s*\|\s*"
)
# Trailing language/pack markers like "Title |FR|", "Title _FR", "Title - FR".
# The piped marker must be a single short token ("|FR|", "|VOSTFR|"); the
# underscored one must be a known language token — "Foo _bar" is not a tag.
_TRAILING_LANG_TAG_RE = re.compile(
    r"(?:\s*\|\s*[A-Za-z0-9+]{1,8}\s*\|\s*"
    r"|\s+_(?:" + "|".join(_LANG_PREFIX_TOKENS) + r")\s*"
    r"|\s+-\s*(?:FR|EN|VF|VOSTFR|MULTI)\s*)$",
    re.IGNORECASE,
)
# French box-set / pack marker ("intégrales des saisons", "INTEGRALE VOF 576p
# Opu", "L'intégrale de la série", ...). Only the FRENCH forms (accented, or
# ending in -e): the English "integral" opens real titles ("The Integral
# Trees"). The marker is only removed — with its tail — when that tail is
# pack/release noise (see `_strip_integrale_suffix`), never `.*$` blindly:
# "Calcul intégral pour les nuls" must keep every word.
_INTEGRALE_MARKER_RE = re.compile(
    r"(?<=\S)\s+(?:l['’]\s*)?int(?:égrales?|égral|egrales?)\b",
    re.IGNORECASE,
)
# Words a pack tail may contain ("de la série", "des saisons", "saisons 1 à 7").
_PACK_TAIL_WORDS = frozenset({
    "de", "la", "le", "les", "des", "du", "d", "l", "et", "a", "en",
    "serie", "series", "saison", "saisons", "season", "seasons", "s",
    "complete", "completes", "complet", "complets", "coffret", "pack",
    "episodes", "episode", "ep", "eps", "integrale", "integrales", "integral",
})
_TAIL_TOKEN_RE = re.compile(r"\w+")
_LEADING_PIPE_MARK_RE = re.compile(r"^\s*\|\s*[A-Za-z0-9+&.\-]{1,10}\s*\|\s*")
_LEADING_BRACKET_MARK_RE = re.compile(r"^\s*\[[^\]]*\]\s*")
_YEAR_TOKEN_RE = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")
# Upper bound for a BARE 4-digit token to be read as a release year. Computed
# once at import (a long-lived process must not reject next year's titles, so
# it carries a margin for announced-but-unreleased items).
_MAX_PLAUSIBLE_YEAR = _dt.date.today().year + 2
_PARENS_YEAR_RE = re.compile(r"[(\[]\s*((?:19|20)\d{2})\s*[)\]]")
_ANY_BRACKET_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_ORPHAN_EDGE_RE = re.compile(r"^[\s\-|:._]+|[\s\-|:._]+$")


def _fold(token: str) -> str:
    decomposed = unicodedata.normalize("NFKD", token.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _is_pack_tail(tail: str) -> bool:
    """True when ``tail`` (text after an "intégrale" marker) is pack/release noise.

    Every token must be a pack word ("de la série"), carry a digit ("160EP",
    "576p"), be all-caps ("VOF", "MMCC"), or be a quality tag; a single final
    release-group token ("Opu") is tolerated once a release token was seen.
    Anything else is ordinary title text, and the marker stays.
    """
    tokens = _TAIL_TOKEN_RE.findall(tail)
    saw_release = False
    for i, tok in enumerate(tokens):
        if _fold(tok) in _PACK_TAIL_WORDS:
            continue
        if any(c.isdigit() for c in tok) or (len(tok) >= 2 and tok.isupper()) \
                or _QUALITY_RE.fullmatch(tok):
            saw_release = True
            continue
        if i == len(tokens) - 1 and saw_release:
            continue
        return False
    return True


def _strip_integrale_suffix(title: str) -> str:
    """Drop a French "intégrale" pack marker and its noise tail, nothing else."""
    for m in _INTEGRALE_MARKER_RE.finditer(title):
        tail = title[m.end():]
        if not tail.strip() and not _fold(m.group(0).strip()).endswith(("e", "es")):
            # Bare masculine adjective at the end ("Le Ski intégral"): a title
            # word, not the feminine pack noun ("Friends L'intégrale").
            continue
        if _is_pack_tail(tail):
            return title[: m.start()]
    return title


def clean_title(raw: str) -> tuple[str, int | None]:
    """Hardened cleaner for Xtream titles → (clean_title, year).

    Strips stacked language/country prefixes, scene separators, the year (in
    parentheses OR bare), quality/release tags anywhere, and leftover brackets —
    while PRESERVING meaningful punctuation inside the title (e.g. the ``-`` in
    "Spider-Man" or "Skarb narodow-Ksiega tajemnic"). Returns the raw string
    untouched if cleaning would empty it (avoids "Unknown" collisions).
    """
    if not raw:
        return ("Unknown", None)
    title = raw

    def _strip_prefixes(value: str) -> str:
        """Leading markers + stacked language/country prefixes, to a fixed
        point. Run TWICE: a quality tag in front ("4K FR Avatar") hides the
        language prefix behind it, and quality tags are only removed at
        step 4 — so a single pass left "FR Avatar"."""
        prev = None
        while prev != value:
            prev = value
            value = _LEADING_PIPE_MARK_RE.sub("", value)
            value = _LEADING_BRACKET_MARK_RE.sub("", value)
            value = _LANG_PREFIX_RE.sub("", value)
            value = _SPACE_PREFIX_RE.sub("", value)
            value = _CAPS_PREFIX_RE.sub("", value)
            value = _LONG_PIPE_PREFIX_RE.sub("", value)
        return value

    # 1) Leading markers + stacked language/country prefixes (loop until stable).
    title = _strip_prefixes(title)

    # 2) Scene separators: dotted/underscored names with no spaces → spaces.
    if " " not in title.strip() and ("." in title or "_" in title):
        title = title.replace(".", " ").replace("_", " ")

    # 3) Year — prefer a parenthesized year, else the last bare plausible year.
    year: int | None = None
    year_was_bare = False
    pm = list(_PARENS_YEAR_RE.finditer(title))
    if pm:
        year = int(pm[-1].group(1))
        title = title[: pm[-1].start()] + " " + title[pm[-1].end():]
    else:
        ym = list(_YEAR_TOKEN_RE.finditer(title))
        if ym:
            m = ym[-1]
            candidate = int(m.group(0))
            # A BARE number is only a release year if it could be one. Without
            # this, "Blade Runner 2049" lost its 2049 and was searched as
            # "Blade Runner" filtered to year 2049 — no match, then the
            # no-year retry happily returned the 1982 film instead. A
            # parenthesized year above is trusted as-is: the author marked it.
            if candidate <= _MAX_PLAUSIBLE_YEAR:
                year_was_bare = True
                year = candidate
                title = title[: m.start()] + " " + title[m.end():]

    # 4) Quality/release/language tags anywhere, integrale pack suffixes, and
    #    trailing language markers, then re-strip prefixes the removed tag was shielding.
    title = _strip_integrale_suffix(title)
    title = _TRAILING_LANG_TAG_RE.sub("", title)
    title = _QUALITY_RE.sub(" ", title)
    title = _strip_prefixes(title.strip())

    # 5) Leftover brackets/braces/parens (non-year), in a loop.
    prev = None
    while prev != title:
        prev = title
        title = _ANY_BRACKET_RE.sub(" ", title)

    # 6) Final tidy: collapse spaces, strip orphan edge separators.
    title = re.sub(r"\s+", " ", title).strip()
    title = _ORPHAN_EDGE_RE.sub("", title)
    title = re.sub(r"\s+", " ", title).strip()

    if not title:
        # Removing a BARE number emptied the title, so that number WAS the
        # title — "1917", "2012", "1984" and "1992" are all real films.
        # Keeping it as a year searched TMDB for an empty title filtered to
        # that year; a panel prefix made it worse ("FR| 1992" fell back to
        # the RAW string, prefix included, which never matched anything).
        # A PARENTHESISED year stays a year: the author marked it as one, so
        # "(2020)" is a title-less row, not a film called 2020.
        if year is not None and year_was_bare:
            return (str(year), None)
        return (raw.strip() or "Unknown", year)
    return (title, year)


def parse_title_year_and_suffix(raw: str) -> tuple[str, int | None, str | None]:
    """Parse an IPTV title like the legacy year-only parser, but also extract a qualifier suffix.

    The Xtream catalog often distinguishes versions of the same media via a
    qualifier in parentheses — e.g. "Les Experts (2000) (US)" vs
    "Les Experts (2000) (HD)". The Jellyfin convention is "Title (Year)" with
    nothing else, so we strip everything by default but return the qualifier
    so the caller can re-attach it on collisions.

    Returns:
        (clean_title, year, suffix) — suffix is None if no non-year qualifier
        was found, otherwise a single string joining all extracted qualifiers
        with " " (e.g. "US", "HD", "VOSTFR FR", ...).

    Examples:
        "Les Experts (2000) (US)"        -> ("Les Experts", 2000, "US")
        "Les Experts (2000) (HD)"        -> ("Les Experts", 2000, "HD")
        "Les Experts (2000)"             -> ("Les Experts", 2000, None)
        "FR - Les Experts (2000) (US)"   -> ("Les Experts", 2000, "US")
        "Better Man (2024) [FHD]"        -> ("Better Man", 2024, None)
        "Foo (US)"                       -> ("Foo", None, "US")
    """
    title = _LEADING_PIPE_RE.sub("", raw)
    title = _LEADING_BRACK_RE.sub("", title)
    title = _COUNTRY_PREFIX_RE.sub("", title)
    title = _strip_trailing_junk(title)

    year: int | None = None
    year_match = _YEAR_ANYWHERE_RE.search(title)
    if year_match:
        year = int(year_match.group(1))
        title = (title[: year_match.start()] + title[year_match.end():])

    # Extract every remaining (non-year) parenthesized fragment as a qualifier.
    suffixes: list[str] = []
    while True:
        m = _PAREN_FRAGMENT_RE.search(title)
        if not m:
            break
        content = m.group(1).strip()
        title = (title[: m.start()] + title[m.end():])
        if content and not _YEAR_ANYWHERE_RE.fullmatch(f"({content})"):
            suffixes.append(content)

    title = _strip_trailing_junk(title)
    title = re.sub(r"\s+", " ", title).strip()

    if not title:
        # The source title was nothing but year and/or qualifier(s) — preserve
        # it intact rather than collapsing to "Unknown" which loses info AND
        # collisions with every other empty-after-strip title.
        fallback = (raw or "").strip()
        if fallback:
            return (fallback, None, None)
        return ("Unknown", None, None)

    suffix = " ".join(suffixes) if suffixes else None
    return (title, year, suffix)


def parse_rating(value) -> float | None:
    """Safely parse a rating value to float."""
    if value is None:
        return None
    try:
        val = float(value)
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None
