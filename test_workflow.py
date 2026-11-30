"""What the workflow must not lose: it holds the keys to production."""

import pathlib
import re
import subprocess

import yaml

ROOT = pathlib.Path(__file__).parent
TEXT = (ROOT / ".github/workflows/docker-image.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
JOBS = WORKFLOW["jobs"]


def test_every_action_is_pinned_to_a_commit():
    """Its owner can move a tag."""
    uses = re.findall(r"uses: (\S+)", TEXT)

    assert uses
    assert [u for u in uses if not re.search(r"@[0-9a-f]{40}$", u)] == []


def test_only_the_build_may_write_and_only_packages():
    """The other jobs run other people's code."""
    assert WORKFLOW["permissions"] == {"contents": "read"}
    allowed = {
        name: job["permissions"] for name, job in JOBS.items() if "permissions" in job
    }
    assert allowed == {"build": {"contents": "read", "packages": "write"}}


def test_what_is_published_is_the_image_that_was_started():
    """A second build can differ: its base images are mutable tags."""
    assert set(JOBS["build"]["needs"]) == set(JOBS) - {"build", "deploy"}
    steps = JOBS["build"]["steps"]
    builds = [s for s in steps if "build-push-action" in s.get("uses", "")]
    assert [(b["with"]["load"], b["with"]["push"]) for b in builds] == [(True, False)]
    names = [s.get("id") for s in steps]
    assert names.index("image") < names.index("smoke") < names.index("push")
    assert TEXT.count("docker push") == 1
    (login,) = [i for i, s in enumerate(steps) if "login-action" in s.get("uses", "")]
    assert names.index("smoke") < login < names.index("push")
    assert steps[names.index("push")]["if"] == "github.event_name == 'push'"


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
