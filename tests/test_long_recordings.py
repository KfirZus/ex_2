"""Long lecture recordings: chunked upload, audio extraction (real ffmpeg), background job.
Only the Gemini calls are faked."""
import io
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from support import Fixture, ai, count, m, one, sql

import jobs
import media
import uploads

FFMPEG = media.ffmpeg_path()


def make_video(seconds, audio=True):
    """A tiny real MP4."""
    path = os.path.join(tempfile.mkdtemp(), "v.mp4")
    args = [FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i",
            "color=s=64x64:r=1:d=%d" % seconds]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:duration=%d" % seconds, "-c:a", "aac"]
    subprocess.run(args + ["-c:v", "mpeg4", "-shortest", path], check=True)
    with open(path, "rb") as f:
        return f.read()


class UploadHelpers(Fixture):
    STUDENTS = 1

    def start(self, data, name="הקלטה.mp4", client=None):
        return (client or self.t).post("/course/%d/upload" % self.cid, json=dict(
            filename=name, size=len(data), modified=1))

    def put(self, uid, offset, piece, client=None):
        return (client or self.t).put("/course/%d/upload/%s?offset=%d" % (self.cid, uid, offset),
                                      data=piece, content_type="application/octet-stream")

    def finish(self, uid, **data):
        return self.t.post("/course/%d/upload/%s/finish" % (self.cid, uid), data=data,
                           content_type="multipart/form-data")

    def upload(self, data, name="הקלטה.mp4", **extra):
        uid = self.start(data, name).get_json()["id"]
        step = uploads.CHUNK_BYTES
        for i in range(0, len(data), step):
            self.assertEqual(self.put(uid, i, data[i:i + step]).status_code, 200)
        return self.finish(uid, **extra).get_json()["recording"]


class ChunkedUpload(UploadHelpers):
    def test_resume_wrong_offset_and_exact_content(self):
        data = os.urandom(2500)
        uid = self.start(data).get_json()["id"]
        self.put(uid, 0, data[:1000])
        again = self.start(data).get_json()  # same file chosen again: continue
        self.assertEqual((again["id"], again["received"]), (uid, 1000))
        r = self.put(uid, 0, data[:1000])    # a repeated piece is not appended twice
        self.assertEqual((r.status_code, r.get_json()["received"]), (409, 1000))
        self.assertEqual(self.finish(uid).status_code, 409)  # incomplete
        self.put(uid, 1000, data[1000:])
        self.finish(uid)
        name, title = one("SELECT filename, title FROM recordings")
        self.assertTrue(name.endswith(".mp4"))  # a Hebrew file name keeps its extension
        self.assertEqual(title, "הקלטה.mp4")
        with open(os.path.join(m.UPLOADS, name), "rb") as f:
            self.assertEqual(f.read(), data)

    def test_lost_finish_answer_does_not_duplicate(self):
        data = os.urandom(100)
        rid = self.upload(data)
        self.assertEqual(self.start(data).get_json(), {"recording": rid})
        self.assertEqual(count("recordings"), 1)
        self.t.post("/recording/%d/delete" % rid)
        self.assertEqual(self.start(data).get_json()["received"], 0)

    def test_limits_types_and_permissions(self):
        self.assertEqual(self.start(b"x", "a.exe").status_code, 400)
        with mock.patch.object(uploads, "MAX_BYTES", 10):
            self.assertEqual(self.start(b"x" * 11).status_code, 413)
        usage = mock.Mock(free=0)
        with mock.patch.object(uploads.shutil, "disk_usage", return_value=usage):
            self.assertEqual(self.start(b"x").status_code, 507)
        self.assertEqual(self.start(b"x", client=self.s1).status_code, 403)
        uid = self.start(b"abc").get_json()["id"]
        self.assertEqual(self.put(uid, 0, b"abc", client=self.s1).status_code, 403)
        self.assertEqual(self.put(uid, 0, b"abcd").status_code, 400)  # more than declared
        self.assertEqual(self.put("../../etc", 0, b"a").status_code, 404)
        with mock.patch.object(uploads, "CHUNK_BYTES", 2):
            self.assertEqual(self.put(uid, 0, b"abc").status_code, 413)

    def test_delete_removes_files(self):
        rid = self.upload(b"data", transcript=(io.BytesIO(b"text"), "t.vtt"))
        names = one("SELECT filename, transcript FROM recordings")
        self.t.post("/recording/%d/delete" % rid)
        for name in names:
            self.assertFalse(os.path.exists(os.path.join(m.UPLOADS, name)))


class Transcripts(unittest.TestCase):
    def test_timestamps_removed_text_kept(self):
        vtt = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.000\nמרצה: שלום\n\n2\n01:30:00,000 --> " \
              "01:30:02,000\nסוף\n"
        self.assertEqual(ai.clean_transcript(vtt), "מרצה: שלום\nסוף")
        self.assertEqual(ai.clean_transcript("סתם\nטקסט"), "סתם\nטקסט")

    def test_end_of_long_transcript_reaches_the_ai(self):
        sent = []
        with mock.patch.object(ai, "_call", lambda s, c, *a, **k: sent.append(c) or "ok"):
            ai.summarize_text("מילה " * 40000 + "הסוף")
        self.assertIn("הסוף", sent[0])

    def test_very_long_text_is_split_without_loss(self):
        text = "word " * 1000
        self.assertEqual("".join(ai._split_text(text, 300)), text)


@unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
class Pipeline(UploadHelpers):
    @classmethod
    def setUpClass(cls):
        cls.video = make_video(95)

    def setUp(self):
        super().setUp()
        self.heard = []
        for p in (mock.patch.object(ai, "API_KEY", "k"),
                  mock.patch.object(jobs, "start_worker"),  # the test runs the jobs itself
                  mock.patch.object(jobs, "CHUNK_PAUSE", 0),
                  mock.patch.object(media, "CHUNK_SECONDS", 30),
                  mock.patch.object(ai, "transcribe_audio", self.hear),
                  mock.patch.object(ai, "summarize_text", lambda t, **k: "סיכום:\n" + t)):
            p.start()
            self.addCleanup(p.stop)
        self.errors = []

    def hear(self, path):
        if self.errors:
            error = self.errors.pop(0)
            if error:
                raise error
        self.assertLess(os.path.getsize(path), 14 * 1024 * 1024)
        self.heard.append(os.path.basename(path))
        return "part " + os.path.basename(path)

    def row(self, cols="status, summary, error"):
        return one("SELECT %s FROM recordings" % cols)

    def test_mp4_to_summary_automatically(self):
        rid = self.upload(self.video)
        self.assertEqual(self.row("status")[0], "queued")  # no button press needed
        self.assertTrue(jobs.process_next())
        status, summary, _ = self.row()
        self.assertEqual(status, "done")
        self.assertEqual(self.heard, ["chunk_%03d.mp3" % i for i in range(4)])
        self.assertIn("chunk_003", summary)
        r = self.s1.post("/recording/%d/summary" % rid).get_json()
        self.assertEqual(r, {"summary": summary, "saved": True})
        self.assertFalse(os.path.exists(jobs.work_dir(rid, self.row("filename")[0])))

    def test_temporary_error_waits_then_continues_where_it_stopped(self):
        self.upload(self.video)
        self.errors = [None, None, ai.TransientAIError("503")]
        jobs.process_next()
        self.assertEqual(self.row("status, stage"), ("queued", "waiting"))
        self.assertFalse(jobs.process_next())  # not due yet
        sql("UPDATE recordings SET next_try=0")
        jobs.process_next()
        self.assertEqual(self.row("status")[0], "done")
        self.assertEqual(len(self.heard), 4)  # finished chunks were not sent again

    def test_gives_up_and_teacher_can_retry(self):
        rid = self.upload(self.video)
        sql("UPDATE recordings SET attempts=?", len(jobs.RETRY_WAITS))
        self.errors = [ai.TransientAIError("quota", quota=True)]
        jobs.process_next()
        self.assertEqual(self.row("status")[0], "error")
        self.assertIn("מכסת", self.row()[2])
        self.s1.post("/recording/%d/summary" % rid)  # a student cannot restart it
        self.assertEqual(self.row("status")[0], "error")
        self.assertEqual(self.s1.post("/recording/%d/retry" % rid).status_code, 403)
        self.t.post("/recording/%d/retry" % rid)
        jobs.process_next()
        self.assertEqual(self.row("status")[0], "done")

    def test_abandoned_job_is_picked_up_after_restart(self):
        self.upload(self.video)
        sql("UPDATE recordings SET status='processing', heartbeat=?", time.time())
        self.assertFalse(jobs.process_next())  # another process is working on it
        sql("UPDATE recordings SET heartbeat=?", time.time() - jobs.LEASE - 1)
        self.assertTrue(jobs.process_next())
        self.assertEqual(self.row("status")[0], "done")

    def test_cut_off_chunk_is_split(self):
        self.upload(self.video)
        self.errors = [ai.CutOff("long")]
        jobs.process_next()
        self.assertEqual(self.row("status")[0], "done")
        self.assertEqual(self.heard[:2], ["chunk_000a.mp3", "chunk_000b.mp3"])

    def test_teacher_transcript_skips_transcription(self):
        self.upload(self.video, transcript=(io.BytesIO("שלום".encode()), "t.txt"))
        jobs.process_next()
        self.assertEqual(self.row()[:2], ("done", "סיכום:\nשלום"))
        self.assertEqual(self.heard, [])

    def test_bad_files_give_clear_errors(self):
        playlist = b"#EXTM3U\n#EXTINF:10,\n/etc/passwd\n#EXT-X-ENDLIST\n"
        for data, words in ((b"\0" * 500, "לא ניתן לקרוא"), (playlist, "לא ניתן לקרוא"),
                            (make_video(2, audio=False), "אין פס קול")):
            sql("DELETE FROM recordings")
            self.upload(data, name="%d.mp4" % len(data))
            jobs.process_next()
            self.assertEqual(self.row()[0], "error")
            self.assertIn(words, self.row()[2])

    def test_silence_is_reported(self):
        self.upload(self.video)
        with mock.patch.object(ai, "transcribe_audio", return_value=""):
            jobs.process_next()
        self.assertIn("לא זוהה דיבור", self.row()[2])

    def test_deleted_while_processing(self):
        rid = self.upload(self.video)

        def hear(path):
            self.t.post("/recording/%d/delete" % rid)
            return "x"
        with mock.patch.object(ai, "transcribe_audio", hear):
            jobs.process_next()
        self.assertEqual(count("recordings"), 0)

    def test_status_page(self):
        rid = self.upload(self.video)
        data = self.s1.get("/course/%d/summaries/status" % self.cid).get_json()
        self.assertEqual(data[str(rid)]["status"], "queued")
        self.assertIn("ממתין", self.t.get("/course/%d/summaries" % self.cid).get_data(as_text=True))


class AudioRequest(unittest.TestCase):
    def call(self, answer, reason="STOP"):
        import json
        seen = {}

        def fake(req, timeout=0):
            seen.update(body=json.loads(req.data), timeout=timeout)
            return io.BytesIO(json.dumps({"candidates": [{"finishReason": reason, "content": {
                "parts": [{"text": answer}]}}]}).encode())
        path = os.path.join(tempfile.mkdtemp(), "a.mp3")
        with open(path, "wb") as f:
            f.write(b"abc")
        with mock.patch.object(ai.urllib.request, "urlopen", fake), \
                mock.patch.object(ai, "API_KEY", "k"), mock.patch.object(ai, "_down_until", {}):
            return ai.transcribe_audio(path), seen

    def test_request_shape_and_timeout(self):
        out, seen = self.call("שלום")
        self.assertEqual(out, "שלום")
        self.assertEqual(seen["body"]["contents"][0]["parts"][0]["inlineData"],
                         {"mimeType": "audio/mp3", "data": "YWJj"})
        self.assertGreater(seen["timeout"], ai.TIMEOUT)

    def test_no_speech_cut_off_and_blocked(self):
        self.assertEqual(self.call(ai.NO_SPEECH)[0], "")
        with self.assertRaises(ai.CutOff):
            self.call("חלק", "MAX_TOKENS")
        with self.assertRaises(RuntimeError):
            self.call("חלק", "RECITATION")


if __name__ == "__main__":
    unittest.main()
