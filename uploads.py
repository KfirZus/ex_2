"""Resumable upload of large recordings in small pieces.

Each request carries only a few MB, so request-size limits and timeouts of the server (or of a
proxy in front of it) are not a problem, memory use stays flat, and after a dropped connection
the upload continues from the last byte that arrived."""
import hashlib
import json
import os
import shutil
import threading
import time

EXTENSIONS = ("mp4", "m4v", "mov", "mkv", "webm", "mp3", "m4a", "wav", "ogg", "aac", "flac",
              "opus")
CHUNK_BYTES = 5 * 1024 * 1024
MAX_BYTES = int(os.environ.get("MAX_RECORDING_MB", 4096)) * 1024 * 1024
SPARE_BYTES = 200 * 1024 * 1024  # disk space that must stay free (audio chunks, database)
KEEP_SECONDS = 48 * 3600         # unfinished uploads older than this are deleted
DONE_SECONDS = 10 * 60
_lock = threading.Lock()         # one writer at a time (per server process)


class UploadError(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


def extension(filename):
    """Lower-case extension if it is an allowed recording type, else None. Taken from the
    original name: secure_filename() drops Hebrew letters, and with them often the dot."""
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return ext if ext in EXTENSIONS else None


def _paths(folder, upload_id):
    # the id is always 32 lowercase hex characters, so it can never contain "../" or a path
    if len(upload_id) != 32 or any(char not in "0123456789abcdef" for char in upload_id):
        raise UploadError("העלאה לא מוכרת", 404)
    base = os.path.join(folder, upload_id)
    return base + ".json", base + ".part"


def start(folder, uid, cid, filename, size, modified):
    """Creates an upload, or finds the unfinished one for the same file (so choosing the file
    again resumes). Returns (upload_id, bytes already received)."""
    if not extension(filename):
        raise UploadError("סוג הקובץ לא נתמך. יש לבחור קובץ וידאו או אודיו (למשל MP4 או M4A).")
    if not isinstance(size, int) or size <= 0:
        raise UploadError("הקובץ ריק.")
    if size > MAX_BYTES:
        raise UploadError("הקובץ גדול מדי. הגודל המרבי הוא %d MB." % (MAX_BYTES // 1048576), 413)
    os.makedirs(folder, exist_ok=True)
    cleanup(folder)
    # the same user choosing the same file again gets the same id, so the upload resumes
    key = json.dumps([uid, cid, filename, size, modified])
    upload_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    meta, part = _paths(folder, upload_id)
    with _lock:
        received = os.path.getsize(part) if os.path.exists(part) else 0
        if shutil.disk_usage(folder).free < size - received + SPARE_BYTES:
            raise UploadError("אין מספיק מקום פנוי בשרת לקובץ הזה.", 507)
        with open(meta, "w", encoding="utf-8") as meta_file:
            json.dump(dict(uid=uid, cid=cid, filename=filename, size=size), meta_file)
        open(part, "ab").close()
    return upload_id, received


def info(folder, upload_id, uid):
    """The saved details of an upload (only for the user who started it)."""
    meta, part = _paths(folder, upload_id)
    try:
        with open(meta, encoding="utf-8") as meta_file:
            data = json.load(meta_file)
        data["received"] = os.path.getsize(part)
    except (OSError, ValueError):
        raise UploadError("ההעלאה לא נמצאה. בחרו את הקובץ שוב.", 404)
    if data["uid"] != uid:
        raise UploadError("העלאה לא מוכרת", 404)
    data["part"], data["meta"] = part, meta
    return data


def append(folder, upload_id, uid, offset, stream, length):
    """Adds one piece at `offset`, which must be where the file currently ends."""
    if not length or length > CHUNK_BYTES:
        raise UploadError("גודל חלק לא תקין", 413)
    piece = stream.read(length)
    with _lock:
        data = info(folder, upload_id, uid)
        if offset != data["received"]:
            raise UploadError("מיקום לא תואם", 409, received=data["received"])
        if len(piece) != length or offset + length > data["size"]:
            raise UploadError("החלק הגיע חלקי", 400, received=data["received"])
        try:
            with open(data["part"], "ab") as part_file:
                part_file.write(piece)
        except OSError:
            os.truncate(data["part"], offset)
            raise UploadError("השרת לא הצליח לשמור את הקובץ (ייתכן שהדיסק מלא).", 507)
    return offset + length


def finish(folder, upload_id, uid, target):
    """Moves the completed file to `target`."""
    with _lock:
        data = info(folder, upload_id, uid)
        if data["received"] != data["size"]:
            raise UploadError("ההעלאה לא הושלמה", 409, received=data["received"])
        os.replace(data["part"], target)
        os.remove(data["meta"])


def remember(folder, upload_id, rid, name):
    """Notes for a few minutes which recording an upload became."""
    with open(os.path.join(folder, upload_id + ".done"), "w", encoding="utf-8") as done_file:
        json.dump([rid, name], done_file)


def finished(folder, upload_id):
    """(recording id, file name) if this upload was completed in the last minutes, else None."""
    path = os.path.join(folder, upload_id + ".done")
    try:
        if time.time() - os.path.getmtime(path) > DONE_SECONDS:
            return None
        with open(path, encoding="utf-8") as done_file:
            return tuple(json.load(done_file))
    except (OSError, ValueError):
        return None


def discard(folder, upload_id):
    """Removes the empty upload that start() opened for an already finished file."""
    for path in _paths(folder, upload_id):
        try:
            os.remove(path)
        except OSError:
            pass


def cleanup(folder):
    """Deletes uploads that were abandoned for KEEP_SECONDS, and old ".done" notes."""
    limit = time.time() - KEEP_SECONDS
    with _lock:
        for name in os.listdir(folder):
            if name.endswith(".done"):
                try:
                    if time.time() - os.path.getmtime(os.path.join(folder, name)) > DONE_SECONDS:
                        os.remove(os.path.join(folder, name))
                except OSError:
                    pass
            if not name.endswith(".part"):
                continue
            part = os.path.join(folder, name)
            try:
                if os.path.getmtime(part) < limit:
                    os.remove(part)
                    os.remove(part[:-5] + ".json")
            except OSError:
                pass
