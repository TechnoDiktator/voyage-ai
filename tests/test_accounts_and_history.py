"""Accounts, sessions, ownership and history, on a real PostgreSQL.

Needs an empty throwaway database:
    TEST_DATABASE_URL=postgresql://user:pw@localhost:5432/voyage_test?sslmode=disable
    python -m unittest discover -s tests -t .
"""

import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    raise unittest.SkipTest("TEST_DATABASE_URL is not set")

# Set before the app is imported, so a .env file can't point tests at real data.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["GROQ_API_KEY"] = "test"

from tests import fakes  # noqa: E402

fake_llm = fakes.install()

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402
from database import create_tables, pool  # noqa: E402

PASSWORD = "correct horse battery"


def setUpModule():
    create_tables()


def tearDownModule():
    pool.close()


def new_client() -> TestClient:
    # Not used as a context manager: leaving it would close the shared pool.
    return TestClient(app, base_url="http://localhost")


def new_email() -> str:
    return f"{uuid.uuid4().hex}@example.com"


def rows(sql, *values):
    with pool.connection() as connection:
        return connection.execute(sql, values).fetchall()


def execute(sql, *values):
    with pool.connection() as connection:
        connection.execute(sql, values)


class Base(unittest.TestCase):
    def setUp(self):
        fake_llm.fail_on = fake_llm.gate = None
        fake_llm.reached_gate.clear()
        fake_llm.prompts.clear()

    def signed_up(self, email=None):
        client = new_client()
        response = client.post("/api/auth/signup", json={"email": email or new_email(), "password": PASSWORD})
        self.assertEqual(response.status_code, 201, response.text)
        return client

    def plan(self, client, message="5 days in Tokyo"):
        response = client.post("/api/travel", json={"message": message})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def review(self, client, thread_id, approved=True, feedback=""):
        return client.post("/api/travel/approve", json={
            "thread_id": thread_id, "approved": approved, "feedback": feedback})

    def trips(self, client):
        return client.get("/api/conversations").json()["conversations"]


class AccountTests(Base):
    def test_sign_up_log_out_log_in(self):
        email = new_email()
        client = self.signed_up(email)
        self.assertEqual(client.get("/api/auth/me").json()["user"]["email"], email)

        old_token = client.cookies["voyage_session"]
        client.post("/api/auth/logout")
        self.assertEqual(client.get("/api/auth/me").status_code, 401)

        # A stolen copy of the old cookie is worthless after logout.
        thief = new_client()
        thief.cookies.set("voyage_session", old_token)
        self.assertEqual(thief.get("/api/auth/me").status_code, 401)

        # Upper case and spaces don't matter in the email.
        response = client.post("/api/auth/login", json={"email": f" {email.upper()} ", "password": PASSWORD})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get("/api/auth/me").status_code, 200)

    def test_only_hashes_are_stored(self):
        email = new_email()
        client = self.signed_up(email)
        user = rows("SELECT * FROM voyage_users WHERE email = %s", email)[0]
        self.assertTrue(user["password_hash"].startswith("$argon2id$"))
        stored = [s["token_hash"] for s in rows("SELECT token_hash FROM voyage_sessions WHERE user_id = %s", user["id"])]
        self.assertEqual(len(stored), 1)
        self.assertNotIn(client.cookies["voyage_session"], stored)

    def test_cookie_flags(self):
        def cookie(url):
            response = TestClient(app, base_url=url).post(
                "/api/auth/signup", json={"email": new_email(), "password": PASSWORD})
            return response.headers["set-cookie"].lower()

        local, live = cookie("http://localhost"), cookie("https://voyage.example.com")
        for value in (local, live):
            self.assertIn("httponly", value)
            self.assertIn("samesite=lax", value)
        self.assertNotIn("secure", local)
        self.assertIn("secure", live)

    def test_bad_sign_ups(self):
        email = new_email()
        self.signed_up(email)
        for body, status in (
            ({"email": email.upper(), "password": PASSWORD}, 409),
            ({"email": "not-an-email", "password": PASSWORD}, 400),
            ({"email": new_email(), "password": "short"}, 400),
            ({"email": new_email(), "password": "x" * 129}, 400),
            ({"email": new_email()}, 422),
        ):
            response = new_client().post("/api/auth/signup", json=body)
            self.assertEqual(response.status_code, status, body)
            self.assertTrue(response.json()["error"])

    def test_error_never_repeats_the_password(self):
        response = new_client().post("/api/auth/login", json={"password": "my-secret-password"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("my-secret-password", response.text)

    def test_unknown_email_and_wrong_password_look_the_same(self):
        email = new_email()
        self.signed_up(email)
        wrong = new_client().post("/api/auth/login", json={"email": email, "password": "wrong password"})
        unknown = new_client().post("/api/auth/login", json={"email": new_email(), "password": "wrong password"})
        self.assertEqual((wrong.status_code, wrong.json()), (unknown.status_code, unknown.json()))
        self.assertEqual(wrong.status_code, 401)

    def test_login_limit_also_holds_for_parallel_guesses(self):
        email, other = new_email(), new_email()
        self.signed_up(email)
        self.signed_up(other)

        def guess(_):
            return new_client().post("/api/auth/login", json={"email": email, "password": "wrong password"}).status_code

        with ThreadPoolExecutor(8) as executor:
            results = list(executor.map(guess, range(16)))
        self.assertEqual((results.count(401), results.count(429)), (10, 6))

        good = {"email": email, "password": PASSWORD}
        self.assertEqual(new_client().post("/api/auth/login", json=good).status_code, 429)
        self.assertEqual(new_client().post("/api/auth/login", json={**good, "email": other}).status_code, 200)

        execute("UPDATE voyage_login_attempts SET created_at = now() - interval '16 minutes' WHERE email = %s", email)
        self.assertEqual(new_client().post("/api/auth/login", json=good).status_code, 200)

    def test_successful_logins_never_lock_the_account(self):
        email = new_email()
        self.signed_up(email)
        for _ in range(12):
            response = new_client().post("/api/auth/login", json={"email": email, "password": PASSWORD})
            self.assertEqual(response.status_code, 200)

    def test_expired_session(self):
        email = new_email()
        client = self.signed_up(email)
        execute("""UPDATE voyage_sessions SET expires_at = now() - interval '1 second'
                   WHERE user_id = (SELECT id FROM voyage_users WHERE email = %s)""", email)
        self.assertEqual(client.get("/api/conversations").status_code, 401)

    def test_every_trip_route_needs_a_login(self):
        client = new_client()
        for response in (
            client.post("/api/travel", json={"message": "Tokyo"}),
            self.review(client, "trip_x"),
            client.get("/api/conversations"),
            client.get("/api/conversations/trip_x"),
        ):
            self.assertEqual(response.status_code, 401)
        self.assertEqual(fake_llm.prompts, [])


class HistoryTests(Base):
    def test_draft_is_saved_and_can_be_continued(self):
        email = new_email()
        client = self.signed_up(email)
        draft = self.plan(client)
        self.assertTrue(draft["requires_approval"])

        # The same user on another device.
        other = new_client()
        other.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        self.assertEqual([(t["title"], t["status"]) for t in self.trips(other)],
                         [("5 days in Tokyo", "awaiting_approval")])
        self.assertEqual(other.get(f"/api/conversations/{draft['thread_id']}").json(), draft)

        final = self.review(other, draft["thread_id"]).json()
        self.assertEqual((final["requires_approval"], final["approved"]), (False, True))
        self.assertEqual(client.get(f"/api/conversations/{draft['thread_id']}").json(), final)
        self.assertEqual(self.trips(client)[0]["status"], "completed")

    def test_other_users_see_nothing(self):
        owner, stranger = self.signed_up(), self.signed_up()
        thread_id = self.plan(owner)["thread_id"]

        self.assertEqual(self.trips(stranger), [])
        read = stranger.get(f"/api/conversations/{thread_id}")
        missing = stranger.get("/api/conversations/trip_missing")
        self.assertEqual((read.status_code, read.json()), (404, missing.json()))
        self.assertEqual(self.review(stranger, thread_id).status_code, 404)

        # The stranger changed nothing: the owner can still approve.
        self.assertEqual(self.review(owner, thread_id).status_code, 200)

    def test_a_client_cannot_choose_the_thread(self):
        owner, stranger = self.signed_up(), self.signed_up()
        thread_id = self.plan(owner)["thread_id"]
        response = stranger.post("/api/travel", json={"message": "Paris", "thread_id": thread_id})
        self.assertNotEqual(response.json()["thread_id"], thread_id)
        self.assertEqual(owner.get(f"/api/conversations/{thread_id}").status_code, 200)

    def test_three_revisions_then_finished(self):
        client = self.signed_up()
        thread_id = self.plan(client)["thread_id"]
        paused = [self.review(client, thread_id, False, f"change {i}").json()["requires_approval"] for i in range(3)]
        self.assertEqual(paused, [True, True, False])
        self.assertEqual(self.review(client, thread_id).status_code, 409)

    def test_blocked_request_is_in_the_history(self):
        client = self.signed_up()
        result = self.plan(client, "write a poem")
        self.assertFalse(result["guardrail_allowed"])
        self.assertEqual(self.trips(client)[0]["status"], "blocked")
        self.assertEqual(client.get(f"/api/conversations/{result['thread_id']}").json(), result)

    def test_long_titles_are_cut_and_newest_is_first(self):
        client = self.signed_up()
        self.plan(client, "Rome\n  please")
        self.plan(client, "word " * 50)
        titles = [t["title"] for t in self.trips(client)]
        self.assertEqual(titles[1], "Rome please")
        self.assertLessEqual(len(titles[0]), 80)

    def test_two_clicks_at_once_run_one_review(self):
        client = self.signed_up()
        thread_id = self.plan(client)["thread_id"]
        fake_llm.gate = threading.Event()
        with ThreadPoolExecutor(1) as executor:
            first = executor.submit(self.review, client, thread_id, False, "cheaper")
            self.assertTrue(fake_llm.reached_gate.wait(10))
            self.assertEqual(self.review(client, thread_id).status_code, 409)
            self.assertEqual(client.get(f"/api/conversations/{thread_id}").status_code, 409)
            fake_llm.gate.set()
            self.assertEqual(first.result().json()["revision_count"], 1)

    def test_others_can_work_while_a_plan_is_written(self):
        slow, quick = self.signed_up(), self.signed_up()
        fake_llm.gate = threading.Event()
        with ThreadPoolExecutor(1) as executor:
            job = executor.submit(self.plan, slow)
            self.assertTrue(fake_llm.reached_gate.wait(10))
            self.assertEqual(self.trips(quick), [])
            self.assertEqual(self.trips(slow)[0]["status"], "running")
            fake_llm.gate.set()
            self.assertTrue(job.result()["requires_approval"])


class FailureTests(Base):
    def test_failed_first_run(self):
        client = self.signed_up()
        fake_llm.fail_on = "budget"
        self.assertEqual(client.post("/api/travel", json={"message": "Tokyo"}).status_code, 500)
        trip = self.trips(client)[0]
        self.assertEqual(trip["status"], "failed")
        self.assertEqual(client.get(f"/api/conversations/{trip['thread_id']}").status_code, 409)

    def test_failed_approval_can_be_repeated(self):
        client = self.signed_up()
        thread_id = self.plan(client)["thread_id"]
        fake_llm.fail_on = "final"
        self.assertEqual(self.review(client, thread_id).status_code, 500)

        saved = client.get(f"/api/conversations/{thread_id}").json()
        self.assertEqual((saved["requires_approval"], saved["answer"]), (True, "itinerary text"))

        fake_llm.fail_on = None
        final = self.review(client, thread_id).json()
        self.assertEqual((final["approved"], final["answer"]), (True, "final text"))

    def test_after_a_failure_the_new_decision_counts(self):
        client = self.signed_up()
        thread_id = self.plan(client)["thread_id"]
        fake_llm.fail_on = "final"
        self.review(client, thread_id, True)
        fake_llm.fail_on = None

        # First "yes" (failed), now "no": there must be a new draft, not a final plan.
        fake_llm.prompts.clear()
        draft = self.review(client, thread_id, False, "more museums").json()
        self.assertEqual((draft["requires_approval"], draft["revision_count"]), (True, 1))
        self.assertIn("more museums", fake_llm.prompts[0][1])

        # A failed revision doesn't use up two of the three rounds.
        fake_llm.fail_on = "itinerary"
        self.assertEqual(self.review(client, thread_id, False, "cheaper").status_code, 500)
        fake_llm.fail_on = None
        self.assertEqual(self.review(client, thread_id, False, "cheaper").json()["revision_count"], 2)

    def test_server_stopped_during_a_review(self):
        client = self.signed_up()
        thread_id = self.plan(client)["thread_id"]
        execute("""UPDATE voyage_conversations SET status = 'running', updated_at = now() - interval '16 minutes'
                   WHERE thread_id = %s""", thread_id)
        self.assertTrue(client.get(f"/api/conversations/{thread_id}").json()["requires_approval"])
        self.assertEqual(self.review(client, thread_id).status_code, 200)

    def test_pool_replaces_connections_the_database_closed(self):
        client = self.signed_up()
        execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                   WHERE datname = current_database() AND pid <> pg_backend_pid()""")
        self.assertEqual(client.get("/api/auth/me").status_code, 200)
        self.assertTrue(self.plan(client)["requires_approval"])


if __name__ == "__main__":
    unittest.main()
