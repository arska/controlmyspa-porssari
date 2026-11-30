"""The bot token stays out of Sentry, checked at the transport.

Telegram wants the token in the URL of every API call, and the SDK records
those URLs in spans, breadcrumbs, exception messages and local variables.
"""

import http.server
import logging
import threading
from unittest.mock import patch

import pytest
import requests
import sentry_sdk
from sentry_sdk.transport import Transport

import app as app_module

TOKEN = "123456:secret-bot-token"  # noqa: S105


class RecordingTransport(Transport):
    """Keep what would be sent, as text per item type."""

    def __init__(self, options=None):
        """Start with nothing captured."""
        super().__init__(options)
        self.sent = []

    def capture_envelope(self, envelope):
        """Record each item of the envelope."""
        self.sent.append(("headers", str(envelope.headers)))
        self.sent += [(i.type, i.payload.get_bytes().decode()) for i in envelope.items]

    def text(self, kind):
        """Return everything sent as one type."""
        sentry_sdk.flush()
        return "".join(text for sent_kind, text in self.sent if sent_kind == kind)


class OkHandler(http.server.BaseHTTPRequestHandler):
    """Answer every POST with an empty 200."""

    def do_POST(self):
        """Answer."""
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        """Stay quiet."""


@pytest.fixture(name="transport")
def transport_fixture(monkeypatch):
    """Run the SDK with the options production uses, into a list."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    transport = RecordingTransport()
    sentry_sdk.init(
        "https://key@example.invalid/1",
        transport=transport,
        **{**app_module.sentry_options(), "traces_sample_rate": 1.0},
    )
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def send_through(url):
    """Send a Telegram message for real, to `url` instead of Telegram."""
    post = requests.post

    def redirected(target, **kwargs):
        return post(target.replace("https://api.telegram.org", url), **kwargs)

    with patch("app.requests.post", side_effect=redirected):
        app_module.send_telegram("hello")


def test_a_sent_message_does_not_leak_the_token(transport):
    """The span and the breadcrumb of a successful call carry its URL."""
    server = http.server.HTTPServer(("127.0.0.1", 0), OkHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with app_module.job_span("job"):
            send_through(f"http://127.0.0.1:{server.server_port}")
            logging.getLogger("app").error("boom")
    finally:
        server.shutdown()
        server.server_close()

    for kind in ("span", "event"):
        assert "/sendMessage" in transport.text(kind)  # the call was recorded
    assert TOKEN not in str(transport.sent)


def test_a_failed_message_does_not_leak_the_token(transport):
    """The exception message and the stack's local variables carry the URL."""
    send_through("http://127.0.0.1:9")

    assert "sendMessage" in transport.text("event")
    assert TOKEN not in str(transport.sent)


def test_a_failed_call_does_not_log_the_token(bot, caplog):  # noqa: ARG001
    """Pod logs have more readers than secrets do."""
    post = requests.post

    def refused(url, **kwargs):
        return post(
            url.replace("https://api.telegram.org", "http://127.0.0.1:9"), **kwargs
        )

    with patch("app.scheduler"), patch("app.requests.post", side_effect=refused):
        app_module.initialize()

    assert "sendMessage" in caplog.text
    assert "setWebhook" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("answer", [401, 500])
def test_a_refused_call_is_an_error(bot, caplog, answer):  # noqa: ARG001
    """A wrong token must not be logged as a registered webhook."""
    response = requests.Response()
    response.status_code = answer
    caplog.set_level(logging.INFO, logger="app")
    with patch("app.scheduler"), patch("app.requests.post", return_value=response):
        app_module.initialize()

    assert f"setWebhook answered {answer}" in caplog.text
    assert "registered" not in caplog.text


def test_a_request_to_the_old_webhook_does_not_leak_the_token(transport):
    """Telegram uses the old URL until the new one is registered."""
    app_module.APP.test_client().post(f"/telegram/{TOKEN}", json={})

    assert "/telegram/" in transport.text("span")
    assert TOKEN not in str(transport.sent)


def test_a_webhook_call_does_not_leak_its_secret(transport):
    """Sentry records request headers, and whoever knows the secret is Telegram."""
    secret = app_module.webhook_secret(TOKEN)
    post_status({"X-Telegram-Bot-Api-Secret-Token": secret})

    assert "x-telegram-bot-api-secret-token" in transport.text("span").lower()
    assert secret not in str(transport.sent)


def test_the_token_is_removed_from_keys_too(transport):
    """A recorded mapping can have it on either side."""
    logging.getLogger("app").error("boom", extra={TOKEN: "value"})

    assert '"[Filtered]":"value"' in transport.text("event")
    assert TOKEN not in transport.text("event")


@pytest.mark.parametrize("token", [None, ""])
def test_events_are_sent_unchanged_without_a_token(transport, monkeypatch, token):
    """Replacing an empty string would garble every event."""
    if token is None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    else:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    logging.getLogger("app").error("boom")

    assert '"message":"boom"' in transport.text("event")


def post_status(headers):
    """Send /status to the webhook."""
    with patch("app.send_telegram") as send:
        response = app_module.APP.test_client().post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/status"}},
            headers=headers,
        )
    return response.status_code, send.called


def registered_webhook():
    """Return what initialize() registers with Telegram."""
    with patch("app.scheduler"), patch("app.requests.post") as post:
        app_module.initialize()
    (call,) = [c for c in post.call_args_list if "setWebhook" in str(c)]
    return call.kwargs["json"]


@pytest.fixture(name="bot")
def bot_fixture(monkeypatch):
    """Configure the bot."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://example.com/")


@pytest.mark.usefixtures("bot")
def test_telegram_calls_with_the_secret_it_was_given():
    """The registered secret opens the webhook, and the URL has no token."""
    webhook = registered_webhook()

    assert webhook["url"] == "https://example.com/telegram"
    assert TOKEN not in str(webhook)
    headers = {"X-Telegram-Bot-Api-Secret-Token": webhook["secret_token"]}
    assert post_status(headers) == (200, True)


@pytest.mark.usefixtures("bot")
@pytest.mark.parametrize("secret", [None, "", "wrong", "ä", TOKEN])
def test_a_call_without_the_secret_is_rejected(secret):
    """Anyone can reach the URL and name an allowed chat."""
    headers = {} if secret is None else {"X-Telegram-Bot-Api-Secret-Token": secret}

    assert post_status(headers) == (404, False)


@pytest.mark.usefixtures("bot")
def test_no_token_means_no_webhook(monkeypatch):
    """The secret of an empty token is known to everyone."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    secret = app_module.webhook_secret("")

    headers = {"X-Telegram-Bot-Api-Secret-Token": secret}
    assert post_status(headers) == (404, False)
