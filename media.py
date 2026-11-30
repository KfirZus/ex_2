"""Audio extraction with ffmpeg: turns a long video / audio file into small speech-only chunks.

ffmpeg reads the file from disk as a stream, so memory use stays small however long the
recording is. A system ffmpeg is used when there is one; otherwise the binary that comes with
the imageio-ffmpeg package (installed by requirements.txt), so nothing has to be set up by hand."""
import glob
import os
import shutil
import subprocess
import sys

try:  # optional: an ffmpeg binary that pip installs, used when the system has none
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None

CHUNK_SECONDS = max(30, int(os.environ.get("TRANSCRIBE_CHUNK_SECONDS", 600)))
FFMPEG_TIMEOUT = int(os.environ.get("FFMPEG_TIMEOUT", 3600))
AUDIO_BITRATE = "32k"  # mono 16 kHz speech: about 2.4 MB per 10 minutes
MIN_TAIL_BYTES = 4000  # about one second at that bitrate
# Containers we accept. ffmpeg detects the type from the content, so without this list an
# uploaded "video" could really be a playlist that makes ffmpeg read other files or URLs.
FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,ogg,aac,flac"


class MediaError(RuntimeError):
    """The file cannot be processed. The message is Hebrew text that the user may see."""


def ffmpeg_path():
    """Path of an ffmpeg binary, or None."""
    found = os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")
    if found:
        return found
    if imageio_ffmpeg is None:
        return None
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except RuntimeError:
        return None


def _run(args, timeout):
    exe = ffmpeg_path()
    if not exe:
        raise MediaError("בשרת לא מותקן ffmpeg. יש להריץ: pip install -r requirements.txt")
    try:
        return subprocess.run(
            [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-protocol_whitelist", "file", "-format_whitelist", FORMATS] + args,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MediaError("חילוץ האודיו ארך זמן רב מדי והופסק.")


def _failure(finished_process):
    """A Hebrew MediaError that explains why ffmpeg failed (the full log goes to the console)."""
    log = finished_process.stderr.decode("utf-8", "replace")
    print("[ffmpeg]", log[-2000:], file=sys.stderr)
    if "matches no streams" in log or "does not contain any stream" in log:
        return MediaError("בקובץ אין פס קול, ולכן אי אפשר לסכם אותו.")
    if "No space left" in log:
        return MediaError("אין מספיק מקום פנוי בשרת.")
    return MediaError("לא ניתן לקרוא את הקובץ. ייתכן שהוא פגום או שאינו קובץ וידאו/אודיו.")


def _encode(source, extra, target, segment_seconds=None):
    """Converts `source` to small mono MP3 speech audio (split into segments if asked)."""
    args = ["-i", os.path.abspath(source)] + extra + [
        "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000",
        "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE]
    if segment_seconds:
        args += ["-f", "segment", "-segment_time", str(segment_seconds), "-reset_timestamps", "1"]
    finished_process = _run(args + [target], FFMPEG_TIMEOUT)
    if finished_process.returncode != 0:
        raise _failure(finished_process)


def split_audio(source, folder, seconds=None):
    """Extracts the first audio track of `source` into folder/chunk_000.mp3, chunk_001.mp3, ...
    Returns the sorted paths."""
    os.makedirs(folder, exist_ok=True)
    for old in glob.glob(os.path.join(glob.escape(folder), "chunk_*.mp3")):
        os.remove(old)
    _encode(source, [], os.path.join(folder, "chunk_%03d.mp3"), seconds or CHUNK_SECONDS)
    chunks = sorted(glob.glob(os.path.join(glob.escape(folder), "chunk_*.mp3")))
    # A split often leaves a fraction of a second at the end. Sending it would waste a request
    # from the quota, and a model may invent text for it.
    if len(chunks) > 1 and os.path.getsize(chunks[-1]) < MIN_TAIL_BYTES:
        os.remove(chunks.pop())
    if not chunks or not any(os.path.getsize(chunk) for chunk in chunks):
        raise MediaError("בקובץ אין פס קול, ולכן אי אפשר לסכם אותו.")
    return chunks


def halve(chunk, seconds):
    """Splits one chunk in two (used when its transcript is too long for one answer)."""
    base = os.path.splitext(chunk)[0]
    half = seconds / 2
    parts = (base + "a.mp3", base + "b.mp3")
    _encode(chunk, ["-t", str(half)], parts[0])
    _encode(chunk, ["-ss", str(half)], parts[1])
    return parts
