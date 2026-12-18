import asyncio
import http.client
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from telegram.ext import ApplicationBuilder

# Force safe in-memory SQLite before importing app modules in case .env points to remote Postgres
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["ALLOW_SQLITE_FALLBACK"] = "1"

import config  # noqa: E402
from bot.web_server import HealthCheckHandler, build_tornado_app  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_render_external_url_and_deterministic_secret(self):
        env = {
            "BOT_TOKEN": "123456:ABCDEF_test_token",
            "RENDER_EXTERNAL_URL": "https://studyfind-bot.onrender.com/",
            "WEBHOOK_URL": "",
            "WEBHOOK_SECRET": "",
        }
        with patch.dict(os.environ, env, clear=False):
            reloaded = importlib.reload(config)
            self.assertEqual(reloaded.WEBHOOK_URL, "https://studyfind-bot.onrender.com")
            self.assertEqual(reloaded.WEBHOOK_PATH, "webhook")
            self.assertEqual(len(reloaded.WEBHOOK_SECRET), 32)
            self.assertRegex(reloaded.WEBHOOK_SECRET, r"^[A-Za-z0-9_-]+$")


class DatabaseConnectionTests(unittest.TestCase):
    def test_explicit_unreachable_postgres_raises_without_sqlite_fallback(self):
        env = os.environ.copy()
        env["DATABASE_URL"] = "postgresql://user:pass@127.0.0.1:1/nonexistent"
        env.pop("ALLOW_SQLITE_FALLBACK", None)

        script = (
            "import sys, time; "
            "time.sleep = lambda *_args, **_kw: None; "
            "import database.connection"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Could not connect to configured DATABASE_URL", proc.stderr)

    def test_unset_database_url_falls_back_to_sqlite_in_dev(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = os.environ.copy()
            env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            env["DATABASE_URL"] = "postgresql://user:pass@127.0.0.1:1/nonexistent"
            env["ALLOW_SQLITE_FALLBACK"] = "1"
            script = (
                "import sys, time; "
                "time.sleep = lambda *_args, **_kw: None; "
                "import database.connection as dc; "
                "assert dc.check_db_health() is True"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)


class PollingHealthHandlerTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), HealthCheckHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_root_get_and_head(self):
        for method in ("GET", "HEAD"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request(method, "/")
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            self.assertEqual(resp.status, 200)
            if method == "GET":
                self.assertEqual(body, b"StudyFind Bot is running live!")
            else:
                self.assertEqual(body, b"")

    def test_health_endpoint_ok_and_degraded(self):
        with patch("bot.web_server.check_db_health", return_value=True):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            payload = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(payload["db"], "ok")

        with patch("bot.web_server.check_db_health", return_value=False):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("HEAD", "/health")
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            self.assertEqual(resp.status, 503)
            self.assertEqual(body, b"")


class TornadoWebhookAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tornado.httpserver import HTTPServer as TornadoHTTPServer
        from tornado.netutil import bind_sockets

        self.ptb_app = (
            ApplicationBuilder()
            .token("123456:TESTTOKEN")
            .updater(None)
            .job_queue(None)
            .build()
        )
        tornado_app = build_tornado_app(self.ptb_app, webhook_path="webhook", secret_token="supersecret")
        self.http_server = TornadoHTTPServer(tornado_app)
        sockets = bind_sockets(0, "127.0.0.1")
        self.port = sockets[0].getsockname()[1]
        self.http_server.add_sockets(sockets)
        self.base_url = f"http://127.0.0.1:{self.port}"

    async def asyncTearDown(self):
        self.http_server.stop()
        await self.http_server.close_all_connections()

    async def test_root_and_health_get_head(self):
        async with httpx.AsyncClient(base_url=self.base_url, trust_env=False) as client:
            for method in ("GET", "HEAD"):
                resp = await client.request(method, "/")
                self.assertEqual(resp.status_code, 200)

            with patch("bot.web_server.check_db_health", return_value=True):
                resp = await client.get("/health")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["mode"], "webhook")

                head_resp = await client.head("/health")
                self.assertEqual(head_resp.status_code, 200)

            with patch("bot.web_server.check_db_health", return_value=False):
                resp = await client.get("/health")
                self.assertEqual(resp.status_code, 503)

    async def test_webhook_secret_and_update_enqueue(self):
        payload = json.dumps(
            {
                "update_id": 1001,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42, "is_bot": False, "first_name": "Student"},
                    "text": "/start",
                },
            }
        )

        async with httpx.AsyncClient(base_url=self.base_url, trust_env=False) as client:
            # Missing secret token -> 403
            no_tok = await client.post("/webhook", content=payload)
            self.assertEqual(no_tok.status_code, 403)

            # Wrong secret token -> 403
            bad_tok = await client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
                content=payload,
            )
            self.assertEqual(bad_tok.status_code, 403)

            # Invalid JSON with valid secret -> 400
            bad_json = await client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "supersecret"},
                content="{bad",
            )
            self.assertEqual(bad_json.status_code, 400)

            # Valid update -> 200 and queued
            ok = await client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "supersecret"},
                content=payload,
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(self.ptb_app.update_queue.qsize(), 1)


class GlobalErrorHandlerTests(unittest.TestCase):
    def test_error_alert_rate_limited(self):
        import bot.main as main_mod

        main_mod._LAST_ERROR_ALERT_TS = 0.0
        bot = MagicMock()
        bot.send_message = AsyncMock()
        ctx = SimpleNamespace(bot=bot, error=RuntimeError("boom"))

        with patch.object(main_mod, "CHIEF_TELEGRAM_ID", 99999):
            asyncio.run(main_mod.global_error_handler(None, ctx))
            asyncio.run(main_mod.global_error_handler(None, ctx))

        bot.send_message.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
