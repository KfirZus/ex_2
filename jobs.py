"""Background processing of lecture recordings:
    media file -> audio chunks (ffmpeg) -> transcript of each chunk -> one AI summary.

A web request would time out long before a 90 minute lecture is done, so one worker thread does
the work and records its state in the `recordings` table, which makes it survive restarts.
Finished chunk transcripts are kept on disk: a retry continues where it stopped.

Status of a recording (column `status`):
    queued      waiting for the worker (also after a temporary AI error, until `next_try`)
    processing  the worker is on it; it updates `heartbeat` every HEARTBEAT seconds
    done        the summary is saved
    error       failed for good; the teacher can press "try again"
"""
import os
import shutil
import sqlite3
import sys
import threading
import time
import traceback

import ai
import media

ACTIVE = ("queued", "processing")
LEASE = 90          # seconds without a heartbeat after which a job counts as abandoned
HEARTBEAT = 15
POLL = 5            # seconds between looks for new work
RETRY_WAITS = (60, 120, 300, 600, 900, 1800)  # waits after temporary AI errors, then give up
CHUNK_PAUSE = float(os.environ.get("TRANSCRIBE_PAUSE_SECONDS", 2))  # eases per-minute quotas
MAX_HALVING_DEPTH = 2  # a chunk whose transcript is too long is cut in half at most twice

DB_PATH = UPLOADS = WORK = None
_wake = threading.Event()
_lock = threading.Lock()
_thread = None


def configure(db_path, uploads, work):
    """Called once by app.py: where the database, the uploads and the scratch folder are."""
    global DB_PATH, UPLOADS, WORK
    DB_PATH, UPLOADS, WORK = db_path, uploads, work


def _connect():
    # the worker has its own connection (Flask's per-request one is not available in a thread)
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _exec(sql, *args):
    """Runs one UPDATE and returns how many rows it changed (0 = the recording was deleted)."""
    connection = _connect()
    try:
        cursor = connection.execute(sql, args)
        connection.commit()
        return cursor.rowcount
    finally:
        connection.close()


def _get(recording_id):
    connection = _connect()
    try:
        return connection.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
    finally:
        connection.close()


def work_dir(recording_id, filename):
    # the file name is unique, while SQLite may reuse the id of a deleted recording
    return os.path.join(WORK, "%d_%s" % (recording_id, filename[:10]))


def enqueue(recording_id):
    """Queues a recording (also used for "try again"). Does nothing if it is already queued."""
    _exec("UPDATE recordings SET status='queued', stage='', done=0, total=0, error='', "
          "attempts=0, next_try=0, heartbeat=0 "
          "WHERE id=? AND (status IS NULL OR status NOT IN ('queued','processing'))", recording_id)
    start_worker()
    _wake.set()


def start_worker():
    """Starts the worker thread unless it is already running."""
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_loop, name="recording-worker", daemon=True)
            _thread.start()


def _loop():
    while True:
        try:
            worked = process_next()
        except Exception:  # keep the worker alive whatever happens to one job
            traceback.print_exc()
            worked = False
        if not worked:
            # clear first, then wait: an enqueue() that happens in between is not lost
            _wake.clear()
            _wake.wait(POLL)


def _claim():
    """Takes one waiting job. The conditional UPDATE keeps two server processes apart."""
    now = time.time()
    ready = "((status='queued' AND next_try<=?) OR (status='processing' AND heartbeat<?))"
    connection = _connect()
    try:
        for row in connection.execute("SELECT id FROM recordings WHERE %s ORDER BY id" % ready,
                                      (now, now - LEASE)).fetchall():
            cursor = connection.execute("UPDATE recordings SET status='processing', heartbeat=? "
                                        "WHERE id=? AND %s" % ready, (now, row["id"], now, now - LEASE))
            connection.commit()
            if cursor.rowcount:  # 0 = another process claimed it first
                return row["id"]
    finally:
        connection.close()
    return None


def process_next():
    """Processes one waiting job. Returns False when there was nothing to do."""
    recording_id = _claim()
    if recording_id is None:
        return False
    stop = threading.Event()

    def beat():
        # proves the job is alive; without it another process would take the job after LEASE
        while not stop.wait(HEARTBEAT):
            try:
                _exec("UPDATE recordings SET heartbeat=? WHERE id=? AND status='processing'",
                      time.time(), recording_id)
            except sqlite3.Error as error:
                print("[jobs] heartbeat failed:", error, file=sys.stderr)
    threading.Thread(target=beat, daemon=True).start()
    try:
        _process(recording_id)
    except _Deleted:
        pass
    except media.MediaError as error:
        _fail(recording_id, str(error))
    except ai.TransientAIError as error:
        _retry_later(recording_id, error)
    except Exception:  # unexpected: record it so the teacher sees an error, not an endless spinner
        if _get(recording_id) is None:  # deleted meanwhile: its files disappeared under our feet
            return True
        traceback.print_exc()
        _fail(recording_id, "העיבוד נכשל. אפשר לנסות שוב; פרטי השגיאה מופיעים בחלון השרת.")
    finally:
        stop.set()
    return True


class _Deleted(Exception):
    """The teacher deleted the recording while it was being processed."""


def _progress(recording_id, stage, done=0, total=0):
    """Saves the progress shown on the page; raises _Deleted if the row is gone."""
    if not _exec("UPDATE recordings SET stage=?, done=?, total=?, heartbeat=? WHERE id=?",
                 stage, done, total, time.time(), recording_id):
        raise _Deleted()


def _fail(recording_id, message):
    print("[jobs] recording %s failed: %s" % (recording_id, message), file=sys.stderr)
    _exec("UPDATE recordings SET status='error', error=? WHERE id=?", message, recording_id)


def _retry_later(recording_id, error):
    """Temporary AI problem: queue again after a growing wait, and give up after RETRY_WAITS."""
    print("[jobs] recording %s, temporary AI error: %s" % (recording_id, error), file=sys.stderr)
    row = _get(recording_id)
    if row is None:
        return
    if row["attempts"] >= len(RETRY_WAITS):
        _fail(recording_id, "מכסת השימוש ב-AI של Google נוצלה. נסו שוב מחר; מה שכבר תומלל נשמר."
              if error.quota else
              "שירות ה-AI אינו זמין כרגע. לחצו על \"נסו שוב\" מאוחר יותר; מה שכבר תומלל נשמר.")
        return
    _exec("UPDATE recordings SET status='queued', stage='waiting', attempts=attempts+1, "
          "next_try=? WHERE id=?", time.time() + RETRY_WAITS[row["attempts"]], recording_id)


def _read(path):
    with open(path, encoding="utf-8", errors="ignore") as text_file:
        return text_file.read()


def _write(path, text):
    """All or nothing, so a crash cannot leave half a transcript that looks finished."""
    with open(path + ".tmp", "w", encoding="utf-8") as text_file:
        text_file.write(text)
    os.replace(path + ".tmp", path)


def _transcribe_chunk(chunk, seconds, depth=0):
    """Transcript of one chunk. If the answer is cut off (too much speech for one answer), the
    chunk is split in two halves that are transcribed separately."""
    try:
        return ai.transcribe_audio(chunk)
    except ai.CutOff:
        if depth >= MAX_HALVING_DEPTH:
            raise
        return "\n".join(_transcribe_chunk(half, seconds / 2, depth + 1)
                         for half in media.halve(chunk, seconds))


def _transcribe(recording_id, row, folder):
    """Transcript of the whole recording, chunk by chunk (finished chunks are reused)."""
    source = os.path.join(UPLOADS, row["filename"])
    os.makedirs(folder, exist_ok=True)
    # the chunk length is fixed per job, so saved transcripts still match after a config change
    size_file = os.path.join(folder, "chunk_seconds")
    if not os.path.exists(size_file):
        _write(size_file, str(media.CHUNK_SECONDS))
    seconds = int(_read(size_file))
    _progress(recording_id, "audio")
    chunks = media.split_audio(source, folder, seconds)
    texts = []
    for index, chunk in enumerate(chunks):
        _progress(recording_id, "transcribe", index, len(chunks))
        saved = os.path.splitext(chunk)[0] + ".txt"
        if not os.path.exists(saved):
            _write(saved, _transcribe_chunk(chunk, seconds))
            _exec("UPDATE recordings SET attempts=0 WHERE id=?", recording_id)  # we made progress
            if index + 1 < len(chunks):
                time.sleep(CHUNK_PAUSE)
        texts.append(_read(saved))
    text = "\n".join(chunk_text for chunk_text in texts if chunk_text).strip()
    if not text:
        raise media.MediaError("לא זוהה דיבור בהקלטה. בדקו שהמיקרופון פעל בזמן ההקלטה.")
    return text


def _process(recording_id):
    """One job from start to end: transcript (uploaded or made here), then the summary."""
    row = _get(recording_id)
    if row is None:
        raise _Deleted()
    if not ai.ai_enabled():
        raise media.MediaError("שירות ה-AI לא מוגדר בשרת (חסר GEMINI_API_KEY).")
    folder = work_dir(recording_id, row["filename"])
    if row["transcript"]:
        text = _read(os.path.join(UPLOADS, row["transcript"]))
        if not text.strip():
            raise media.MediaError("קובץ התמלול ריק.")
    else:
        text = _transcribe(recording_id, row, folder)
        name = os.path.splitext(row["filename"])[0] + "_transcript.txt"
        _write(os.path.join(UPLOADS, name), text)
        if not _exec("UPDATE recordings SET transcript=? WHERE id=?", name, recording_id):
            os.remove(os.path.join(UPLOADS, name))
            raise _Deleted()
        shutil.rmtree(folder, ignore_errors=True)
    _progress(recording_id, "summary")
    try:
        summary = ai.summarize_text(text, background=True)
    except ai.TransientAIError:
        raise
    except RuntimeError as error:
        print("[jobs] summary failed:", error, file=sys.stderr)
        raise media.MediaError("יצירת הסיכום נכשלה. אפשר לנסות שוב.")
    _exec("UPDATE recordings SET summary=?, status='done', stage='', error='' WHERE id=?",
          summary, recording_id)
    shutil.rmtree(folder, ignore_errors=True)
