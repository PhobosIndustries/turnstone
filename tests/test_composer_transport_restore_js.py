"""The composer transport arm restores the operator's text.

``postAndSettleSend`` is the only send arm that destroys the composer before
it knows the outcome: ``sendMessage`` clears the input ahead of the POST, so
the transport ``.catch`` is the sole path that can lose written text, and it
is exactly where an auth failure lands because ``authFetch`` rejects once a
session renewal is refused.  A session expiry therefore used to eat whatever
the operator had typed, while every server-rejected arm (queue full, busy,
cross-user) restored it.  These tests pin that asymmetry shut.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_QUEUE = _ROOT / "turnstone" / "shared_static" / "composer_queue.js"

# A stub ctx plus the queue the transport arm mutates.  Restoration and error
# text are recorded rather than performed, so the assertions read as intent.
_HARNESS = r"""
const assert = (await import("node:assert/strict")).default;

const removed = [];
const queue = {remove: (el) => removed.push(el)};

function makeCtx() {
  return {
    errors: [],
    restored: [],
    isBusy: true,
    setBusy() {},
    queuedEl: null,
    optimisticEl: null,
    renderError(msg) { this.errors.push(msg); },
    restoreInput() { this.restored.push("restored"); },
  };
}

// No HTTP response at all: a refused renewal or a dropped connection.  The
// send arm takes the rejected promise itself, not a factory.
function rejectingSend(error) {
  return Promise.reject(error);
}

const post = (await import(moduleUrl)).postAndSettleSend;
"""


def _run(tmp_path: Path, body: str) -> None:
    """Evaluate ``postAndSettleSend`` from the real module against a stub ctx."""
    if shutil.which("node") is None:
        pytest.skip("node binary not available on PATH")

    module = tmp_path / "composer_queue.mjs"
    module.write_text(_QUEUE.read_text(encoding="utf-8"), encoding="utf-8")
    script = tmp_path / "harness.mjs"
    script.write_text(
        "const moduleUrl = " + json.dumps(module.as_uri()) + ";\n" + _HARNESS + "\n" + body,
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_a_transport_failure_restores_the_composer(tmp_path: Path) -> None:
    """The core regression: text must come back when the send never landed."""
    _run(
        tmp_path,
        """
const ctx = makeCtx();
await post(queue, rejectingSend(new Error("boom")), ctx);
assert.equal(ctx.restored.length, 1, "transport failure did not restore the composer");
assert.equal(ctx.errors.length, 1, "the operator is still told it failed");
""",
    )


def test_an_expired_session_is_reported_in_plain_language(tmp_path: Path) -> None:
    """``authFetch`` rejects with Error("auth"), an internal signal.

    Showing "Connection error: auth" tells the operator nothing about why
    they are being asked to sign in again.
    """
    _run(
        tmp_path,
        """
const ctx = makeCtx();
await post(queue, rejectingSend(new Error("auth")), ctx);
assert.equal(ctx.restored.length, 1, "an expired session must not eat the text");
assert.equal(ctx.errors[0], "Your session expired. Please sign in again.");
assert.ok(
  ctx.errors[0].indexOf("auth") === -1,
  "the internal auth signal leaked into user-facing text",
);
""",
    )


def test_an_accepted_turn_is_not_rolled_back(tmp_path: Path) -> None:
    """A response that failed AFTER the turn landed must not restore text.

    Guards the fix: restoring unconditionally would let the operator resend
    something the server already accepted.
    """
    _run(
        tmp_path,
        """
const ctx = makeCtx();
// Both bubbles carry the marker sendBubbleWasAccepted reads
// (dataset.serverAccepted === "true"), so the arm must bail before touching
// the composer.
ctx.queuedEl = {isConnected: true, dataset: {serverAccepted: "true"}};
ctx.optimisticEl = {isConnected: true, dataset: {serverAccepted: "true"}};
await post(queue, rejectingSend(new Error("boom")), ctx);
assert.equal(ctx.restored.length, 0, "an accepted turn was rolled back");
""",
    )


def test_every_failure_arm_restores_in_source() -> None:
    """Wiring guard: all four arms restore, not just the transport one.

    The behaviour tests above cover the transport arm; this pins that a
    refactor cannot drop restoration from a server-rejected arm, which is the
    failure mode the original defect came from.
    """
    src = _QUEUE.read_text(encoding="utf-8")
    assert src.count("ctx.restoreInput()") >= 4, (
        "expected restoration in all four send arms; a new arm may have dropped ctx.restoreInput()"
    )
