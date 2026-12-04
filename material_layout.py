"""Sort new ILIAS downloads into a small, predictable set of subfolders per course.

Every course folder gets the same layout:

    Vorlesung/                 lecture slides, scripts, handouts
    Vorlesung/Literatur/       readings
    Übung/Aufgaben/            exercise sheets (also English "Exercise", "Tutorial")
    Übung/Loesungen/           their solutions
    Übung/Onlinequiz/Aufgaben/ quizzes on the exercises (and …/Loesungen/)
    Tutorium/Aufgaben/         Tutorium sheets
    Tutorium/Loesungen/        their solutions
    Tutorium/Folien/, Sachverhalte/, Literatur/, Zusatzfaelle/
                               only if the ILIAS Tutorium has folders with these names
    Prüfung/                   exam rules, calculator lists, cover sheets
    Prüfung/Aufgaben/          old exams, mock exams
    Prüfung/Loesungen/         exam solutions (also exams that include them)
    Lernmaterial/              vocabulary, grammar, cheat sheets, formula collections
    Organisatorisches/         syllabus, schedules, info sheets
    Sonstiges/                 everything that matches no rule

The ILIAS folders decide first, then the file name:

- A folder named for one of these parts ("Exams", "Klausurvorbereitung", "02_Übung",
  "Lecture Notes", "Tutorials", "Literatur", "General Information") sends its files there.
  The innermost such folder wins, so "Week 04/Exercise and tutorial tasks" is Übung.
- Lecture units ("Week 04 & 05 - Stochastic Variability", "00_Einfuehrung …",
  "Extraslides (Prof. Olbert)") stay as subfolders of Vorlesung/ with their ILIAS name.
- Any other ILIAS folder ("AGW (Arbeitsgruppenwettbewerb)", "Group Presentations")
  becomes a folder of its own with its ILIAS name, including its subfolders.
- Without such folders the file name decides, as before. Strong name rules (exams,
  syllabus, formula sheets) apply everywhere except inside folders of their own.

The ILIAS course title (e.g. a separate course "… - Tutorium") and folders called
"Tutorium" lead to Tutorium unless the file name explicitly says Übung, Exercise or
Tutorial, so FIN 401's exercise sheets in an ILIAS "Tutorium" folder still land under
Übung. An English "Tutorial" counts as Übung; only "Tutorium" leads to Tutorium/.
Exercise, Tutorium and exam files always end in Aufgaben/ or Loesungen/, which the
Lernstand tracker relies on.
Duplicate detection does not depend on these folders, so you can move files
around afterwards without re-downloading them.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path


def normalized(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def solution(text: str) -> bool:
    text = normalized(text)
    if re.search(r"ohne\s+l(?:ö|oe)sung|without\s+solution", text):
        return False
    return bool(re.search(r"lösung|loesung|solution|answer.?key|musterlös|(?:^|[_\W])sol(?:[_\W]|$)", text))


def _any(text: str, words: tuple[str, ...]) -> bool:
    return any(word in text for word in words)


TUTORIUM_PARTS = (  # ILIAS folder word -> subfolder of Tutorium/
    (("zusatzf",), "Zusatzfaelle"),
    (("folien", "slides"), "Folien"),
    (("sachverhalt",), "Sachverhalte"),
    (("literatur", "reading"), "Literatur"),
)

# ILIAS folders that only group things and say nothing about them.
GENERIC_FOLDER = re.compile(r"^(?:dateien|files|materialien|material|materials|unterlagen|downloads?|inhalte?|"
                            r"content|kursmaterial(?:ien)?|course materials?|ordner)$")
# Folder name -> part of the course folder. Checked in this order; the innermost folder that matches wins.
FOLDER_PARTS = (
    ("Prüfung", re.compile(r"^exams?\b|(?:old|previous|past) exams?\b|klausur|prüfung|pruefung|mock|altklausur")),
    ("Tutorium", re.compile(r"tutori(?:um|en)|tutorat")),
    ("Übung", re.compile(r"übung|uebung|exercise|tutorials?\b|assignments?\b|problem sets?|aufgaben|quiz")),
    ("Organisatorisches", re.compile(r"^(?:general |allgemeine )?info(?:rmation(?:en)?|s)?$|organisatori|"
                                     r"^general information")),
    ("Literatur", re.compile(r"literatur|readings?\b")),
    ("Vorlesung", re.compile(r"vorlesung|lecture|slides|folien|skript|script|handout|"
                             r"einführung|einfuehrung|introduction|grundlagen|"
                             r"\b(?:week|woche|kapitel|chapter|session|sitzung|lektion|unit)\b|^vl\b")),
)
# Folders that are nothing but the name of their part are not kept as subfolders.
PLAIN_LECTURE_FOLDER = re.compile(r"^(?:vorlesung(?:en)?|vorlesungsfolien|vorlesungsunterlagen|lectures?|"
                                  r"lecture (?:notes|slides|materials?)|slides|folien|foliensatz|skript|script)$")
SOLUTION_FOLDER = re.compile(r"lösung|loesung|solution")


def _strip_number(label: str) -> str:
    """"02_Übung" -> "übung": ILIAS folders are often numbered for their order."""
    return re.sub(r"^\d{1,2}[\s_.-]+", "", normalized(label)).strip()


def folder_part(label: str) -> str | None:
    name = _strip_number(label)
    return next((part for part, pattern in FOLDER_PARTS if pattern.search(name)), None)


def _safe(label: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", unicodedata.normalize("NFC", label)).strip(" .") or "Ordner"


def _tutorium_part(name: str, context: str) -> str:
    """Keep the ILIAS folders of a Tutorium course (slides, case texts, readings, extra cases).

    The innermost folder decides; solutions go to Loesungen unless they are extra cases.
    """
    labels = context.split("\n")[:-1]
    for label in reversed(labels):
        for words, part in TUTORIUM_PARTS:
            if _any(label, words):
                return "Loesungen" if solution(name) and part != "Zusatzfaelle" else part
    return "Loesungen" if solution(name) else "Aufgaben"


def _tasks(kind: Path, name: str, in_solution_folder: bool, quiz: bool = False) -> Path:
    # Quizzes on an exercise ("Onlinequiz_Übung 6_Fragen") are their own series.
    if (quiz or "quiz" in name) and kind == Path("Übung"):
        kind = kind / "Onlinequiz"
    return kind / ("Loesungen" if in_solution_folder or solution(name) else "Aufgaben")


def download_category(text: str, course: str) -> Path:
    """Return the course-relative folder for a file.

    `text` holds the ILIAS course title, the folder labels the file was found under and the
    link label, one per line, with the file name as the last line. `course` is the course
    folder name.
    """
    context = normalized(text)
    lines = unicodedata.normalize("NFC", text).split("\n")
    name = normalized(lines[-1])
    # [course title, folder, …, folder, link label, file name]
    folders = [label.strip() for label in lines[1:-2]
               if label.strip() and not GENERIC_FOLDER.match(_strip_number(label))]
    parts = [folder_part(label) for label in folders]
    in_solution_folder = any(SOLUTION_FOLDER.search(_strip_number(label)) for label in folders)
    quiz_folder = any("quiz" in normalized(label) for label in folders)

    # An English "Tutorial" is an exercise session, not a German "Tutorium".
    exercise_words = ("übung", "uebung", "exercise", "tutorial", "assignment", "aufgabe", "blatt",
                      "problem set", "quiz")
    # "FIN_401_EX10_Questions", "Ex 3": numbered exercises without the full word.
    numbered_exercise = re.search(r"(?:^|[_\W])ex\s?\d", name)
    exercise_name = numbered_exercise or _any(name, exercise_words)
    # A file name that explicitly says exercise wins over an ILIAS course or folder called
    # "Tutorium": courses like FIN 401 keep their exercise sheets there. Generic words like "Blatt"
    # or "Aufgabe" do not, so "Blatt 3 … Fälle" from the LAW Tutorium course stays a Tutorium sheet.
    explicit_exercise = numbered_exercise or _any(name, ("übung", "uebung", "exercise", "tutorial"))

    # A folder of its own on ILIAS ("AGW (Arbeitsgruppenwettbewerb)") stays one, with its subfolders.
    # Lecture units (weeks, chapters) are not: they become subfolders of Vorlesung below.
    if folders and not any(parts) and not re.search(r"tutori(?:um|en)|tutorat", normalized(lines[0])):
        return Path(*(_safe(label) for label in folders))

    if _any(name, ("taschenrechner", "deckblatt", "faq", "klausurregeln")):
        return Path("Prüfung")
    # Old exams: "Klausur …", "Exam …", "Mock …", or a semester tag like "HWS 24 Section I …".
    old_exam = re.search(r"^(?:hws|fss|ws|ss)\s?\d{2}\b.*\b(?:section|teil|part)\b", name)
    # "Günstigerprüfung" in a reading is not an exam.
    if old_exam or re.search(r"klausur|exam|(?<![a-zäöüß])(?:prüfung|pruefung)|altklausur|mock", name):
        return Path("Prüfung") / ("Loesungen" if in_solution_folder or solution(name) else "Aufgaben")
    if _any(name, ("organis", "syllabus", "schedule", "zeitplan", "infoblatt", "einteilung", "termine",
                   "modulbeschreibung", "memo", "attendance", "anwesenheit", "certificate", "zertifikat",
                   "marking key", "bewertungsschema", "grading")) or re.search(r"(?:^|\s)info\b", name):
        return Path("Organisatorisches")
    if _any(name, ("vocab", "glossar", "glossary", "grammar", "grammatik", "cheat sheet", "cheatsheet",
                   "formelsammlung", "formula sheet", "formelblatt", "irregular verbs", "alphabet",
                   "spickzettel", "merkblatt")):
        return Path("Lernmaterial")

    tutorium = re.compile(r"tutori(?:um|en)|tutorat")
    is_tutorial = bool(tutorium.search(name) or tutorium.search(context)) and not explicit_exercise
    if is_tutorial:
        return Path("Tutorium") / _tutorium_part(name, context)

    # The innermost ILIAS folder that names a part of the course.
    folder = next((part for part in reversed(parts) if part), None)
    lecture_units = [_safe(label) for label, part in zip(folders, parts)
                     if part == "Vorlesung" and not PLAIN_LECTURE_FOLDER.match(_strip_number(label))]
    if folder == "Prüfung":
        # Old exams carry a year ("OPM301_2023", "HWS 22"); notes like "Rundungen im Steuerrecht" do not.
        if not re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)|(?:hws|fss|ws|ss)\s?\d{2}\b", name):
            return Path("Prüfung")
        return Path("Prüfung") / ("Loesungen" if in_solution_folder or solution(name) else "Aufgaben")
    if folder == "Übung" or (folder in ("Vorlesung", "Literatur", None) and explicit_exercise):
        return _tasks(Path("Übung"), name, in_solution_folder, quiz_folder)
    if folder == "Organisatorisches":
        return Path("Organisatorisches")
    if folder == "Literatur":
        return Path("Vorlesung/Literatur")
    if folder == "Vorlesung":
        return Path("Vorlesung", *lecture_units)

    if exercise_name or solution(name):
        return _tasks(Path("Übung"), name, in_solution_folder)

    lecture_words = ("vorlesung", "lecture", "slide", "skript", "script", "folie", "handout",
                     "introduction", "einführung", "einfuehrung", "chapter", "kapitel")
    # Lecture parts like "OPM301_II_Optimization" or "FIN 401 – III Valuation".
    lecture_part = re.search(r"^[a-z]{2,4}\s?\d{3}[\s_–-]+(?:[ivx]{1,4}|\d{1,2})[\s_.–-]", name)
    # Numbered chapters glued to their title, as in LAW 301: "25Pflichtverletzungen", "1PrivatRÖffentlR".
    lecture_part = lecture_part or re.match(r"\d{1,2}[A-ZÄÖÜ][a-zäöüß]", lines[-1].strip())
    if _any(name, lecture_words) or lecture_part or re.search(r"\bvl\s*\d", name):
        return Path("Vorlesung")
    if _any(context, ("vorlesung", "lecture", "slides", "skript", "folien", "handout", "foliensatz")) or re.search(r"\bvl\s*\d", context):
        return Path("Vorlesung")
    if "literatur" in context or "reading" in context:
        return Path("Vorlesung/Literatur")
    return Path("Sonstiges")
