"""Glue between homework submissions and the AI deep review ("סקירה מעמיקה ע"י AI").

    upload  -> text_of_upload()  validates the file and returns its text (saved in submissions.text)
    review  -> deep_review()     builds the reviewed content (file text, or the GitHub project for a
                                 .txt with a link) plus the other submissions, and calls ai.py
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import ai
import github_repo
import submission_files
from github_repo import GitHubRepoError
from submission_files import SubmissionFileError, extension

PEER_WORKERS = 6
SOURCE_LABELS = {".pdf": "קובץ PDF", ".docx": "מסמך Word", ".doc": "מסמך Word (doc)",
                 ".txt": "קובץ טקסט"}


class ReviewInputError(RuntimeError):
    """The review cannot run; str(e) is a Hebrew message for the user, status the HTTP code."""

    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def text_of_upload(file_storage):
    """Text of an uploaded werkzeug FileStorage; leaves the stream ready to be saved."""
    submission_files.check_extension(file_storage.filename)
    data = file_storage.stream.read()
    file_storage.stream.seek(0)
    return submission_files.extract_text(data, file_storage.filename)


def _github_link(row):
    if extension(row["orig"]) != ".txt":
        return None
    try:
        return submission_files.find_github_link(row["text"] or "")
    except SubmissionFileError:
        return None


def kind_of(row):
    """What the submission page should say about the file: {"type", "repo"}."""
    link = _github_link(row)
    if link:
        return {"type": "github", "repo": "%s/%s" % link[:2]}
    ext = extension(row["orig"])
    return {"type": {".pdf": "pdf", ".docx": "word", ".doc": "word"}.get(ext, "text"), "repo": None}


def _content(row, uploads, budget, max_files=github_repo.MAX_FILES):
    """(text, source label) that represents one submission. Raises SubmissionFileError /
    GitHubRepoError."""
    ext = extension(row["orig"])
    text = row["text"] or ""
    if ext in (".pdf", ".docx", ".doc") and row["filename"]:
        # read again from the file: rows saved before this feature hold raw bytes, not text
        path = os.path.join(uploads, row["filename"])
        if os.path.isfile(path):
            text = submission_files.extract_file(path, row["orig"])
    if ext == ".txt":
        link = submission_files.find_github_link(text)
        if link:
            owner, repo, ref, sub = link
            digest = github_repo.repo_digest(owner, repo, ref, sub, budget=budget, max_files=max_files)
            return digest, "פרויקט GitHub (%s/%s) - מבנה התיקיות, README וקבצי הקוד העיקריים" % (
                owner, repo)
    return text, SOURCE_LABELS.get(ext, "קובץ")


def _peer_text(row, uploads):
    """Text of another submission for comparison; on any problem its saved text is used."""
    try:
        return _content(row, uploads, budget=ai.PEER_MAX_CHARS, max_files=6)[0]
    except (SubmissionFileError, GitHubRepoError) as e:
        print("[review] peer %s: %s" % (row["id"], e), file=sys.stderr)
        return row["text"] or ""


def deep_review(row, peers, uploads):
    """Hebrew review text of submission `row` compared with `peers` (submission rows)."""
    try:
        mine, source = _content(row, uploads, budget=ai.REVIEW_MAX_CHARS - 5000)
    except SubmissionFileError as e:
        raise ReviewInputError(str(e), 422)
    except GitHubRepoError as e:
        raise ReviewInputError(str(e), 502)
    if not mine.strip():
        raise ReviewInputError("לא נמצא בהגשה תוכן לבדיקה. יש להגיש קובץ עם טקסט או קישור ל-GitHub.")
    with ThreadPoolExecutor(max_workers=PEER_WORKERS) as pool:
        texts = list(pool.map(lambda p: _peer_text(p, uploads), peers[:ai.MAX_PEERS]))
    others = [("עבודה %d" % (i + 1), t) for i, t in enumerate(texts)]
    return ai.review_homework("", mine, others, source)
