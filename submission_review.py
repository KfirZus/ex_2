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
from submission_files import SubmissionFileError  # re-exported: app.py catches it from here

PEER_WORKERS = 6           # other submissions read in parallel
PEER_GITHUB_MAX_FILES = 6  # files read from each other student's GitHub project
# Homework is read into memory to extract its text. The server accepts requests of up to
# 500 MB (for lecture recordings), so homework files get their own, much smaller limit.
MAX_SUBMISSION_BYTES = 25 * 1024 * 1024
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
    data = file_storage.stream.read(MAX_SUBMISSION_BYTES + 1)  # one byte more tells "too big"
    if len(data) > MAX_SUBMISSION_BYTES:
        raise SubmissionFileError("הקובץ גדול מדי. הגודל המרבי להגשה הוא %d MB."
                                  % (MAX_SUBMISSION_BYTES // (1024 * 1024)))
    file_storage.stream.seek(0)
    return submission_files.extract_text(data, file_storage.filename)


def _github_link(row):
    if submission_files.extension(row["orig"]) != ".txt":
        return None
    try:
        return submission_files.find_github_link(row["text"] or "")
    except SubmissionFileError:
        return None


def kind_of(row):
    """What the submission page should say about the file: {"type", "repo"}."""
    link = _github_link(row)
    if link:
        owner, repo = link[:2]
        return {"type": "github", "repo": "%s/%s" % (owner, repo)}
    file_extension = submission_files.extension(row["orig"])
    return {"type": {".pdf": "pdf", ".docx": "word", ".doc": "word"}.get(file_extension, "text"),
            "repo": None}


def _content(row, uploads, budget, max_files=github_repo.MAX_FILES):
    """(text, source label) that represents one submission. Raises SubmissionFileError /
    GitHubRepoError."""
    file_extension = submission_files.extension(row["orig"])
    text = row["text"] or ""
    if file_extension in (".pdf", ".docx", ".doc") and row["filename"]:
        # read again from the file: rows saved before this feature hold raw bytes, not text
        path = os.path.join(uploads, row["filename"])
        if os.path.isfile(path):
            text = submission_files.extract_file(path, row["orig"])
    if file_extension == ".txt":
        link = submission_files.find_github_link(text)
        if link:
            owner, repo, ref, subdir = link
            digest = github_repo.repo_digest(owner, repo, ref, subdir, budget=budget, max_files=max_files)
            return digest, "פרויקט GitHub (%s/%s) - מבנה התיקיות, README וקבצי הקוד העיקריים" % (
                owner, repo)
    return text, SOURCE_LABELS.get(file_extension, "קובץ")


def _peer_text(row, uploads):
    """Text of another submission for comparison; on any problem its saved text is used."""
    try:
        return _content(row, uploads, budget=ai.PEER_MAX_CHARS, max_files=PEER_GITHUB_MAX_FILES)[0]
    except (SubmissionFileError, github_repo.GitHubRepoError) as error:
        print("[review] peer %s: %s" % (row["id"], error), file=sys.stderr)
        return row["text"] or ""


def deep_review(row, peers, uploads):
    """Hebrew review text of submission `row` compared with `peers` (submission rows)."""
    try:
        my_text, source = _content(row, uploads, budget=ai.REVIEW_MAX_CHARS - 5000)
    except SubmissionFileError as error:
        raise ReviewInputError(str(error), 422)
    except github_repo.GitHubRepoError as error:
        raise ReviewInputError(str(error), 502)
    if not my_text.strip():
        raise ReviewInputError("לא נמצא בהגשה תוכן לבדיקה. יש להגיש קובץ עם טקסט או קישור ל-GitHub.")
    with ThreadPoolExecutor(max_workers=PEER_WORKERS) as pool:
        peer_texts = list(pool.map(lambda peer: _peer_text(peer, uploads), peers[:ai.MAX_PEERS]))
    # other submissions are labelled by number only, so no student's name reaches the AI
    others = [("עבודה %d" % number, peer_text) for number, peer_text in enumerate(peer_texts, start=1)]
    return ai.review_homework("", my_text, others, source)
