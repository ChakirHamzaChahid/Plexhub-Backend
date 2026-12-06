"""Tests for the hardened Xtream title cleaner + normalizer (scraping plan §4)."""
import pytest

from app.utils.string_normalizer import clean_title, normalize_for_sorting


class TestCleanTitle:
    @pytest.mark.parametrize("raw, expected", [
        ("Avatar (FR)", ("Avatar", None)),
        ("Avatar (2009) (FR)", ("Avatar", 2009)),
        ("VOSTFR - Dune", ("Dune", None)),
        ("Fr - Le Parrain", ("Le Parrain", None)),
        ("FRA - Le Parrain (1972)", ("Le Parrain", 1972)),
        ("Spider-Man : No Way Home (2021) MULTI 1080p", ("Spider-Man : No Way Home", 2021)),
        ("Le.Cygne.Noir.2010.MULTI.1080p", ("Le Cygne Noir", 2010)),
        ("Oppenheimer 2023", ("Oppenheimer", 2023)),
        ("John Wick [4K] [MULTI]", ("John Wick", None)),
        ("|VM| Tulsa King  (2022)", ("Tulsa King", 2022)),
        ("Black Widow (2021) [FHD MULTi-SUBAR]", ("Black Widow", 2021)),
        ("Skarb narodow-Ksiega tajemnic (2007) [PL]", ("Skarb narodow-Ksiega tajemnic", 2007)),
    ])
    def test_table(self, raw, expected):
        assert clean_title(raw) == expected

    @pytest.mark.parametrize("raw, expected_title", [
        # A bare space was NOT accepted as a prefix separator, so 213 real
        # catalogue titles reached TMDB as "FR <titre>" and never matched.
        ("FR Les Châtiments", "Les Châtiments"),
        ("FR Casque et talons hauts", "Casque et talons hauts"),
        ("VOSTFR Parasite", "Parasite"),
        ("VF Le Roi Lion", "Le Roi Lion"),
        # `[` as separator: no closing bracket ever comes, so the leftover
        # bracket pass could not help either.
        ("FR[ Les Enfants perdus", "Les Enfants perdus"),
        # Separator with no space after it.
        ("FR|Les Visiteurs", "Les Visiteurs"),
        # A quality tag in front hides the language prefix behind it, and
        # quality tags are only stripped after the prefix pass.
        ("4K FR Avatar", "Avatar"),
        ("FR - Le Parrain", "Le Parrain"),
        # FHD was listed in the older trailing-tag parser but NOT in the tag
        # set `clean_title` uses, so these reached TMDB verbatim and always
        # came back `no_candidates` (21 distinct catalogue titles).
        ("FR The Captain FHD", "The Captain"),
        ("FR The Bombardment FHD", "The Bombardment"),
        ("Avatar FHD MULTI", "Avatar"),
        ("FHD Le Parrain", "Le Parrain"),
    ])
    def test_strips_panel_language_prefixes(self, raw, expected_title):
        assert clean_title(raw)[0] == expected_title

    @pytest.mark.parametrize("raw", [
        # Every one of these starts with 2-4 uppercase letters followed by a
        # space. Stripping that blindly to fix "FR " would have destroyed
        # them — LEGO(33), WWE(16), USS(4), OSS(3) rows in the real catalogue.
        "LEGO Batman Le Film",
        "USS Indianapolis",
        "OSS 117 Rio ne répond plus",
        "WWE Raw",
        "THE Matrix",
        "US Marshals",
        "IT Chapter Two",
        "UK 18",
        "IFRI Story",
        # Pre-existing bug fixed in passing: `:` is ordinary punctuation after
        # an acronym, and accepting it as a prefix separator turned this into
        # "Los Angeles".
        "NCIS: Los Angeles",
    ])
    def test_never_eats_a_real_title_word(self, raw):
        assert clean_title(raw)[0] == raw

    @pytest.mark.parametrize("raw, expected", [
        # The number IS the title. Reading it as a year left an EMPTY title,
        # which fell back to the RAW string — prefix included, unmatchable.
        ("FR| 1992", ("1992", None)),
        ("1917", ("1917", None)),
        ("2012", ("2012", None)),
        ("FR| 1978 [VOSTFR]", ("1978", None)),
        # A bare number too far in the future is not a release year.
        ("Blade Runner 2049", ("Blade Runner 2049", None)),
        # ...but a plausible one still is, and a parenthesised year is
        # trusted as-is because the author marked it.
        ("Le Film 2024", ("Le Film", 2024)),
        ("Le Parrain (1972)", ("Le Parrain", 1972)),
    ])
    def test_a_number_that_is_the_title_is_not_a_year(self, raw, expected):
        assert clean_title(raw) == expected

    def test_empty_falls_back_to_raw(self):
        # Nothing but tags/year -> keep raw rather than collapse to "Unknown".
        title, year = clean_title("(2020)")
        assert year == 2020
        assert title == "(2020)"

    def test_none_safe(self):
        assert clean_title("") == ("Unknown", None)


class TestNormalizeForSorting:
    def test_strips_punctuation_and_lowercases(self):
        assert normalize_for_sorting("Spider-Man : No Way Home") == "spider man no way home"

    def test_strips_leading_article(self):
        assert normalize_for_sorting("The Matrix") == "matrix"

    def test_strips_accents(self):
        assert normalize_for_sorting("Les Misérables") == "miserables"

    def test_collapses_whitespace(self):
        assert normalize_for_sorting("A   :  B") == "b"


class TestLot13TitleCleaningRegressions:
    def test_fr_underscore_and_pipe_prefixes(self):
        assert clean_title("FR_ XXx") == ("XXx", None)
        assert clean_title("FR_ The Last Warrior") == ("The Last Warrior", None)
        assert clean_title("TAMIL| Pattas") == ("Pattas", None)

    def test_trailing_lang_markers(self):
        assert clean_title("Film Test |FR|") == ("Film Test", None)
        assert clean_title("Film Test _FR") == ("Film Test", None)

    def test_integrale_series_pack_suffixes(self):
        assert clean_title("NOOB intégrales des saisons") == ("NOOB", None)
        assert clean_title("Peaky Blinders iNTEGRALE CUSTOM AAC 2 0 QC") == ("Peaky Blinders", None)
        assert clean_title("Notre Belle Famille Step By Step 1991 Intégral 160EP Thebatou8652") == (
            "Notre Belle Famille Step By Step", 1991,
        )
        assert clean_title("Les Enquetes du Commissaire Maigret 1967 INTEGRALE VOF 576p Opu") == (
            "Les Enquetes du Commissaire Maigret", 1967,
        )
        assert clean_title("Les Demoiselles du téléphone Integrale MMCC") == (
            "Les Demoiselles du téléphone", None,
        )
        assert clean_title("Hartley Coeurs A Vif L'integrale") == ("Hartley Coeurs A Vif", None)
        assert clean_title("Over There L'intégrale de la série") == ("Over There", None)


class TestConservativeIntegraleAndPipeStripping:
    """Real titles that the former `.*$` / generic pipe rules destroyed."""

    @pytest.mark.parametrize(
        "raw, expected",
        [
            # The word is part of the title, not a pack marker: keep every word.
            ("Calcul intégral pour les nuls", "Calcul intégral pour les nuls"),
            ("Le Ski intégral (2019)", "Le Ski intégral"),
            ("Mathématiques intégrale et dérivée", "Mathématiques intégrale et dérivée"),
            # English "integral" is never a French pack marker.
            ("The Integral Trees", "The Integral Trees"),
            ("Integral Man 2021", "Integral Man"),
        ],
    )
    def test_integrale_in_real_titles_survives(self, raw, expected):
        assert clean_title(raw)[0] == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("Mad Men Intégrale Saisons 1 à 7", "Mad Men"),
            ("Friends L'intégrale", "Friends"),
            ("Kaamelott Integrale Complete MULTI 1080p", "Kaamelott"),
        ],
    )
    def test_integrale_pack_markers_still_stripped(self, raw, expected):
        assert clean_title(raw)[0] == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("SHERLOCK | The Abominable Bride", "SHERLOCK | The Abominable Bride"),
            ("CHERNOBYL| Le Documentaire", "CHERNOBYL| Le Documentaire"),
            # the orphan leading "|" is tidied, the words are kept
            ("|Love, Death & Robots| Volume 3", "Love, Death & Robots| Volume 3"),
            ("Foo Fighters _bar", "Foo Fighters _bar"),
        ],
    )
    def test_upper_case_or_piped_real_titles_survive(self, raw, expected):
        assert clean_title(raw)[0] == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("TAMIL| Pattas", "Pattas"),
            ("NETFLIX | Stranger Things", "Stranger Things"),
            ("|FR| Les Visiteurs", "Les Visiteurs"),
            ("| VOSTFR | Demon Slayer", "Demon Slayer"),
            ("Les Visiteurs |VF|", "Les Visiteurs"),
            ("Les Visiteurs _VOSTFR", "Les Visiteurs"),
        ],
    )
    def test_panel_markers_still_stripped(self, raw, expected):
        assert clean_title(raw)[0] == expected
