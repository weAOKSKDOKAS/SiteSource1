"""Phase 1 — the bridge package exists, imports cleanly, and is mounted on the app.

Structure only: every function is still a stub. What these assert is that the seam is wired —
the modules import without touching a database or a network, and the router's paths are on the
app's OpenAPI schema (``app.openapi()``, never ``app.routes``: FastAPI's lazy ``include_router``
puts an ``_IncludedRouter`` wrapper in ``app.routes`` and breaks that style of assertion — see
CLAUDE.md trap 1).
"""

import importlib

import pytest

BRIDGE_MODULES = [
    "bridge",
    "bridge.identity",
    "bridge.parts",
    "bridge.scope",
    "bridge.decisions",
    "bridge.router",
]

EXPECTED_PATHS = {
    "/bridge/{set_id}/bq-candidates",
    "/bridge/{set_id}/bq-part",
    "/bridge/{set_id}/scope",
    "/bridge/{set_id}/route/analyze",
    "/bridge/{set_id}/route/confirm",
}


@pytest.mark.parametrize("name", BRIDGE_MODULES)
def test_every_bridge_module_imports(name):
    assert importlib.import_module(name) is not None


def test_the_bridge_router_is_mounted_on_the_app():
    import api

    paths = set(api.app.openapi()["paths"])          # openapi(), not app.routes (trap 1)
    assert EXPECTED_PATHS <= paths


def test_the_scope_endpoint_carries_both_verbs():
    import api

    methods = {m.lower() for m in api.app.openapi()["paths"]["/bridge/{set_id}/scope"]}
    assert {"get", "post"} <= methods


def test_no_stub_survives_now_that_every_phase_has_landed():
    # This started life as the inverse — a list of stubs asserted to raise NotImplementedError —
    # and shrank by one entry per phase. Now that the last one is implemented, the useful assertion
    # is that none came back: a NotImplementedError left in a shipped path would be a 500 on an
    # endpoint that looks wired.
    import bridge.decisions
    import bridge.identity
    import bridge.parts
    import bridge.router
    import bridge.scope

    for mod in (bridge.identity, bridge.parts, bridge.scope, bridge.decisions, bridge.router):
        source = open(mod.__file__, encoding="utf-8").read()
        assert "NotImplementedError" not in source, f"{mod.__name__} still carries a stub"


def test_the_bridge_never_imports_the_gmail_path():
    # The bridge carries a tender into routing; it sends nothing. Importing the Gmail seam here
    # would be the first step toward a dispatch side-effect nobody asked for.
    import bridge.decisions
    import bridge.identity
    import bridge.parts
    import bridge.router
    import bridge.scope

    for mod in (bridge.identity, bridge.parts, bridge.scope, bridge.decisions, bridge.router):
        source = open(mod.__file__, encoding="utf-8").read()
        assert "gmail" not in source.lower()


def test_no_bridge_module_imports_the_mail_provider():
    """The whole package this time, not just the scaffold five. RULED: an automated pass wired
    `pipeline.gmail_client.create_draft_ids` into bridge/submission.py — outside the sweep above,
    so the boundary held only where it happened to be measured. The bridge PREPARES (it freezes
    the reviewed content into the durable outbox and records that it did); `pipeline.outbound`
    DRAFTS. Wire-contract key names and user-facing strings may say Gmail; the provider CLIENT
    may not be imported from anywhere in the bridge."""
    import pathlib

    import bridge

    for path in sorted(pathlib.Path(bridge.__file__).parent.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert "gmail_client" not in source, \
            f"bridge/{path.name} reaches the mail provider; drafting belongs to pipeline.outbound"
