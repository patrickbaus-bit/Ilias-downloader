#!/usr/bin/env python3
"""Move already downloaded files to where the current sorting rules put them.

Uses herkunft.json, which every sync fills with the ILIAS folders of each file. Only files that
lie in one of the downloader's own folders (Vorlesung, Übung/Aufgaben, Sonstiges, …) are moved;
folders you created yourself, Q-Summit and the like stay untouched. Nothing is overwritten or
deleted. Without --ausfuehren only the list is shown.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import unicodedata
from pathlib import Path

import settings
from download_ilias import HashCache, file_digest, read_json, write_json
from material_layout import download_category

# Folders the downloader creates itself; only files in these are moved.
OWN_FOLDERS = {
    "Vorlesung", "Vorlesung/Literatur", "Übung/Aufgaben", "Übung/Loesungen",
    "Übung/Onlinequiz/Aufgaben", "Übung/Onlinequiz/Loesungen", "Tutorium/Aufgaben", "Tutorium/Loesungen",
    "Tutorium/Folien", "Tutorium/Sachverhalte", "Tutorium/Literatur", "Tutorium/Zusatzfaelle",
    "Prüfung", "Prüfung/Aufgaben", "Prüfung/Loesungen", "Lernmaterial", "Organisatorisches", "Sonstiges",
}
MD_MANIFEST = ".ilias-md-manifest.json"


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def files_in(course_dir: Path):
    for directory, subdirs, filenames in os.walk(course_dir):
        subdirs[:] = [d for d in subdirs if not d.startswith(".") and not d.casefold().startswith("markdown")]
        for name in filenames:
            path = Path(directory) / name
            if not name.startswith((".", "~$")) and not path.is_symlink():
                yield path


def digest_of(path: Path, cache: HashCache) -> str:
    info = path.stat()
    digest = cache.lookup(path, info)
    if not digest:
        digest = file_digest(path)
        cache.store(path, info, digest)
    return digest


def plan(course_dir: Path, course: str, origins: dict[str, str], cache: HashCache,
         only_own: bool) -> list[tuple[Path, Path]]:
    """[(file, new folder)] for files whose folder differs from the current rules."""
    moves = []
    if not course_dir.is_dir():
        return moves
    for path in sorted(files_in(course_dir)):
        folder = nfc(path.parent.relative_to(course_dir).as_posix())
        if only_own and folder not in OWN_FOLDERS:
            continue
        try:
            text = origins.get(digest_of(path, cache))
        except OSError:
            continue
        if text is None:
            continue
        target = download_category(text, course)
        # Sonstiges is the rule of last resort: a file already sorted somewhere stays there.
        if target == Path("Sonstiges"):
            continue
        if nfc(target.as_posix()) != folder:
            moves.append((path, course_dir / target))
    return moves


def free_name(target: Path) -> Path:
    stem, suffix, n = target.stem, target.suffix, 2
    while target.exists():
        target = target.with_name(f"{stem} ({n}){suffix}")
        n += 1
    return target


def remove_empty(directory: Path, stop: Path) -> None:
    while directory != stop and directory.is_dir():
        (directory / ".DS_Store").unlink(missing_ok=True)
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def move_markdown(md_root: Path, manifest: dict, old: Path, new: Path, root: Path) -> None:
    """Move the Markdown copy along, so it is not converted again."""
    key = old.relative_to(root).as_posix()
    entry = manifest.pop(key, None) or manifest.pop(nfc(key), None)
    if not entry:
        return
    new_key = new.relative_to(root).as_posix()
    if entry.get("out"):
        old_out = md_root / entry["out"]
        new_out = md_root / Path(new_key).parent / Path(entry["out"]).name
        if old_out.exists() and not new_out.exists():
            new_out.parent.mkdir(parents=True, exist_ok=True)
            text = old_out.read_text(encoding="utf-8")
            text = text.replace(f"quelle: {json.dumps(key, ensure_ascii=False)}",
                                f"quelle: {json.dumps(new_key, ensure_ascii=False)}", 1)
            new_out.write_text(text, encoding="utf-8")
            os.utime(new_out, (old_out.stat().st_atime, old_out.stat().st_mtime))
            old_out.unlink()
            figures = old_out.with_name(f"{old_out.stem}.abbildungen")
            if figures.is_dir():
                figures.rename(new_out.with_name(f"{new_out.stem}.abbildungen"))
            remove_empty(old_out.parent, md_root)
            entry["out"] = new_out.relative_to(md_root).as_posix()
        else:
            entry.pop("out", None)  # converted again on the next run
    manifest[new_key] = entry


def main() -> None:
    parser = argparse.ArgumentParser(description="Vorhandene ILIAS-Dateien nach den aktuellen Regeln neu einsortieren.")
    parser.add_argument("--ausfuehren", action="store_true", help="Wirklich verschieben (sonst nur Vorschau)")
    parser.add_argument("--kurs", help="Nur Kurse, deren Name diesen Text enthält")
    args = parser.parse_args()

    config = settings.load()
    root = Path(config["semester_dir"]).expanduser().resolve()
    md_root = Path(config["markdown_dir"]).expanduser().resolve()
    all_origins = read_json(settings.ORIGIN_FILE)
    if not all_origins:
        raise SystemExit("Noch keine Herkunftsdaten. Bitte zuerst einmal ./run.sh ausführen.")
    cache = HashCache(settings.HASH_CACHE_FILE)
    published = read_json(settings.PUBLISHED_FILE)
    md_manifest_path = md_root / MD_MANIFEST
    md_manifest = read_json(md_manifest_path)

    total = 0
    for course, origins in sorted(all_origins.items()):
        if args.kurs and args.kurs.casefold() not in course.casefold():
            continue
        mirror_moves = plan(settings.MIRROR_DIR / course, course, origins, cache, only_own=False)
        moves = plan(root / course, course, origins, cache, only_own=True)
        if not moves and not mirror_moves:
            continue
        print(f"\n{course}: {len(moves)} Dateien")
        for path, target in moves:
            old = path.parent.relative_to(root / course).as_posix()
            new = target.relative_to(root / course).as_posix()
            print(f"  {path.name}\n      {old}  →  {new}")
        total += len(moves)
        if not args.ausfuehren:
            continue
        for base, items, is_mirror in ((settings.MIRROR_DIR / course, mirror_moves, True), (root / course, moves, False)):
            for path, target_dir in items:
                target_dir.mkdir(parents=True, exist_ok=True)
                target = free_name(target_dir / path.name)
                info = path.stat()
                digest = cache.lookup(path, info)
                path.rename(target)
                if digest:
                    cache.store(target, target.stat(), digest)
                if is_mirror:
                    old_key = f"{course}/{path.relative_to(base).as_posix()}"
                    if old_key in published:
                        published[f"{course}/{target.relative_to(base).as_posix()}"] = published.pop(old_key)
                else:
                    move_markdown(md_root, md_manifest, path, target, root)
                remove_empty(path.parent, base)
    if args.ausfuehren:
        cache.forget_missing(settings.MIRROR_DIR)
        cache.save()
        write_json(settings.PUBLISHED_FILE, published)
        if md_manifest:
            md_manifest_path.write_text(json.dumps(md_manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n{total} Dateien verschoben.")
    elif total:
        print(f"\n{total} Dateien würden verschoben. Ausführen mit: ./sortieren.sh --ausfuehren")
    else:
        print("Alles liegt bereits richtig.")


if __name__ == "__main__":
    main()
