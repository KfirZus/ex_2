# כיתה חכמה – Smart Classroom (Flask, Hebrew RTL)

Implements the SRS "Smart Classroom Management Web Application" and Ex2 (I2SE).

## Run
    pip install -r requirements.txt   # flask, pypdf (PDF homework), bundled ffmpeg; the rest is optional
    copy .env.example .env            # then set SECRET_KEY and TEACHER_CODE (and GEMINI_API_KEY for AI)
    python seed_demo.py               # demo teacher/students/course (optional)
    python app.py                     # http://<your-ip>:5000   ($env:PORT="5055" to change)

Demo logins (after seed): `teacher / 1234`, `student1..5 / 1234`, course code `DEMO01`.
New teachers register with `TEACHER_CODE`; if it is not set, a one-time code is printed in the server window.

Phones: open `http://<laptop-ip>:5000` on the same Wi-Fi, then "Add to Home screen" (installable PWA).
Live camera QR scanning needs HTTPS on phones: `$env:HTTPS="1"; python app.py` (self-signed, needs `cryptography`).
Without it, students can photograph the QR code ("צילום קוד QR") or type the course code. The QR libraries are
served from `static/vendor/`, so no internet connection is needed.

## SRS coverage
| SRS | Where |
|---|---|
| Login + Teacher/Student fork | `/login`, `/register`, role checks in `app.py` |
| Permanent course + QR join (warns about overlapping hours) | `/course/new`, `/course/<id>/add-people`, `/join` |
| Course dashboard (attendance and homework statistics) | `/course/<id>` |
| Tab 1 Attendance (10 min timer, Wi-Fi only, photo + AI headcount, student history) | `/course/<id>/attendance*` |
| Tab 2 Lesson notes (200 chars, anonymous "student", gated start time) | `/course/<id>/notes`, `/lesson/<id>` |
| Tab 3 Polls (10s answer, 5s reveal, review arrows, delete confirm) | `/course/<id>/polls*`, `/poll-run/<id>*` |
| Tab 4 Lecture summaries (long recordings, modal + download, delete confirm) | `/course/<id>/summaries` |
| Tab 5 Homework (on time / late hours, edit deadline, AI deep review vs peers) | `/course/<id>/homework`, `/box/<id>`, `/submission/<id>` |
| Tab 6 Supplementary | announcements, participants, attendance spreadsheet export |
| Ex2 "main feature": attendance spreadsheet | `/course/<id>/attendance/export.csv` (opens in Excel / Google Sheets) |

## Configuration
Settings go in `.env` (copy `.env.example`; it is git-ignored) or in real environment variables, which win over `.env`.

| Variable | Meaning |
|---|---|
| `SECRET_KEY` | Signs the login cookie. Without it a random key is used per run (with a warning), so everyone is logged out on restart. |
| `TEACHER_CODE` | Password for registering as a teacher. Without it a one-time code is printed at start-up. |
| `ALLOWED_NETWORKS` | CIDRs counted as school Wi-Fi for attendance (default: loopback + private ranges; for a real class e.g. `192.168.1.0/24`). |
| `BEHIND_PROXY=1` | Only behind a reverse proxy (nginx, a tunnel): trust the client address it adds in `X-Forwarded-For`. Otherwise that header is ignored. |
| `GEMINI_API_KEY` | Enables real AI: photo headcount, transcription, lecture summary, homework review. Without it: local fallbacks (headcount "not available", extractive summary, similarity-based review). Free key: https://aistudio.google.com/apikey |
| `GEMINI_MODEL`, `GEMINI_FALLBACK_MODEL` | Model (default `gemini-3.8-flash`) and comma-separated fallbacks tried when it is overloaded (default `gemini-3.6-flash,gemini-3.5-flash-lite`; empty = none). |
| `GITHUB_TOKEN` | Optional: raises GitHub's limit from 60 to 5000 requests per hour for homework GitHub links. |
| `PUBLIC_URL` | Optional: address put in the join QR code (e.g. an https tunnel). |
| `SC_DATA` | Data folder (database + uploads), default `data/`. |
| `PORT`, `HTTPS=1` | Port (default 5000); self-signed HTTPS. |

Recording settings are listed under "Long lecture recordings".

## Homework submissions
- Accepted: PDF, Word (`.docx`; old `.doc` best effort) and `.txt` (plain text, or a link to a GitHub repository), up to 25 MB.
  Empty, damaged, password-protected or other files are refused at upload with a message.
- AI deep review compares the work with up to 12 other submissions, labelled "עבודה 1, 2…" (never by name).
- GitHub links: the review reads the folder tree, README and main code files (skipping dependencies, binaries,
  lock files and files over 120 KB). Only public repositories are read (2 API calls each, cached 30 minutes).

## Long lecture recordings (MP4 → summary)
The teacher picks one file and presses the upload button. No manual audio extraction or splitting.

1. The browser uploads it in 5 MB pieces with a progress bar and automatic retries. After a dropped connection or a closed tab, choosing the same file again continues the upload (unfinished uploads are kept 48 hours).
2. A background worker extracts mono 16 kHz audio with ffmpeg in 10 minute MP3 chunks (`media.py`).
3. Gemini transcribes each chunk, then summarizes the whole transcript (`jobs.py`). If the teacher uploads a transcript (txt / vtt / srt), steps 2–3's transcription is skipped.
4. The page shows the progress. Temporary AI errors and quota limits are retried automatically (waits of 1 to 30 minutes); finished chunks are kept, so "נסו שוב" continues where it stopped. After a restart a job resumes within about 90 seconds.

Settings (all optional): `MAX_RECORDING_MB` (4096), `TRANSCRIBE_CHUNK_SECONDS` (600), `TRANSCRIBE_PAUSE_SECONDS` (2), `FFMPEG_TIMEOUT` (3600), `FFMPEG_PATH` (default: system ffmpeg, else the one from `imageio-ffmpeg`).

- **Quota:** a 90 minute lecture takes about 10 AI requests (9 chunks + 1 summary). Free-tier daily limits are small; longer chunks (900) mean fewer requests.
- **Disk:** recordings are kept (200 MB must stay free; checked before an upload starts). Deleting a recording deletes its files.
- **Behind a proxy:** allow request bodies of at least 6 MB (nginx: `client_max_body_size 10m;`).

## Security and privacy
- Each page checks the role and course membership: teachers see only their own courses, students only courses they joined, and a student sees only their own homework.
- Attendance counts only from `ALLOWED_NETWORKS`, judged by the real address of the connection.
- Requests from other web sites are refused (`Origin` / `Referer` check) and the login cookie is `SameSite=Lax`.
- After 10 wrong passwords for one username from one address, logins are refused for 10 minutes (kept in memory).
- AI: photos, lecture audio, transcripts and homework text are sent to Google. E-mails, phone numbers and 9-digit IDs are masked and photo metadata is dropped (needs Pillow); names inside the text and voices are not. On Google's free tier this data may be reviewed and used by Google, so use a billed project for real students.

## Known limits (demo scope)
- Audio / video is summarized only with a `GEMINI_API_KEY`; without one, summaries need a transcript file.
- The recording worker is a thread inside the web server: it needs a long-running server and a persistent disk (not serverless hosting).
- Delete confirmations use the browser's `confirm()` dialog (OK / Cancel), not custom "כן / לא" buttons (STD defect D-02).

## Tests
    pip install -r requirements-test.txt
    python -m unittest discover -s tests -v
    coverage run -m unittest discover -s tests; coverage report

Project documents in `docs/`: SOW (scope of work), STP (test plan), STD (test procedures). Files in `tests/`:
- `test_stp_unit.py` – STP U-01..U-20; `test_stp_logic.py` – STP logic L-06..L-26; `test_stp_permissions.py` – P-01..P-18.
- `test_std_cases.py` – STD E-01, E-02, N-04..N-06 (server side).
- `test_app.py` – original logic tests (L-01..L-05 and others) + Gemini client (network mocked; no key needed).
- `test_security_fixes.py` – open redirect, cross-site requests, login lockout, homework size limits, private GitHub repositories.
- `test_course_stats.py` – course dashboard numbers; `test_schedule_and_homework.py` – course hours / overlap rules and homework boxes.
- `test_submission_files.py` – PDF / Word / txt extraction, GitHub reading (mocked) and the AI review input.
- `test_long_recordings.py` – chunked upload, ffmpeg extraction (real ffmpeg) and the background job (AI faked).

A case the STP/STD expects to fail is marked `@unittest.expectedFailure` until it is fixed; none are open now.

Load tests (STD section 7, L-02/L-03): `loadtest/seed_load.py` + `loadtest/locustfile.py`.
