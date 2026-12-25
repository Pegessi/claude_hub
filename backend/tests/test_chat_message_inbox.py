"""Isolated durable inbox contract and crash-boundary tests."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from claude_hub.models.chat_message import (
    ChatMessageCreate,
    ChatMessageEnvelope,
    ChatMessageState,
    utc_now,
)
from claude_hub.services import local_storage
from claude_hub.services.chat_message_inbox import (
    ChatMessageInbox,
    InboxError,
    InboxEvidence,
    InboxTarget,
)
from claude_hub.services.local_storage import DocumentNotSliceable, read_document


class Harness:
    def __init__(self, path: Path, **limits: int) -> None:
        self.target_value = InboxTarget("inc-1", "conversation-1")
        self.calls: list[str] = []
        self.proof = InboxEvidence("absent")
        self.mode = "ok"
        self.inbox = ChatMessageInbox(path, self.target, self.submit, self.evidence, **limits)

    def target(self, tab: str) -> InboxTarget:
        if self.mode == "deleted":
            raise InboxError(404, "deleted")
        return self.target_value

    async def evidence(self, item):
        return self.proof

    async def submit(self, item, before):
        self.calls.append(item.call_id)
        if self.mode == "busy":
            raise InboxError(409, "busy")
        before()
        if self.mode == "ambiguous":
            raise RuntimeError("lost provider ack")
        if self.mode == "fast_complete":
            await self.inbox.completed(item.tab_id, item.turn_id, "completed")

    async def enqueue(self, call: str = "call-1", text: str = "hello", principal: str = "actor"):
        return await self.inbox.enqueue(
            "tab", principal, principal, ChatMessageCreate(message=text, call_id=call)
        )


@pytest.mark.asyncio
async def test_durable_reload_and_concurrent_idempotency(tmp_path):
    h = Harness(tmp_path / "inbox.json")
    receipts = await asyncio.gather(*(h.enqueue() for _ in range(20)))
    assert len({r.message_id for r in receipts}) == 1
    assert read_document(h.inbox.path)["messages"][0]["message"] == "hello"
    clone = Harness(h.inbox.path)
    assert (await clone.enqueue()).message_id == receipts[0].message_id
    with pytest.raises(InboxError) as exc:
        await clone.enqueue(text="different")
    assert exc.value.status == 409
    assert (await clone.enqueue(principal="other")).message_id != receipts[0].message_id
    assert len(list(tmp_path.iterdir())) == 1  # call ids never become paths


@pytest.mark.asyncio
async def test_source_hint_part_of_fingerprint_and_private_receipts(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    with pytest.raises(InboxError) as exc:
        await h.inbox.enqueue(
            "tab",
            "actor",
            "actor",
            ChatMessageCreate(message="hello", call_id="call-1", source_tab_id="spoof"),
        )
    assert exc.value.status == 409
    for tab, principal in [("other", "actor"), ("tab", "other")]:
        with pytest.raises(InboxError) as exc:
            await h.inbox.get(tab, r.message_id, principal)
        assert exc.value.status == 404


@pytest.mark.parametrize("limits", [{"max_pending": 1}, {"max_bytes": 5}])
@pytest.mark.asyncio
async def test_caps_and_retry_when_full(tmp_path, limits):
    h = Harness(tmp_path / "store.json", **limits)
    r = await h.enqueue()
    assert (await h.enqueue()).message_id == r.message_id
    with pytest.raises(InboxError) as exc:
        await h.enqueue("call-2")
    assert exc.value.status == 429
    await h.inbox.cancel("tab", r.message_id, "actor")
    await h.enqueue("call-2")


@pytest.mark.asyncio
async def test_fifo_busy_no_coalescing_and_completion(tmp_path):
    h = Harness(tmp_path / "store.json")
    a, b = await h.enqueue(), await h.enqueue("call-2")
    h.mode = "busy"
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", a.message_id, "actor")).state == "waiting"
    assert h.calls == ["call-1"]
    h.mode = "ok"
    await asyncio.gather(h.inbox.pump("tab"), h.inbox.pump("tab"))
    assert h.calls == ["call-1", "call-1"]
    assert (await h.inbox.get("tab", a.message_id, "actor")).state == "accepted"
    await h.inbox.completed("tab", a.turn_id, "completed")
    await h.inbox.pump("tab")
    assert h.calls[-1] == "call-2"
    assert (await h.inbox.get("tab", b.message_id, "actor")).state == "accepted"


@pytest.mark.asyncio
async def test_cancel_queued_waiting_and_reject_submitted(tmp_path):
    h = Harness(tmp_path / "store.json")
    a = await h.enqueue()
    h.target_value = InboxTarget("inc-1", "conversation-1", "goal_active")
    await h.inbox.pump("tab")
    assert (await h.inbox.cancel("tab", a.message_id, "actor")).state == "cancelled"
    assert (await h.inbox.cancel("tab", a.message_id, "actor")).state == "cancelled"
    b = await h.enqueue("next")
    h.target_value = InboxTarget("inc-1", "conversation-1")
    await h.inbox.pump("tab")
    with pytest.raises(InboxError) as exc:
        await h.inbox.cancel("tab", b.message_id, "actor")
    assert exc.value.status == 409


@pytest.mark.parametrize(
    "proof,started,state,expected",
    [
        ("absent", False, "dispatching", "queued"),
        ("absent", True, "dispatching", "uncertain"),
        ("started", False, "dispatching", "uncertain"),
        ("absent", False, "accepted", "uncertain"),
        ("live", True, "accepted", "accepted"),
        ("completed", True, "accepted", "completed"),
        ("failed", True, "uncertain", "failed"),
        ("cancelled", True, "dispatching", "cancelled"),
    ],
)
@pytest.mark.asyncio
async def test_restart_evidence_matrix(tmp_path, proof, started, state, expected):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    h.inbox.messages[r.message_id].state = state
    h.inbox.messages[r.message_id].submission_started = started
    h.inbox._save()
    clone = Harness(h.inbox.path)
    clone.proof = InboxEvidence(proof)
    await clone.inbox.reconcile(restarting=True)
    assert (await clone.inbox.get("tab", r.message_id, "actor")).state == expected
    assert clone.calls == []


@pytest.mark.asyncio
async def test_uncertain_blocks_following_and_terminal_evidence_releases(tmp_path):
    h = Harness(tmp_path / "store.json")
    a = await h.enqueue()
    await h.enqueue("next")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    await h.inbox.pump("tab")
    assert h.calls == ["call-1"]
    assert (await h.inbox.get("tab", a.message_id, "actor")).state == "uncertain"
    h.proof = InboxEvidence("completed")
    await h.inbox.reconcile()
    h.mode = "ok"
    await h.inbox.pump("tab")
    assert h.calls == ["call-1", "next"]


@pytest.mark.asyncio
async def test_completion_before_ack_wins(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    h.mode = "fast_complete"
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", r.message_id, "actor")).state == "completed"


@pytest.mark.asyncio
async def test_archive_reject_hold_restore(tmp_path):
    h = Harness(tmp_path / "store.json")
    h.target_value = InboxTarget("inc-1", "conversation-1", "archived")
    with pytest.raises(InboxError) as exc:
        await h.enqueue()
    assert exc.value.status == 409
    h.target_value = InboxTarget("inc-1", "conversation-1")
    r = await h.enqueue()
    h.target_value = InboxTarget("inc-1", "conversation-1", "archived")
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", r.message_id, "actor")).waiting_reason == "archived"
    h.target_value = InboxTarget("inc-1", "conversation-1")
    await h.inbox.pump("tab")
    assert h.calls == ["call-1"]


@pytest.mark.parametrize(
    "change,expected",
    [("deleted", "cancelled"), ("incarnation", "failed"), ("conversation", "failed")],
)
@pytest.mark.asyncio
async def test_target_fences(tmp_path, change, expected):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    if change == "deleted":
        h.mode = "deleted"
    else:
        h.target_value = InboxTarget(
            "inc-2" if change == "incarnation" else "inc-1", "new-conversation"
        )
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", r.message_id, "actor")).state == expected
    assert h.calls == []


@pytest.mark.asyncio
async def test_save_failure_does_not_ack_and_fails_closed(tmp_path, monkeypatch):
    h = Harness(tmp_path / "store.json")
    monkeypatch.setattr(
        "claude_hub.services.chat_message_inbox_persistence.write_document",
        Mock(side_effect=OSError("disk full")),
    )
    with pytest.raises(OSError):
        await h.enqueue()
    assert h.inbox.messages == {}
    with pytest.raises(InboxError) as exc:
        await h.enqueue()
    assert exc.value.status == 503


@pytest.mark.asyncio
async def test_expiry_keeps_nonreplayable_tombstone(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    await h.inbox.completed("tab", r.turn_id, "completed")
    h.inbox.messages[r.message_id].updated_at = utc_now() - timedelta(days=31)
    await h.inbox.reconcile()
    assert h.inbox.messages[r.message_id].message == ""
    clone = Harness(h.inbox.path)
    for operation in [clone.enqueue(), clone.inbox.get("tab", r.message_id, "actor")]:
        with pytest.raises(InboxError) as exc:
            await operation
        assert exc.value.status == 410


@pytest.mark.parametrize(
    "payload",
    [
        {"message": " ", "call_id": "x"},
        {"message": "x", "call_id": " "},
        {"message": "界" * 21846, "call_id": "x"},
        {"message": "x", "call_id": "x", "origin": "feishu"},
        {"message": "x", "call_id": "x", "steer": True},
        {"message": "x", "call_id": "x", "source_tab_id": " "},
    ],
)
def test_strict_public_contract(payload):
    with pytest.raises(ValidationError):
        ChatMessageCreate.model_validate(payload)


def test_corrupt_or_unknown_store_fails_closed(tmp_path):
    path = tmp_path / "store.json"
    path.write_text('{"version":999}')
    with pytest.raises(RuntimeError):
        Harness(path)
    path = path.with_name("corrupt.json")
    path.write_text("not-json")
    with pytest.raises(json.JSONDecodeError):
        Harness(path)


@pytest.mark.asyncio
async def test_cancel_race_dispatching_cannot_cancel(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(item, before):
        entered.set()
        await release.wait()
        before()

    h.inbox.submit = gated
    task = asyncio.create_task(h.inbox.pump("tab"))
    await entered.wait()
    with pytest.raises(InboxError) as exc:
        await h.inbox.cancel("tab", r.message_id, "actor")
    assert exc.value.status == 409
    release.set()
    await task
    assert (await h.inbox.get("tab", r.message_id, "actor")).state == "accepted"


@pytest.mark.asyncio
async def test_goal_changed_between_dispatch_and_delivery_holds(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()

    async def changed(item, before):
        h.target_value = InboxTarget("inc-1", "conversation-1", "goal_active")
        before()
        pytest.fail("must not deliver after Goal ownership changes")

    h.inbox.submit = changed
    await h.inbox.pump("tab")
    item = h.inbox.messages[r.message_id]
    assert item.state == "waiting"
    assert not item.submission_started


@pytest.mark.asyncio
async def test_evidence_read_error_never_replays(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    h.inbox.messages[r.message_id].state = "dispatching"

    async def unavailable(item):
        raise OSError("transcript unreadable")

    h.inbox.evidence = unavailable
    await h.inbox.reconcile(restarting=True)
    await h.inbox.pump("tab")
    assert h.inbox.messages[r.message_id].state == "uncertain"
    assert h.calls == []


@pytest.mark.asyncio
async def test_conversation_reset_allows_new_intent_without_delivering_old(tmp_path):
    h = Harness(tmp_path / "store.json")
    old = await h.enqueue()
    h.target_value = InboxTarget("inc-1", "conversation-2")
    new = await h.enqueue("new-intent")
    await h.inbox.pump("tab")
    assert h.inbox.messages[old.message_id].state == "failed"
    assert h.inbox.messages[new.message_id].state == "accepted"
    assert h.calls == ["new-intent"]


@pytest.mark.asyncio
async def test_reset_then_initial_provider_id_binds_same_new_epoch(tmp_path):
    h = Harness(tmp_path / "store.json")
    old = await h.enqueue()
    h.target_value = InboxTarget("inc-1", None)
    new = await h.enqueue("post-reset-intent")
    new_epoch = h.inbox.messages[new.message_id].incarnation

    async def assign_provider_id(item, before):
        h.calls.append(item.call_id)
        # Native readiness may persist its initial provider ID only after the
        # new intent was accepted. This binds the reset epoch, not a new one.
        h.target_value = InboxTarget("inc-1", "conversation-2")
        before()

    h.inbox.submit = assign_provider_id
    await h.inbox.pump("tab")
    assert h.inbox.messages[old.message_id].state == "failed"
    assert h.inbox.messages[new.message_id].state == "accepted"
    assert h.inbox.messages[new.message_id].incarnation == new_epoch
    assert h.calls == ["post-reset-intent"]


@pytest.mark.asyncio
async def test_lifespan_pump_wakes_for_enqueue_and_completion_without_scheduler(tmp_path):
    h = Harness(tmp_path / "store.json")
    await h.inbox.start()
    try:
        first = await h.enqueue(call="first")
        second = await h.enqueue(call="second")
        for _ in range(100):
            if h.calls:
                break
            await asyncio.sleep(0.001)
        assert h.calls == [first.call_id]
        await h.inbox.completed("tab", first.turn_id, "completed")
        for _ in range(100):
            if len(h.calls) == 2:
                break
            await asyncio.sleep(0.001)
        assert h.calls == [first.call_id, second.call_id]
    finally:
        await h.inbox.stop()
    assert h.inbox._runner is None


@pytest.mark.asyncio
async def test_accepted_lost_runtime_becomes_uncertain_without_restart(tmp_path):
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    await h.inbox.pump("tab")
    h.inbox.messages[row.message_id].updated_at = utc_now() - timedelta(seconds=61)
    await h.inbox.reconcile()
    assert (await h.inbox.get("tab", row.message_id, "actor")).state == "uncertain"
    assert h.calls == [row.call_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("submission_started", [False, True])
async def test_held_submission_does_not_block_new_tab_or_its_fifo(tmp_path, submission_started):
    h = Harness(tmp_path / "store.json")
    entered, release, b_first, b_second = (asyncio.Event() for _ in range(4))

    async def held_submit(item, before):
        h.calls.append(item.call_id)
        if item.tab_id == "A":
            if submission_started:
                before()
            entered.set()
            await release.wait()
            if not submission_started:
                before()
        else:
            before()
            (b_first if item.call_id == "b-first" else b_second).set()

    h.inbox.submit = held_submit
    await h.inbox.start()
    try:
        await h.inbox.enqueue(
            "A", "actor", "actor", ChatMessageCreate(message="held", call_id="a-first")
        )
        await asyncio.wait_for(entered.wait(), 1)
        await h.inbox.enqueue(
            "A", "actor", "actor", ChatMessageCreate(message="later", call_id="a-second")
        )
        first = await h.inbox.enqueue(
            "B", "actor", "actor", ChatMessageCreate(message="first", call_id="b-first")
        )
        await h.inbox.enqueue(
            "B", "actor", "actor", ChatMessageCreate(message="second", call_id="b-second")
        )
        await asyncio.wait_for(b_first.wait(), 1)
        assert h.calls == ["a-first", "b-first"]
        await h.inbox.completed("B", first.turn_id, "completed")
        await asyncio.wait_for(b_second.wait(), 1)
        assert h.calls == ["a-first", "b-first", "b-second"]
        assert not release.is_set()
    finally:
        release.set()
        await h.inbox.stop()


@pytest.mark.asyncio
async def test_periodic_recovery_advances_other_tab_while_submission_is_held(tmp_path):
    h = Harness(tmp_path / "store.json")
    h.inbox.redrain_seconds = 0.01
    entered, release, b_first, b_second = (asyncio.Event() for _ in range(4))
    recovered = False

    async def evidence(item):
        return InboxEvidence("completed" if item.call_id == "b-first" and recovered else "live")

    async def submit(item, before):
        h.calls.append(item.call_id)
        before()
        if item.tab_id == "A":
            entered.set()
            await release.wait()
        else:
            (b_first if item.call_id == "b-first" else b_second).set()

    h.inbox.evidence, h.inbox.submit = evidence, submit
    await h.inbox.start()
    try:
        # B is already accepted before A stalls; completion evidence later
        # arrives without a callback/wakeup, exercising periodic recovery.
        first = await h.inbox.enqueue(
            "B", "actor", "actor", ChatMessageCreate(message="first", call_id="b-first")
        )
        await asyncio.wait_for(b_first.wait(), 1)
        await h.inbox.enqueue(
            "A", "actor", "actor", ChatMessageCreate(message="held", call_id="a-first")
        )
        await asyncio.wait_for(entered.wait(), 1)
        await h.inbox.enqueue(
            "B", "actor", "actor", ChatMessageCreate(message="second", call_id="b-second")
        )
        recovered = True
        await asyncio.wait_for(b_second.wait(), 1)
        assert (await h.inbox.get("B", first.message_id, "actor")).state == "completed"
        assert not release.is_set()
        assert h.calls == ["b-first", "a-first", "b-second"]
    finally:
        release.set()
        await h.inbox.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("submission_started", [False, True])
async def test_stop_joins_held_tab_pump_without_cancelling_possible_delivery(
    tmp_path, submission_started
):
    h = Harness(tmp_path / "store.json")
    entered, release = asyncio.Event(), asyncio.Event()
    cancelled = False

    async def submit(item, before):
        nonlocal cancelled
        if submission_started:
            before()
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        if not submission_started:
            before()  # shutdown must fence this not-yet-submitted intent

    h.inbox.submit = submit
    await h.inbox.start()
    row = await h.enqueue()
    await asyncio.wait_for(entered.wait(), 1)
    stopping = asyncio.create_task(h.inbox.stop())
    try:
        await asyncio.sleep(0)
        assert not stopping.done()
        assert not cancelled
        with pytest.raises(InboxError) as exc:
            await h.enqueue(call="after-stop")
        assert exc.value.status == 503
    finally:
        release.set()
        await asyncio.wait_for(stopping, 1)
    assert not cancelled
    assert h.inbox._runner is None
    assert not h.inbox._pump_tasks
    clone = Harness(h.inbox.path)
    await clone.inbox.reconcile(restarting=True)
    assert clone.inbox.messages[row.message_id].state == (
        "uncertain" if submission_started else "queued"
    )


@pytest.mark.asyncio
async def test_unexpected_pump_failure_keeps_periodic_backoff(tmp_path):
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    entered = asyncio.Event()
    attempts = 0

    def broken_target(tab):
        nonlocal attempts
        attempts += 1
        entered.set()
        raise RuntimeError("unexpected target resolver failure")

    h.inbox.target = broken_target
    await h.inbox.start()
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.sleep(0.03)
        assert attempts == 1
        assert h.inbox.messages[row.message_id].state == "queued"
    finally:
        await h.inbox.stop()


@pytest.mark.asyncio
async def test_inspect_chat_delivery_uses_indexed_turn_query_without_full_stream_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.chat_message_inbox import inspect_chat_delivery

    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(tmp_path / "streams"))
    store = AgentStreamStore("terminal-tabs", "terminal-tab-tab-indexed")
    now = utc_now()
    for seq, turn_id, kind, payload in [
        (0, "other-turn", AgentStreamEventType.TURN_STARTED, {"summary": "other"}),
        (1, "target-turn", AgentStreamEventType.TURN_STARTED, {"summary": "target"}),
        (2, "target-turn", AgentStreamEventType.TURN_COMPLETED, {"status": "completed"}),
    ]:
        await store.append(
            AgentStreamEvent(
                stream_sequence=seq,
                created_at=now,
                session_id="terminal-tab-tab-indexed",
                tab_id="tab-indexed",
                agent_type=AgentType.CODEX,
                type=kind,
                turn_id=turn_id,
                run_epoch=1,
                payload=payload,
            )
        )

    read_rows_calls: list[tuple[int, int | None, str | None]] = []
    original_read_rows = AgentStreamStore._read_rows

    def spy_read_rows(
        self: AgentStreamStore,
        since: int = -1,
        limit: int | None = None,
        turn_id: str | None = None,
        through: int | None = None,
        kind: str | None = None,
    ) -> list[AgentStreamEvent]:
        read_rows_calls.append((since, limit, turn_id))
        return original_read_rows(self, since, limit, turn_id, through, kind)

    monkeypatch.setattr(
        AgentStreamStore,
        "read_since",
        Mock(side_effect=AssertionError("inspect_chat_delivery must not scan via read_since")),
    )
    monkeypatch.setattr(AgentStreamStore, "_read_rows", spy_read_rows)

    evidence = await inspect_chat_delivery("tab-indexed", "target-turn")
    assert evidence.state == "completed"
    assert read_rows_calls == [(-1, None, "target-turn")]

    absent = await inspect_chat_delivery("tab-indexed", "missing-turn")
    assert absent.state == "absent"
    assert read_rows_calls[-1] == (-1, None, "missing-turn")


@pytest.mark.asyncio
async def test_reconcile_throttles_repeated_checks_on_uncertain_direct_messages(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", row.message_id, "actor")).state == "uncertain"

    evidence_calls = 0

    async def counting_evidence(item: object) -> InboxEvidence:
        nonlocal evidence_calls
        evidence_calls += 1
        return h.proof

    h.inbox.evidence = counting_evidence
    h.proof = InboxEvidence("started")
    t0 = utc_now()

    await h.inbox.reconcile(now=t0)
    assert evidence_calls == 1

    # Repeated coordinator passes inside the 60s window are throttled.
    await h.inbox.reconcile(now=t0 + timedelta(seconds=10))
    await h.inbox.reconcile(now=t0 + timedelta(seconds=59))
    assert evidence_calls == 1

    # Once 60s have elapsed, reconcile probes evidence again and resolves when terminal.
    h.proof = InboxEvidence("completed")
    await h.inbox.reconcile(now=t0 + timedelta(seconds=60))
    assert evidence_calls == 2
    assert (await h.inbox.get("tab", row.message_id, "actor")).state == "completed"


@pytest.mark.asyncio
async def test_list_reads_lock_free_snapshot_without_blocking_on_held_lock(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path / "store.json")
    first = await h.enqueue("call-1", "one")
    second = await h.enqueue("call-2", "two")
    await h.enqueue("call-other", "other", principal="other")

    await h.inbox._lock.acquire()
    try:
        receipts = await asyncio.wait_for(h.inbox.list("tab", "actor"), timeout=0.1)
    finally:
        h.inbox._lock.release()

    assert [r.message_id for r in receipts] == [first.message_id, second.message_id]


@pytest.mark.asyncio
async def test_proven_rejection_releases_the_queue_without_replay(tmp_path: Path) -> None:
    """A rejection tombstone unblocks the tab but never resends by itself."""
    h = Harness(tmp_path / "store.json")
    first = await h.enqueue()
    later = await h.enqueue("next")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", first.message_id, "actor")).state == "uncertain"
    assert h.calls == ["call-1"]

    h.proof = InboxEvidence("rejected")
    await h.inbox.reconcile()
    released = await h.inbox.get("tab", first.message_id, "actor")
    assert released.state == "uncertain"
    assert released.queue_released is True
    assert released.turn_id == first.turn_id, "a rejection is never replayed automatically"
    assert h.inbox.messages[first.message_id].submission_started, "the fence stays closed"
    assert "retry" in (released.error or "").lower()

    h.mode = "ok"
    await h.inbox.pump("tab")
    assert h.calls == ["call-1", "next"]
    assert (await h.inbox.get("tab", later.message_id, "actor")).state == "accepted"

    # If the provider did accept the prompt, its completion still settles the
    # receipt even though it no longer owns the queue.
    await h.inbox.completed("tab", first.turn_id, "completed")
    assert (await h.inbox.get("tab", first.message_id, "actor")).state == "completed"


@pytest.mark.asyncio
async def test_ambiguous_receipt_never_replays_automatically(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("rejected")
    started = utc_now()
    for attempt in range(3):
        await h.inbox.reconcile(now=started + timedelta(seconds=61 * (attempt + 1)))
        await h.inbox.pump("tab")
    receipt = await h.inbox.get("tab", row.message_id, "actor")
    assert receipt.state == "uncertain"
    assert receipt.queue_released is True
    assert receipt.turn_id == row.turn_id
    assert h.inbox.messages[row.message_id].retry_count == 0
    assert h.calls == ["call-1"]


@pytest.mark.asyncio
async def test_live_ambiguous_receipt_keeps_the_queue_fence(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    first = await h.enqueue()
    later = await h.enqueue("next")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("live")
    await h.inbox.reconcile()
    running = await h.inbox.get("tab", first.message_id, "actor")
    assert running.state == "uncertain", "a live turn is never a completed delivery"
    assert running.queue_released is False
    await h.inbox.pump("tab")
    assert h.calls == ["call-1"]
    await h.inbox.completed("tab", first.turn_id, "completed")
    h.mode = "ok"
    await h.inbox.pump("tab")
    assert h.calls == ["call-1", "next"]
    assert (await h.inbox.get("tab", later.message_id, "actor")).state == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["newer_turn", "stale"])
async def test_ambiguous_receipt_releases_queue_on_durable_idle_proof(
    tmp_path: Path, reason: str
) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    later = await h.enqueue("next")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    stale_at = utc_now() + timedelta(seconds=h.inbox.uncertain_release_seconds + 1)
    if reason == "newer_turn":
        h.proof = InboxEvidence("started", provider_idle=True, newer_turn=True)
        await h.inbox.reconcile()
    else:
        h.proof = InboxEvidence("started", provider_idle=True, newer_turn=False)
        await h.inbox.reconcile(now=stale_at)
    receipt = await h.inbox.get("tab", row.message_id, "actor")
    assert receipt.state == "uncertain"
    assert receipt.queue_released is True
    assert "retry" in (receipt.error or "").lower()
    # Releasing the ambiguous head must let the following intent through.
    h.mode = "ok"
    await h.inbox.pump("tab")
    assert h.calls[-1] == "next"
    assert (await h.inbox.get("tab", later.message_id, "actor")).state == "accepted"


@pytest.mark.asyncio
async def test_ambiguous_receipt_keeps_blocking_while_the_provider_may_be_busy(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    await h.enqueue("next")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("started", provider_idle=False, newer_turn=False)
    await h.inbox.reconcile()
    await h.inbox.reconcile(now=utc_now() + timedelta(seconds=60))
    receipt = await h.inbox.get("tab", row.message_id, "actor")
    assert receipt.state == "uncertain"
    assert receipt.queue_released is False
    assert h.calls == ["call-1"]


@pytest.mark.asyncio
async def test_retry_reopens_terminal_message_with_a_fresh_turn_id(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.inbox._change(row.message_id, "failed", "provider unavailable")
    replay = await h.inbox.retry("tab", row.message_id, "actor")
    assert replay.state == "queued"
    assert replay.turn_id == f"hub-message-{row.message_id}-r1"
    assert replay.error is None
    assert replay.queue_released is False
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", row.message_id, "actor")).state == "accepted"
    with pytest.raises(InboxError) as exc:
        await h.inbox.retry("tab", row.message_id, "actor")
    assert exc.value.status == 409
    with pytest.raises(InboxError) as exc:
        await h.inbox.retry("tab", row.message_id, "other-principal")
    assert exc.value.status == 404


@pytest.mark.asyncio
async def test_dismiss_and_cancel_keep_their_separate_contracts(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    # A plain cancel refuses a submitted intent; dismissal is the explicit path.
    with pytest.raises(InboxError) as exc:
        await h.inbox.cancel("tab", row.message_id, "actor")
    assert exc.value.status == 409
    dismissed = await h.inbox.dismiss("tab", row.message_id, "actor")
    assert dismissed.state == "cancelled"
    # Dismissal is idempotent at the API boundary only for cancelled receipts.
    with pytest.raises(InboxError) as exc:
        await h.inbox.dismiss("tab", row.message_id, "actor")
    assert exc.value.status == 409

    scheduled = await h.enqueue("scheduled")
    h.inbox.messages[scheduled.message_id].scheduled_run_id = "run-1"
    h.inbox._change(scheduled.message_id, "uncertain", "scheduler uncertainty")
    h.inbox._save()
    # A scheduled run owns its own cancellation bookkeeping.
    with pytest.raises(InboxError) as exc:
        await h.inbox.dismiss("tab", scheduled.message_id, "actor")
    assert exc.value.status == 409


@pytest.mark.asyncio
async def test_dismiss_refuses_a_live_delivery(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("live")
    with pytest.raises(InboxError) as exc:
        await h.inbox.dismiss("tab", row.message_id, "actor")
    assert exc.value.status == 409


@pytest.mark.asyncio
async def test_inspect_chat_delivery_separates_rejection_from_ambiguous_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.chat_delivery_evidence import inspect_chat_delivery

    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(tmp_path / "streams"))
    store = AgentStreamStore("terminal-tabs", "terminal-tab-t")

    async def append(turn: str, kind: AgentStreamEventType, payload: dict[str, object]) -> None:
        await store.append(
            AgentStreamEvent(
                stream_sequence=0,
                created_at=datetime.now(timezone.utc),
                session_id="terminal-tab-t",
                tab_id="t",
                agent_type=AgentType.CODEX,
                type=kind,
                turn_id=turn,
                run_epoch=1,
                payload=payload,
            )
        )

    await append("plain-rejection", AgentStreamEventType.TURN_STARTED, {"summary": "hello"})
    await append(
        "plain-rejection",
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "failed", "delivery_rejected": True},
    )
    evidence = await inspect_chat_delivery("t", "plain-rejection")
    assert evidence.state == "rejected"
    assert evidence.last_sequence >= 0

    await append("ambiguous", AgentStreamEventType.TURN_STARTED, {"summary": "hello"})
    await append(
        "ambiguous",
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "failed", "delivery_rejected": True, "delivery_uncertain": True},
    )
    assert (await inspect_chat_delivery("t", "ambiguous")).state == "started"

    await append("late-completion", AgentStreamEventType.TURN_STARTED, {"summary": "hello"})
    await append(
        "late-completion",
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "failed", "delivery_rejected": True},
    )
    await append("late-completion", AgentStreamEventType.TURN_COMPLETED, {"status": "completed"})
    assert (await inspect_chat_delivery("t", "late-completion")).state == "completed"

    # A later attempt for the same turn id outranks an older tombstone.
    await append("retried", AgentStreamEventType.TURN_STARTED, {"summary": "first"})
    await append(
        "retried",
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "failed", "delivery_rejected": True},
    )
    assert (await inspect_chat_delivery("t", "retried")).state == "rejected"
    await append("retried", AgentStreamEventType.TURN_STARTED, {"summary": "second"})
    assert (await inspect_chat_delivery("t", "retried")).state == "started"


@pytest.mark.asyncio
async def test_inspect_tab_turn_activity_requires_a_newer_real_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from claude_hub.models import AgentStreamEvent, AgentStreamEventType, AgentType
    from claude_hub.services.agent_stream.store import AgentStreamStore
    from claude_hub.services.chat_delivery_evidence import inspect_tab_turn_activity

    monkeypatch.setenv("CLAUDE_HUB_STATE_ROOT", str(tmp_path / "streams"))
    store = AgentStreamStore("terminal-tabs", "terminal-tab-t")
    created = datetime.now(timezone.utc)

    async def append(turn: str, kind: AgentStreamEventType, payload: dict[str, object]) -> int:
        event = await store.append(
            AgentStreamEvent(
                stream_sequence=0,
                created_at=created,
                session_id="terminal-tab-t",
                tab_id="t",
                agent_type=AgentType.CODEX,
                type=kind,
                turn_id=turn,
                run_epoch=1,
                payload=payload,
            )
        )
        return int(event.stream_sequence)

    await append("mine", AgentStreamEventType.TURN_STARTED, {"summary": "mine"})
    mine_end = await append(
        "mine",
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "failed", "delivery_rejected": True},
    )
    activity = await inspect_tab_turn_activity("t", turn_id="mine", after_sequence=mine_end)
    assert activity.idle and not activity.newer_turn

    # A synthetic rejection of another turn is not a real turn.
    await append("rejected", AgentStreamEventType.TURN_STARTED, {"summary": "rejected"})
    await append(
        "rejected",
        AgentStreamEventType.TURN_COMPLETED,
        {"status": "failed", "delivery_rejected": True},
    )
    activity = await inspect_tab_turn_activity("t", turn_id="mine", after_sequence=mine_end)
    assert activity.idle and not activity.newer_turn

    # Neither is a steered boundary.
    await append("steered", AgentStreamEventType.TURN_STARTED, {"summary": "steered"})
    await append(
        "steered", AgentStreamEventType.TURN_COMPLETED, {"status": "cancelled", "steered": True}
    )
    activity = await inspect_tab_turn_activity("t", turn_id="mine", after_sequence=mine_end)
    assert activity.idle and not activity.newer_turn

    await append("newer", AgentStreamEventType.TURN_STARTED, {"summary": "newer"})
    await append("newer", AgentStreamEventType.TURN_COMPLETED, {"status": "completed"})
    activity = await inspect_tab_turn_activity("t", turn_id="mine", after_sequence=mine_end)
    assert activity.idle and activity.newer_turn

    # A completion older than our own turn is never "newer" evidence.
    activity = await inspect_tab_turn_activity("t", turn_id="mine", after_sequence=10_000)
    assert activity.idle and not activity.newer_turn

    # A receipt with no durable sequence borrows no historical turn as proof.
    activity = await inspect_tab_turn_activity("t", turn_id="absent", after_sequence=-1)
    assert activity.idle and not activity.newer_turn

    await append("running", AgentStreamEventType.TURN_STARTED, {"summary": "running"})
    activity = await inspect_tab_turn_activity("t", turn_id="mine", after_sequence=mine_end)
    assert not activity.idle and not activity.newer_turn


@pytest.mark.asyncio
async def test_live_ambiguous_receipt_ignores_the_release_window(tmp_path: Path) -> None:
    """A running turn keeps the fence no matter how long it has been running."""
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    await h.enqueue("next")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("live")
    await h.inbox.reconcile(now=utc_now() + timedelta(seconds=601))
    receipt = await h.inbox.get("tab", row.message_id, "actor")
    assert receipt.state == "uncertain"
    assert receipt.queue_released is False
    assert h.calls == ["call-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_state", ["dispatching", "accepted"])
async def test_rejection_normalizes_a_recovered_receipt_before_releasing(
    tmp_path: Path, stale_state: ChatMessageState
) -> None:
    """A restart leaves dispatching/accepted behind; a rejection must settle it."""
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    later = await h.enqueue("next")
    h.inbox._change(row.message_id, stale_state)
    h.proof = InboxEvidence("rejected")
    await h.inbox.reconcile(restarting=True)
    receipt = await h.inbox.get("tab", row.message_id, "actor")
    assert receipt.state == "uncertain", "a rejected recovery is ambiguous, not in flight"
    assert receipt.queue_released is True
    h.mode = "ok"
    await h.inbox.pump("tab")
    assert (await h.inbox.get("tab", later.message_id, "actor")).state == "accepted"


@pytest.mark.asyncio
async def test_terminal_settlement_clears_the_released_fence(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("rejected")
    await h.inbox.reconcile()
    assert (await h.inbox.get("tab", row.message_id, "actor")).queue_released is True
    await h.inbox.completed("tab", row.turn_id, "completed")
    settled = await h.inbox.get("tab", row.message_id, "actor")
    assert settled.state == "completed"
    assert settled.queue_released is False


@pytest.mark.asyncio
@pytest.mark.parametrize("proof", [InboxEvidence("live"), InboxEvidence("completed")])
async def test_actions_refuse_a_live_or_finished_turn(tmp_path: Path, proof: InboxEvidence) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = proof
    for call in (
        lambda: h.inbox.retry("tab", row.message_id, "actor"),
        lambda: h.inbox.dismiss("tab", row.message_id, "actor"),
    ):
        with pytest.raises(InboxError) as exc:
            await call()
        assert exc.value.status == 409
    assert h.inbox.messages[row.message_id].turn_id == row.turn_id


@pytest.mark.asyncio
async def test_actions_refuse_a_question_answer_receipt(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.inbox.messages[row.message_id].kind = "question_answer"
    with pytest.raises(InboxError) as exc:
        await h.inbox.cancel("tab", row.message_id, "actor")
    assert exc.value.status == 409
    h.inbox._change(row.message_id, "uncertain", "question answer uncertainty")
    with pytest.raises(InboxError) as exc:
        await h.inbox.dismiss("tab", row.message_id, "actor")
    assert exc.value.status == 409


@pytest.mark.asyncio
async def test_restart_recovery_preserves_a_released_receipt(tmp_path: Path) -> None:
    h = Harness(tmp_path / "store.json")
    row = await h.enqueue()
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("rejected")
    await h.inbox.reconcile()
    before = await h.inbox.get("tab", row.message_id, "actor")
    h.proof = InboxEvidence("started")
    await h.inbox.reconcile(restarting=True)
    after = await h.inbox.get("tab", row.message_id, "actor")
    assert after.queue_released is True
    assert after.state == "uncertain"
    assert after.error == before.error
    assert after.updated_at == before.updated_at


def _stored_message_rows(path: Path) -> dict[str, bytes]:
    import sqlite3

    from claude_hub.services.local_storage import storage_location

    database, name = storage_location(path)
    with sqlite3.connect(database) as db:
        return {
            key: digest
            for key, digest in db.execute(
                "SELECT key,digest FROM document_rows WHERE name=?", (name,)
            )
            if json.loads(key)[0] == "messages"
        }


@pytest.mark.asyncio
async def test_waiting_retry_keeps_updated_at_and_writes_nothing(tmp_path, monkeypatch):
    """A re-probed parked intent must not look like progress or cost a commit."""
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    h.target_value = InboxTarget("inc-1", "conversation-1", "goal_active")
    await h.inbox.pump("tab")
    parked = h.inbox.messages[r.message_id]
    assert (parked.state, parked.waiting_reason) == ("waiting", "goal_active")
    stamp = parked.updated_at
    rows = _stored_message_rows(h.inbox.path)

    commits: list[int] = []
    original = h.inbox._save

    def counting(dirty=None):
        commits.append(1)
        return original(dirty)

    monkeypatch.setattr(h.inbox, "_save", counting)
    await h.inbox.pump("tab")

    assert commits == [], "an unchanged waiting retry must not commit"
    assert h.inbox.messages[r.message_id].updated_at == stamp
    assert _stored_message_rows(h.inbox.path) == rows


@pytest.mark.asyncio
async def test_incremental_commit_rewrites_only_the_changed_envelope(tmp_path):
    h = Harness(tmp_path / "store.json")
    receipts = [await h.enqueue(f"call-{index}") for index in range(4)]
    before = _stored_message_rows(h.inbox.path)

    await h.inbox.cancel("tab", receipts[1].message_id, "actor")

    after = _stored_message_rows(h.inbox.path)
    changed = {key for key in before if before[key] != after[key]}
    assert len(changed) == 1, changed
    assert json.loads(next(iter(changed)))[0] == "messages"
    clone = Harness(h.inbox.path)
    assert (await clone.inbox.get("tab", receipts[1].message_id, "actor")).state == "cancelled"
    for index in (0, 2, 3):
        assert (await clone.inbox.get("tab", receipts[index].message_id, "actor")).state == "queued"
    assert read_document(h.inbox.path) == h.inbox._payload()


@pytest.mark.asyncio
async def test_appends_and_updates_keep_the_document_authoritative(tmp_path):
    h = Harness(tmp_path / "store.json")
    first = await h.enqueue("call-1")
    h.target_value = InboxTarget("inc-1", "conversation-1", "goal_active")
    await h.inbox.pump("tab")
    second = await h.enqueue("call-2", text="second")
    h.mode = "ambiguous"
    await h.inbox.pump("tab")
    h.proof = InboxEvidence("completed")
    await h.inbox.reconcile()

    stored = read_document(h.inbox.path)
    assert stored == h.inbox._payload()
    assert [item["message_id"] for item in stored["messages"]] == [
        first.message_id,
        second.message_id,
    ]
    clone = Harness(h.inbox.path)
    assert (await clone.inbox.get("tab", first.message_id, "actor")).state == "waiting"
    assert (await clone.inbox.get("tab", second.message_id, "actor")).state == "queued"


@pytest.mark.asyncio
async def test_full_dump_path_stays_available_for_shared_container_mutation(tmp_path):
    """Callers that edit questions/receipts directly still get a full write."""
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    h.inbox.messages[r.message_id].turn_metadata = {"origin": "external"}
    h.inbox._save()
    assert read_document(h.inbox.path)["messages"][0]["turn_metadata"] == {"origin": "external"}


@pytest.mark.asyncio
async def test_commit_serializes_one_envelope_not_the_inbox(tmp_path, monkeypatch):
    """Commit cost must follow the change, not the inbox size."""
    h = Harness(tmp_path / "store.json")
    receipts = [await h.enqueue(f"call-{index}") for index in range(60)]
    calls = 0
    original = local_storage._json_bytes

    def counting(value):
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(local_storage, "_json_bytes", counting)
    dumps = 0
    original_dump = ChatMessageEnvelope.model_dump

    def counting_dump(self, *args, **kwargs):
        nonlocal dumps
        dumps += 1
        return original_dump(self, *args, **kwargs)

    monkeypatch.setattr(ChatMessageEnvelope, "model_dump", counting_dump)
    await h.inbox.cancel("tab", receipts[0].message_id, "actor")
    incremental = calls
    assert dumps < 10, dumps

    calls = 0
    dumps = 0
    monkeypatch.setattr(local_storage, "_json_bytes", original)
    h.inbox._save()
    full = dumps
    assert full >= 60, full


@pytest.mark.asyncio
async def test_unloadable_row_shape_falls_back_to_a_full_write(tmp_path, monkeypatch):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    monkeypatch.setattr(
        "claude_hub.services.chat_message_inbox_persistence.write_document_slice",
        Mock(side_effect=DocumentNotSliceable("imported layout")),
    )
    await h.inbox.cancel("tab", r.message_id, "actor")
    assert read_document(h.inbox.path)["messages"][0]["state"] == "cancelled"


@pytest.mark.asyncio
async def test_failed_incremental_commit_rolls_memory_back(tmp_path, monkeypatch):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    monkeypatch.setattr(
        "claude_hub.services.chat_message_inbox_persistence.write_document_slice",
        Mock(side_effect=OSError("disk full")),
    )
    with pytest.raises(OSError):
        await h.inbox.cancel("tab", r.message_id, "actor")
    assert h.inbox.messages[r.message_id].state == "queued"
    with pytest.raises(InboxError) as exc:
        await h.inbox.cancel("tab", r.message_id, "actor")
    assert exc.value.status == 503


@pytest.mark.asyncio
async def test_expired_tombstones_are_compacted_to_their_replay_guard(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    await h.inbox.completed("tab", r.turn_id, "completed")
    item = h.inbox.messages[r.message_id]
    item.updated_at = utc_now() - timedelta(days=31)
    item.turn_metadata = {"origin": "hub_message", "hub_message": {"label": "x" * 400}}
    item.error = "kept until compaction"
    await h.inbox.reconcile()
    await h.inbox.reconcile()

    assert item.expired is True
    assert item.turn_metadata == {}
    assert item.error is None
    stored = read_document(h.inbox.path)["messages"][0]
    assert stored["turn_metadata"] == {}
    assert stored["expired"] is True
    clone = Harness(h.inbox.path)
    with pytest.raises(InboxError) as exc:
        await clone.enqueue()
    assert exc.value.status == 410


@pytest.mark.asyncio
async def test_restart_restores_the_incrementally_written_state(tmp_path):
    h = Harness(tmp_path / "store.json")
    first = await h.enqueue("call-1")
    second = await h.enqueue("call-2", text="second")
    await h.inbox.cancel("tab", first.message_id, "actor")
    h.target_value = InboxTarget("inc-1", "conversation-1", "goal_active")
    await h.inbox.pump("tab")

    clone = Harness(h.inbox.path)
    assert clone.inbox.messages[first.message_id].state == "cancelled"
    assert clone.inbox.messages[second.message_id].state == "waiting"
    assert clone.inbox.conversations == h.inbox.conversations
    assert clone.inbox.epochs == h.inbox.epochs


@pytest.mark.asyncio
async def test_coalesced_subagent_tombstone_keeps_its_replay_guard(tmp_path):
    """Compaction must not erase the secondary call_ids a coalesced result fences."""
    h = Harness(tmp_path / "store.json")
    first = await h.inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-1",
        subagent_name="one",
        turn_id="turn-1",
        source_tab_id=None,
        call_id="sub-1",
        message="first result",
        label="sa-1",
    )
    second = await h.inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-2",
        subagent_name="two",
        turn_id="turn-2",
        source_tab_id=None,
        call_id="sub-2",
        message="second result",
        label="sa-2",
    )
    assert second.message_id == first.message_id
    item = h.inbox.messages[first.message_id]
    assert len(item.turn_metadata["hub_message"]["subagent_results"]) == 2
    item.state = "completed"
    item.updated_at = utc_now() - timedelta(days=31)
    await h.inbox.reconcile()

    compacted = read_document(h.inbox.path)["messages"][0]
    assert compacted["expired"] is True
    entries = compacted["turn_metadata"]["hub_message"]["subagent_results"]
    assert [entry["call_id"] for entry in entries] == ["sub-1", "sub-2"]
    assert all("message" not in entry and "label" not in entry for entry in entries)

    # Both the original and the coalesced call_ids stay non-replayable.
    clone = Harness(h.inbox.path)
    for call_id in ("sub-1", "sub-2"):
        with pytest.raises(InboxError) as exc:
            await clone.inbox.enqueue_subagent_result(
                "tab",
                subagent_id="sa-3",
                subagent_name="three",
                turn_id="turn-3",
                source_tab_id=None,
                call_id=call_id,
                message="replay",
                label="sa-3",
            )
        assert exc.value.status in {409, 410}, (call_id, exc.value.status)
    assert len(clone.inbox.messages) == 1


@pytest.mark.asyncio
async def test_expiry_compacts_in_the_same_pass(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    await h.inbox.completed("tab", r.turn_id, "completed")
    item = h.inbox.messages[r.message_id]
    item.updated_at = utc_now() - timedelta(days=31)
    item.turn_metadata = {"origin": "hub_message", "hub_message": {"label": "x" * 200}}
    await h.inbox.reconcile()
    stored = read_document(h.inbox.path)["messages"][0]
    assert stored["expired"] is True
    assert stored["turn_metadata"] == {}
    rows = _stored_message_rows(h.inbox.path)
    await h.inbox.reconcile()
    assert _stored_message_rows(h.inbox.path) == rows, "an expired row must not be rewritten again"


@pytest.mark.asyncio
async def test_retention_rewrites_are_bounded_per_pass(tmp_path):
    h = Harness(tmp_path / "store.json")
    receipt = await h.enqueue("call-0")
    template = h.inbox.messages[receipt.message_id]
    h.inbox.messages.clear()
    for index in range(120):
        message_id = f"receipt-{index}"
        h.inbox.messages[message_id] = template.model_copy(
            update={
                "message_id": message_id,
                "call_id": f"call-{index}",
                "sequence": index + 1,
                "state": "completed",
                "updated_at": utc_now() - timedelta(days=31),
                "turn_metadata": {"origin": "hub_message"},
            }
        )
    h.inbox._save()
    await h.inbox.reconcile()
    stored = read_document(h.inbox.path)["messages"]
    compacted = sum(1 for item in stored if item["turn_metadata"] == {})
    assert compacted == 100, compacted
    await h.inbox.reconcile()
    stored = read_document(h.inbox.path)["messages"]
    assert all(item["turn_metadata"] == {} for item in stored)


@pytest.mark.asyncio
async def test_unlisted_append_or_removal_forces_a_full_partition(tmp_path):
    h = Harness(tmp_path / "store.json")
    first = await h.enqueue("call-1")
    second = await h.enqueue("call-2")
    # A tail envelope added without being named in the commit is never dropped.
    extra = h.inbox.messages[second.message_id].model_copy(
        update={"message_id": "extra", "call_id": "call-extra", "sequence": 3}
    )
    h.inbox.messages["extra"] = extra
    await h.inbox.cancel("tab", first.message_id, "actor")
    stored = read_document(h.inbox.path)["messages"]
    assert [item["message_id"] for item in stored] == [
        first.message_id,
        second.message_id,
        "extra",
    ]

    # A removal renumbers the tail, which only a full partition can express.
    del h.inbox.messages[second.message_id]
    h.inbox._change(first.message_id, "waiting", "retry")
    stored = read_document(h.inbox.path)["messages"]
    assert sorted(item["message_id"] for item in stored) == sorted([first.message_id, "extra"])
    clone = Harness(h.inbox.path)


@pytest.mark.asyncio
async def test_shared_conversation_pin_is_not_hidden_by_a_waiting_retry(tmp_path):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    h.target_value = InboxTarget("inc-1", "conversation-1", "goal_active")
    await h.inbox.pump("tab")
    h.target_value = InboxTarget("inc-1", "conversation-2", "goal_active")
    await h.inbox.pump("tab")
    stored = read_document(h.inbox.path)
    assert stored["conversations"]["tab:inc-1"] == "conversation-2"
    assert stored["epochs"]["tab:inc-1"] == 1


@pytest.mark.asyncio
async def test_failed_reload_keeps_the_projection_and_stays_closed(tmp_path, monkeypatch):
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    monkeypatch.setattr(
        "claude_hub.services.chat_message_inbox_persistence.write_document_slice",
        Mock(side_effect=OSError("disk full")),
    )
    monkeypatch.setattr(
        "claude_hub.services.chat_message_inbox_persistence.has_stored_document",
        Mock(side_effect=OSError("store offline")),
    )
    with pytest.raises(OSError):
        await h.inbox.cancel("tab", r.message_id, "actor")
    assert h.inbox._closing is True
    assert r.message_id in h.inbox.messages
    with pytest.raises(InboxError) as exc:
        await h.inbox.cancel("tab", r.message_id, "actor")
    assert exc.value.status == 503


@pytest.mark.asyncio
async def test_retry_then_enqueue_stays_row_scoped(tmp_path, monkeypatch):
    """A parked retry leaves _pending; the next admission must not full-write."""
    h = Harness(tmp_path / "store.json")
    parked = await h.enqueue("call-parked")
    item = h.inbox.messages[parked.message_id]
    h.inbox._change(parked.message_id, "waiting", "goal_active")
    h.inbox._change(parked.message_id, "waiting", "goal_active")
    assert h.inbox._pending == {parked.message_id}

    full_writes: list[int] = []
    from claude_hub.services import chat_message_inbox_persistence as persistence

    original = persistence.write_document

    def spy(path, payload):
        full_writes.append(len(payload["messages"]))
        return original(path, payload)

    monkeypatch.setattr(persistence, "write_document", spy)
    await h.enqueue("call-fresh")
    assert full_writes == [], f"admission fell back to a whole-inbox write: {full_writes}"

    stored = read_document(h.inbox.path)
    assert [row["call_id"] for row in stored["messages"]] == ["call-parked", "call-fresh"]
    assert stored["messages"][0]["state"] == "waiting"
    assert item.waiting_reason == "goal_active"


@pytest.mark.asyncio
async def test_expiry_of_a_bare_receipt_is_persisted(tmp_path):
    """An expire must reach SQLite even when the payload is already empty."""
    h = Harness(tmp_path / "store.json")
    r = await h.enqueue()
    await h.inbox.completed("tab", r.turn_id, "completed")
    item = h.inbox.messages[r.message_id]
    item.updated_at = utc_now() - timedelta(days=31)
    # A receipt that never carried a status URL or metadata has nothing to
    # compact, so only the expiry itself can make it dirty.
    item.status_url, item.label, item.error = "", None, None
    item.turn_metadata = {}

    await h.inbox.reconcile()
    stored = read_document(h.inbox.path)["messages"][0]
    assert stored["expired"] is True
    assert stored["message"] == ""
    assert stored["principal_email"] is None

    clone = Harness(h.inbox.path)
    assert clone.inbox.messages[r.message_id].expired is True, "expiry was lost on restart"


class _ChatTurnGate:
    """A Chat owned by a turn this inbox does not send.

    Feishu messages dispatch through their own per-tab queue, so while one runs
    the inbox sees a busy Chat exactly like any other caller: a child result has
    to park instead of being dropped, replaced or replayed.
    """

    def __init__(self, path: Path) -> None:
        self.busy = True
        self.delivered: list[str] = []
        self.inbox = ChatMessageInbox(
            path, lambda tab: InboxTarget("inc-1"), self.submit, self.evidence
        )

    async def submit(self, item, before_delivery):
        if self.busy:
            raise InboxError(409, "Waiting for the current Chat turn")
        before_delivery()
        self.delivered.append(item.call_id)

    async def evidence(self, item):
        return InboxEvidence("absent")


async def _enqueue_child_result(chat: _ChatTurnGate, *, subagent_id: str, turn_id: str):
    return await chat.inbox.enqueue_subagent_result(
        "tab",
        subagent_id=subagent_id,
        subagent_name="reviewer",
        turn_id=turn_id,
        source_tab_id="child-tab",
        call_id=f"subagent-result:{subagent_id}:{turn_id}",
        message=f"[Sub-agent result] {subagent_id} finished",
        label="Sub-agent result: reviewer",
    )


@pytest.mark.asyncio
async def test_subagent_result_parks_behind_a_feishu_turn_and_runs_after_it(tmp_path):
    """A Feishu turn owns the Chat: the finished child waits rather than vanishes."""

    chat = _ChatTurnGate(tmp_path / "inbox.json")
    receipt = await _enqueue_child_result(chat, subagent_id="sub-1", turn_id="sub-turn-1")
    await chat.inbox.pump("tab")
    item = chat.inbox.messages[receipt.message_id]
    assert item.state == "waiting", "a busy Chat parks the result instead of failing it"
    assert chat.delivered == []

    # The Feishu turn ends and releases the Chat's turn guard.
    chat.busy = False
    chat.inbox.note_runtime_ready("tab")
    await chat.inbox.pump("tab")
    assert chat.delivered == ["subagent-result:sub-1:sub-turn-1"]
    assert chat.inbox.messages[receipt.message_id].state == "accepted"

    await chat.inbox.pump("tab")
    assert chat.delivered == ["subagent-result:sub-1:sub-turn-1"], "never delivered twice"
    await chat.inbox.stop()


@pytest.mark.asyncio
async def test_queued_message_and_child_result_both_survive_a_busy_chat(tmp_path):
    """The two directions do not starve or duplicate each other.

    A queued message and a finished child both wait for the Chat, then run in
    FIFO order: each one reaches the main Agent exactly once.
    """

    chat = _ChatTurnGate(tmp_path / "inbox2.json")
    first = await chat.inbox.enqueue(
        "tab", "local", "Local", ChatMessageCreate(message="first", call_id="call-first")
    )
    result = await _enqueue_child_result(chat, subagent_id="sub-2", turn_id="sub-turn-2")
    await chat.inbox.pump("tab")
    assert chat.delivered == []
    assert chat.inbox.messages[first.message_id].state == "waiting"
    # The leader's failed submission ends this pump pass: the child is still
    # queued behind it, which is a queue position rather than a failure.
    assert chat.inbox.messages[result.message_id].state == "queued"

    chat.busy = False
    chat.inbox.note_runtime_ready("tab")
    await chat.inbox.pump("tab")
    await chat.inbox.pump("tab")
    assert chat.delivered == ["call-first", "subagent-result:sub-2:sub-turn-2"]
    assert chat.inbox.messages[result.message_id].state == "accepted"
    await chat.inbox.stop()


def _scheduled_envelope(tab_id: str, run_id: str, turn_id: str) -> ChatMessageEnvelope:
    now = utc_now()
    return ChatMessageEnvelope(
        message_id=run_id,
        call_id=run_id,
        tab_id=tab_id,
        turn_id=turn_id,
        state="queued",
        created_at=now,
        updated_at=now,
        status_url="",
        principal="scheduler",
        actor="scheduler",
        incarnation="",
        fingerprint=run_id,
        message=f"[Scheduled Task] {run_id}",
        sequence=0,
        scheduled_run_id=run_id,
        scheduled_task_id=f"task-{run_id}",
        turn_metadata={"origin": "scheduled_task"},
    )


@pytest.mark.asyncio
async def test_due_scheduled_head_passes_an_accepted_turn_only_on_an_open_boundary(tmp_path):
    """A second due timer may share a tree that already handed over its reply.

    The first timer's turn stays ``accepted`` for the whole life of the tree, so
    the FIFO head used to park behind it until every native child settled. Once
    the runtime reports the idle-root boundary the due occurrence is probed again
    — and only then: with the boundary closed it keeps waiting.
    """
    h = Harness(tmp_path / "store.json")
    boundary: dict[str, bool] = {"open": False}

    async def probe(tab_id: str) -> bool:
        assert tab_id == "tab"
        return boundary["open"]

    h.inbox.scheduled_boundary_open = probe

    first = h.inbox.admit_scheduled(_scheduled_envelope("tab", "run-1", "scheduled-run-1"))
    await h.inbox.pump("tab")
    assert h.inbox.messages[first.message_id].state == "accepted"
    assert h.calls == ["run-1"]

    # A second due occurrence queues behind the accepted turn: closed boundary.
    second = h.inbox.admit_scheduled(_scheduled_envelope("tab", "run-2", "scheduled-run-2"))
    await h.inbox.pump("tab")
    assert h.inbox.messages[second.message_id].state == "queued"
    assert h.calls == ["run-1"]

    # The tree delivered its root reply and only waits on native children.
    boundary["open"] = True
    await h.inbox.pump("tab")
    assert h.inbox.messages[second.message_id].state == "accepted"
    assert h.calls == ["run-1", "run-2"]

    # An ordinary message never takes the boundary.
    boundary["open"] = True
    from claude_hub.models.chat_message import ChatMessageCreate

    ordinary = await h.inbox.enqueue(
        "tab", "actor", "actor", ChatMessageCreate(message="also this", call_id="ordinary-1")
    )
    await h.inbox.pump("tab")
    # It stays queued behind the accepted turns instead of taking their lane.
    assert h.inbox.messages[ordinary.message_id].state == "queued"
    assert h.inbox.messages[ordinary.message_id].waiting_reason is None
    assert h.calls == ["run-1", "run-2"]
    h.inbox.scheduled_boundary_open = None


@pytest.mark.asyncio
async def test_due_scheduled_head_is_not_starved_by_waiting_subagent_result_on_open_boundary(
    tmp_path,
):
    """On an open idle-root boundary, probe the waiting scheduled head before yielding.

    When an accepted turn owns the open tree and ``pending`` holds a waiting
    scheduled head ``m1`` followed by a waiting non-injectable
    ``subagent_result`` ``m2``, ``pump`` must try ``m1`` first instead of
    jumping straight to ``m2`` and starving ``m1``. If ``m1`` itself parks,
    ``pump`` still yields to ``m2`` in the same pass without looping.
    """
    h = Harness(tmp_path / "store.json")
    boundary: dict[str, bool] = {"open": False}
    non_injectable_ids: set[str] = set()
    prepare_reason: dict[str, str | None] = {"value": None}

    async def probe(tab_id: str) -> bool:
        assert tab_id == "tab"
        return boundary["open"]

    async def prepare(item: ChatMessageEnvelope) -> str | None:
        return prepare_reason["value"]

    orig_submit = h.inbox.submit

    async def submit(item: ChatMessageEnvelope, before) -> None:
        if item.call_id in non_injectable_ids:
            raise InboxError(409, "Waiting for the current Chat turn")
        await orig_submit(item, before)

    h.inbox.submit = submit
    h.inbox.scheduled_boundary_open = probe
    h.inbox.scheduled_prepare = prepare

    # 1. Accept an initial turn on the open tree.
    first = h.inbox.admit_scheduled(_scheduled_envelope("tab", "run-0", "scheduled-run-0"))
    await h.inbox.pump("tab")
    assert h.inbox.messages[first.message_id].state == "accepted"

    # 2. Enqueue scheduled head m1 (parked as waiting) and non-injectable m2 behind it.
    m1 = h.inbox.admit_scheduled(_scheduled_envelope("tab", "run-1", "scheduled-run-1"))
    h.inbox._change(m1.message_id, "waiting", "waiting for the current Chat response")
    m2 = await h.inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-1",
        subagent_name="helper",
        turn_id="sub-1",
        source_tab_id=None,
        call_id="sub-result-1",
        message="helper finished",
        label="Sub-agent result: helper",
        status="completed",
    )
    non_injectable_ids.add(m2.call_id)
    await h.inbox.pump("tab")
    # Boundary closed: m1 stays waiting, m2 was probed and parked as waiting.
    assert h.inbox.messages[m1.message_id].state == "waiting"
    assert h.inbox.messages[m2.message_id].state == "waiting"
    assert h.calls == ["run-0"]

    # 3. Open the idle-root boundary: pump MUST try scheduled head m1 first!
    boundary["open"] = True
    await h.inbox.pump("tab")
    assert h.inbox.messages[m1.message_id].state == "accepted"
    assert h.inbox.messages[m2.message_id].state == "waiting"
    assert h.calls == ["run-0", "run-1"]

    # 4. When a waiting scheduled head m3 itself parks on an open boundary,
    #    pump yields to the subagent_result m2 behind it in the same pass.
    m3 = h.inbox.admit_scheduled(_scheduled_envelope("tab", "run-2", "scheduled-run-2"))
    # Give m3 an earlier sequence than m2 so m3 is head ahead of m2.
    h.inbox.messages[m3.message_id].sequence = h.inbox.messages[m2.message_id].sequence - 1
    h.inbox._change(m3.message_id, "waiting", "waiting for the current Chat response")
    prepare_reason["value"] = "waiting for the active Goal"
    non_injectable_ids.discard(m2.call_id)
    await h.inbox.pump("tab")
    assert h.inbox.messages[m3.message_id].state == "waiting"
    assert h.inbox.messages[m3.message_id].waiting_reason == "waiting for the active Goal"
    assert h.inbox.messages[m2.message_id].state == "accepted"
    assert h.calls == ["run-0", "run-1", "sub-result-1"]

    # 5. If both m3 and a new non-injectable m4 park on an open boundary, pump
    #    returns cleanly without looping.
    m4 = await h.inbox.enqueue_subagent_result(
        "tab",
        subagent_id="sa-2",
        subagent_name="helper-2",
        turn_id="sub-2",
        source_tab_id=None,
        call_id="sub-result-2",
        message="helper 2 finished",
        label="Sub-agent result: helper-2",
        status="completed",
    )
    non_injectable_ids.add(m4.call_id)
    await h.inbox.pump("tab")
    assert h.inbox.messages[m3.message_id].state == "waiting"
    assert h.inbox.messages[m4.message_id].state == "waiting"
    await h.inbox.stop()
