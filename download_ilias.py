#!/usr/bin/env python3
"""Download ILIAS course materials into one local folder per course (Uni Mannheim)."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from datetime import date
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

from playwright.sync_api import Error, Page, sync_playwright

import settings

HOST = "ilias.uni-mannheim.de"
HOME = f"https://{HOST}/ilias.php?baseClass=ilDashboardGUI&cmd=jumpToSelectedItems"
# Pages that list the courses and groups the user is a member of (ILIAS 7–9 variants).
MEMBERSHIP_PAGES = (
    f"https://{HOST}/ilias.php?baseClass=ilDashboardGUI&cmd=jumpToMemberships",
    f"https://{HOST}/ilias.php?baseClass=ilmembershipoverviewgui",
    HOME,
)
IDP_HOST = "idp.uni-mannheim.de"
OUTPUT = Path(settings.load()["semester_dir"])

FILE_LINK = re.compile(r"/goto\.php/(?:file|f|zip|exc|pdf)/|sendfile|cmd=deliver|cmd=download|cmd=sendfile|cmdclass=ilobjfilegui", re.I)
FOLDER_LINK = re.compile(r"/goto\.php/fold/|cmdclass=ilobjfoldergui", re.I)
HTML = ("text/html", "application/xhtml")


def ilias_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname == HOST


def traversal_key(url: str) -> str:
    """Collapse ILIAS action/tab URLs pointing to the same repository object."""
    parsed = urlparse(url)
    direct = re.search(r"/goto\.php/(crs|grp|fold)/(\d+)", parsed.path, re.I)
    if direct:
        return f"{direct.group(1).lower()}:{direct.group(2)}"
    if FOLDER_LINK.search(url):
        ref_ids = parse_qs(parsed.query).get("ref_id")
        if ref_ids:
            return f"fold:{ref_ids[0]}"
    return url


def safe_name(value: str, fallback: str = "Material") -> str:
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", value).strip(". ")
    return value[:160] or fallback


def response_filename(url: str, headers: dict[str, str], label: str) -> str:
    disposition = headers.get("content-disposition", "")
    encoded = re.search(r"filename\*=\s*[^']*''([^;]+)", disposition, re.I)
    quoted = re.search(r'filename\s*=\s*"([^"]+)"', disposition, re.I)
    plain = re.search(r'filename\s*=\s*([^;]+)', disposition, re.I)
    if encoded:
        name = unquote(encoded.group(1))
    elif quoted:
        name = quoted.group(1)
    elif plain:
        name = unquote(plain.group(1))
    else:
        link_label = label.rsplit("\n", 1)[-1]
        name = link_label if Path(link_label).suffix else Path(urlparse(url).path).name
        if not Path(name).suffix or name.lower() in ("goto.php", "ilias.php"):
            extension = mimetypes.guess_extension(headers.get("content-type", "").split(";", 1)[0]) or ""
            name = safe_name(link_label or "ilias-datei") + extension
    name = html.unescape(name)
    # ILIAS sends "&" in file names as "aamp;" (sometimes "amp;").
    name = re.sub(r"(?<![A-Za-z])a?amp;", "&", name)
    if not Path(name).suffix:
        name += mimetypes.guess_extension(headers.get("content-type", "").split(";", 1)[0]) or ""
    return safe_name(name, "ilias-datei")


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class HashCache:
    """SHA-256 per file, valid as long as size and modification time are unchanged.

    os.stat() never downloads a cloud file, so known files are checked without reading them.
    """

    def __init__(self, path: Path):
        self.path = path
        self.entries: dict[str, list] = read_json(path)
        self.seen: set[str] = set()

    def lookup(self, path: Path, info: os.stat_result) -> str | None:
        key = str(path)
        self.seen.add(key)
        entry = self.entries.get(key)
        if isinstance(entry, list) and len(entry) == 3 and entry[:2] == [info.st_size, info.st_mtime_ns]:
            return entry[2]
        return None

    def store(self, path: Path, info: os.stat_result, digest: str) -> None:
        self.entries[str(path)] = [info.st_size, info.st_mtime_ns, digest]
        self.seen.add(str(path))

    def forget_missing(self, directory: Path) -> None:
        """Drop entries below directory that the last scan did not see (deleted or moved files)."""
        prefix = str(directory) + os.sep
        for key in [key for key in self.entries if key.startswith(prefix) and key not in self.seen]:
            del self.entries[key]

    def save(self) -> None:
        write_json(self.path, self.entries)


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def existing_hashes(course_dir: Path, cache: HashCache) -> set[str]:
    # Generated Markdown/assets are not downloaded course originals. In particular,
    # reading cloud-backed generated files can block indefinitely.
    hashes = set()
    skipped = 0
    cached = 0

    hash_worker = """import hashlib, pathlib, sys
p = pathlib.Path(sys.argv[1])
if not p.is_file() or p.is_symlink():
    sys.exit(0)
h = hashlib.sha256()
with p.open('rb') as f:
    for chunk in iter(lambda: f.read(1024 * 1024), b''):
        h.update(chunk)
print(h.hexdigest())
"""

    print("  prüfe vorhandene Originaldateien …", flush=True)
    for directory, subdirs, filenames in os.walk(course_dir):
        subdirs[:] = [name for name in subdirs
                      if not name.startswith('.') and not name.casefold().startswith('markdown')
                      and not (Path(directory) / name).is_symlink()]
        for name in filenames:
            path = Path(directory) / name
            if name.startswith('.') or path.is_symlink():
                continue
            try:
                info = path.stat()
            except OSError as exc:
                skipped += 1
                print(f"  lokale Datei übersprungen: {path.relative_to(course_dir)} ({exc})", flush=True)
                continue
            known = cache.lookup(path, info)
            if known:
                hashes.add(known)
                cached += 1
                continue
            worker = None
            try:
                # Isolate filesystem reads: a cloud-provider read may not respond
                # to Python signal timers. The main process must remain responsive.
                worker = subprocess.Popen([sys.executable, '-c', hash_worker, str(path)],
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                output, error = worker.communicate(timeout=5)
                if worker.returncode:
                    raise OSError(error.decode(errors='replace').strip()[-300:])
                digest = output.decode().strip()
                if re.fullmatch(r'[0-9a-f]{64}', digest):
                    hashes.add(digest)
                    cache.store(path, info, digest)
            except (OSError, subprocess.TimeoutExpired) as exc:
                skipped += 1
                reason = 'Datei reagiert nicht innerhalb von 5 Sekunden' if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                print(f"  lokale Datei übersprungen: {path.relative_to(course_dir)} ({reason})", flush=True)
            finally:
                if worker is not None:
                    if worker.poll() is None:
                        worker.kill()
                        try:
                            worker.communicate(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            pass
                    if worker.stdout:
                        worker.stdout.close()
                    if worker.stderr:
                        worker.stderr.close()
    cache.forget_missing(course_dir)
    print(f"  {len(hashes)} Dateiinhalte geprüft ({cached} aus dem Cache), "
          f"{skipped} lokale Dateien übersprungen", flush=True)
    return hashes


def object_target(url: str) -> str | None:
    """Return 'crs/123' or 'grp/123' for a link to an ILIAS course or group, else None."""
    if not ilias_url(url):
        return None
    parsed = urlparse(url)
    patterns = (
        r"/goto\.php/(crs|grp)/(\d+)",          # ILIAS 9: /goto.php/crs/123
        r"/goto_[^/]*?_(crs|grp)_(\d+)\.html",   # static links: goto_client_crs_123.html
    )
    for pattern in patterns:
        match = re.search(pattern, parsed.path, re.I)
        if match:
            return f"{match.group(1).lower()}/{match.group(2)}"
    query = parse_qs(parsed.query)
    target = re.fullmatch(r"(crs|grp)_(\d+)", (query.get("target") or [""])[0], re.I)
    if target:
        return f"{target.group(1).lower()}/{target.group(2)}"
    ref = (query.get("ref_id") or [""])[0]
    cmd_class = (query.get("cmdClass") or query.get("cmdclass") or [""])[0].lower()
    if ref.isdigit() and cmd_class in ("ilobjcoursegui", "ilobjgroupgui"):
        return f"{'crs' if cmd_class == 'ilobjcoursegui' else 'grp'}/{ref}"
    return None


def discover_courses(page: Page) -> dict[str, str]:
    """Return {ILIAS target: title} for all courses and groups linked from the membership pages."""
    found: dict[str, str] = {}
    for url in MEMBERSHIP_PAGES:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        except Error:
            continue
        if not ilias_url(page.url):
            continue
        try:
            # The membership lists are partly filled in by JavaScript after the page loads.
            page.wait_for_load_state("networkidle", timeout=10_000)
        except Error:
            pass
        for href, label in content_links(page):
            target = object_target(href)
            title = re.sub(r"\s+", " ", label.split("\n", 1)[0]).strip()
            if target and title and len(title) > 2 and target not in found:
                found[target] = title
        if found and url != HOME:
            break
    return found


SEMESTER = re.compile(r"\((HWS|FSS|WT|ST|WS|SS)\s*(\d{4})(?:/\d{2,4})?\)", re.I)
# Order within a year: spring/summer before autumn/winter.
SEMESTER_ORDER = {"fss": 0, "st": 0, "ss": 0, "hws": 1, "wt": 1, "ws": 1}


def semester_key(title: str) -> tuple[int, int] | None:
    match = SEMESTER.search(title)
    if not match:
        return None
    return int(match.group(2)), SEMESTER_ORDER[match.group(1).casefold()]


def base_title(title: str) -> str:
    """Course name without ILIAS tags like [V], [1. PG] or (HWS 2026), for matching groups."""
    title = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", title)
    return re.sub(r"\s+", " ", title).strip(" -–").casefold()


def folder_name(title: str) -> str:
    """Readable folder: drop [..] tags, keep the semester, replace slashes."""
    name = re.sub(r"\s*\[[^\]]*\]", "", title)
    name = re.sub(r"\s*/+\s*", " - ", name)
    name = re.sub(r"\s*:\s*", " - ", name)
    return re.sub(r"\s+", " ", name).strip()


def build_entries(found: dict[str, str]) -> list[dict]:
    """Group the found objects into selectable entries.

    Tutorial/exercise groups belong to the course they were created in: same base name
    and the closest smaller ILIAS id. They are listed under that course and downloaded
    into its folder. Groups without such a course stay separate entries.
    """
    courses = [{"title": title, "targets": [target], "groups": [], "semester": semester_key(title),
                "id": int(target.split("/")[1]), "base": base_title(title)}
               for target, title in found.items() if target.startswith("crs/")]
    loose = []
    for target, title in found.items():
        if not target.startswith("grp/"):
            continue
        gid, gbase = int(target.split("/")[1]), base_title(title)
        parents = [c for c in courses if c["id"] < gid and (gbase.startswith(c["base"]) or c["base"].startswith(gbase))]
        if parents:
            parent = max(parents, key=lambda c: c["id"])
            parent["targets"].append(target)
            parent["groups"].append(title)
        else:
            loose.append({"title": title, "targets": [target], "groups": [], "semester": None,
                          "id": gid, "base": gbase})
    entries = courses + loose
    # Newest semester first, then alphabetically; entries without a semester at the end.
    entries.sort(key=lambda e: (e["semester"] is None, tuple(-x for x in (e["semester"] or (0, 0))), e["title"].casefold()))
    return entries


def calendar_semester(today: date | None = None) -> tuple[int, int]:
    """Semester running on `today`: HWS from September through February, FSS March through August."""
    today = today or date.today()
    if today.month >= 9:
        return today.year, 1
    if today.month <= 2:
        return today.year - 1, 1
    return today.year, 0


def newest_semester(entries: list[dict]) -> tuple[int, int] | None:
    return max((e["semester"] for e in entries if e["semester"]), default=None)


def first_relevant_semester(entries: list[dict], today: date | None = None) -> tuple[int, int] | None:
    """Oldest semester still worth syncing: the running one (or, if ILIAS shows no course for it
    yet, the newest one found). Courses of later semesters are always included."""
    newest = newest_semester(entries)
    if newest is None:
        return None
    return min(calendar_semester(today), newest)


def visible_entries(entries: list[dict], all_semesters: bool, today: date | None = None) -> tuple[list[dict], int]:
    """Current and upcoming semesters unless all_semesters; returns (entries, number hidden)."""
    start = first_relevant_semester(entries, today)
    if all_semesters or start is None:
        return entries, 0
    shown = [e for e in entries if e["semester"] and e["semester"] >= start]
    return shown, len(entries) - len(shown)


def semester_label(key: tuple[int, int] | None) -> str:
    if key is None:
        return "Ohne Semesterangabe"
    return f"{'HWS' if key[1] else 'FSS'} {key[0]}"


def print_found(entries: list[dict], hidden: int = 0) -> None:
    print("\nDiese Kurse habe ich auf ILIAS gefunden (Tutoriums-/Übungsgruppen hängen am Kurs):")
    current = object()
    for number, entry in enumerate(entries, 1):
        if entry["semester"] != current:
            current = entry["semester"]
            print(f"\n  {semester_label(current)}")
        print(f"  {number:>3}. {entry['title']}")
        for group in entry["groups"]:
            print(f"         + Gruppe: {group}")
    if hidden:
        print(f"\n  ({hidden} Kurse aus vergangenen Semestern oder ohne Semesterangabe ausgeblendet –"
              " anzeigen mit --alle-semester)")


def parse_selection(answer: str, entries: list[dict]) -> list[int]:
    """Parse '1 3 5-8', 'alle' or 'aktuell' into 1-based numbers; raise ValueError on bad input."""
    count = len(entries)
    answer = answer.strip().casefold()
    if not answer or answer in ("alle", "all"):
        return list(range(1, count + 1))
    if answer in ("aktuell", "current"):
        start = first_relevant_semester(entries)
        if start is None:
            raise ValueError("Keine Semesterangaben gefunden – bitte Nummern angeben.")
        return [n for n, e in enumerate(entries, 1) if e["semester"] and e["semester"] >= start]
    chosen: list[int] = []
    for part in re.split(r"[\s,;]+", answer):
        if "-" in part:
            start, end = (int(x) for x in part.split("-", 1))
            chosen.extend(range(start, end + 1))
        elif part:
            chosen.append(int(part))
    if not all(1 <= n <= count for n in chosen):
        raise ValueError(f"Bitte nur Nummern von 1 bis {count} verwenden.")
    return list(dict.fromkeys(chosen))


def courses_from(entries: list[dict], chosen: list[int]) -> dict[str, list[str]]:
    courses: dict[str, list[str]] = {}
    for n in chosen:
        entry = entries[n - 1]
        name = safe_name(folder_name(entry["title"]), entry["targets"][0].replace("/", "-"))
        while name in courses:
            name += " (2)"
        courses[name] = entry["targets"]
    return courses


def remember_mode(selection: str, entries: list[dict], all_entries: list[dict]) -> None:
    config = settings.load()
    config["course_mode"] = "aktuell" if selection.strip().casefold() in ("", "aktuell", "current", "alle", "all") \
        and entries == visible_entries(all_entries, False)[0] else "manuell"
    start = first_relevant_semester(all_entries)
    config["course_semester"] = semester_label(start) if start else None
    settings.save(config)


def choose_courses(found: dict[str, str], selection: str | None = None,
                   all_semesters: bool = False) -> dict[str, list[str]]:
    """Return {folder name: [targets]}; asks in the terminal unless `selection` is given."""
    if not found:
        raise RuntimeError("Auf ILIAS wurden keine Kurse gefunden. Bist du in Kursen eingeschrieben?")
    all_entries = build_entries(found)
    entries, hidden = visible_entries(all_entries, all_semesters)
    if selection is not None:
        try:
            chosen = parse_selection(selection, entries)
        except ValueError as exc:
            print_found(entries, hidden)
            raise RuntimeError(f"Ungültige Kursauswahl '{selection}': {exc}") from None
    else:
        print_found(entries, hidden)
        print("\nWelche sollen heruntergeladen werden? Nummern mit Leerzeichen oder Komma trennen,")
        print("Bereiche mit Bindestrich (z. B. 1 3 5-8). Enter = alle angezeigten.")
        while True:
            try:
                selection = input("> ")
                chosen = parse_selection(selection, entries)
                break
            except ValueError as exc:
                print(str(exc) if "Nummern" in str(exc) or "Semester" in str(exc) else "Bitte nur Zahlen eingeben, z. B. 1 3 5-8.")
    courses = courses_from(entries, chosen)
    remember_mode(selection, [entries[n - 1] for n in chosen], all_entries)
    print(f"\n{len(courses)} {'Kurs' if len(courses) == 1 else 'Kurse'} gespeichert in {settings.COURSES_FILE}:")
    for name, targets in courses.items():
        extra = f" (+ {len(targets) - 1} Gruppe{'n' if len(targets) > 2 else ''})" if len(targets) > 1 else ""
        print(f"  – {name}{extra}")
    if settings.load()["course_mode"] == "aktuell":
        print("Neue Kurse dieses Semesters kommen automatisch dazu; zum nächsten Semester wird")
        print("automatisch umgestellt. Andere Auswahl: ./run.sh --kurse-waehlen\n")
    else:
        print("Zum nächsten Semester stellt der Downloader automatisch auf alle neuen Kurse um.")
        print("Andere Auswahl: ./run.sh --kurse-waehlen\n")
    return courses


def refresh_courses(page: Page, saved: dict[str, list[str]]) -> dict[str, list[str]]:
    """Follow the newest semester: add new courses (mode 'aktuell') or switch at a semester change."""
    config = settings.load()
    found = discover_courses(page)
    if not found:
        print("Hinweis: Kursliste auf ILIAS nicht lesbar – verwende die gespeicherte Auswahl.", flush=True)
        return saved
    all_entries = build_entries(found)
    start = first_relevant_semester(all_entries)
    if start is None:
        return saved
    label = semester_label(start)
    current, _ = visible_entries(all_entries, False)
    if config.get("course_semester") is None:
        # Selection made by hand (or by an older version): remember the semester, change nothing.
        config["course_semester"], config["course_mode"] = label, "manuell"
        settings.save(config)
        return saved
    if label != config.get("course_semester"):
        print(f"Semesterwechsel: Ab jetzt werden die Kurse ab {label} geladen.", flush=True)
    elif config["course_mode"] != "aktuell":
        return saved
    fresh = courses_from(current, list(range(1, len(current) + 1)))
    # Keep folder names and extra groups the user set in courses.json for courses that stay.
    by_target = {target: name for name, targets in saved.items() for target in targets}
    courses: dict[str, list[str]] = {}
    for name, targets in fresh.items():
        kept = by_target.get(targets[0])
        if kept:
            courses[kept] = list(dict.fromkeys(saved[kept] + targets))
        else:
            courses[name] = targets
    added = [name for name in courses if name not in saved]
    for name in added:
        print(f"  + {name}", flush=True)
    if courses != saved:
        settings.save_courses(courses)
        config = settings.load()
        config["course_mode"], config["course_semester"] = "aktuell", label
        settings.save(config)
    return courses


def category(text: str, course_name: str) -> Path:
    from material_layout import download_category
    return download_category(text, course_name)


def content_links(page: Page) -> list[tuple[str, str]]:
    return page.evaluate(
        """() => {
            const area = document.querySelector('main, #mainspacekeeper, .ilContent') || document;
            return [...area.querySelectorAll('a[href]')].map(a => [
                a.href, (a.innerText || a.getAttribute('aria-label') || a.title || '').trim()
            ]);
        }"""
    )


def save_file(page: Page, url: str, label: str, course_name: str, course_dir: Path, hashes: set[str],
              cache: HashCache, origins: dict[str, str]) -> int:
    """Download one file into the mirror (course_dir lies in settings.MIRROR_DIR)."""
    cookies = page.context.cookies([url])
    cookie_header = "; ".join(f"{item['name']}={item['value']}" for item in cookies)
    request = Request(url, headers={"Cookie": cookie_header, "User-Agent": "Mozilla/5.0"})
    temporary = None
    print(f"  lade: {label.rsplit(chr(10), 1)[-1] or urlparse(url).path}", flush=True)
    try:
        with urlopen(request, timeout=30) as response:
            headers = dict(response.headers.items())
            content_type = headers.get("Content-Type", "").lower()
            if any(content_type.startswith(kind) for kind in HTML):
                if "login.php" in response.url:
                    raise RuntimeError("ILIAS-Sitzung abgelaufen. Bitte erneut anmelden und starten.")
                return 0
            digest_builder = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=course_dir, prefix=".ilias-", suffix=".part", delete=False) as output:
                temporary = Path(output.name)
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
                    digest_builder.update(chunk)
            if temporary.stat().st_size == 0:
                return 0
            digest = digest_builder.hexdigest()
            name = response_filename(response.url, {key.lower(): value for key, value in headers.items()}, label)
            origins[digest] = f"{label}\n{name}"
            if digest in hashes:
                print(f"  vorhanden: {name}")
                return 0
            destination = course_dir / category(f"{label}\n{name}", course_name)
            destination.mkdir(parents=True, exist_ok=True)
            target = destination / name
            if target.exists():
                target = destination / f"{target.stem}-{digest[:8]}{target.suffix}"
            temporary.replace(target)
            temporary = None
            hashes.add(digest)
            cache.store(target, target.stat(), digest)
            print(f"  neu: {target.relative_to(course_dir)}")
            return 1
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def copy_file(source: Path, destination: Path, digest: str) -> None:
    """Copy via a hidden temporary name, so an interrupted copy never looks like a finished file.
    `cp -c` clones on APFS (no extra disk space while both copies are unchanged)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".ilias-{digest[:12]}.part")
    try:
        result = subprocess.run(["/bin/cp", "-c", "-p", str(source), str(temporary)], capture_output=True)
        if result.returncode:
            shutil.copy2(source, temporary)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def publish_course(course_name: str, mirror_root: Path, root: Path, cache: HashCache,
                   published: dict[str, str], target_hashes: set[str]) -> int:
    """Copy new mirror files into the material folder, only in that direction.

    Never overwrites or deletes anything there: a different file with the same name gets the
    content hash as suffix, as before. What you delete there is not copied again (published).
    A file whose content already lies somewhere in the course folder (renamed or moved) is skipped.
    """
    mirror_dir, course_dir = mirror_root / course_name, root / course_name
    copied = 0
    for directory, subdirs, filenames in os.walk(mirror_dir):
        subdirs[:] = sorted(name for name in subdirs if not name.startswith("."))
        for name in sorted(filenames):
            source = Path(directory) / name
            if name.startswith(".") or source.is_symlink():
                continue
            relative = source.relative_to(mirror_dir)
            key = f"{course_name}/{relative.as_posix()}"
            info = source.stat()
            digest = cache.lookup(source, info)
            if not digest:
                digest = file_digest(source)
                cache.store(source, info, digest)
            if published.get(key) == digest:
                continue
            if digest not in target_hashes:
                target = course_dir / relative
                if target.exists() or target.is_symlink():
                    target = target.with_name(f"{target.stem}-{digest[:8]}{target.suffix}")
                if not (target.exists() or target.is_symlink()):
                    try:
                        copy_file(source, target, digest)
                    except OSError as exc:
                        print(f"  nicht in den Materialordner kopiert: {relative} ({exc})", file=sys.stderr)
                        continue
                    target_hashes.add(digest)
                    copied += 1
            published[key] = digest
    if copied:
        print(f"  {copied} Dateien in den Materialordner kopiert", flush=True)
    return copied


def crawl_course(page: Page, course_name: str, starts: tuple[str, ...], root: Path, depth: int,
                 cache: HashCache, published: dict[str, str]) -> int:
    course_dir = root / course_name
    course_dir.mkdir(parents=True, exist_ok=True)
    mirror_dir = settings.MIRROR_DIR / course_name
    mirror_dir.mkdir(parents=True, exist_ok=True)
    target_hashes = existing_hashes(course_dir, cache)
    # Everything ever downloaded stays in the mirror: files deleted in the material folder
    # are therefore not downloaded again.
    hashes = target_hashes | existing_hashes(mirror_dir, cache)
    cache.save()
    all_origins = read_json(settings.ORIGIN_FILE)
    origins = all_origins.setdefault(course_name, {})
    try:
        return download_course(page, course_name, starts, mirror_dir, depth, hashes, cache, origins)
    finally:  # also after an aborted run: what is in the mirror goes into the material folder
        write_json(settings.ORIGIN_FILE, all_origins)
        publish_course(course_name, settings.MIRROR_DIR, root, cache, published, target_hashes)
        cache.save()
        write_json(settings.PUBLISHED_FILE, published)


def download_course(page: Page, course_name: str, starts: tuple[str, ...], course_dir: Path, depth: int,
                    hashes: set[str], cache: HashCache, origins: dict[str, str]) -> int:
    """Crawl one course on ILIAS and download new files into course_dir (its folder in the mirror)."""
    queue = deque((f"https://{HOST}/goto.php/{start}", 0, "") for start in starts)
    visited: set[str] = set()
    count = 0
    while queue:
        url, level, label = queue.popleft()
        key = traversal_key(url)
        if key in visited or level > depth:
            continue
        visited.add(key)
        try:
            if FILE_LINK.search(url):
                count += save_file(page, url, label, course_name, course_dir, hashes, cache, origins)
                continue
            response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            if response is None or not ilias_url(page.url):
                continue
            if "login.php" in page.url:
                raise RuntimeError("ILIAS-Sitzung abgelaufen. Bitte erneut anmelden und starten.")
            content_type = (response.header_value("content-type") or "").lower()
            if not any(content_type.startswith(kind) for kind in HTML):
                count += save_file(page, url, label, course_name, course_dir, hashes, cache, origins)
                continue
            if level == depth:
                continue
            links = content_links(page)
            title = page.title()
            print(f"  Ebene {level}: {title} – {len(links)} Links", flush=True)
            # The course page title goes first, so sorting knows that a separate ILIAS course
            # ("LAW 301 Bürgerliches Recht - Tutorium [T]") is a Tutorium.
            context = label or re.sub(r"^Inhalt:\s*|:\s*ILIAS$", "", title).strip()
            for href, child_label in links:
                if ilias_url(href) and traversal_key(href) not in visited and (FILE_LINK.search(href) or FOLDER_LINK.search(href)):
                    queue.append((href, level + 1, f"{context}\n{child_label}".strip()))
        except (Error, URLError, TimeoutError) as exc:
            if page.is_closed():
                raise RuntimeError("ILIAS-Browser geschlossen. Der Abgleich ist unvollständig; bitte erneut starten.") from exc
            print(f"  übersprungen: {url} ({exc})", file=sys.stderr)
    return count


def auto_login(page: Page, credentials: tuple[str, str] | None) -> bool:
    """Fill the Shibboleth form once with Keychain credentials; never retried to avoid lockouts."""
    if credentials is None or urlparse(page.url).hostname != IDP_HOST:
        return False
    try:
        page.wait_for_selector("#username", timeout=15_000)
    except Error:
        return False
    username, password = credentials
    page.fill("#username", username)
    page.fill("#password", password)
    page.click("button[name=_eventId_proceed]")
    print(f"Anmeldung als {username} mit Daten aus dem macOS-Schlüsselbund …", flush=True)
    return True


def login_problem(page: Page) -> str:
    if urlparse(page.url).hostname == IDP_HOST and page.locator("#password").count():
        return "ILIAS-Anmeldung fehlgeschlagen. Bitte Uni-ID und Passwort in der App prüfen."
    return "ILIAS verlangt einen weiteren Anmeldeschritt. Bitte mit sichtbarem Browserfenster starten."


def main() -> None:
    parser = argparse.ArgumentParser(description="Lädt ILIAS-Kursmaterialien in einen Ordner pro Kurs.")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="Zielordner (darin entsteht ein Ordner pro Kurs)")
    parser.add_argument("--depth", type=int, default=settings.load()["depth"], help="Maximale Unterordnertiefe")
    parser.add_argument("--kurse-waehlen", dest="choose", action="store_true", help="Kurse neu auswählen (fragt im Terminal)")
    parser.add_argument("--kurse-auflisten", dest="list_courses", action="store_true",
                        help="Nur anmelden und die gefundenen Kurse nummeriert anzeigen, nichts herunterladen")
    parser.add_argument("--kurse", dest="selection", metavar="AUSWAHL",
                        help="Kurse ohne Rückfrage wählen: 'aktuell' (alle des neuesten Semesters) oder Nummern wie '1 3 5-8'")
    parser.add_argument("--alle-semester", dest="all_semesters", action="store_true",
                        help="Bei der Kursauswahl auch ältere Semester anzeigen")
    parser.add_argument("--browser", choices=("webkit", "chromium", "firefox"), default="webkit")
    parser.add_argument("--session-file", type=Path, help="Lokale ILIAS-Sitzungsdatei")
    parser.add_argument("--headless", action="store_true", help="Ohne Browserfenster; erfordert gültige Sitzung oder gespeicherte Zugangsdaten")
    parser.add_argument("--no-auto-login", action="store_true", help="Zugangsdaten aus dem Schlüsselbund nicht verwenden")
    md = parser.add_mutually_exclusive_group()
    md.add_argument("--markdown", action="store_true", default=None,
                    help="Danach Markdown-Kopien erzeugen (Standard: laut Einstellung)")
    md.add_argument("--kein-markdown", dest="markdown", action="store_false",
                    help="Diesmal keine Markdown-Kopien erzeugen")
    parser.add_argument("--use-settings", action="store_true", help="Hintergrund- und Markdown-Option aus settings.json übernehmen (für den Zeitplan)")
    args = parser.parse_args()
    if args.use_settings:
        config = settings.load()
        args.headless = args.headless or (config["headless"] and settings.get_credentials() is not None)
    if args.markdown is None:
        args.markdown = bool(settings.load()["markdown_after_sync"])
    root = args.output.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    reselect = args.choose or args.selection is not None or args.list_courses
    courses = None if reselect else settings.load_courses()
    if courses is None and args.selection is None and not args.list_courses and not sys.stdin.isatty():
        raise RuntimeError("Noch keine Kurse ausgewählt. Erst ./run.sh --kurse-auflisten, "
                           "dann ./run.sh --kurse '1 3 5' (oder im Terminal ./run.sh --kurse-waehlen).")
    settings.SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    session_file = (args.session_file or settings.SESSION_FILE).expanduser().resolve()
    with sync_playwright() as playwright:
        browser = getattr(playwright, args.browser).launch(headless=args.headless)
        context = browser.new_context(
            accept_downloads=True,
            storage_state=str(session_file) if session_file.exists() else None,
        )
        page = context.new_page()
        page.goto(HOME, wait_until="domcontentloaded")
        logged_in = "ildashboardgui" in page.url.lower()
        submitted = not logged_in and not args.no_auto_login and auto_login(page, settings.get_credentials())
        if args.headless and not logged_in and not submitted:
            raise RuntimeError("ILIAS-Anmeldung erforderlich. Bitte Zugangsdaten in der App speichern "
                               "oder mit sichtbarem Browserfenster starten.")
        if not logged_in and not submitted:
            print("Bitte im geöffneten ILIAS-Fenster anmelden. Danach geht es automatisch weiter.", flush=True)
        deadline = 60 if args.headless else None
        waited = 0
        while True:
            dashboards = [
                candidate for candidate in context.pages
                if ilias_url(candidate.url) and "ildashboardgui" in candidate.url.lower()
            ]
            if dashboards:
                page = dashboards[-1]
                context.storage_state(path=str(session_file))
                session_file.chmod(0o600)
                break
            if deadline is not None and waited >= deadline:
                raise RuntimeError(login_problem(page))
            if submitted and waited == 15 and not args.headless:
                print(login_problem(page) + " Du kannst es im geöffneten Fenster selbst abschließen.", flush=True)
            # Playwright must process browser events while waiting for SAML.
            page.wait_for_timeout(1000)
            waited += 1
        if args.list_courses:
            found = discover_courses(page)
            if not found:
                raise RuntimeError("Auf ILIAS wurden keine Kurse gefunden. Bist du in Kursen eingeschrieben?")
            print_found(*visible_entries(build_entries(found), args.all_semesters))
            print("\nAuswahl übernehmen und herunterladen mit: ./run.sh --kurse aktuell  (alle angezeigten)")
            print("oder nur einzelne:                        ./run.sh --kurse '1 3 5-8'")
            context.close()
            browser.close()
            return
        if courses is None:
            courses = choose_courses(discover_courses(page), args.selection, args.all_semesters)
            settings.save_courses(courses)
        else:
            courses = refresh_courses(page, courses)
        total = 0
        cache = HashCache(settings.HASH_CACHE_FILE)
        published = read_json(settings.PUBLISHED_FILE)
        for course_name, starts in courses.items():
            print(f"Kurs: {course_name}", flush=True)
            total += crawl_course(page, course_name, tuple(starts), root, args.depth, cache, published)
        context.close()
        browser.close()
    print(f"Fertig: {total} neue Dateien in {root}", flush=True)
    if args.markdown:
        import md_convert
        target = Path(settings.load()["markdown_dir"]).expanduser().resolve()
        md_convert.run(root, target, timeout=1800, retry_failed=False, jobs=max(1, min(4, (os.cpu_count() or 2) // 2)))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, Error) as exc:
        print(f"FEHLER: {str(exc).splitlines()[0]}", file=sys.stderr, flush=True)
        sys.exit(1)
