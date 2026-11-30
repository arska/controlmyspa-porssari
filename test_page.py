"""The page keeps the admin password, so it must not run just any script."""

import re

import pytest

import app as app_module


@pytest.fixture(name="page")
def page_fixture():
    """Load the status page."""
    return app_module.APP.test_client().get("/")


def test_scripts_are_exact_versions_with_a_hash(page):
    """Their publishers, and the CDN, can change anything else."""
    tags = re.findall(r"<script[^>]* src=[^>]*>", page.text)

    assert len(tags) == 3
    for tag in tags:
        assert re.search(r"@\d+\.\d+\.\d+/", tag), tag
        assert re.search(r'integrity="sha384-[A-Za-z0-9+/]{64}"', tag), tag
        assert 'crossorigin="anonymous"' in tag, tag


def test_the_page_cannot_be_framed(page):
    """A page around it could place its buttons under other ones."""
    assert page.headers["X-Frame-Options"] == "DENY"


def test_only_scripts_the_page_names_run(page):
    """And they can send data nowhere else."""
    policy = page.headers["Content-Security-Policy"]
    nonce = re.search(r'<script nonce="([^"]+)">', page.text).group(1)

    assert f"script-src 'nonce-{nonce}';" in policy
    assert page.text.count("<script") == page.text.count(f'nonce="{nonce}"') == 4
    assert "connect-src 'self'" in policy
    assert "onclick=" not in page.text


def test_the_nonce_is_new_each_time(page):
    """One that can be known in advance allows any script."""
    again = app_module.APP.test_client().get("/")

    assert (
        page.headers["Content-Security-Policy"]
        != again.headers["Content-Security-Policy"]
    )
