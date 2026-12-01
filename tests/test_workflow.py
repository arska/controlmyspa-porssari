"""What the workflow must not lose: it holds the keys to production."""

import pathlib
import re
import subprocess

import yaml

ROOT = pathlib.Path(__file__).parent.parent
TEXT = (ROOT / ".github/workflows/docker-image.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
JOBS = WORKFLOW["jobs"]


def test_every_action_is_pinned_to_a_commit():
    """Its owner can move a tag."""
    uses = re.findall(r"uses: (\S+)", TEXT)

    assert uses
    assert [u for u in uses if not re.search(r"@[0-9a-f]{40}$", u)] == []


def test_only_the_publisher_may_write_and_it_runs_no_tools():
    """The other jobs run other people's code, with a token that can only read."""
    assert WORKFLOW["permissions"] == {"contents": "read"}
    allowed = {n: job["permissions"] for n, job in JOBS.items() if "permissions" in job}
    assert allowed == {"publish": {"packages": "write"}}
    publish = JOBS["publish"]
    assert publish["if"] == "github.event_name == 'push'"
    actions = {s["uses"].split("@")[0] for s in publish["steps"] if "uses" in s}
    assert actions == {"actions/download-artifact", "docker/login-action"}
    commands = " ".join(s.get("run", "") for s in publish["steps"])
    assert not re.search(r"\b(uv|uvx|nox|python|docker run|docker build)\b", commands)


def test_what_is_published_is_the_image_that_was_started():
    """A second build can differ: its base images are mutable tags."""
    assert set(JOBS["build"]["needs"]) == {"test", "alerts"}
    assert JOBS["publish"]["needs"] == ["build"]
    assert JOBS["deploy"]["needs"] == ["publish"]
    builds = re.findall(r"uses: docker/build-push-action", TEXT)
    assert len(builds) == 1
    ids = [s.get("id") for s in JOBS["build"]["steps"]]
    assert ids.index("image") < ids.index("smoke") < ids.index("save")


def test_runs_wait_for_each_other():
    """The older one would finish last."""
    assert WORKFLOW["concurrency"]["cancel-in-progress"] is False


def test_the_deploy_replaces_the_tag_by_the_digest(tmp_path):
    """Run the workflow's own command on the manifest."""
    (command,) = re.findall(r'sed -i ("s#.*#")', TEXT)
    manifest = tmp_path / "deployment.yaml"
    manifest.write_text((ROOT / "deploy/deployment.yaml").read_text())
    result = subprocess.run(  # noqa: S602
        f"sed {command} {manifest}",
        shell=True,
        check=True,
        capture_output=True,
        text=True,
        env={"DIGEST": "sha256:abc", "PATH": "/usr/bin:/bin"},
    )

    container = yaml.safe_load(result.stdout)["spec"]["template"]["spec"]["containers"][
        0
    ]
    assert container["image"] == "ghcr.io/arska/controlmyspa-porssari@sha256:abc"
