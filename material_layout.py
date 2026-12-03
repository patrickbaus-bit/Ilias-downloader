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

The file name decides first. The ILIAS course title and folder labels (e.g. a
separate course "… - Tutorium" or a folder called "Tutorium") count as context:
everything there lands under Tutorium unless the name explicitly says Übung,
Exercise or Tutorial, so FIN 401's exercise sheets in an ILIAS "Tutorium" folder
still land under Übung. An English "Tutorial" counts as Übung; only "Tutorium"
leads to the Tutorium folder.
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
    return bool(re.search(r"lösung|loesung|solution|answer.?key|musterlös|(?:^|[_\W])sol(?:[_\W]|$)", normalized(text)))


def _any(text: str, words: tuple[str, ...]) -> bool:
    return any(word in text for word in words)


TUTORIUM_PARTS = (  # ILIAS folder word -> subfolder of Tutorium/
    (("zusatzf",), "Zusatzfaelle"),
    (("folien", "slides"), "Folien"),
    (("sachverhalt",), "Sachverhalte"),
    (("literatur", "reading"), "Literatur"),
)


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


def download_category(text: str, course: str) -> Path:
    """Return the course-relative folder for a file.

    `text` holds the ILIAS folder labels the file was found under, one per line,
    with the file name as the last line. `course` is the course folder name.
    """
    context = normalized(text)
    name = normalized(text.rsplit("\n", 1)[-1])

    if _any(name, ("taschenrechner", "deckblatt", "faq", "klausurregeln")):
        return Path("Prüfung")
    # Old exams: "Klausur …", "Exam …", or a semester tag like "HWS 24 Section I …".
    old_exam = re.search(r"^(?:hws|fss|ws|ss)\s?\d{2}\b.*\b(?:section|teil|part)\b", name)
    if old_exam or re.search(r"klausur|exam|prüfung|pruefung|altklausur|probeklausur", name):
        return Path("Prüfung") / ("Loesungen" if solution(name) else "Aufgaben")
    if _any(name, ("organis", "syllabus", "schedule", "zeitplan", "infoblatt", "einteilung", "termine",
                   "modulbeschreibung", "memo", "attendance", "anwesenheit", "certificate", "zertifikat",
                   "marking key", "bewertungsschema", "grading")) or re.search(r"(?:^|\s)info\b", name):
        return Path("Organisatorisches")
    if _any(name, ("vocab", "glossar", "glossary", "grammar", "grammatik", "cheat sheet", "cheatsheet",
                   "formelsammlung", "formula sheet", "formelblatt", "irregular verbs", "alphabet",
                   "spickzettel", "merkblatt")):
        return Path("Lernmaterial")

    # An English "Tutorial" is an exercise session, not a German "Tutorium".
    exercise_words = ("übung", "uebung", "exercise", "tutorial", "assignment", "aufgabe", "blatt",
                      "problem set", "quiz")
    # "FIN_401_EX10_Questions", "Ex 3": numbered exercises without the full word.
    numbered_exercise = re.search(r"(?:^|[_\W])ex\s?\d", name)
    exercise_name = numbered_exercise or _any(name, exercise_words)
    tutorium = re.compile(r"tutori(?:um|en)|tutorat")
    # A file name that explicitly says exercise wins over an ILIAS course or folder called
    # "Tutorium": courses like FIN 401 keep their exercise sheets there. Generic words like "Blatt"
    # or "Aufgabe" do not, so "Blatt 3 … Fälle" from the LAW Tutorium course stays a Tutorium sheet.
    explicit_exercise = numbered_exercise or _any(name, ("übung", "uebung", "exercise", "tutorial"))
    is_tutorial = bool(tutorium.search(name) or tutorium.search(context)) and not explicit_exercise
    if is_tutorial:
        return Path("Tutorium") / _tutorium_part(name, context)
    if exercise_name or solution(name):
        # Quizzes on an exercise ("Onlinequiz_Übung 6_Fragen") are their own series.
        kind = Path("Übung/Onlinequiz") if "quiz" in name else Path("Übung")
        return kind / ("Loesungen" if solution(name) else "Aufgaben")

    lecture_words = ("vorlesung", "lecture", "slide", "skript", "script", "folie", "handout",
                     "introduction", "einführung", "einfuehrung", "chapter", "kapitel")
    # Lecture parts like "OPM301_II_Optimization" or "FIN 401 – III Valuation".
    lecture_part = re.search(r"^[a-z]{2,4}\s?\d{3}[\s_–-]+(?:[ivx]{1,4}|\d{1,2})[\s_.–-]", name)
    # Numbered chapters glued to their title, as in LAW 301: "25Pflichtverletzungen", "1PrivatRÖffentlR".
    raw_name = unicodedata.normalize("NFC", text.rsplit("\n", 1)[-1]).strip()
    lecture_part = lecture_part or re.match(r"\d{1,2}[A-ZÄÖÜ][a-zäöüß]", raw_name)
    if _any(name, lecture_words) or lecture_part or re.search(r"\bvl\s*\d", name):
        return Path("Vorlesung")
    if _any(context, ("vorlesung", "lecture", "slides", "skript", "folien", "handout", "foliensatz")) or re.search(r"\bvl\s*\d", context):
        return Path("Vorlesung")
    if "literatur" in context or "reading" in context:
        return Path("Vorlesung/Literatur")
    return Path("Sonstiges")
