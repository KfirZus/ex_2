"""Text extraction for homework submissions: PDF, Word (.docx / .doc) and .txt.

A .txt file that holds a GitHub link is a "GitHub submission": the repository itself is read only
when the AI deep review runs (see github_repo.py).

Errors are raised as SubmissionFileError with a Hebrew message that can be shown to the user as is.
Needs `pypdf` for PDF files; Word files are read with the standard library only."""
import re
import zipfile
import zlib
from xml.etree import ElementTree

ALLOWED_EXTENSIONS = (".pdf", ".docx", ".doc", ".txt")
ACCEPT_ATTR = ",".join(ALLOWED_EXTENSIONS)  # for <input type=file accept=...>
MAX_TEXT = 200000        # characters kept from one file
MAX_PDF_PAGES = 300
MIN_DOC_RUN = 4          # shortest run of letters that counts as text in an old .doc file

# github.com/<owner>/<repo>[.git][/tree/<branch>[/<sub/dir>]]  (scheme and "www." are optional)
GITHUB_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})"
    r"(?:/tree/([^\s#?]+))?", re.I)
# anything that looks like a github.com link, valid or not
ANY_GITHUB_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com[^\s<>\"')\]]*", re.I)


class SubmissionFileError(ValueError):
    """The file cannot be used; str(e) is a Hebrew message for the user."""


def extension(filename):
    name = (filename or "").lower().strip()
    return name[name.rfind("."):] if "." in name else ""


def check_extension(filename):
    if extension(filename) not in ALLOWED_EXTENSIONS:
        raise SubmissionFileError(
            "סוג הקובץ אינו נתמך. ניתן להגיש PDF, Word (docx / doc) או קובץ טקסט (txt) "
            "עם קישור לריפוזיטורי ב-GitHub.")


# ------------------------------------------------------------------ cleanup
def _clean(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_TEXT]


def _require_text(text, kind):
    if not re.search(r"\w{2,}", text):
        raise SubmissionFileError(
            "לא נמצא טקסט בקובץ ה-%s. ייתכן שהקובץ ריק או סרוק כתמונה; "
            "יש להגיש קובץ עם טקסט (למשל PDF שנשמר מ-Word)." % kind)
    return text


# ---------------------------------------------------------------------- PDF
def _pdf_text(data):
    if not data.startswith(b"%PDF"):
        raise SubmissionFileError("קובץ ה-PDF פגום או שאינו קובץ PDF אמיתי.")
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - depends on the installation
        raise SubmissionFileError("השרת אינו מוגדר לקריאת קבצי PDF (חסרה הספרייה pypdf).")
    import io
    import logging
    logging.getLogger("pypdf").setLevel(logging.ERROR)  # broken-but-readable files are common
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")  # many "protected" PDFs only restrict printing / copying
            except Exception:
                pass
        pages = []
        for page in reader.pages[:MAX_PDF_PAGES]:
            pages.append(page.extract_text() or "")
    except Exception as e:  # pypdf raises assorted errors on damaged files
        if "encrypt" in str(e).lower() or "password" in str(e).lower():
            raise SubmissionFileError("קובץ ה-PDF מוגן בסיסמה. יש להגיש קובץ ללא סיסמה.")
        raise SubmissionFileError("קובץ ה-PDF פגום ולא ניתן לקרוא אותו.")
    return _require_text(_clean("\n\n".join(pages)), "PDF")


# -------------------------------------------------------------------- .docx
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DOCX_PARTS = re.compile(r"word/(document|footnotes|endnotes)\.xml$")


def _docx_part_text(xml):
    root = ElementTree.fromstring(xml)
    paras = []
    for p in root.iter(_W + "p"):
        out = []
        for el in p.iter():
            if el.tag == _W + "t" and el.text:
                out.append(el.text)
            elif el.tag == _W + "tab":
                out.append("\t")
            elif el.tag in (_W + "br", _W + "cr"):
                out.append("\n")
        paras.append("".join(out))
    return "\n".join(paras)


def _docx_text(data):
    import io
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if "word/document.xml" not in names:
                raise SubmissionFileError("קובץ ה-Word פגום או שאינו קובץ docx תקין.")
            parts = sorted(n for n in names if _DOCX_PARTS.match(n))  # document first
            parts.sort(key=lambda n: n != "word/document.xml")
            text = "\n\n".join(_docx_part_text(z.read(n)) for n in parts)
    except SubmissionFileError:
        raise
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, OSError, zlib.error,
            NotImplementedError, RuntimeError):
        raise SubmissionFileError("קובץ ה-Word פגום ולא ניתן לקרוא אותו.")
    return _require_text(_clean(text), "Word")


# ---------------------------------------------------------- .doc (Word 97)
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# letters, digits, punctuation and spaces in Latin / Hebrew - stored as UTF-16LE in the file
_DOC_U16 = re.compile(rb"(?:[\x20-\x7e\t\r\n]\x00|[\xd0-\xea]\x05|[\x00-\xff]\x20){%d,}" % MIN_DOC_RUN)
_DOC_8BIT = re.compile(rb"[\x20-\x7e\t\r\n]{%d,}" % (MIN_DOC_RUN * 2))


def _doc_text(data):
    """Best effort for the old binary Word format (no extra packages): collects the runs of
    readable characters. Formatting is lost; .docx or PDF is preferred."""
    if not data.startswith(_OLE_MAGIC):
        if data.startswith(b"PK"):  # a .docx saved with the wrong extension
            return _docx_text(data)
        raise SubmissionFileError("קובץ ה-Word (doc) פגום או שאינו קובץ Word תקין.")
    runs = [m.group().decode("utf-16-le", "ignore") for m in _DOC_U16.finditer(data)]
    if len(re.findall(r"\w", "".join(runs))) < 8:  # older files keep the text as 8-bit characters
        runs = [m.group().decode("cp1252", "ignore") for m in _DOC_8BIT.finditer(data)]
    junk = re.compile(r"^(?:[\W\d_]+|Microsoft.*|Normal|Times New Roman|Arial|Calibri|"
                      r"Default Paragraph Font|Table Normal|Root Entry|WordDocument|"
                      r"SummaryInformation|DocumentSummaryInformation|Title|Word\.Document.*)$")
    lines = [r.strip() for r in "\n".join(runs).split("\n")]
    text = "\n".join(l for l in lines if l and not junk.match(l))
    return _require_text(_clean(text),
                         "Word (doc). מומלץ לשמור את הקובץ כ-docx או PDF ולהגיש שוב")


# ---------------------------------------------------------------------- txt
def _decode_txt(data):
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):  # UTF-16 with a byte-order mark (Notepad "Unicode")
        return data.decode("utf-16", errors="ignore")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1255", errors="ignore")  # Hebrew Windows text files


def find_github_link(text):
    """(owner, repo, ref_or_None, subdir_or_None) of the first GitHub repository link, or None.
    Raises SubmissionFileError when there is a github.com link but it does not point to a repo."""
    m = GITHUB_URL_RE.search(text or "")
    if m:
        owner, repo, tree = m.group(1), m.group(2), m.group(3)
        repo = re.sub(r"\.git$", "", repo, flags=re.I).rstrip(".")
        if repo and owner.lower() not in ("orgs", "settings", "topics", "marketplace", "features"):
            ref, _, sub = (tree or "").strip("/").partition("/")
            return owner, repo, ref or None, sub or None
    if ANY_GITHUB_RE.search(text or ""):
        raise SubmissionFileError(
            "הקישור ל-GitHub בקובץ אינו תקין. יש לכתוב קישור מלא לריפוזיטורי, למשל: "
            "https://github.com/user/project")
    return None


# -------------------------------------------------------------------- entry
def extract_text(data, filename):
    """Readable text of an uploaded submission. Raises SubmissionFileError for files that are
    not supported, empty, damaged or (for .txt) hold a broken GitHub link."""
    check_extension(filename)
    if not data or not data.strip():
        raise SubmissionFileError("הקובץ ריק. יש לבחור קובץ עם תוכן.")
    ext = extension(filename)
    if ext == ".pdf":
        return _pdf_text(data)
    if ext == ".docx":
        return _docx_text(data)
    if ext == ".doc":
        return _doc_text(data)
    text = _clean(_decode_txt(data))
    if not text:
        raise SubmissionFileError("הקובץ ריק. יש לבחור קובץ עם תוכן.")
    find_github_link(text)  # validates a GitHub link if there is one
    return text


def extract_file(path, filename):
    with open(path, "rb") as f:
        return extract_text(f.read(), filename)
