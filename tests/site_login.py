"""Authenticate through the production HTTP API against an isolated test database."""

from apps.api.app.accounts import bootstrap


def sign_in(client, factory):
    password = "offline-test-only"
    with factory() as db:
        bootstrap(db, "甲", password)
    assert (
        client.post("/api/auth/login", json={"username": "甲", "password": password}).status_code
        == 200
    )
