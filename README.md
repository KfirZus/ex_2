# כיתה חכמה – Smart Classroom (Flask, Hebrew RTL)

Implements the SRS "Smart Classroom Management Web Application" and Ex2 (I2SE).

## Run
    pip install -r requirements.txt   # flask, pypdf (PDF homework), bundled ffmpeg; the rest is optional
    python seed_demo.py        # demo teacher/students/course (optional)
    python app.py              # http://<your-ip>:5000   (PORT=5055 to change)

Demo logins (after seed): `teacher / 1234`, `student1..5 / 1234`, course code `DEMO01`.
New teachers register with the teacher code (env `TEACHER_CODE`). If it is not set, a random
one-time code is generated at start-up and printed in the server window.

Phones: open `http://<laptop-ip>:5000` on the same Wi-Fi, then "Add to Home screen" (installable PWA).
Live camera QR scanning needs HTTPS on phones: run `HTTPS=1 python app.py` (self-signed, needs `cryptography`).
Without it the join screen still works via "צילום קוד QR" (photo of the code) or typing the code.

## SRS coverage
| SRS | Where |
|---|---|
| Login + Teacher/Student fork | `/login`, `/register`, role checks in `app.py` |
| Permanent course + QR join | `/course/new`, `/course/<id>/add-people`, `/join` |
| Tab 1 Attendance (10 min timer, Wi-Fi only, photo + AI headcount, student history) | `/course/<id>/attendance*` |
| Tab 2 Lesson notes (200 chars, anonymous "student", gated start time) | `/course/<id>/notes`, `/lesson/<id>` |
| Tab 3 Polls (10s answer, 5s reveal, review arrows, delete confirm) | `/course/<id>/polls*`, `/poll-run/<id>*` |
| Tab 4 Lecture summaries (modal + download, delete confirm) | `/course/<id>/summaries` |
| Tab 5 Homework (on time / late hours, edit deadline, AI deep review vs peers) | `/course/<id>/homework`, `/box/<id>`, `/submission/<id>` |
| Tab 6 Supplementary | announcements, participants, attendance spreadsheet export |
| Ex2 "main feature": attendance spreadsheet | `/course/<id>/attendance/export.csv` (opens in Excel / Google Sheets) |

## Configuration (env vars)
- `ALLOWED_NETWORKS` – CIDRs counted as school Wi-Fi (default: loopback + private ranges, so the demo works anywhere; set e.g. `192.168.1.0/24` for the real class). The check uses the real address of the connection; a client-sent `X-Forwarded-For` header is ignored.
- `BEHIND_PROXY=1` – only when the app runs behind a reverse proxy (nginx, a tunnel): then the client address the proxy adds in `X-Forwarded-For` is used.
- Put settings in a local `.env` file (copy `.env.example`; it is git-ignored) or set them as real environment variables (hosting dashboard). Real env vars win over `.env`.
- `GEMINI_API_KEY` (+ optional `GEMINI_MODEL`, default `gemini-3.8-flash`, and `GEMINI_FALLBACK_MODEL`, comma separated, default `gemini-3.6-flash,gemini-3.5-flash-lite`, empty to disable; free key from https://aistudio.google.com/apikey) – enables real AI: headcount from photo, lecture summary, homework deep review. Without it: local fallbacks (headcount shows "not available", extractive summary, similarity-based review).
- `GITHUB_TOKEN` (optional) – homework submitted as a `.txt` file with a GitHub repository link is read from GitHub for the AI deep review (folder tree, README and main code/config files, skipping `node_modules`, `.git`, binaries, lock files and files over 120 KB, cut to a length budget). Public repos need no token, but GitHub then allows 60 API requests per hour (2 per repository read, cached for 30 minutes); a token (no scopes needed) raises this to 5000. Private repositories are always refused, even when the token could read them, so students cannot read private code through the server's token.
- Homework file types: PDF, Word (`.docx`; old `.doc` best effort) and `.txt` (plain text, or a GitHub link). Empty, damaged, password-protected or other files are refused at upload with a message.
- AI privacy: photos, lecture audio, transcripts and homework text are sent to Google. E-mails, phone numbers and 9-digit IDs are masked and photo metadata is dropped (needs Pillow), but names inside the text are not. On Google's free tier people may review this data and it may be used to improve Google's products – use a billed project for real students.
- `SC_DATA` – data folder (DB + uploads). `SECRET_KEY` – session key. Set it in `.env`: without it a random key is used for each run (and a warning is printed), so everyone is logged out on every restart.
- Homework uploads are limited to 25 MB.

## Long lecture recordings (MP4 → summary)
The teacher picks one file and presses the upload button. No manual audio extraction or splitting.

1. The browser uploads it in 5 MB pieces, with a progress bar and automatic retries. After a dropped connection or a closed tab, choosing the same file again continues the upload (unfinished uploads are kept 48 hours).
2. A background worker extracts mono 16 kHz audio with ffmpeg, in 10 minute MP3 chunks (`media.py`).
3. Each chunk is transcribed by Gemini, then the whole transcript is summarized (`jobs.py`). A teacher-supplied transcript skips steps 2-3's transcription.
4. The page shows the progress. Temporary AI errors and quota limits are retried automatically (waits of 1 to 30 minutes); finished chunks are kept, so "נסו שוב" continues where it stopped. After a server restart a job resumes within about 90 seconds (once the server runs and, if not started with `python app.py`, someone opens the summaries page).

Settings (all optional): `MAX_RECORDING_MB` (4096), `TRANSCRIBE_CHUNK_SECONDS` (600), `TRANSCRIBE_PAUSE_SECONDS` (2), `FFMPEG_TIMEOUT` (3600), `FFMPEG_PATH` (default: system ffmpeg, else the one from `imageio-ffmpeg`).

- **Quota:** a 90 minute lecture takes 10 AI requests (9 chunks + 1 summary), more if there are retries. Free-tier daily limits are small; check yours in Google AI Studio. Longer chunks (900) mean fewer requests.
- **Disk:** recordings are kept, so leave room for them (plus 200 MB spare, which is checked before an upload starts). Deleting a recording deletes its files.
- **Behind a proxy:** allow request bodies of at least 6 MB (nginx: `client_max_body_size 10m;`, its default of 1 MB would block uploads).
- **Privacy:** the lecture audio is sent to Google as it is. Voices and spoken names cannot be masked; tell participants, and use a billed project for real classes.

## Known limits (demo scope)
- Audio / video is transcribed and summarized only with a `GEMINI_API_KEY`. Without one, summaries need a transcript file.
- The recording worker is a thread inside the web server: it needs a long-running server and a persistent disk (not serverless hosting).
- Cross-site requests are blocked by an `Origin` / `Referer` check and a `SameSite=Lax` session cookie (no per-form CSRF tokens).
- Wrong passwords: after 10 failed logins for one username from one address, logins are refused for 10 minutes (kept in memory, so a restart clears it).

## Tests
    pip install -r requirements-test.txt
    python -m unittest discover -s tests -v

Test plan / design: `docs/` (STP, STD). Files in `tests/`:
- `test_long_recordings.py` – chunked upload, ffmpeg extraction (real ffmpeg) and the background job (AI faked).
- `test_app.py` – original logic tests + Gemini client (the network is mocked; no key needed).
- `test_submission_files.py` – PDF / Word / txt extraction, GitHub repository reading (mocked) and the AI deep-review input.
- `test_schedule_and_homework.py` – course hours / overlap rules and homework boxes.
- `test_stp_unit.py` – STP U-01..U-20; `test_stp_logic.py` – new STP logic cases (L-06..L-26);
  `test_stp_permissions.py` – P-01..P-18; `test_std_cases.py` – STD E-01, E-02, N-04..N-06.
- `test_security_fixes.py` – open redirect, cross-site requests, login lockout, homework size limits, private GitHub repositories.
- Cases the STP/STD mark "expected to fail today" are `@unittest.expectedFailure`; when a fix
  lands they show as "unexpected success" – remove the decorator then.

Load tests (STD section 7, L-02/L-03): `loadtest/seed_load.py` + `loadtest/locustfile.py`.
