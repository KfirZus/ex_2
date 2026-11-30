"""Reads a public GitHub repository into one compact text "digest" for the AI deep review:
the folder tree, the README, and the main config / source files, within a character budget.

Plain HTTPS through the GitHub REST API (2 calls per repository) and raw.githubusercontent.com
for the files - no extra packages. Optional GITHUB_TOKEN raises the API limit from 60 to 5000
requests per hour. Only public repositories are read: the token belongs to the server, so a
student must not be able to read a private repository through it.

Errors are raised as GitHubRepoError with a Hebrew message that can be shown to the user as is."""
import json
import os
import posixpath
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = "https://api.github.com/repos/%s/%s"
RAW = "https://raw.githubusercontent.com/%s/%s/%s/%s"
TIMEOUT = 12            # seconds per HTTP request
TOTAL_BUDGET = 30       # seconds for reading one repository's files
CACHE_SECONDS = 30 * 60
MAX_FILE_BYTES = 120 * 1024   # larger files are skipped (generated, data, bundles...)
MAX_FILES = 30                # files whose content is read
PER_FILE_CHARS = 8000         # each file is cut to this many characters
TREE_LINES = 250              # lines of the folder tree that are listed

SKIP_DIRS = {
    ".git", "node_modules", "bower_components", "vendor", "venv", ".venv", "env", "__pycache__",
    ".idea", ".vscode", ".vs", "dist", "build", "out", "target", "bin", "obj", "coverage",
    ".next", ".nuxt", ".cache", ".gradle", ".pytest_cache", ".mypy_cache", ".tox", "site-packages",
    "Pods", "DerivedData", ".dart_tool", ".terraform", "migrations", "__snapshots__",
}
BINARY_EXT = {
    "png", "jpg", "jpeg", "gif", "bmp", "ico", "webp", "svg", "tif", "tiff", "psd", "ai", "heic",
    "mp3", "mp4", "wav", "ogg", "avi", "mov", "mkv", "webm", "flac", "m4a",
    "zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar", "jar", "war", "whl", "egg",
    "exe", "dll", "so", "dylib", "o", "a", "lib", "class", "pyc", "pyo", "pyd", "obj", "bin", "dat",
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt",
    "ttf", "otf", "woff", "woff2", "eot", "db", "sqlite", "sqlite3", "pkl", "npy", "npz", "h5",
    "onnx", "pt", "pth", "ckpt", "parquet", "apk", "ipa", "iso", "dmg", "map",
}
SKIP_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "pipfile.lock",
    "composer.lock", "gemfile.lock", "cargo.lock", "go.sum", ".ds_store", "thumbs.db",
}
CONFIG_FILES = {
    "package.json", "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "pipfile",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "cargo.toml", "go.mod",
    "gemfile", "composer.json", "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "makefile", "cmakelists.txt", "tsconfig.json", "vite.config.js", "vite.config.ts",
    "webpack.config.js", "angular.json", ".env.example", "app.json", "manage.py", "pubspec.yaml",
}
ENTRY_NAMES = {"main", "app", "index", "server", "program", "__main__", "application", "run", "cli"}
SOURCE_EXT = {
    "py", "js", "jsx", "ts", "tsx", "java", "kt", "c", "h", "cpp", "hpp", "cc", "cs", "go", "rs",
    "rb", "php", "swift", "m", "scala", "dart", "vue", "svelte", "html", "css", "scss", "sql",
    "sh", "ps1", "r", "lua", "pl", "ipynb", "yml", "yaml", "toml", "json", "xml", "md", "txt",
    "ini", "cfg", "gradle", "kts", "fs", "ex", "exs", "hs", "clj", "elm", "sol",
}
TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|spec|specs)(/|$)", re.I)

_cache = {}  # (owner, repo, ref, subdir) -> (time, digest)
_cache_lock = threading.Lock()


class GitHubRepoError(RuntimeError):
    """The repository could not be read; str(error) is a Hebrew message for the user."""


def _headers(api=True):
    headers = {"User-Agent": "smart-classroom-review"}
    if api:
        headers["Accept"] = "application/vnd.github+json"
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def _get(url, api=True, max_bytes=None):
    http_request = urllib.request.Request(url, headers=_headers(api))
    with urllib.request.urlopen(http_request, timeout=TIMEOUT) as response:
        return response.read(max_bytes) if max_bytes else response.read()


def _api_json(url, name):
    try:
        return json.loads(_get(url))
    except urllib.error.HTTPError as http_error:
        if http_error.code == 404:
            raise GitHubRepoError(
                "הריפוזיטורי %s לא נמצא ב-GitHub, או שהוא פרטי. יש לוודא שהקישור נכון ושהריפוזיטורי "
                "ציבורי." % name)
        if http_error.code in (401, 403, 429):
            rate_limited = (http_error.headers or {}).get("X-RateLimit-Remaining") == "0"
            if rate_limited or http_error.code == 429:
                raise GitHubRepoError(
                    "הגענו למכסת הבקשות של GitHub. נסו שוב בעוד כמה דקות "
                    "(מנהל המערכת יכול להגדיר GITHUB_TOKEN כדי להגדיל את המכסה).")
            raise GitHubRepoError("אין הרשאה לקרוא את הריפוזיטורי %s ב-GitHub." % name)
        if http_error.code == 409:  # empty repository
            raise GitHubRepoError("הריפוזיטורי %s ריק - אין בו קבצים לבדיקה." % name)
        raise GitHubRepoError("GitHub החזיר שגיאה (%s). נסו שוב מאוחר יותר." % http_error.code)
    except (OSError, ValueError) as error:  # timeout, DNS, bad JSON
        print("[GitHub] %s failed: %s" % (url, error), file=sys.stderr)
        raise GitHubRepoError("לא ניתן להתחבר ל-GitHub כרגע. נסו שוב בעוד כמה דקות.")


# ---------------------------------------------------------------- selection
def _skipped(path, size):
    """True for files not worth reading: dependencies, build output, binaries, lock files..."""
    parts = path.split("/")
    if any(folder in SKIP_DIRS or folder.endswith(".egg-info") for folder in parts[:-1]):
        return True
    name = parts[-1].lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return (name in SKIP_FILES or ext in BINARY_EXT or name.endswith((".min.js", ".min.css"))
            or size > MAX_FILE_BYTES)


def _priority(path):
    """Lower = read first: README, config, entry points, then source by depth; tests later."""
    name = posixpath.basename(path).lower()
    stem, _, ext = name.rpartition(".") if "." in name else (name, "", "")
    depth = path.count("/")
    if name.startswith("readme"):
        return (0, depth, path)
    if name in CONFIG_FILES:
        return (1, depth, path)
    if stem in ENTRY_NAMES and ext in SOURCE_EXT:
        return (2, depth, path)
    if ext in SOURCE_EXT and ext not in ("md", "txt", "json", "xml", "yml", "yaml"):
        return (4 if TEST_DIR.search(path) else 3, depth, path)
    return (5, depth, path)


def _tree_listing(paths):
    """Indented folder tree (folders end with /), cut to TREE_LINES lines."""
    lines, seen = [], set()
    for path in sorted(paths):
        parts = path.split("/")
        for depth in range(len(parts) - 1):
            folder = "/".join(parts[:depth + 1])
            if folder not in seen:
                seen.add(folder)
                lines.append("  " * depth + parts[depth] + "/")
        lines.append("  " * (len(parts) - 1) + parts[-1])
    if len(lines) > TREE_LINES:
        lines = lines[:TREE_LINES] + ["... (עוד %d שורות)" % (len(lines) - TREE_LINES)]
    return "\n".join(lines)


def _read_file(owner, repo, ref, path, deadline):
    if time.monotonic() > deadline:
        return None
    url = RAW % (owner, repo, urllib.parse.quote(ref, safe=""), urllib.parse.quote(path))
    try:
        data = _get(url, api=False, max_bytes=MAX_FILE_BYTES)
    except (OSError, ValueError) as error:
        print("[GitHub] %s not read: %s" % (path, error), file=sys.stderr)
        return None
    if b"\x00" in data[:4000]:  # binary after all
        return None
    text = data.decode("utf-8", errors="replace")
    if path.lower().endswith(".ipynb"):
        text = _notebook_code(text)
    if len(text) > PER_FILE_CHARS:
        text = text[:PER_FILE_CHARS] + "\n... [הקובץ קוצר - %d תווים במקור]" % len(text)
    return text


def _notebook_code(raw):
    """Jupyter notebooks: keep the cells' code and markdown, drop outputs and images."""
    try:
        cells = json.loads(raw).get("cells") or []
    except ValueError:
        return raw
    return "\n\n".join("# [%s]\n%s" % (cell.get("cell_type"), "".join(cell.get("source") or []))
                       for cell in cells if isinstance(cell, dict))


# --------------------------------------------------------------------- main
def repo_digest(owner, repo, ref=None, subdir=None, budget=45000, max_files=MAX_FILES):
    """Text describing the repository for the LLM, at most about `budget` characters."""
    key = (owner.lower(), repo.lower(), ref, subdir, budget)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
    name = "%s/%s" % (owner, repo)
    info = _api_json(API % (owner, repo), name)
    if info.get("private"):
        # the server's token may be able to read it, but the student who linked it may not
        raise GitHubRepoError("הריפוזיטורי %s פרטי. יש להגיש קישור לריפוזיטורי ציבורי." % name)
    ref = ref or info.get("default_branch") or "main"
    tree = _api_json((API % (owner, repo)) + "/git/trees/%s?recursive=1"
                     % urllib.parse.quote(ref, safe=""), name)
    # "blob" entries are files (the others are folders)
    blobs = [(entry["path"], entry.get("size") or 0) for entry in tree.get("tree") or []
             if entry.get("type") == "blob" and isinstance(entry.get("path"), str)]
    if subdir:
        prefix = subdir.strip("/") + "/"
        blobs = [(path, size) for path, size in blobs if path.startswith(prefix)]
    if not blobs:
        raise GitHubRepoError("לא נמצאו קבצים בריפוזיטורי %s%s." % (name, " (בתיקייה %s)" % subdir
                                                                     if subdir else ""))
    kept = [(path, size) for path, size in blobs if not _skipped(path, size)]
    if not kept:
        raise GitHubRepoError("בריפוזיטורי %s אין קבצי קוד או טקסט שניתן לבדוק "
                              "(רק קבצים בינאריים או כבדים)." % name)

    chosen = sorted(kept, key=lambda blob: _priority(blob[0]))[:max_files]
    deadline = time.monotonic() + TOTAL_BUDGET
    with ThreadPoolExecutor(max_workers=8) as pool:
        texts = list(pool.map(lambda blob: _read_file(owner, repo, ref, blob[0], deadline), chosen))

    head = ["פרויקט GitHub: https://github.com/%s (ענף: %s%s)" % (
        name, ref, ", תיקייה: %s" % subdir if subdir else "")]
    if info.get("description"):
        head.append("תיאור: %s" % info["description"])
    if info.get("language"):
        head.append("שפה עיקרית: %s" % info["language"])
    head.append("סה\"כ %d קבצים (%d אחרי סינון קבצים בינאריים / תלויות / כבדים)%s."
                % (len(blobs), len(kept), "; הרשימה מ-GitHub חלקית" if tree.get("truncated") else ""))
    parts = ["\n".join(head), "## מבנה התיקיות\n" + _tree_listing(path for path, _ in kept)]
    used = sum(len(part) for part in parts)
    included = 0
    for (path, _), text in zip(chosen, texts):
        if not text or not text.strip():
            continue
        block = "## קובץ: %s\n```\n%s\n```" % (path, text.strip())
        if used + len(block) > budget:
            room = budget - used - 200
            if room < 1500:
                continue
            block = "## קובץ: %s\n```\n%s\n... [קוצר בגלל מגבלת אורך]\n```" % (path, text[:room])
        parts.append(block)
        used += len(block)
        included += 1
    not_read = len(kept) - included
    if not_read > 0:
        parts.append("(%d קבצים נוספים לא נכללו בגלל מגבלת אורך; מוצגים רק המבנה והקבצים "
                     "העיקריים.)" % not_read)
    if not included:
        raise GitHubRepoError("לא ניתן היה לקרוא את קבצי הריפוזיטורי %s. נסו שוב מאוחר יותר." % name)
    digest = "\n\n".join(parts)
    with _cache_lock:
        _cache[key] = (time.monotonic(), digest)
    return digest
