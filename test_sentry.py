"""What reaches Sentry, checked at the transport: no network, no mocked SDK.

3.0 stopped turning log records into events and started collecting more by
default. Both are silent, so a renamed call that still runs proves nothing.
"""

import contextlib
import json
import logging
import os
from unittest.mock import patch

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport

import app as app_module

SECRET = "hunter2"  # noqa: S105
# Named, because stack frames quote the source line a literal stands on.
ADDRESS = "192.0.2.7"


class RecordingTransport(Transport):
    """Keep envelopes instead of sending them."""

    def __init__(self, options=None):
        """Start with nothing captured."""
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope):
        """Record the envelope."""
        self.envelopes.append(envelope)

    def items(self, kind):
        """Return the captured items of one type."""
        return [i for e in self.envelopes for i in e.items if i.type == kind]

    def events(self):
        """Return the captured error events."""
        return [i.get_event() for i in self.items("event")]


@pytest.fixture(name="transport")
def transport_fixture():
    """Run the SDK with the options production uses, into a list."""
    transport = RecordingTransport()
    sentry_sdk.init(
        "https://key@example.invalid/1",
        transport=transport,
        **{**app_module.sentry_options(), "traces_sample_rate": 1.0},
    )
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def test_an_error_record_becomes_an_event(transport):
    """pricing, storage and APScheduler report failures only by logging them."""
    logging.getLogger("pricing").error("boom")

    assert [e["logentry"]["message"] for e in transport.events()] == ["boom"]


def test_a_warning_record_stays_in_the_log(transport):
    """An outage that ends on its own is logged as a warning, not reported."""
    logging.getLogger("pricing").warning("try again later")
    sentry_sdk.flush()

    assert transport.events() == []
    assert transport.items("log") == []


def test_local_variables_named_like_secrets_are_filtered(transport):
    """Stack frames carry local variables, some of which are credentials."""
    try:
        password = SECRET
        token = SECRET
        raise ValueError(len(password + token))  # noqa: TRY301
    except ValueError:
        sentry_sdk.capture_exception()

    values = transport.events()[0]["exception"]["values"][0]
    frame_vars = values["stacktrace"]["frames"][-1]["vars"]
    for name in ("password", "token"):
        assert frame_vars[name] == "'[Filtered]'"


@pytest.mark.parametrize("name", ["CONTROLMYSPA_PASS", "ADMIN_PASSWORD"])
def test_configured_secrets_are_removed_wherever_they_are(transport, monkeypatch, name):
    """The SDK filters names of local variables, not what is inside them."""
    monkeypatch.setenv(name, SECRET)
    try:
        sent = {"email": "a", "value": os.environ[name]}
        raise ValueError(len(sent))  # noqa: TRY301
    except ValueError:
        sentry_sdk.capture_exception()

    assert "email" in str(transport.events())
    assert SECRET not in str(transport.events())


@pytest.mark.parametrize(
    "secret", ["hunter\\two", 'hunter"two', "hunter'two", "huntärtwo"]
)
@pytest.mark.parametrize(
    "spell", [str, json.dumps, lambda s: json.dumps(s).encode(), str.encode]
)
def test_a_secret_is_removed_however_it_is_spelled(
    transport, monkeypatch, secret, spell
):
    """Local variables are sent as their repr, and request bodies are JSON bytes."""
    monkeypatch.setenv("CONTROLMYSPA_PASS", secret)
    try:
        sent = {"email": "a", "value": spell(os.environ["CONTROLMYSPA_PASS"])}
        raise ValueError(len(sent))  # noqa: TRY301
    except ValueError:
        sentry_sdk.capture_exception()

    frames = transport.events()[0]["exception"]["values"][0]["stacktrace"]["frames"]
    value = frames[-1]["vars"]["sent"]["value"]
    assert "[Filtered]" in value
    assert "hunt" not in value


def test_a_bearer_token_inside_a_variable_is_removed(transport):
    """The requests library keeps the headers of a Balboa call in a local variable."""
    try:
        sent = {"headers": {"Authorization": "Bearer " + SECRET, "Accept": "x"}}
        raise ValueError(len(sent))  # noqa: TRY301
    except ValueError:
        sentry_sdk.capture_exception()

    assert "Accept" in str(transport.events())
    assert SECRET not in str(transport.events())


def test_request_bodies_cookies_and_addresses_are_not_collected(transport):
    """3.0 collects all three by default."""
    with patch("app.control", side_effect=ValueError), contextlib.suppress(ValueError):
        client = app_module.APP.test_client()
        client.set_cookie("a", SECRET)
        client.post(
            "/api/override",
            json={"action": "disable", "note": SECRET},
            headers={"X-Forwarded-For": ADDRESS, "Authorization": f"Bearer {SECRET}"},
            environ_base={"REMOTE_ADDR": ADDRESS},
        )

    (event,) = transport.events()
    assert event["request"]["method"] == "POST"  # the request was looked at
    assert SECRET not in str(event["request"])
    assert ADDRESS not in str(event["request"])
    assert ADDRESS not in str(event.get("user"))


def test_a_job_is_its_own_trace_root(transport):
    """A control cycle started by a request is not a part of that request."""
    with sentry_sdk.start_span(name="request") as request:
        with app_module.job_span("Update Spa") as job:
            assert job.trace_id != request.trace_id
        with sentry_sdk.start_span(name="after the job") as after:
            assert after.trace_id == request.trace_id
    sentry_sdk.flush()

    spans = [
        span
        for item in transport.items("span")
        for span in item.payload.json["items"]
        if span["name"] == "Update Spa"
    ]
    assert len(spans) == 1
    assert spans[0]["is_segment"]
    assert spans[0]["attributes"]["sentry.op"]["value"] == "task"


@pytest.mark.usefixtures("transport")
def test_each_run_of_a_job_is_a_trace_of_its_own():
    """The sampling decision belongs to the trace, so one would fit all runs."""
    traces = set()
    for _ in range(3):
        with app_module.job_span("Update Spa") as job:
            traces.add(job.trace_id)

    assert len(traces) == 3
