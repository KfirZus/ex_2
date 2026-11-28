"""Background processing of lecture recordings:
    media file -> audio chunks (ffmpeg) -> transcript of each chunk -> one AI summary.

A web request would time out long before a 90 minute lecture is done, so one worker thread does
the work and records its state in the `recordings` table, which makes it survive restarts.
Finished chunk transcripts are kept on disk: a retry continues where it stopped."""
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

DB_PATH = UPLOADS = WORK = None
_wake = threading.Event()
_lock = threading.Lock()
_thread = None


def configure(db_path, uploads, work):
    global DB_PATH, UPLOADS, WORK
    DB_PATH, UPLOADS, WORK = db_path, uploads, work


def _connect():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def _exec(sql, *args):
    c = _connect()
    try:
        cur = c.execute(sql, args)
        c.commit()
        return cur.rowcount
    finally:
        c.close()


def _get(rid):
    c = _connect()
    try:
        return c.execute("SELECT * FROM recordings WHERE id=?", (rid,)).fetchone()
    finally:
        c.close()


def work_dir(rid, filename):
    # the file name is unique, while SQLite may reuse the id of a deleted recording
    return os.path.join(WORK, "%d_%s" % (rid, filename[:10]))


def enqueue(rid):
    """Queues a recording (also used for "try again"). Does nothing if it is already queued."""
    _exec("UPDATE recordings SET status='queued', stage='', done=0, total=0, error='', "
          "attempts=0, next_try=0, heartbeat=0 "
          "WHERE id=? AND (status IS NULL OR status NOT IN ('queued','processing'))", rid)
    start_worker()
    _wake.set()


def start_worker():
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_loop, name="recording-worker", daemon=True)
            _thread.start()


def _loop():
    while True:
        try:
            worked = process_next()
        except Exception:
            traceback.print_exc()
            worked = False
        if not worked:
            _wake.wait(POLL)
            _wake.clear()


def _claim():
    """Takes one waiting job. The conditional UPDATE keeps two server processes apart."""
    now = time.time()
    ready = ("((status='queued' AND next_try<=?) OR (status='processing' AND heartbeat<?))")
    c = _connect()
    try:
        for row in c.execute("SELECT id FROM recordings WHERE %s ORDER BY id" % ready,
                             (now, now - LEASE)).fetchall():
            cur = c.execute("UPDATE recordings SET status='processing', heartbeat=? "
                            "WHERE id=? AND %s" % ready, (now, row["id"], now, now - LEASE))
            c.commit()
            if cur.rowcount:
                return row["id"]
    finally:
        c.close()
    return None


def process_next():
    """Processes one waiting job. Returns False when there was nothing to do."""
    rid = _claim()
    if rid is None:
        return False
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT):
            try:
                _exec("UPDATE recordings SET heartbeat=? WHERE id=? AND status='processing'",
                      time.time(), rid)
            except sqlite3.Error as e:
                print("[jobs] heartbeat failed:", e, file=sys.stderr)
    threading.Thread(target=beat, daemon=True).start()
    try:
        _process(rid)
    except _Deleted:
        pass
    except media.MediaError as e:
        _fail(rid, str(e))
    except ai.TransientAIError as e:
        _retry_later(rid, e)
    except Exception:
        if _get(rid) is None:  # deleted meanwhile: its files disappeared under our feet
            return True
        traceback.print_exc()
        _fail(rid, "העיבוד נכשל. אפשר לנסות שוב; פרטי השגיאה מופיעים בחלון השרת.")
    finally:
        stop.set()
    return True


class _Deleted(Exception):
    """The teacher deleted the recording while it was being processed."""


def _progress(rid, stage, done=0, total=0):
    if not _exec("UPDATE recordings SET stage=?, done=?, total=?, heartbeat=? WHERE id=?",
                 stage, done, total, time.time(), rid):
        raise _Deleted()


def _fail(rid, message):
    print("[jobs] recording %s failed: %s" % (rid, message), file=sys.stderr)
    _exec("UPDATE recordings SET status='error', error=? WHERE id=?", message, rid)


def _retry_later(rid, e):
    print("[jobs] recording %s, temporary AI error: %s" % (rid, e), file=sys.stderr)
    row = _get(rid)
    if row is None:
        return
    if row["attempts"] >= len(RETRY_WAITS):
        _fail(rid, "מכסת השימוש ב-AI של Google נוצלה. נסו שוב מחר; מה שכבר תומלל נשמר."
              if e.quota else
              "שירות ה-AI אינו זמין כרגע. לחצו על \"נסו שוב\" מאוחר יותר; מה שכבר תומלל נשמר.")
        return
    _exec("UPDATE recordings SET status='queued', stage='waiting', attempts=attempts+1, "
          "next_try=? WHERE id=?", time.time() + RETRY_WAITS[row["attempts"]], rid)


def _read(path):
    with open(path, encoding="utf-8", errors="ignore") as f:
        return f.read()


def _write(path, text):
    """All or nothing, so a crash cannot leave half a transcript that looks finished."""
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def _transcribe_chunk(chunk, seconds, depth=0):
    try:
        return ai.transcribe_audio(chunk)
    except ai.CutOff:
        if depth >= 2:
            raise
        return "\n".join(_transcribe_chunk(p, seconds / 2, depth + 1)
                         for p in media.halve(chunk, seconds))


def _transcribe(rid, row, folder):
    source = os.path.join(UPLOADS, row["filename"])
    os.makedirs(folder, exist_ok=True)
    # the chunk length is fixed per job, so saved transcripts still match after a config change
    size_file = os.path.join(folder, "chunk_seconds")
    if not os.path.exists(size_file):
        _write(size_file, str(media.CHUNK_SECONDS))
    seconds = int(_read(size_file))
    _progress(rid, "audio")
    chunks = media.split_audio(source, folder, seconds)
    texts = []
    for i, chunk in enumerate(chunks):
        _progress(rid, "transcribe", i, len(chunks))
        saved = os.path.splitext(chunk)[0] + ".txt"
        if not os.path.exists(saved):
            _write(saved, _transcribe_chunk(chunk, seconds))
            _exec("UPDATE recordings SET attempts=0 WHERE id=?", rid)  # we made progress
            if i + 1 < len(chunks):
                time.sleep(CHUNK_PAUSE)
        texts.append(_read(saved))
    text = "\n".join(t for t in texts if t).strip()
    if not text:
        raise media.MediaError("לא זוהה דיבור בהקלטה. בדקו שהמיקרופון פעל בזמן ההקלטה.")
    return text


def _process(rid):
    row = _get(rid)
    if row is None:
        raise _Deleted()
    if not ai.ai_enabled():
        raise media.MediaError("שירות ה-AI לא מוגדר בשרת (חסר GEMINI_API_KEY).")
    folder = work_dir(rid, row["filename"])
    if row["transcript"]:
        text = _read(os.path.join(UPLOADS, row["transcript"]))
        if not text.strip():
            raise media.MediaError("קובץ התמלול ריק.")
    else:
        text = _transcribe(rid, row, folder)
        name = os.path.splitext(row["filename"])[0] + "_transcript.txt"
        _write(os.path.join(UPLOADS, name), text)
        if not _exec("UPDATE recordings SET transcript=? WHERE id=?", name, rid):
            os.remove(os.path.join(UPLOADS, name))
            raise _Deleted()
        shutil.rmtree(folder, ignore_errors=True)
    _progress(rid, "summary")
    try:
        summary = ai.summarize_text(text, background=True)
    except ai.TransientAIError:
        raise
    except RuntimeError as e:
        print("[jobs] summary failed:", e, file=sys.stderr)
        raise media.MediaError("יצירת הסיכום נכשלה. אפשר לנסות שוב.")
    _exec("UPDATE recordings SET summary=?, status='done', stage='', error='' WHERE id=?",
          summary, rid)
    shutil.rmtree(folder, ignore_errors=True)
