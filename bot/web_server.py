import asyncio
import hmac
import json
import logging
import os
import re
import signal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update
from telegram.ext import Application

from database.connection import check_db_health

logger = logging.getLogger(__name__)


class HealthCheckHandler(BaseHTTPRequestHandler):
    """HTTP health check handler for polling deployments on Render/Koyeb."""

    def _send_health_response(self, include_body: bool) -> None:
        if self.path.split("?", 1)[0].rstrip("/") == "/health":
            db_ok = check_db_health()
            status = HTTPStatus.OK if db_ok else HTTPStatus.SERVICE_UNAVAILABLE
            content_type = "application/json"
            body = json.dumps(
                {"status": "ok" if db_ok else "degraded", "mode": "polling", "db": "ok" if db_ok else "unreachable"}
            ).encode("utf-8")
        else:
            status = HTTPStatus.OK
            content_type = "text/plain"
            body = b"StudyFind Bot is running live!"

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        self._send_health_response(include_body=True)

    def do_HEAD(self) -> None:
        self._send_health_response(include_body=False)

    def log_message(self, format, *args) -> None:
        pass


def start_health_server() -> None:
    """Start background HTTP health check server for polling mode."""
    try:
        port = int(os.getenv("PORT", "10000"))
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        logger.info(f"Health check HTTP server listening on port {port}")
        server.serve_forever()
    except Exception as e:
        logger.warning(f"Health check server error: {e}")


def build_tornado_app(application: Application, webhook_path: str, secret_token: str):
    """Build a Tornado web application serving root/health checks and Telegram webhooks."""
    import tornado.web

    class RootHandler(tornado.web.RequestHandler):
        """Root liveness endpoint supporting GET and HEAD for Render and uptime monitors."""

        async def _respond(self, include_body: bool) -> None:
            self.set_status(HTTPStatus.OK)
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            if include_body:
                self.write("StudyFind Bot is running live!")

        async def get(self) -> None:
            await self._respond(include_body=True)

        async def head(self) -> None:
            await self._respond(include_body=False)

    class HealthHandler(tornado.web.RequestHandler):
        """Database-aware readiness endpoint supporting GET and HEAD."""

        async def _respond(self, include_body: bool) -> None:
            db_ok = await asyncio.to_thread(check_db_health)
            self.set_status(HTTPStatus.OK if db_ok else HTTPStatus.SERVICE_UNAVAILABLE)
            self.set_header("Content-Type", "application/json; charset=utf-8")
            if include_body:
                self.write(
                    json.dumps(
                        {
                            "status": "ok" if db_ok else "degraded",
                            "mode": "webhook",
                            "db": "ok" if db_ok else "unreachable",
                        }
                    )
                )

        async def get(self) -> None:
            await self._respond(include_body=True)

        async def head(self) -> None:
            await self._respond(include_body=False)

    class WebhookHandler(tornado.web.RequestHandler):
        """Telegram webhook update receiver with secret-token verification."""

        SUPPORTED_METHODS = ("POST",)

        def initialize(self, bot_app: Application, token: str) -> None:
            self.bot_app = bot_app
            self.expected_token = token

        async def post(self) -> None:
            if self.expected_token:
                provided = self.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if not provided or not hmac.compare_digest(provided, self.expected_token):
                    raise tornado.web.HTTPError(HTTPStatus.FORBIDDEN, reason="Invalid secret token")

            try:
                data = json.loads(self.request.body.decode("utf-8"))
                update = Update.de_json(data, self.bot_app.bot)
            except Exception as exc:
                logger.warning(f"Failed to parse incoming webhook update: {exc}")
                raise tornado.web.HTTPError(HTTPStatus.BAD_REQUEST, reason="Invalid update payload") from exc

            if update:
                if hasattr(self.bot_app.bot, "insert_callback_data"):
                    self.bot_app.bot.insert_callback_data(update)
                await self.bot_app.update_queue.put(update)

            self.set_status(HTTPStatus.OK)
            self.set_header("Content-Type", "application/json; charset=utf-8")
            self.write('{"ok":true}')

    class QuietTornadoApp(tornado.web.Application):
        def log_request(self, handler: tornado.web.RequestHandler) -> None:
            pass

    clean_path = webhook_path.strip("/") or "webhook"
    return QuietTornadoApp(
        [
            (r"/", RootHandler),
            (r"/health/?", HealthHandler),
            (rf"/{re.escape(clean_path)}/?", WebhookHandler, {"bot_app": application, "token": secret_token}),
        ]
    )


async def _set_webhook_with_retry(
    application: Application,
    full_webhook_url: str,
    secret_token: str,
    attempts: int = 3,
) -> None:
    """Register the webhook with Telegram using short exponential backoff."""
    for attempt in range(1, attempts + 1):
        try:
            await application.bot.set_webhook(
                url=full_webhook_url,
                secret_token=secret_token or None,
                drop_pending_updates=False,
            )
            logger.info(f"Telegram webhook registered at {full_webhook_url}")
            return
        except Exception as exc:
            logger.warning(f"set_webhook attempt {attempt}/{attempts} failed: {exc}")
            if attempt == attempts:
                raise
            await asyncio.sleep(2 ** (attempt - 1))


async def _serve_webhook(
    application: Application,
    port: int,
    webhook_url: str,
    webhook_path: str,
    secret_token: str,
) -> None:
    """Run the PTB Application alongside the Tornado HTTP server until signaled to stop."""
    from tornado.httpserver import HTTPServer as TornadoHTTPServer

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    tornado_app = build_tornado_app(application, webhook_path=webhook_path, secret_token=secret_token)
    http_server = TornadoHTTPServer(tornado_app)

    await application.initialize()
    try:
        if application.post_init:
            await application.post_init(application)
        await application.start()

        http_server.listen(port, address="0.0.0.0")
        logger.info(f"Webhook HTTP server listening on 0.0.0.0:{port}")

        clean_path = webhook_path.strip("/") or "webhook"
        full_webhook_url = f"{webhook_url.rstrip('/')}/{clean_path}"
        await _set_webhook_with_retry(application, full_webhook_url, secret_token)

        await stop_event.wait()
    finally:
        http_server.stop()
        await http_server.close_all_connections()
        if application.running:
            await application.stop()
        if application.post_stop:
            await application.post_stop(application)
        await application.shutdown()
        if application.post_shutdown:
            await application.post_shutdown(application)


def run_webhook_application(
    application: Application,
    port: int,
    webhook_url: str,
    webhook_path: str,
    secret_token: str,
) -> None:
    """Start the bot in webhook mode with integrated GET/HEAD health endpoints."""
    try:
        asyncio.run(
            _serve_webhook(
                application=application,
                port=port,
                webhook_url=webhook_url,
                webhook_path=webhook_path,
                secret_token=secret_token,
            )
        )
    except KeyboardInterrupt:
        logger.info("Webhook server interrupted; shutdown complete.")
