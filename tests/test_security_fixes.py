"""Regression tests for the production-readiness audit fixes (open redirect, CSRF origin check,
login lockout, homework size limits, private GitHub repositories).

The X-Forwarded-For, default SECRET_KEY / TEACHER_CODE, deleted-poll and poll-answer fixes are
covered by the STP / STD cases (P-10, P-14..P-17, N-06, U-08, U-17, L-19)."""
import io
import json
import os
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import PW, Fixture, count, m  # noqa: E402

import github_repo  # noqa: E402
import submission_files  # noqa: E402
import submission_review  # noqa: E402


class OpenRedirect(Fixture):
    STUDENTS = 1

    def test_control_characters_cannot_turn_next_into_another_site(self):
        # browsers drop tabs / newlines inside URLs, so "/\t/evil.com" would become "//evil.com"
        # ...and Werkzeug decodes %-escapes in the Location header, so "%09" / "%2F" count too
        for bad in ("/\t/evil.example", "/\n/evil.example", "/\r//evil.example", "/%09/evil.example",
                    "/%2F/evil.example", "/%5C/evil.example"):
            client = self.client()
            response = client.post("/login", data=dict(username="student1", password=PW, next=bad))
            self.assertEqual(response.headers["Location"], "/courses", repr(bad))

    def test_local_next_still_works(self):
        response = self.client().post("/login", data=dict(username="student1", password=PW,
                                                          next="/course/%d" % self.cid))
        self.assertEqual(response.headers["Location"], "/course/%d" % self.cid)


class CrossSiteRequests(Fixture):
    STUDENTS = 1

    def test_same_site_origin_is_allowed(self):
        response = self.t.post(self.att("/start"), headers={"Origin": "http://localhost"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(count("att_sessions"), 1)

    def test_foreign_origin_is_refused_for_json_too(self):
        response = self.t.post("/course/%d/polls/save" % self.cid, headers={"Origin": "http://evil.example"},
                               json={"questions": [{"text": "q", "options": [{"text": "a"}, {"text": "b"}]}]})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(count("polls"), 0)

    def test_null_origin_is_refused(self):
        # sandboxed iframes and some redirects send "Origin: null"
        self.assertEqual(self.t.post(self.att("/start"), headers={"Origin": "null"}).status_code, 403)

    def test_get_requests_are_not_checked(self):
        self.assertEqual(self.t.get("/courses", headers={"Origin": "http://evil.example"}).status_code, 200)


class LoginLockout(Fixture):
    STUDENTS = 2

    def fail(self, username, times):
        client = self.client()
        for _ in range(times):
            client.post("/login", data=dict(username=username, password="wrong"))

    def test_lockout_is_per_username(self):
        self.fail("student1", m.LOGIN_MAX_FAILURES)
        locked = self.client().post("/login", data=dict(username="student1", password=PW))
        self.assertEqual(locked.status_code, 429)
        other = self.client().post("/login", data=dict(username="student2", password=PW))
        self.assertEqual(other.status_code, 302)

    def test_a_few_mistakes_do_not_lock(self):
        self.fail("student1", m.LOGIN_MAX_FAILURES - 1)
        self.assertEqual(self.client().post("/login", data=dict(username="student1", password=PW)).status_code, 302)

    def test_failures_expire(self):
        self.fail("student1", m.LOGIN_MAX_FAILURES)
        with mock.patch.object(m.time, "time", return_value=m.time.time() + m.LOGIN_WINDOW_SECONDS + 1):
            response = self.client().post("/login", data=dict(username="student1", password=PW))
        self.assertEqual(response.status_code, 302)


class HomeworkSizeLimits(Fixture):
    STUDENTS = 1

    def test_oversized_submission_is_refused_with_a_message(self):
        bid = self.new_box()
        with mock.patch.object(submission_review, "MAX_SUBMISSION_BYTES", 100):
            self.submit(self.s1, bid, "x" * 101)
        html = self.s1.get("/box/%d" % bid).get_data(as_text=True)
        self.assertIn("הקובץ גדול מדי", html)
        self.assertEqual(count("submissions"), 0)

    def test_submission_at_the_limit_is_accepted(self):
        bid = self.new_box()
        with mock.patch.object(submission_review, "MAX_SUBMISSION_BYTES", 100):
            self.submit(self.s1, bid, "word " * 20)  # exactly 100 bytes
        self.assertEqual(count("submissions"), 1)

    def test_docx_zip_bomb_is_refused_before_unpacking(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", "<w:document>" + " " * 5000 + "</w:document>")
        with mock.patch.object(submission_files, "MAX_DOCX_PART_BYTES", 1000):
            with self.assertRaises(submission_files.SubmissionFileError) as caught:
                submission_files.extract_text(buffer.getvalue(), "work.docx")
        self.assertIn("גדול מדי", str(caught.exception))


class PrivateGitHubRepository(unittest.TestCase):
    def setUp(self):
        github_repo._cache.clear()

    def test_private_repository_is_not_read_even_with_a_token(self):
        requested = []

        def fake_get(url, api=True, max_bytes=None):
            requested.append(url)
            return json.dumps({"default_branch": "main", "private": True}).encode()
        with mock.patch.object(github_repo, "_get", fake_get), \
                mock.patch.dict(os.environ, {"GITHUB_TOKEN": "server-token"}):
            with self.assertRaises(github_repo.GitHubRepoError) as caught:
                github_repo.repo_digest("school", "secret-solutions")
        self.assertIn("פרטי", str(caught.exception))
        self.assertEqual(len(requested), 1)  # stopped before listing or downloading any file


if __name__ == "__main__":
    unittest.main()
