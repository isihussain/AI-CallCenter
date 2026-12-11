"""HTTP integration checks using temporary storage and synthetic customer data."""
import http.client
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import sys
import threading
import types
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("api_test_backend", Path(__file__).resolve().parents[1] / "backend.py")
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = backend.hash_password("Synthetic-test-password")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_patch = patch.object(backend, "DB_PATH", str(Path(self.directory.name) / "test.db"))
        self.secret_patch = patch.object(backend, "SECRET_PATH", str(Path(self.directory.name) / "test.secret"))
        self.db_patch.start()
        self.secret_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.addCleanup(self.secret_patch.stop)
        backend.SESSIONS.clear()
        backend.LOGIN_ATTEMPTS.clear()
        backend.LOGIN_LAST_PRUNE = 0
        backend.PROVIDER_LIMITS.clear()
        self.external_calls = patch.object(backend.urllib.request, "urlopen", side_effect=AssertionError("External provider calls are forbidden in API tests"))
        self.external_mock = self.external_calls.start()
        self.addCleanup(self.external_calls.stop)
        with closing(backend.db()) as conn, conn:
            for tid, name, role in ((1, "Demo Administrator", "admin"), (2, "Example Customer", "customer"), (3, "Example Workshop", "customer")):
                conn.execute("INSERT INTO tenants(id,name,username,password_hash,role,credits,created_at) VALUES(?,?,?,?,?,100,?)",
                             (tid, name, f"test-{tid}", self.password_hash, role, backend.now()))
                backend.SESSIONS[f"session-{tid}"] = {"tenant_id":tid, "role":role, "expires":backend.now()+3600}
            conn.execute("UPDATE tenants SET email='customer@example.com' WHERE id=2")
            for tid in (2, 3):
                conn.execute("INSERT INTO calls(tenant_id,call_id,caller,status,started_at,ended_at) VALUES(?,?,?,'ended',100,220)", (tid, f"call-{tid}", f"demo-caller-{tid}"))
                conn.execute("INSERT INTO appointments(tenant_id,customer_name,phone,service,appointment_at,created_at) VALUES(?,?,?,?,?,?)",
                             (tid, f"Demo Contact {tid}", "demo-phone", "Consultation", "2026-10-29T10:00:00+03:00", 100))
                conn.execute("INSERT INTO crm_contacts(id,tenant_id,name,phone,created_at,updated_at) VALUES(?,?,?,?,100,100)", (tid, tid, f"Demo Contact {tid}", "demo-phone"))
                conn.execute("INSERT INTO knowledge_documents(id,tenant_id,language,title,content,status,created_at,updated_at) VALUES(?,?,'en',?,?,'published',100,100)",
                             (tid, tid, f"Demo knowledge {tid}", f"Original customer content {tid}"))
                conn.execute("INSERT INTO tenant_ai_settings(tenant_id,greeting,updated_at) VALUES(?,?,100)", (tid, f"Original greeting {tid}"))
            for key in ("user_agreement", "kvkk_text"):
                conn.execute("INSERT OR REPLACE INTO system_settings(key,value,updated_at) VALUES(?,'Synthetic legal text',100)", (key,))
        self.server = backend.ThreadingHTTPServer(("127.0.0.1", 0), backend.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval":0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, data=None, tenant=2, extra_headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        headers = {}
        if tenant is not None:
            headers["Cookie"] = f"oim_session=session-{tenant}"
        headers.update(extra_headers or {})
        payload = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(data)
        try:
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            raw = response.read()
            result = json.loads(raw) if raw else {}
            return response.status, result, dict(response.getheaders())
        finally:
            conn.close()

    def get(self, path, tenant=2):
        status, data, _ = self.request("GET", path, tenant=tenant)
        self.assertEqual(status, 200, data)
        return data


class TenantIsolationTests(ApiTestCase):
    def test_concurrent_failed_logins_cannot_bypass_the_lockout(self):
        def fail_login(_):
            return self.request("POST", "/api/login", {"username":"test-2", "password":"wrong"}, tenant=None)[0]

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses=list(pool.map(fail_login,range(6)))

        self.assertEqual(statuses.count(401),5)
        self.assertEqual(statuses.count(429),1)
        self.assertEqual(backend.LOGIN_ATTEMPTS[("127.0.0.1","test-2")]["count"],5)

    def test_login_rejects_oversized_request_bodies(self):
        with patch.object(backend,"MAX_REQUEST_BODY_BYTES",1):
            status,_,_=self.request("POST","/api/login",{"username":"test-2","password":"wrong"},tenant=None)
        self.assertEqual(status,413)

    def test_full_login_throttle_cache_does_not_block_valid_users(self):
        current=backend.now()
        backend.LOGIN_ATTEMPTS.update({(f"198.51.100.{index}",f"user-{index}"):{"count":5,"first":current,"locked_until":current+900} for index in range(backend.LOGIN_MAX_ENTRIES)})
        failed_status,_,_=self.request("POST","/api/login",{"username":"new-user","password":"wrong"},tenant=None)
        self.assertEqual(failed_status,401)
        self.assertEqual(len(backend.LOGIN_ATTEMPTS),backend.LOGIN_MAX_ENTRIES)
        status,_,_=self.request("POST","/api/login",{"username":"test-2","password":"Synthetic-test-password"},tenant=None)
        self.assertEqual(status,200)
        self.assertEqual(len(backend.LOGIN_ATTEMPTS),backend.LOGIN_MAX_ENTRIES)

    def test_concurrent_failures_cannot_overfill_login_throttle_cache(self):
        current=backend.now()
        backend.LOGIN_ATTEMPTS.update({(f"198.51.100.{index}",f"user-{index}"):{"count":5,"first":current,"locked_until":current+900} for index in range(backend.LOGIN_MAX_ENTRIES-1)})
        barrier=threading.Barrier(2)

        def fail_login(username):
            return self.request("POST","/api/login",{"username":username,"password":"wrong"},tenant=None)[0]

        with patch.object(backend,"check_password",side_effect=lambda *_: (barrier.wait(timeout=2) and False)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses=list(pool.map(fail_login,("test-2","test-3")))

        self.assertEqual(statuses,[401,401])
        self.assertEqual(len(backend.LOGIN_ATTEMPTS),backend.LOGIN_MAX_ENTRIES)

    def test_recording_tenant_requires_an_explicit_prefix(self):
        self.assertEqual(backend.recording_tenant_id("t3-20261114-caller-123.wav"),3)
        self.assertEqual(backend.recording_tenant_id("T12-caller-123.WAV"),12)
        self.assertIsNone(backend.recording_tenant_id("call-123.wav"))
        self.assertIsNone(backend.recording_tenant_id("t0-call-123.wav"))
        self.assertIsNone(backend.recording_tenant_id("t2-.wav"))
        self.assertIsNone(backend.recording_tenant_id("t9223372036854775808-call.wav"))

    @unittest.skipUnless(hasattr(os,'O_DIRECTORY') and hasattr(os,'O_NOFOLLOW') and os.open in os.supports_dir_fd, 'Safe directory-relative opens require POSIX support')
    def test_recording_open_rejects_symlinks_and_non_regular_files(self):
        root=Path(self.directory.name)
        (root/"audio.wav").write_bytes(b"synthetic audio")
        (root/"folder.wav").mkdir()
        os.symlink(root/"audio.wav",root/"linked.wav")
        root_fd=os.open(root,os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close,root_fd)

        with backend.open_recording(root_fd,"audio.wav") as recording:
            self.assertEqual(recording.read(),b"synthetic audio")
        with self.assertRaises(OSError):
            backend.open_recording(root_fd,"linked.wav")
        with self.assertRaises(OSError):
            backend.open_recording(root_fd,"folder.wav")

    def test_login_throttle_separates_clients_behind_a_trusted_proxy(self):
        with patch.object(backend, "TRUST_PROXY_HEADERS", True):
            for _ in range(5):
                status, _, _ = self.request(
                    "POST", "/api/login", {"username":"test-2", "password":"wrong"}, tenant=None,
                    extra_headers={"X-Forwarded-For":"198.51.100.10"})
                self.assertEqual(status, 401)
            self.assertEqual(self.request(
                "POST", "/api/login", {"username":"test-2", "password":"wrong"}, tenant=None,
                extra_headers={"X-Forwarded-For":"198.51.100.10"})[0], 429)
            self.assertEqual(self.request(
                "POST", "/api/login", {"username":"test-2", "password":"Synthetic-test-password"}, tenant=None,
                extra_headers={"X-Forwarded-For":"198.51.100.11"})[0], 200)

    def test_login_throttle_ignores_forwarded_ip_when_proxy_is_not_trusted(self):
        with patch.object(backend, "TRUST_PROXY_HEADERS", False):
            for attempt in range(5):
                status, _, _ = self.request(
                    "POST", "/api/login", {"username":"test-2", "password":"wrong"}, tenant=None,
                    extra_headers={"X-Forwarded-For":f"198.51.100.{attempt + 10}"})
                self.assertEqual(status, 401)
            self.assertEqual(self.request(
                "POST", "/api/login", {"username":"test-2", "password":"Synthetic-test-password"}, tenant=None,
                extra_headers={"X-Forwarded-For":"203.0.113.99"})[0], 429)

    def test_protected_endpoints_require_a_session(self):
        for path in ("/api/me", "/api/calls", "/api/appointments", "/api/contacts", "/api/contact-requests", "/api/admin/contact-requests", "/api/knowledge", "/api/tenant/ai-settings", "/api/readiness", "/api/live-calls", "/api/usage-report", "/api/analytics/summary", "/api/callbacks", "/api/privacy", "/api/admin/tenants"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path, tenant=None)[0], 401)
        self.assertEqual(self.request("POST", "/api/tenant/ai-settings", {"greeting":"Test"}, tenant=None)[0], 401)
        self.assertEqual(self.request("POST", "/api/contact-requests", {"message":"Demo"}, tenant=None)[0], 401)

    def test_customers_cannot_override_their_read_scope(self):
        for tid in (2, 3):
            other = 3 if tid == 2 else 2
            for path in ("/api/calls", "/api/appointments", "/api/contacts", "/api/knowledge"):
                with self.subTest(tenant=tid, path=path):
                    data = self.get(f"{path}?tenant_id={other}", tenant=tid)
                    self.assertEqual(len(data["items"]), 1)
                    text = json.dumps(data["items"])
                    self.assertNotIn(f"Demo Contact {other}", text)
                    self.assertNotIn(f"Demo knowledge {other}", text)
                    self.assertNotIn(f"call-{other}", text)
            self.assertEqual(self.get(f"/api/tenant/ai-settings?tenant_id={other}", tid)["greeting"], f"Original greeting {tid}")

    def test_cross_customer_contact_reads_and_writes_are_rejected(self):
        self.assertEqual(self.request("GET", "/api/contacts/3?tenant_id=3")[0], 404)
        for action in ("update", "delete"):
            status, _, _ = self.request("POST", f"/api/contacts/3/{action}", {"tenant_id":3, "name":"Overwritten"})
            self.assertEqual(status, 404)
        self.assertEqual(self.get("/api/contacts", tenant=3)["items"][0]["name"], "Demo Contact 3")

    def test_contact_mutations_work_with_post_and_get_is_read_only(self):
        self.assertEqual(self.request("GET", "/api/contacts/2/delete")[0], 405)
        self.assertEqual(len(self.get("/api/contacts")["items"]), 1)
        self.assertEqual(self.request("POST", "/api/contacts/2/update", {"name":"Updated demo contact"})[0], 200)
        self.assertEqual(self.get("/api/contacts")["items"][0]["name"], "Updated demo contact")
        self.assertEqual(self.request("POST", "/api/contacts/2/delete", {})[0], 200)
        self.assertEqual(self.get("/api/contacts")["items"], [])

    def test_knowledge_updates_cannot_change_another_tenant(self):
        payload = {"tenant_id":3, "id":3, "language":"en", "title":"Changed", "content":"Changed", "status":"published"}
        self.assertEqual(self.request("POST", "/api/knowledge", payload)[0], 404)
        self.assertEqual(self.get("/api/knowledge", tenant=3)["items"][0]["content"], "Original customer content 3")
        payload["id"] = 2
        self.assertEqual(self.request("POST", "/api/knowledge", payload)[0], 200)
        self.assertEqual(self.get("/api/knowledge")["items"][0]["content"], "Changed")

    def test_ai_settings_writes_use_the_session_tenant(self):
        message = "Здравствуйте! Demo greeting stays in its original language."
        self.assertEqual(self.request("POST", "/api/tenant/ai-settings", {"tenant_id":3,"greeting":message,"voice":"coral"})[0], 200)
        self.assertEqual(self.get("/api/tenant/ai-settings")["greeting"], message)
        self.assertEqual(self.get("/api/tenant/ai-settings", 3)["greeting"], "Original greeting 3")

    def test_customer_created_records_stay_with_their_session(self):
        self.assertEqual(self.request("POST", "/api/contacts", {"tenant_id":3,"name":"New demo contact"})[0], 200)
        self.assertEqual(len(self.get("/api/contacts")["items"]), 2)
        self.assertEqual(len(self.get("/api/contacts", 3)["items"]), 1)

    def test_demo_contact_request_is_session_scoped_and_visible_in_admin_crm(self):
        payload = {
            "tenant_id":3,
            "name":"Spoofed demo name",
            "email":"spoofed@example.invalid",
            "contact_phone":"+1 202-555-0101",
            "message":"[DEMO] Please contact me about my account setup.",
        }
        status, created, _ = self.request("POST", "/api/contact-requests", payload, 2)
        self.assertEqual(status, 201, created)
        self.assertEqual(created["status"], "new")

        customer_history = self.get("/api/contact-requests", tenant=2)["items"]
        self.assertEqual(len(customer_history), 1)
        self.assertEqual(customer_history[0]["message"], payload["message"])
        self.assertNotIn("name", customer_history[0])
        self.assertEqual(self.get("/api/contact-requests", tenant=3)["items"], [])
        self.assertEqual(self.request("POST", "/api/contact-requests", {"message":"Admin must not file as a customer"}, tenant=1)[0], 403)

        admin_items = self.get("/api/admin/contact-requests", tenant=1)["items"]
        self.assertEqual(len(admin_items), 1)
        self.assertEqual(admin_items[0]["tenant_id"], 2)
        self.assertEqual(admin_items[0]["name"], "Example Customer")
        self.assertEqual(admin_items[0]["email"], "customer@example.com")
        self.assertEqual(admin_items[0]["contact_phone"], payload["contact_phone"])
        self.assertEqual(admin_items[0]["message"], payload["message"])
        self.assertEqual(self.request("GET", "/api/admin/contact-requests", tenant=2)[0], 403)

    def test_contact_request_validation_and_admin_status_updates(self):
        self.assertEqual(self.request("POST", "/api/contact-requests", {"message":"  "}, tenant=2)[0], 400)
        self.assertEqual(self.request("POST", "/api/contact-requests", {"message":"Need a callback", "contact_phone":"not a number"}, tenant=2)[0], 400)
        self.assertEqual(self.request("POST", "/api/contact-requests", {"message":"x" * 2001}, tenant=2)[0], 400)
        status, created, _ = self.request("POST", "/api/contact-requests", {"message":"[DEMO] Status flow"}, tenant=2)
        self.assertEqual(status, 201)
        self.assertEqual(self.request("POST", f"/api/admin/contact-requests/{created['id']}/status", {"status":"resolved"}, tenant=2)[0], 403)
        self.assertEqual(self.request("POST", f"/api/admin/contact-requests/{created['id']}/status", {"status":"unknown"}, tenant=1)[0], 400)
        self.assertEqual(self.request("POST", f"/api/admin/contact-requests/{created['id']}/status", {"status":[]}, tenant=1)[0], 400)
        self.assertEqual(self.request("POST", f"/api/admin/contact-requests/{created['id']}/status", {"status":"in_progress"}, tenant=1)[0], 200)
        self.assertEqual(self.get("/api/admin/contact-requests", tenant=1)["items"][0]["status"], "in_progress")
        self.assertEqual(self.request("POST", "/api/admin/contact-requests/999/status", {"status":"resolved"}, tenant=1)[0], 404)

    def test_administrator_routes_reject_customer_sessions(self):
        for path in ("/api/admin/tenants", "/api/admin/providers", "/api/admin/billing", "/api/admin/legal-settings", "/api/admin/tenants/3/sip"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 403)
        for path in ("/api/admin/tenants", "/api/admin/providers", "/api/admin/billing", "/api/admin/tenants/3/credits", "/api/admin/tenants/3/password", "/api/admin/tenants/3/sip"):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path, {})[0], 403)

    def test_administrator_can_select_and_update_a_customer(self):
        self.assertEqual(self.get("/api/calls?tenant_id=3", 1)["items"][0]["call_id"], "call-3")
        self.assertEqual(self.get("/api/contacts?tenant_id=3", 1)["items"][0]["name"], "Demo Contact 3")
        self.assertEqual(self.request("POST", "/api/contacts/3/update", {"tenant_id":3,"name":"Admin edit"}, 1)[0], 200)
        self.assertEqual(self.get("/api/contacts", 3)["items"][0]["name"], "Admin edit")
        payload = {"name":"New synthetic tenant","username":"new-demo","password":"Synthetic-unique-password","agreement_accepted":True}
        self.assertEqual(self.request("POST", "/api/admin/tenants", payload, 1)[0], 200)

    def test_real_login_issues_a_secure_http_only_cookie(self):
        status, data, headers = self.request("POST", "/api/login", {"username":"test-2","password":"Synthetic-test-password"}, None)
        self.assertEqual(status, 200)
        self.assertEqual(data["user"]["id"], 2)
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])

    def test_google_oauth_state_is_session_bound_and_one_time(self):
        with patch.dict("os.environ", {"GOOGLE_CLIENT_ID":"synthetic-client", "GOOGLE_CLIENT_SECRET":"synthetic-secret"}):
            status, data, _ = self.request("GET", "/api/google/start", tenant=2)
            self.assertEqual(status, 200)
            state = backend.urllib.parse.parse_qs(backend.urlparse(data["url"]).query)["state"][0]

            status, _, _ = self.request("GET", f"/api/google/callback?{backend.urllib.parse.urlencode({'state':state,'code':'synthetic-code'})}", tenant=3)
            self.assertEqual(status, 302)
            self.assertEqual(self.external_mock.call_count, 0)

            response = types.SimpleNamespace(read=lambda: json.dumps({"access_token":"synthetic-access","refresh_token":"synthetic-refresh","expires_in":3600}).encode())
            with patch.object(backend.urllib.request, "urlopen", return_value=response) as exchange:
                status, _, _ = self.request("GET", f"/api/google/callback?{backend.urllib.parse.urlencode({'state':state,'code':'synthetic-code'})}", tenant=2)
                self.assertEqual(status, 302)
                self.assertEqual(exchange.call_count, 1)

            status, _, _ = self.request("GET", f"/api/google/callback?{backend.urllib.parse.urlencode({'state':state,'code':'synthetic-code'})}", tenant=2)
            self.assertEqual(status, 302)
            self.assertEqual(self.external_mock.call_count, 0)


class CallHistoryTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.day = 1793232000  # 2026-10-29 00:00:00 UTC
        with closing(backend.db()) as conn, conn:
            conn.execute("DELETE FROM calls")
            for i in range(123):
                status = "failed" if i % 3 == 0 else "ended"
                caller = "demo-100" if i % 2 == 0 else "demo-200"
                started = self.day + (i // 30) * 86400
                conn.execute("INSERT INTO calls(tenant_id,call_id,caller,status,started_at,ended_at,billed_credits) VALUES(2,?,?,?,?,?,0.5)",
                             (f"history-{i}", caller, status, started, started+120))
                conn.execute("INSERT INTO call_usage(call_id,total_tokens,estimated_openai_usd,updated_at) VALUES(?,10,0.01,100)", (f"history-{i}",))
            conn.execute("INSERT INTO calls(tenant_id,call_id,caller,status,started_at) VALUES(3,'private-other-tenant','demo-100','ended',?)", (self.day,))

    def test_pages_reach_older_calls_and_have_stable_tie_ordering(self):
        first = self.get("/api/calls?page_size=50")
        self.assertEqual(first["pagination"]["total"], 123)
        self.assertEqual(first["summary"]["total_calls"], 123)
        self.assertEqual(first["summary"]["total_tokens"], 1230)
        self.assertAlmostEqual(first["summary"]["estimated_openai_usd"], 1.23)
        self.assertEqual(first["items"][0]["call_id"], "history-122")
        calls = []
        for page in (1,2,3):
            result = self.get(f"/api/calls?page_size=50&page={page}&snapshot_id={first['pagination']['snapshot_id']}")
            calls.extend(x["call_id"] for x in result["items"])
            self.assertNotIn("private-other-tenant", calls)
        self.assertEqual(len(calls), 123)
        self.assertEqual(len(set(calls)), 123)
        self.assertEqual(calls[-1], "history-0")

    def test_snapshot_keeps_new_calls_out_of_subsequent_pages(self):
        first = self.get("/api/calls?page_size=25")
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(2,'new-call','incoming',?)", (self.day+999999,))
        after = self.get(f"/api/calls?page=2&page_size=25&snapshot_id={first['pagination']['snapshot_id']}")
        self.assertEqual(after["pagination"]["total"], 123)
        self.assertFalse(set(x["call_id"] for x in first["items"]) & set(x["call_id"] for x in after["items"]))
        self.assertEqual(self.get("/api/calls")["summary"]["total_calls"], 124)

    def test_filters_apply_to_full_history_with_inclusive_utc_dates(self):
        result = self.get("/api/calls?date_from=2026-10-29&date_to=2026-10-29&status=ended&caller=100&page_size=5")
        self.assertEqual(result["pagination"]["total"], 10)
        self.assertEqual(len(result["items"]), 5)
        self.assertEqual(result["summary"]["completed_calls"], 10)
        self.assertEqual(result["summary"]["average_duration_seconds"], 120)
        self.assertEqual(result["summary"]["billed_credits"], 5)
        self.assertEqual(result["traffic"], [{"day":"2026-10-29","calls":10}])

    def test_caller_wildcards_are_literal(self):
        self.assertEqual(self.get("/api/calls?caller=%25")["items"], [])
        self.assertEqual(self.get("/api/calls?caller=_")["items"], [])

    def test_bad_queries_return_validation_errors(self):
        cases = ("page=0","page=-1","page=abc","page_size=0","page_size=101","page_size=1.5",
                 "page=1&page=2","status=unknown","date_from=2026-02-30","date_to=wrong",
                 "date_from=2026-10-30&date_to=2026-10-29","snapshot_id=-1","date_from=")
        for query in cases:
            if query == "date_from=":
                self.assertEqual(self.request("GET", "/api/calls?"+query)[0], 200)
                continue
            with self.subTest(query=query):
                status, data, _ = self.request("GET", "/api/calls?"+query)
                self.assertEqual(status, 400, data)
                self.assertEqual(data["code"], "invalid_call_query")

    def test_empty_and_out_of_range_pages_keep_complete_summary(self):
        empty = self.get("/api/calls?caller=does-not-exist")
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["pagination"]["total_pages"], 0)
        self.assertEqual(empty["summary"]["total_calls"], 0)
        distant = self.get("/api/calls?page=999")
        self.assertEqual(distant["items"], [])
        self.assertEqual(distant["summary"]["total_calls"], 123)

    def test_admin_selection_is_validated_and_customer_spoofing_is_ignored(self):
        self.assertEqual(self.request("GET", "/api/calls?tenant_id=wrong", tenant=1)[0], 400)
        self.assertEqual(self.get("/api/calls?tenant_id=3")["summary"]["total_calls"], 123)
        self.assertEqual(self.get("/api/calls?tenant_id=3", 1)["summary"]["total_calls"], 1)
        self.assertEqual(self.get("/api/calls", 1)["items"], [])


class OperationsFeatureTests(ApiTestCase):
    def test_non_finite_credit_and_billing_values_are_rejected(self):
        invalid=float('inf')
        payload={"name":"Invalid Credit Demo","username":"invalid-credit-demo","password":"Synthetic-unique-password","agreement_accepted":True,"credits":invalid}
        self.assertEqual(self.request("POST","/api/admin/tenants",payload,tenant=1)[0],400)
        self.assertEqual(self.request("POST","/api/admin/tenants/2/credits",{"amount":invalid},tenant=1)[0],400)
        self.assertEqual(self.request("POST","/api/usage",{"tenant_id":2,"amount":invalid},tenant=1)[0],400)
        self.assertEqual(self.request("POST","/api/admin/billing",{"credits_per_minute":invalid},tenant=1)[0],400)
        with closing(backend.db()) as conn:
            self.assertEqual(conn.execute("SELECT credits FROM tenants WHERE id=2").fetchone()[0],100)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tenants WHERE username='invalid-credit-demo'").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT credits_per_minute FROM billing_settings WHERE id=1").fetchone()[0],0.1)

    def test_concurrent_usage_debits_cannot_overdraw_a_customer(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("UPDATE tenants SET credits=100 WHERE id=2")
        barrier=threading.Barrier(3)
        statuses=[]

        def debit():
            barrier.wait()
            statuses.append(self.request("POST","/api/usage",{"tenant_id":2,"amount":60},tenant=1)[0])

        workers=[threading.Thread(target=debit) for _ in range(2)]
        for worker in workers: worker.start()
        barrier.wait()
        for worker in workers: worker.join(timeout=6)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertCountEqual(statuses,[200,400])
        with closing(backend.db()) as conn:
            self.assertEqual(conn.execute("SELECT credits FROM tenants WHERE id=2").fetchone()[0],40)
            self.assertEqual(conn.execute("SELECT SUM(amount) FROM ledger WHERE tenant_id=2").fetchone()[0],-60)

    def test_readiness_is_tenant_scoped_and_never_returns_credentials(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(2,'sip-user','100','sip.example.test',?,100)", (backend.protect("synthetic-sip-secret"),))
            conn.execute("INSERT INTO provider_settings(provider,api_key,model,enabled,updated_at) VALUES('openai',?,'gpt-realtime',1,100)", (backend.protect("synthetic-provider-secret"),))
        with patch.dict(backend.os.environ, {"OPENAI_API_KEY":""}):
            customer = self.get("/api/readiness?tenant_id=3", 2)
            admin = self.get("/api/readiness?tenant_id=2", 1)
        self.assertEqual(customer["tenant_id"], 2)
        self.assertEqual([item["key"] for item in admin["checks"]], ["sip", "provider", "greeting", "knowledge"])
        self.assertTrue(admin["checks"][0]["ready"])
        self.assertTrue(admin["checks"][1]["ready"])
        self.assertEqual(admin["pbx_route"], "unverified")
        serialized = json.dumps(admin)
        self.assertNotIn("synthetic-sip-secret", serialized)
        self.assertNotIn("synthetic-provider-secret", serialized)
        self.assertEqual(customer['diagnostics']['sip']['registration'], 'unverified')
        self.assertEqual(customer['diagnostics']['realtime']['connection'], 'unverified')
        self.assertIsNone(customer['diagnostics']['webhook']['last_received_at'])
        with patch.dict(backend.os.environ, {'OPENAI_WEBHOOK_SECRET':'synthetic-webhook-secret'}):
            data=self.get('/api/readiness', 2)
        self.assertTrue(data['diagnostics']['webhook']['configured'])
        self.assertNotIn('synthetic-webhook-secret', json.dumps(data))

    def test_operational_alerts_use_tenant_scoped_failure_and_callback_counts(self):
        with closing(backend.db()) as conn, conn:
            for i in range(3):
                conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(2,?,'failed',?)",(f'alert-call-{i}',backend.now()))
            conn.execute("INSERT INTO callback_requests(tenant_id,call_id,phone,created_at,remind_at) VALUES(2,'call-2','demo-phone',100,?)",(backend.now()-1,))
        alerts=self.get('/api/live-calls?tenant_id=3',2)['alerts']
        self.assertEqual({x['code']:x['count'] for x in alerts},{'recent_call_failures':3,'callbacks_due':1})
        self.assertEqual(self.get('/api/live-calls',3)['alerts'],[])

    def test_knowledge_search_history_is_tenant_scoped(self):
        backend.log_knowledge_search(2, 'call-2', 'hours', ['Public demo hours'])
        backend.log_knowledge_search(3, 'call-3', 'price', ['Other customer data'])
        customer=self.get('/api/knowledge-search-events?tenant_id=3',2)
        self.assertEqual(len(customer['items']),1)
        self.assertEqual(customer['items'][0]['results'],['Public demo hours'])
        self.assertNotIn('Other customer data',json.dumps(customer))
        admin=self.get('/api/knowledge-search-events?tenant_id=3',1)
        self.assertEqual(admin['items'][0]['query'],'price')

    def test_callback_details_are_tenant_scoped_and_validated(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO callback_requests(tenant_id,call_id,phone,reason,created_at) VALUES(2,'call-2','demo-phone','help',100)")
            request_id=conn.execute('SELECT id FROM callback_requests WHERE call_id=?',('call-2',)).fetchone()['id']
        path=f'/api/callbacks/{request_id}/details'
        body={'assignee':'Demo agent','notes':'Follow up','remind_at':1800000000}
        self.assertEqual(self.request('POST',path,body,tenant=3)[0],404)
        self.assertEqual(self.request('POST',path,dict(body,remind_at=-1),tenant=2)[0],400)
        self.assertEqual(self.request('POST',path,body,tenant=2)[0],200)
        item=self.get('/api/callbacks',2)['items'][0]
        self.assertEqual((item['assignee'],item['notes'],item['remind_at']),('Demo agent','Follow up',1800000000))

    def test_usage_report_has_inclusive_utc_dates_and_separates_estimates(self):
        start = int(backend.datetime(2026, 10, 29, tzinfo=backend.timezone.utc).timestamp())
        with closing(backend.db()) as conn, conn:
            for tenant_id, call_id, started in ((2,"usage-2-a",start),(2,"usage-2-b",start+86400),(3,"usage-3-a",start)):
                conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at,ended_at,billed_credits) VALUES(?,?,'ended',?,?,0.5)",(tenant_id,call_id,started,started+60))
            conn.execute("INSERT INTO call_usage(call_id,total_tokens,estimated_openai_usd,updated_at) VALUES('usage-2-a',100,0.0125,?)",(start,))
        query="/api/usage-report?date_from=2026-10-29&date_to=2026-10-30"
        customer=self.get(query,2)
        self.assertEqual(sum(row["calls"] for row in customer["daily"]),2)
        self.assertEqual(customer["daily"][0]["estimated_openai_usd"],0.0125)
        self.assertIsNone(customer["daily"][1]["estimated_openai_usd"])
        self.assertEqual({row["tenant_id"] for row in customer["tenants"]},{2})
        admin=self.get(query,1)
        self.assertEqual({row["tenant_id"] for row in admin["tenants"]},{2,3})
        self.assertEqual(self.request("GET","/api/usage-report?date_from=2026-10-01&date_to=2027-01-02",tenant=2)[0],400)
        self.assertEqual(self.request("GET","/api/usage-report?date_from=2026-11-01&date_to=2026-10-01",tenant=2)[0],400)

    def test_call_tenant_resolution_requires_one_unambiguous_match(self):
        with closing(backend.db()) as conn, conn:
            conn.executemany("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(?,?,?,'sip.example.test','',?)",
                             ((2,"sip-2","+1 555 000 2000",backend.now()),(3,"sip-3","+1 555 000 3000",backend.now())))
        self.assertEqual(backend.tenant_from_payload({"to":"+1 555 000 3000"}),3)
        self.assertIsNone(backend.tenant_from_payload({"to":"+1 555 000 9999"}))
        with closing(backend.db()) as conn, conn:
            conn.execute("UPDATE tenant_sip SET did='+1 555 000 3000' WHERE tenant_id=2")
        self.assertIsNone(backend.tenant_from_payload({"to":"+1 555 000 3000"}))

    def test_unmatched_realtime_call_is_rejected_without_assigning_a_tenant(self):
        event={"type":"realtime.call.incoming","data":{"call_id":"unrouted-call","to":"+1 555 000 9999"}}
        raw=json.dumps(event).encode()
        secret_key=b"synthetic-webhook-key"
        webhook_id="synthetic-webhook-id"
        timestamp=str(backend.now())
        signature=backend.base64.b64encode(backend.hmac.new(secret_key,(webhook_id+'.'+timestamp+'.').encode()+raw,backend.hashlib.sha256).digest()).decode()
        headers={"webhook-id":webhook_id,"webhook-timestamp":timestamp,"webhook-signature":"v1,"+signature}
        secret="whsec_"+backend.base64.b64encode(secret_key).decode()
        with patch.dict("os.environ",{"OPENAI_WEBHOOK_SECRET":secret}):
            status,data,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=headers)
        self.assertEqual(status,200)
        self.assertEqual(data,{"ok":True,"accepted":False,"reason":"tenant_unresolved"})
        with closing(backend.db()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM calls WHERE call_id='unrouted-call'").fetchone())

    def test_realtime_webhook_deduplicates_calls_and_preserves_tenant_ownership(self):
        with closing(backend.db()) as conn, conn:
            conn.executemany("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(?,?,?,'sip.example.test','',?)",
                             ((2,"sip-2","+1 555 000 2000",backend.now()),(3,"sip-3","+1 555 000 3000",backend.now())))

        secret_key=b"synthetic-webhook-key"
        secret="whsec_"+backend.base64.b64encode(secret_key).decode()

        def signed_headers(event, webhook_id):
            raw=json.dumps(event).encode()
            timestamp=str(backend.now())
            signed=(webhook_id+'.'+timestamp+'.').encode()+raw
            signature=backend.base64.b64encode(backend.hmac.new(secret_key,signed,backend.hashlib.sha256).digest()).decode()
            return {"webhook-id":webhook_id,"webhook-timestamp":timestamp,"webhook-signature":"v1,"+signature}

        first_event={"type":"realtime.call.incoming","data":{"call_id":"realtime-call-id","to":"+1 555 000 2000"}}
        changed_tenant_event={"type":"realtime.call.incoming","data":{"call_id":"realtime-call-id","to":"+1 555 000 3000"}}
        with patch.dict("os.environ",{"OPENAI_WEBHOOK_SECRET":secret,"OIM_INPUT_TRANSCRIPTION_MODEL":"gpt-transcribe"}), \
             patch.object(backend,"configured_openai",return_value=("synthetic-openai-key","gpt-realtime")), \
             patch.object(backend,"knowledge_context",return_value=""), \
             patch.object(backend,"start_realtime_sideband") as sideband, \
             patch.object(backend.urllib.request,"urlopen",return_value=object()) as provider_accept:
            first_status,first_data,_=self.request("POST","/api/openai/webhook",first_event,tenant=None,extra_headers=signed_headers(first_event,"event-first"))
            same_event_status,same_event_data,_=self.request("POST","/api/openai/webhook",first_event,tenant=None,extra_headers=signed_headers(first_event,"event-first"))
            duplicate_status,duplicate_data,_=self.request("POST","/api/openai/webhook",first_event,tenant=None,extra_headers=signed_headers(first_event,"event-retry"))
            conflict_status,_,_=self.request("POST","/api/openai/webhook",changed_tenant_event,tenant=None,extra_headers=signed_headers(changed_tenant_event,"event-first"))
            mismatch_status,mismatch_data,_=self.request("POST","/api/openai/webhook",changed_tenant_event,tenant=None,extra_headers=signed_headers(changed_tenant_event,"event-mismatch"))

        self.assertEqual(first_status,200)
        self.assertEqual(first_data,{"ok":True,"accepted":True})
        self.assertEqual(same_event_status,200)
        self.assertEqual(same_event_data,{"ok":True,"accepted":True,"duplicate":True})
        self.assertEqual(duplicate_status,200)
        self.assertEqual(duplicate_data,{"ok":True,"accepted":True,"duplicate":True})
        self.assertEqual(conflict_status,409)
        self.assertEqual(mismatch_status,200)
        self.assertEqual(mismatch_data,{"ok":True,"accepted":False,"reason":"call_tenant_mismatch"})
        self.assertEqual(provider_accept.call_count,1)
        accepted=json.loads(provider_accept.call_args.args[0].data)
        self.assertEqual(accepted['audio']['input']['transcription']['model'],'gpt-transcribe')
        self.assertEqual(sideband.call_count,1)
        with closing(backend.db()) as conn:
            call=conn.execute("SELECT tenant_id,status FROM calls WHERE call_id='realtime-call-id'").fetchone()
        self.assertEqual((call["tenant_id"],call["status"]),(2,"active"))

    def test_simulated_incoming_call_greeting_and_conversation(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(2,'sip-2','+1 555 000 2000','sip.example.test','',?)",(backend.now(),))
        event={'type':'realtime.call.incoming','data':{'call_id':'synthetic-dialogue','to':'+1 555 000 2000'}}
        secret_key=b'synthetic-webhook-key'; secret='whsec_'+backend.base64.b64encode(secret_key).decode()
        webhook_id='synthetic-dialogue-event'; timestamp=str(backend.now())
        signed=(webhook_id+'.'+timestamp+'.').encode()+json.dumps(event).encode()
        signature=backend.base64.b64encode(backend.hmac.new(secret_key,signed,backend.hashlib.sha256).digest()).decode()
        headers={'webhook-id':webhook_id,'webhook-timestamp':timestamp,'webhook-signature':'v1,'+signature}
        sent=[]
        events=iter([
            {'type':'conversation.item.input_audio_transcription.completed','transcript':'Can I book?'},
            {'type':'response.output_audio_transcript.done','transcript':'How can I help?'},
            {'type':'realtime.call.ended'},
        ])
        class Socket:
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return None
            async def send(self,message): sent.append(json.loads(message))
            def __aiter__(self): return self
            async def __anext__(self):
                try: return json.dumps(next(events))
                except StopIteration: raise StopAsyncIteration
        fake=types.SimpleNamespace(connect=lambda *args,**kwargs:Socket(),ConnectionClosed=type('ConnectionClosed',(Exception,),{}))
        def start(call_id,tenant_id): asyncio.run(backend.realtime_sideband(call_id,tenant_id))
        with patch.dict(sys.modules,{'websockets':fake}), patch.dict('os.environ',{'OPENAI_WEBHOOK_SECRET':secret}), \
             patch.object(backend,'configured_openai',return_value=('synthetic-key','gpt-realtime')), \
             patch.object(backend,'start_realtime_sideband',side_effect=start), \
             patch.object(backend.urllib.request,'urlopen',return_value=object()), patch('builtins.print'):
            status,data,_=self.request('POST','/api/openai/webhook',event,tenant=None,extra_headers=headers)
        self.assertEqual((status,data['accepted']),(200,True))
        self.assertEqual(sent[0]['type'],'response.create')
        self.assertEqual(sent[0]['response']['output_modalities'],['audio'])
        self.assertIn('Original greeting 2',sent[0]['response']['instructions'])
        with closing(backend.db()) as conn:
            row=conn.execute('SELECT tenant_id,status,transcript FROM calls WHERE call_id=?',('synthetic-dialogue',)).fetchone()
        self.assertEqual((row['tenant_id'],row['status']),(2,'ended'))
        self.assertIn('Müşteri: Can I book?',row['transcript'])
        self.assertIn('AI: How can I help?',row['transcript'])

    def test_realtime_webhook_redelivery_retries_a_failed_accept(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(2,'sip-2','+1 555 000 2000','sip.example.test','',?)",(backend.now(),))

        event={"type":"realtime.call.incoming","data":{"call_id":"retryable-call-id","to":"+1 555 000 2000"}}
        raw=json.dumps(event).encode()
        secret_key=b"synthetic-webhook-key"
        secret="whsec_"+backend.base64.b64encode(secret_key).decode()
        webhook_id="retryable-webhook-event"

        def signed_headers():
            timestamp=str(backend.now())
            signed=(webhook_id+'.'+timestamp+'.').encode()+raw
            signature=backend.base64.b64encode(backend.hmac.new(secret_key,signed,backend.hashlib.sha256).digest()).decode()
            return {"webhook-id":webhook_id,"webhook-timestamp":timestamp,"webhook-signature":"v1,"+signature}

        provider_responses=[backend.urllib.error.URLError("synthetic transient failure"),object()]
        with patch.dict("os.environ",{"OPENAI_WEBHOOK_SECRET":secret}), \
             patch.object(backend,"configured_openai",return_value=("synthetic-openai-key","gpt-realtime")), \
             patch.object(backend,"knowledge_context",return_value=""), \
             patch.object(backend,"start_realtime_sideband") as sideband, \
             patch.object(backend.urllib.request,"urlopen",side_effect=provider_responses) as provider_accept:
            first_status,_,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=signed_headers())
            retry_status,retry_data,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=signed_headers())

        self.assertEqual(first_status,502)
        self.assertEqual(retry_status,200)
        self.assertEqual(retry_data,{"ok":True,"accepted":True})
        self.assertEqual(provider_accept.call_count,2)
        self.assertEqual(sideband.call_count,1)
        with closing(backend.db()) as conn:
            call=conn.execute("SELECT status,failure_code FROM calls WHERE call_id='retryable-call-id'").fetchone()
            receipt=conn.execute("SELECT status FROM webhook_receipts WHERE webhook_id=?",(webhook_id,)).fetchone()
        self.assertEqual((call["status"],call["failure_code"]),("active",""))
        self.assertEqual(receipt["status"],"accepted")

    def test_realtime_webhook_redelivery_retries_sideband_without_reaccepting(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(2,'sip-2','+1 555 000 2000','sip.example.test','',?)",(backend.now(),))

        event={"type":"realtime.call.incoming","data":{"call_id":"sideband-retry-call","to":"+1 555 000 2000"}}
        raw=json.dumps(event).encode()
        secret_key=b"synthetic-webhook-key"
        secret="whsec_"+backend.base64.b64encode(secret_key).decode()
        webhook_id="sideband-retry-event"

        def signed_headers():
            timestamp=str(backend.now())
            signed=(webhook_id+'.'+timestamp+'.').encode()+raw
            signature=backend.base64.b64encode(backend.hmac.new(secret_key,signed,backend.hashlib.sha256).digest()).decode()
            return {"webhook-id":webhook_id,"webhook-timestamp":timestamp,"webhook-signature":"v1,"+signature}

        with patch.dict("os.environ",{"OPENAI_WEBHOOK_SECRET":secret}), \
             patch.object(backend,"configured_openai",return_value=("synthetic-openai-key","gpt-realtime")), \
             patch.object(backend,"knowledge_context",return_value=""), \
             patch.object(backend,"start_realtime_sideband",side_effect=[RuntimeError("synthetic sideband error"),None]) as sideband, \
             patch.object(backend.urllib.request,"urlopen",return_value=object()) as provider_accept:
            first_status,_,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=signed_headers())
            retry_status,retry_data,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=signed_headers())

        self.assertEqual(first_status,502)
        self.assertEqual(retry_status,200)
        self.assertEqual(retry_data,{"ok":True,"accepted":True})
        self.assertEqual(provider_accept.call_count,1)
        self.assertEqual(sideband.call_count,2)
        with closing(backend.db()) as conn:
            call=conn.execute("SELECT status,failure_code FROM calls WHERE call_id='sideband-retry-call'").fetchone()
            receipt=conn.execute("SELECT status FROM webhook_receipts WHERE webhook_id=?",(webhook_id,)).fetchone()
        self.assertEqual((call["status"],call["failure_code"]),("active",""))
        self.assertEqual(receipt["status"],"accepted")

    def test_realtime_webhook_does_not_acknowledge_an_unfinished_call(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO tenant_sip(tenant_id,username,did,domain,password,updated_at) VALUES(2,'sip-2','+1 555 000 2000','sip.example.test','',?)",(backend.now(),))

        event={"type":"realtime.call.incoming","data":{"call_id":"unfinished-webhook-call","to":"+1 555 000 2000"}}
        raw=json.dumps(event).encode()
        secret_key=b"synthetic-webhook-key"
        secret="whsec_"+backend.base64.b64encode(secret_key).decode()
        webhook_id="unfinished-webhook-event"

        def signed_headers(event_id):
            timestamp=str(backend.now())
            signed=(event_id+'.'+timestamp+'.').encode()+raw
            signature=backend.base64.b64encode(backend.hmac.new(secret_key,signed,backend.hashlib.sha256).digest()).decode()
            return {"webhook-id":event_id,"webhook-timestamp":timestamp,"webhook-signature":"v1,"+signature}

        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(2,?,'incoming',?)",(event["data"]["call_id"],backend.now()))
            conn.execute("INSERT INTO webhook_receipts(webhook_id,body_sha256,call_id,status,claim_token,created_at,updated_at) VALUES(?,?,?,'processing','active-claim',?,?)",(webhook_id,backend.hashlib.sha256(raw).hexdigest(),event["data"]["call_id"],backend.now(),backend.now()))

        with patch.dict("os.environ",{"OPENAI_WEBHOOK_SECRET":secret}), \
             patch.object(backend,"configured_openai",return_value=("synthetic-openai-key","gpt-realtime")), \
             patch.object(backend.urllib.request,"urlopen",side_effect=AssertionError("Provider must not be called while another webhook owns the event")):
            status,data,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=signed_headers(webhook_id))
            other_status,other_data,_=self.request("POST","/api/openai/webhook",event,tenant=None,extra_headers=signed_headers("second-event-id-for-same-call"))

        self.assertEqual(status,503)
        self.assertEqual(data,{"ok":False,"accepted":False,"retry":True})
        self.assertEqual(other_status,503)
        self.assertEqual(other_data,{"ok":False,"accepted":False,"retry":True})
        with closing(backend.db()) as conn:
            receipt=conn.execute("SELECT status,claim_token FROM webhook_receipts WHERE webhook_id=?",(webhook_id,)).fetchone()
        self.assertEqual((receipt["status"],receipt["claim_token"]),("processing","active-claim"))

    def test_callback_requests_are_idempotent_and_tenant_isolated(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(2,'callback-2','active',?)",(backend.now(),))
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(3,'callback-3','active',?)",(backend.now(),))
        first=backend.save_callback_request(2,"callback-2",{"phone":"+1 (555) 123-4567","reason":"Billing question"})
        duplicate=backend.save_callback_request(2,"callback-2",{"phone":"+1 (555) 987-6543"})
        other=backend.save_callback_request(3,"callback-3",{"phone":"+1 555 222 3333"})
        self.assertFalse(first["duplicate"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(first["request_id"],duplicate["request_id"])
        self.assertEqual(len(self.get("/api/callbacks",2)["items"]),1)
        self.assertEqual(self.request("POST",f"/api/callbacks/{other['request_id']}/complete",{"tenant_id":3},2)[0],404)
        self.assertEqual(self.request("POST",f"/api/callbacks/{first['request_id']}/complete",{},2)[0],200)
        self.assertEqual(self.get("/api/callbacks",2)["items"][0]["status"],"completed")
        with self.assertRaises(ValueError): backend.save_callback_request(2,"callback-2",{"phone":"12"})

    def test_realtime_callback_tool_persists_before_confirmation_output(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(2,'realtime-callback','active',?)",(backend.now(),))
        sent=[]
        events=iter([
            {"type":"response.function_call_arguments.done","name":"request_human_callback","call_id":"function-call-1","arguments":json.dumps({"phone":"+1 555 111 2222","reason":"Need billing help"})},
            {"type":"realtime.call.ended"},
        ])
        class Socket:
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return None
            async def send(self,message): sent.append(json.loads(message))
            def __aiter__(self): return self
            async def __anext__(self):
                try: return json.dumps(next(events))
                except StopIteration: raise StopAsyncIteration
        socket=Socket()
        fake_websockets=types.SimpleNamespace(connect=lambda *args,**kwargs:socket,ConnectionClosed=type("ConnectionClosed",(Exception,),{}))
        with patch.dict(sys.modules,{"websockets":fake_websockets}), patch.object(backend,"configured_openai",return_value=("synthetic-key","gpt-realtime")), patch("builtins.print"):
            asyncio.run(backend.realtime_sideband("realtime-callback",2))
        outputs=[item for item in sent if (item.get("item") or {}).get("type")=="function_call_output"]
        self.assertEqual(len(outputs),1)
        saved=json.loads(outputs[0]["item"]["output"])
        self.assertTrue(saved["ok"])
        self.assertIn("saved",saved["message"])
        with closing(backend.db()) as conn:
            row=conn.execute("SELECT tenant_id,phone,reason FROM callback_requests WHERE call_id='realtime-callback'").fetchone()
        self.assertEqual(row["tenant_id"],2)
        self.assertEqual(row["phone"],"+1 555 111 2222")
        self.assertEqual(row["reason"],"Need billing help")

    def test_call_reviews_validate_access_and_quality_reasons(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("UPDATE calls SET transcript=? WHERE tenant_id=2 AND call_id='call-2'",("\nMüşteri: İade hakkında soru\nAI: Size yardımcı oldum",))
        payload={"call_id":"call-2","outcome":"resolved","summary":"Caller asked about a refund.","notes":"Followed up with the policy."}
        self.assertEqual(self.request("POST","/api/call-review",{**payload,"tenant_id":3})[0],200)
        result=self.get("/api/calls")
        reviewed=next(item for item in result["items"] if item["call_id"]=="call-2")
        self.assertEqual(reviewed["review_summary"],payload["summary"])
        self.assertEqual(reviewed["quality_score"],100)
        self.assertEqual(self.request("POST","/api/call-review",{**payload,"call_id":"call-3"})[0],404)
        self.assertEqual(self.request("POST","/api/call-review",{**payload,"outcome":"invented"})[0],400)
        self.assertEqual(self.request("POST","/api/call-review",{**payload,"summary":"x"*2001})[0],400)

    def test_transcript_cleanup_is_idempotent_and_preserves_call_billing(self):
        timestamp=2_000_000_000
        old=timestamp-31*86400
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO tenant_retention(tenant_id,transcript_retention_days,updated_at) VALUES(2,30,?)",(timestamp,))
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,transcript,started_at,ended_at,billed_credits,billed_at) VALUES(2,'expired-2','ended','private transcript',?,?,1.25,?)",(old,old+60,timestamp))
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,transcript,started_at,ended_at,billed_credits,billed_at) VALUES(3,'expired-3','ended','keep this transcript',?,?,0.5,?)",(old,old+60,timestamp))
            conn.execute("INSERT INTO call_reviews(call_id,tenant_id,outcome,summary,notes,updated_at) VALUES('expired-2',2,'resolved','private summary','private note',?)",(timestamp,))
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at,ended_at) VALUES(2,'review-only','ended',?,?)",(old,old+60))
            conn.execute("INSERT INTO call_reviews(call_id,tenant_id,outcome,summary,notes,updated_at) VALUES('review-only',2,'resolved','private summary','',?)",(timestamp,))
            conn.execute("INSERT INTO knowledge_search_events(tenant_id,call_id,query,results,created_at) VALUES(2,'expired-2','private query','[\"private result\"]',?)",(old,))
            conn.execute("INSERT INTO knowledge_search_events(tenant_id,call_id,query,results,created_at) VALUES(3,'expired-3','keep query','[]',?)",(old,))
            conn.execute("INSERT INTO ledger(tenant_id,amount,kind,reason,created_at) VALUES(2,-1.25,'debit','Synthetic usage',?)",(timestamp,))
        self.assertEqual(backend.purge_expired_transcripts(timestamp),[{"tenant_id":2,"purged_calls":2}])
        self.assertEqual(backend.purge_expired_transcripts(timestamp),[{"tenant_id":2,"purged_calls":0}])
        with closing(backend.db()) as conn:
            self.assertEqual(conn.execute("SELECT transcript,billed_credits,status FROM calls WHERE call_id='expired-2'").fetchone()[:],("",1.25,"ended"))
            self.assertEqual(conn.execute("SELECT summary,notes FROM call_reviews WHERE call_id='expired-2'").fetchone()[:],("",""))
            self.assertEqual(conn.execute("SELECT summary FROM call_reviews WHERE call_id='review-only'").fetchone()[0],"")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM knowledge_search_events WHERE tenant_id=2").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM knowledge_search_events WHERE tenant_id=3").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT transcript FROM calls WHERE call_id='expired-3'").fetchone()[0],"keep this transcript")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger WHERE tenant_id=2").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT last_purged_at FROM tenant_retention WHERE tenant_id=2").fetchone()[0],timestamp)

    def test_retention_setting_cannot_be_redirected_to_another_tenant(self):
        status, saved, _ = self.request("POST","/api/privacy",{"tenant_id":3,"transcript_retention_days":90},2)
        self.assertEqual(status,200)
        self.assertEqual(saved["tenant_id"],2)
        self.assertEqual(self.get("/api/privacy?tenant_id=3",2)["transcript_retention_days"],90)
        self.assertIsNone(self.get("/api/privacy",3)["transcript_retention_days"])
        self.assertEqual(self.request("POST","/api/privacy",{"transcript_retention_days":0},2)[0],400)
        self.assertEqual(self.request("POST","/api/privacy",{"transcript_retention_days":3651},2)[0],400)

    def test_failure_reason_is_safe_and_failed_state_survives_finalization(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO calls(tenant_id,call_id,status,started_at) VALUES(2,'failed-call','active',?)",(backend.now(),))
        backend.record_call_failure("failed-call","provider_error")
        backend.save_call_event("failed-call","active","\nAI: later event")
        with closing(backend.db()) as conn:
            call=conn.execute("SELECT status,failure_code,failure_message FROM calls WHERE call_id='failed-call'").fetchone()
        self.assertEqual(call["status"],"failed")
        self.assertEqual(call["failure_code"],"provider_error")
        self.assertNotIn("api.openai.com",call["failure_message"])

    def test_analytics_summary_kpis_and_tenant_isolation(self):
        with closing(backend.db()) as conn, conn:
            conn.execute("INSERT INTO calls(tenant_id,call_id,caller,status,started_at,ended_at,billed_credits) VALUES(2,'call-analytics-failed','caller-1','failed',300,330,0.0)")
            conn.execute("INSERT INTO call_usage(call_id,input_tokens,output_tokens,total_tokens,estimated_openai_usd,updated_at) VALUES('call-2',100,50,150,0.005,100)")
            conn.execute("INSERT INTO call_reviews(call_id,tenant_id,outcome,summary,updated_at) VALUES('call-2',2,'resolved','Resolved inquiry',100)")
            conn.execute("INSERT INTO appointments(tenant_id,call_id,customer_name,phone,service,appointment_at,created_at) VALUES(2,'call-2','Customer A','555-1234','Demo Service','2026-11-05T10:00:00Z',100)")
            conn.execute("INSERT INTO callback_requests(tenant_id,call_id,phone,reason,status,created_at) VALUES(2,'call-2','555-1234','Follow-up','pending',100)")

        # Customer session (tenant 2)
        customer = self.get("/api/analytics/summary", tenant=2)
        self.assertEqual(customer["tenant_id"], 2)
        kpis = customer["kpis"]
        self.assertEqual(kpis["total_calls"], 2)
        self.assertEqual(kpis["completed_calls"], 1)
        self.assertEqual(kpis["failed_calls"], 1)
        self.assertEqual(kpis["total_duration_seconds"], 120)
        self.assertEqual(kpis["average_duration_seconds"], 120.0)
        self.assertEqual(kpis["success_rate_percent"], 50.0)
        self.assertEqual(kpis["total_tokens"], 150)
        self.assertEqual(kpis["input_tokens"], 100)
        self.assertEqual(kpis["output_tokens"], 50)
        self.assertEqual(kpis["estimated_openai_usd"], 0.005)

        self.assertEqual(customer["by_status"]["ended"], 1)
        self.assertEqual(customer["by_status"]["failed"], 1)
        self.assertEqual(customer["by_outcome"]["resolved"], 1)
        self.assertEqual(customer["by_outcome"]["unreviewed"], 1)
        self.assertEqual(customer["conversion"]["appointments_count"], 1)
        self.assertEqual(customer["conversion"]["callbacks_count"], 1)

        # Customer cannot override scope
        spoofed = self.get("/api/analytics/summary?tenant_id=3", tenant=2)
        self.assertEqual(spoofed["tenant_id"], 2)
        self.assertEqual(spoofed["kpis"]["total_calls"], 2)

        # Admin session (tenant 1) scoping to tenant 2
        admin_scoped = self.get("/api/analytics/summary?tenant_id=2", tenant=1)
        self.assertEqual(admin_scoped["tenant_id"], 2)
        self.assertEqual(admin_scoped["kpis"]["total_calls"], 2)

        # Admin session global aggregate (tenant_id omitted/0)
        admin_global = self.get("/api/analytics/summary", tenant=1)
        self.assertIsNone(admin_global["tenant_id"])
        self.assertEqual(admin_global["kpis"]["total_calls"], 3) # call-2, call-analytics-failed, call-3

    def test_analytics_summary_date_filtering_and_validation(self):
        # Jan 1 1970 UTC covers timestamps 100 and 300
        match = self.get("/api/analytics/summary?date_from=1970-01-01&date_to=1970-01-01", tenant=2)
        self.assertEqual(match["kpis"]["total_calls"], 1) # call-2 at timestamp 100

        # Out-of-range date filter returns 0 calls
        no_match = self.get("/api/analytics/summary?date_from=2026-01-01&date_to=2026-01-02", tenant=2)
        self.assertEqual(no_match["kpis"]["total_calls"], 0)
        self.assertIsNone(no_match["kpis"]["average_duration_seconds"])
        self.assertIsNone(no_match["kpis"]["success_rate_percent"])
        self.assertIsNone(no_match["kpis"]["estimated_openai_usd"])
        self.assertEqual(no_match["kpis"]["metered_calls"],0)

        # Invalid date format returns 400
        status, err, _ = self.request("GET", "/api/analytics/summary?date_from=bad-date", tenant=2)
        self.assertEqual(status, 400)
        self.assertEqual(err.get("code"), "invalid_analytics_query")

        # Inverted date range returns 400
        status_inv, err_inv, _ = self.request("GET", "/api/analytics/summary?date_from=2026-10-30&date_to=2026-10-01", tenant=2)
        self.assertEqual(status_inv, 400)
        self.assertEqual(err_inv.get("code"), "invalid_analytics_query")


if __name__ == "__main__":
    unittest.main()

