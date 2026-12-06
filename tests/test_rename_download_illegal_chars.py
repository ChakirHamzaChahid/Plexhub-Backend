"""tests/test_rename_download_illegal_chars.py — the one-shot on-disk rename
migration for NTFS-illegal characters (app/scripts/rename_download_illegal_chars.py).

The filesystem tests are POSIX-only: creating the very fixtures this migrates
(names with `: " ? * < > |`) is impossible on NTFS — which is exactly why the
bug only exists on a Linux volume served over Samba. The pure-string
`_fixed_name` check runs everywhere.
"""
from __future__ import annotations

import os

import pytest

from app.scripts.rename_download_illegal_chars import _fixed_name, main

_POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="NTFS cannot create the illegal-named fixtures this migrates",
)


def test_fixed_name_matches_sanitizer_illegal_char_step():
    # Same output as download_service._sanitize_segment's illegal-char step.
    assert _fixed_name("Wistoria: Wand and Sword (2024)") == "Wistoria - Wand and Sword (2024)"
    assert _fixed_name('a"b*c?d<e>f|g') == "abcdefg"
    assert _fixed_name("The Matrix (1999)") == "The Matrix (1999)"  # clean -> unchanged


def _make_tree(root):
    movie = root / "Wistoria: Wand and Sword (2024)"
    movie.mkdir(parents=True)
    (movie / "Wistoria: Wand and Sword (2024).mkv").write_bytes(b"x")

    ep_dir = root / "Series" / "Code Geass: Lelouch" / "Season 01"
    ep_dir.mkdir(parents=True)
    (ep_dir / 'Code Geass: Lelouch - S01E01 "Pilot"?.mkv').write_bytes(b"y")

    clean = root / "The Matrix (1999)"
    clean.mkdir()
    (clean / "The Matrix (1999).mkv").write_bytes(b"z")


@_POSIX_ONLY
class TestDryRun:
    def test_dry_run_changes_nothing(self, tmp_path, capsys):
        _make_tree(tmp_path)
        rc = main(["--root", str(tmp_path)])
        assert rc == 0
        # The original illegal-named paths are all still present.
        assert (tmp_path / "Wistoria: Wand and Sword (2024)").is_dir()
        assert (tmp_path / "Series" / "Code Geass: Lelouch").is_dir()
        out = capsys.readouterr().out
        assert "DRY-RUN" in out
        assert "Re-run with --apply" in out


@_POSIX_ONLY
class TestApply:
    def test_apply_renames_illegal_and_leaves_clean_untouched(self, tmp_path):
        _make_tree(tmp_path)
        assert main(["--root", str(tmp_path), "--apply"]) == 0

        # Movie: colon -> ' - ' on BOTH the folder and the file.
        newdir = tmp_path / "Wistoria - Wand and Sword (2024)"
        assert newdir.is_dir()
        assert (newdir / "Wistoria - Wand and Sword (2024).mkv").is_file()
        assert not (tmp_path / "Wistoria: Wand and Sword (2024)").exists()

        # Series: show folder + episode file both cleaned (deepest-first worked).
        show = tmp_path / "Series" / "Code Geass - Lelouch"
        assert show.is_dir()
        season_files = list((show / "Season 01").iterdir())
        assert len(season_files) == 1
        assert not (set('<>:"|?*') & set(season_files[0].name))

        # A clean tree is left exactly as-is.
        assert (tmp_path / "The Matrix (1999)" / "The Matrix (1999).mkv").is_file()

    def test_collision_never_clobbers_existing_target(self, tmp_path, capsys):
        (tmp_path / "A: B").mkdir()      # illegal-named source
        (tmp_path / "A - B").mkdir()     # its sanitized target already exists
        assert main(["--root", str(tmp_path), "--apply"]) == 0
        assert (tmp_path / "A: B").is_dir(), "source must be left intact on collision"
        assert (tmp_path / "A - B").is_dir()
        assert "COLLISION" in capsys.readouterr().out


def test_missing_root_returns_error_code(capsys, monkeypatch):
    from app.config import settings
    for key in ("DOWNLOAD_DIR", "DOWNLOAD_MOVIES_DIR", "DOWNLOAD_SERIES_DIR", "DOWNLOAD_ANIME_DIR"):
        monkeypatch.setattr(settings, key, "")
    assert main([]) == 2
    assert "no download root is configured" in capsys.readouterr().err


def test_default_root_set_is_every_configured_root_deduped(tmp_path, capsys, monkeypatch):
    """Cross-platform (no illegal names needed): which roots get scanned."""
    from app.config import settings
    from app.scripts.rename_download_illegal_chars import _dedupe_roots
    legacy, movies, series = tmp_path / "dl", tmp_path / "Films", tmp_path / "Series"
    nested = legacy / "Anime"
    for d in (legacy, movies, series, nested):
        d.mkdir()
    assert _dedupe_roots([str(legacy), str(movies), str(movies), str(nested), str(series)]) == [
        legacy.resolve(), movies.resolve(), series.resolve(),
    ]
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", str(legacy))
    monkeypatch.setattr(settings, "DOWNLOAD_MOVIES_DIR", str(movies))
    monkeypatch.setattr(settings, "DOWNLOAD_SERIES_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(settings, "DOWNLOAD_ANIME_DIR", str(nested))
    assert main([]) == 0
    captured = capsys.readouterr()
    assert captured.out.count("[DRY-RUN] scanning") == 2      # legacy + movies
    assert "not a directory, skipped" in captured.err         # missing series root
    # An explicit --root overrides the configured set.
    assert main(["--root", str(series)]) == 0
    assert capsys.readouterr().out.count("[DRY-RUN] scanning") == 1


@_POSIX_ONLY
def test_default_walks_every_configured_root_deduped(tmp_path, capsys, monkeypatch):
    """Without --root, the legacy root AND the per-library roots are scanned;
    a duplicate root and a root nested under another are walked only once."""
    from app.config import settings
    legacy = tmp_path / "dl"
    movies = tmp_path / "Films"
    series = tmp_path / "Series"
    nested_anime = legacy / "Anime"         # nested under the legacy root
    for d in (legacy, movies, series, nested_anime):
        d.mkdir()
    (movies / "Alien: Romulus").mkdir()
    (series / "Wisting: S1").mkdir()
    (nested_anime / "Re:Zero").mkdir()
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", str(legacy))
    monkeypatch.setattr(settings, "DOWNLOAD_MOVIES_DIR", str(movies))
    monkeypatch.setattr(settings, "DOWNLOAD_SERIES_DIR", str(movies))   # duplicate of movies
    monkeypatch.setattr(settings, "DOWNLOAD_ANIME_DIR", str(nested_anime))

    # Dry-run by default: plans the renames of legacy (+ nested anime) and
    # movies exactly once each; the duplicate/nested roots add nothing.
    assert main([]) == 0
    out = capsys.readouterr().out
    assert out.count("[DRY-RUN] scanning") == 2
    assert out.count("'Re:Zero'") == 1
    assert "[DRY-RUN] 2 rename(s)" in out
    assert (movies / "Alien: Romulus").is_dir()          # nothing touched

    monkeypatch.setattr(settings, "DOWNLOAD_SERIES_DIR", str(series))
    assert main(["--apply"]) == 0
    assert (movies / "Alien - Romulus").is_dir()
    assert (series / "Wisting - S1").is_dir()
    assert (nested_anime / "Re - Zero").is_dir()
