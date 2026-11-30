"""Nox sessions for linting, formatting, and testing."""

import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import nox

nox.options.default_venv_backend = "uv"
nox.options.reuse_venv = "yes"
nox.options.sessions = ["ruff", "pylint", "tests", "alerts", "docker"]

IMAGE = "controlmyspa-porssari:test"
SMOKE_CONTAINER = "controlmyspa-porssari-smoke"
SMOKE_PORT = 18080
SMOKE_TIMEOUT_SECONDS = 90
HTTP_OK = 200
# Pinned so a promtool release cannot change what the rule tests accept.
PROMETHEUS_IMAGE = "prom/prometheus:v3.14.0"


def _install_locked(session: nox.Session) -> None:
    """Install what uv.lock names, like the image does, plus the dev group.

    Anything newer runs on CI before anybody has seen it.
    """
    session.run_install(
        "uv",
        "sync",
        "--frozen",
        "--no-install-project",
        f"--python={session.virtualenv.location}",
        env={"UV_PROJECT_ENVIRONMENT": session.virtualenv.location},
        external=True,
    )


@nox.session
def ruff(session: nox.Session) -> None:
    """Run ruff linter and formatter checks."""
    _install_locked(session)
    session.run("ruff", "check", ".")
    session.run("ruff", "format", "--check", ".")


@nox.session
def pylint(session: nox.Session) -> None:
    """Run pylint on the application modules."""
    _install_locked(session)
    session.run(
        "pylint", "app", "metrics", "pricing", "scheduling", "storage", "thermal"
    )


@nox.session
def tests(session: nox.Session) -> None:
    """Run the test suite."""
    _install_locked(session)
    session.run(
        "pytest",
        "--cov=app",
        "--cov=metrics",
        "--cov=pricing",
        "--cov=scheduling",
        "--cov=storage",
        "--cov=thermal",
        "--cov-report=term",
        "--cov-report=xml:coverage.xml",
    )


@nox.session
def alerts(session: nox.Session) -> None:
    """Unit-test the alert rules with promtool.

    A rule that parses can still never fire, or fire after every restart.
    promtool replays synthetic series through the real rules and checks both.
    """
    _install_locked(session)
    workdir = Path(session.create_tmp()).resolve()
    session.run(
        "python",
        "-c",
        "import sys, yaml;"
        " rule = yaml.safe_load(open('deploy/prometheusrule.yaml'));"
        " yaml.safe_dump(rule['spec'], open(sys.argv[1], 'w'))",
        str(workdir / "rules.yaml"),
    )
    tests_file = Path("monitoring/prometheusrule_test.yaml")
    (workdir / tests_file.name).write_text(tests_file.read_text())
    session.run(
        "docker",
        "run",
        "--rm",
        "--volume",
        f"{workdir}:/work:ro",
        "--workdir",
        "/work",
        "--entrypoint",
        "promtool",
        PROMETHEUS_IMAGE,
        "test",
        "rules",
        tests_file.name,
        external=True,
    )


def _wait_for_http(url: str, timeout: float) -> None:
    """Poll until `url` answers 200, or give up and say what went wrong."""
    deadline = time.monotonic() + timeout
    last_error: object = "no attempt made"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310
                if response.status == HTTP_OK:
                    return
                last_error = f"HTTP {response.status}"
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
        time.sleep(1)
    msg = f"{url} never became ready: {last_error}"
    raise TimeoutError(msg)


@nox.session(venv_backend="none")
def docker(session: nox.Session) -> None:
    """Build the image and prove the app starts and serves inside it.

    A build that succeeds proves nothing: the image that took production down
    built fine and died on import. So the container is actually run, and the
    status page -- the same path the readiness probe hits -- must answer.
    """
    # CI has built the one it is about to push.
    image = os.environ.get("SMOKE_IMAGE", IMAGE)
    if image == IMAGE:
        session.run("docker", "build", "-t", IMAGE, ".", external=True)
    # Cheap first: a missing module fails here with a readable traceback.
    session.run(
        "docker", "run", "--rm", image, "python", "-c", "import app", external=True
    )

    session.run(
        "docker", "rm", "-f", SMOKE_CONTAINER, external=True, success_codes=[0, 1]
    )
    session.run(
        "docker",
        "run",
        "--detach",
        "--name",
        SMOKE_CONTAINER,
        "--publish",
        f"{SMOKE_PORT}:8080",
        # No spa credentials: control() fails in a background thread, which is
        # what happens in production when the Balboa API is down, and must not
        # stop the web server coming up.
        "--env",
        "TEMP_HIGH=37",
        "--env",
        "TEMP_LOW=10",
        "--env",
        "SQLITE_PATH=/nonexistent/temperatures.db",
        image,
        external=True,
    )
    try:
        _wait_for_http(f"http://127.0.0.1:{SMOKE_PORT}/", SMOKE_TIMEOUT_SECONDS)
        session.log("the image serves the status page")
    except TimeoutError:
        session.run(
            "docker", "logs", SMOKE_CONTAINER, external=True, success_codes=[0, 1]
        )
        raise
    finally:
        session.run(
            "docker", "rm", "-f", SMOKE_CONTAINER, external=True, success_codes=[0, 1]
        )
