"""Cross-regression: timeout salvage lifecycle x parent wakeup coalescing.

Contract under test (two independently reviewed features that meet here):

* A subagent turn that hits its activity-aware deadline keeps a bounded salvage
  summary, stays resumable for a retention lease, and reports ``delivered`` as
  soon as the parent Chat's inbox receipt advances (the timeout lifecycle).
* The parent Chat delivers finished child results through bounded, coalesced,
  atomically split ``subagent_result`` envelopes and a shared receipt contract
  (the inbox wakeup path).

Both must hold at the same time: a salvaged timeout result has to survive
coalescing with a sibling result with its evidence and ``Full output`` pointer
intact, its receipt projection has to read the coalesced receipt, and neither
path may disturb the other's lease or delivery bookkeeping.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from claude_hub.api.routes.agent_stream import messages as messages_module
from claude_hub.models.chat_message import ChatMessageEnvelope
from claude_hub.models.schemas import AgentType
from claude_hub.models.subagent import (
    Subagent,
    SubagentCreate,
    SubagentSalvageDigest,
    SubagentSalvageGitState,
    SubagentSalvageToolStep,
    SubagentSummary,
    SubagentTurn,
    SubagentTurnCreate,
    SubagentTurnStatus,
)
from claude_hub.services import subagent_parent_notify as notify
from claude_hub.services import subagents as subagents_module
from claude_hub.services.chat_message_inbox import (
    ChatMessageInbox,
    InboxEvidence,
    InboxTarget,
)
from claude_hub.services.subagents import SubagentService
from tests.test_subagents import FakeChats

TS = datetime(2026, 12, 14, tzinfo=timezone.utc)
SALVAGE_HEAD = "Progress recovered at timeout:"


def _salvage(*, oversized: bool = False) -> SubagentSalvageDigest:
    return SubagentSalvageDigest(
        tool_calls_total=7,
        tool_calls_failed=1,
        stream_events_read=42,
        effective_timeout_seconds=2400,
        initial_timeout_seconds=1800,
        renewal_count=2,
        wind_down_issued=True,
        elapsed_seconds=2400,
        recent_tools=[
            SubagentSalvageToolStep(
                name="exec_command",
                target="pytest -q tests/test_agent_stream.py",
                status="completed",
                preview="38 passed" + (" x" * 1_200 if oversized else ""),
            )
        ],
        inflight_tools=[
            SubagentSalvageToolStep(
                name="exec_command", target="pytest -q tests/b.py", status="running"
            )
        ],
        last_assistant_text="Half the call sites are migrated; next is the API layer.",
        git_state=SubagentSalvageGitState(branch="feat/x", dirty_count=2, dirty_files=["M a.py"]),
    )


def _timeout_record(message_id: str, *, oversized: bool = False) -> tuple[Subagent, SubagentTurn]:
    """A timed-out, still-resumable subagent whose error text carries the salvage."""
    from claude_hub.services.subagent_salvage import format_timeout_error

    record = Subagent(
        id="sa-timeout",
        name="worker-timeout",
        agent_type=AgentType.CODEX,
        cwd="/repo",
        created_at=TS,
        parent_tab_id="tab-timeout",
        turns=[],
    )
    turn = SubagentTurn(
        turn_id="t-timeout",
        status=SubagentTurnStatus.TIMEOUT,
        started_at=TS,
        completed_at=TS,
        timeout_seconds=2400,
        initial_timeout_seconds=1800,
        renewal_count=2,
        wind_down_issued=True,
        salvage=_salvage(oversized=oversized),
        parent_notify_status="queued",
        parent_notify_message_id=message_id,
        notify_parent="auto",
    )
    turn.error = format_timeout_error(record, turn)
    record.turns.append(turn)
    # The retention lease keeps the Chat hot for one follow-up turn.
    record.retain_until = TS + timedelta(minutes=30)
    return record, turn


def _inbox(tmp_path: Path, submitted: list[ChatMessageEnvelope]) -> ChatMessageInbox:
    async def fake_submit(item: ChatMessageEnvelope, before_delivery: Callable[[], None]) -> None:
        before_delivery()
        submitted.append(item)

    async def fake_evidence(item: ChatMessageEnvelope) -> InboxEvidence:
        return InboxEvidence(state="completed")

    return ChatMessageInbox(
        tmp_path / "inbox.json",
        lambda tab_id: InboxTarget(incarnation="inc-1", conversation_id="conv-1"),
        fake_submit,
        fake_evidence,
    )


def test_salvaged_timeout_wakeup_keeps_evidence_budget_and_pointer() -> None:
    """The single-result wakeup carries salvage evidence, budget facts and the pointer."""
    record, turn = _timeout_record("msg-timeout")
    message = notify.format_parent_wakeup_message(record, turn)

    assert "Status: timeout" in message
    assert "Turn: t-timeout" in message
    assert SALVAGE_HEAD in message
    assert "renewed 2x while active" in message
    assert "asked to wrap up before the deadline" in message
    assert "7 tool call(s), 1 failed" in message
    assert "38 passed" in message
    # Within budget the body passes through losslessly; the on-demand pointer is
    # the generic closing instruction, so nothing is truncated away.
    assert "…" not in message
    assert "claude-hub agent result <id> <turn_id>" in message
    assert len(message.encode("utf-8")) <= notify._WAKEUP_HARD_MAX_BYTES

    # A body past the hard budget truncates, and truncation keeps a literal pointer.
    big_record, big_turn = _timeout_record("msg-big", oversized=True)
    big = notify.format_parent_wakeup_message(big_record, big_turn)
    assert "Full output: claude-hub agent result sa-timeout t-timeout" in big
    assert len(big.encode("utf-8")) <= notify._WAKEUP_HARD_MAX_BYTES


async def test_timeout_salvage_coalesces_with_a_sibling_and_projects_delivered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A salvaged timeout result merges into one batch and still reports delivered."""
    submitted: list[ChatMessageEnvelope] = []
    inbox = _inbox(tmp_path, submitted)
    # Oversized salvage forces a truncation pointer, which must survive coalescing.
    timeout_record, timeout_turn = _timeout_record("pending", oversized=True)
    first = await inbox.enqueue_subagent_result(
        "tab-timeout",
        subagent_id="sa-timeout",
        subagent_name="worker-timeout",
        turn_id="t-timeout",
        source_tab_id=None,
        call_id="call-timeout",
        message=notify.format_parent_wakeup_message(timeout_record, timeout_turn),
        label="Sub-agent result: worker-timeout",
        status="timeout",
        provider="codex",
        model="gpt-5.4",
    )
    timeout_turn.parent_notify_message_id = first.message_id
    monkeypatch.setattr(messages_module, "_inbox", inbox, raising=False)
    # Simulate the head envelope being mid-dispatch so the sibling arrives as its
    # own envelope and pump-time coalescing (not enqueue-time merging) is exercised.
    inbox.messages[first.message_id].state = "dispatching"
    sibling_record = Subagent(
        id="sa-sibling",
        name="worker-sibling",
        agent_type=AgentType.CODEX,
        cwd="/repo",
        created_at=TS,
        parent_tab_id="tab-timeout",
        turns=[
            SubagentTurn(
                turn_id="t-sibling",
                status=SubagentTurnStatus.COMPLETED,
                started_at=TS,
                completed_at=TS,
                timeout_seconds=1800,
                final_text="Sibling finished the docs pass.",
                parent_notify_status="queued",
                parent_notify_message_id="pending",
                notify_parent="auto",
            )
        ],
    )
    second = await inbox.enqueue_subagent_result(
        "tab-timeout",
        subagent_id="sa-sibling",
        subagent_name="worker-sibling",
        turn_id="t-sibling",
        source_tab_id=None,
        call_id="call-sibling",
        message=notify.format_parent_wakeup_message(sibling_record, sibling_record.turns[0]),
        label="Sub-agent result: worker-sibling",
        status="completed",
        provider="codex",
        model="gpt-5.4",
    )
    sibling_record.turns[0].parent_notify_message_id = second.message_id
    assert second.message_id != first.message_id
    inbox.messages[first.message_id].state = "waiting"
    monkeypatch.setattr(
        subagents_module,
        "_service",
        SimpleNamespace(
            _shutting_down=False,
            _subagents={timeout_record.id: timeout_record, sibling_record.id: sibling_record},
        ),
    )

    await inbox.pump("tab-timeout")

    assert len(submitted) == 1
    batch = submitted[0].message
    assert "[Hub Sub-agent Results (2)]" in batch
    # Both entries survive the merge under their own header block.
    assert "--- [1/2] sa-timeout (worker-timeout) | timeout" in batch
    assert "turn t-timeout ---" in batch
    assert "--- [2/2] sa-sibling (worker-sibling) | completed" in batch
    assert "turn t-sibling ---" in batch
    # The truncated timeout entry keeps its literal on-demand pointer.
    assert "Full output: claude-hub agent result sa-timeout t-timeout" in batch
    # Salvage evidence and budget facts are preserved, not stripped as boilerplate.
    assert SALVAGE_HEAD in batch
    assert "renewed 2x while active" in batch
    assert "Sibling finished the docs pass." in batch
    # Per-entry closing instructions are replaced by the single batch instruction.
    assert "Treat this handoff as async evidence" not in batch
    assert batch.count("Treat these handoffs as async evidence") == 1
    assert len(batch.encode("utf-8")) <= notify._WAKEUP_HARD_MAX_BYTES

    # The absorbed envelope is cancelled and both records point at the survivor.
    assert inbox.messages[second.message_id].state == "cancelled"
    assert sibling_record.turns[0].parent_notify_message_id == first.message_id
    assert timeout_turn.parent_notify_message_id == first.message_id
    # An accepted receipt already counts as delivered; completion keeps it delivered.
    assert inbox.messages[first.message_id].state in {"accepted", "completed"}

    # Projection reads the coalesced receipt, so the parent is no longer "queued".
    assert notify.effective_parent_notify_status(timeout_turn) == ("delivered", None)
    inbox.messages[first.message_id].state = "completed"
    assert notify.effective_parent_notify_status(timeout_turn) == ("delivered", None)
    assert notify.project_summary(SubagentSummary.of(timeout_record)).parent_notify_status == (
        "delivered"
    )
    assert "sa-timeout" not in notify.format_sibling_subagent_status("tab-timeout")

    # Delivery bookkeeping never touches the independent hot-resume lease.
    assert timeout_record.retain_until == TS + timedelta(minutes=30)
    assert timeout_record.closed is False


def test_oversized_salvage_batch_keeps_every_pointer_within_the_byte_ceiling() -> None:
    """A large salvaged result is bounded per entry without losing any pointer."""
    entries: list[dict[str, Any]] = [
        {
            "subagent_id": "sa-timeout",
            "subagent_name": "worker-timeout",
            "subagent_turn_id": "t-timeout",
            "status": "timeout",
            "provider": "codex",
            "model": "gpt-5.4",
            "message": notify.format_parent_wakeup_message(
                *_timeout_record("msg-timeout", oversized=True)
            ),
        }
    ]
    for idx in range(1, 7):
        entries.append(
            {
                "subagent_id": f"sa-sib-{idx}",
                "subagent_name": f"worker-{idx}",
                "subagent_turn_id": f"t-sib-{idx}",
                "status": "completed",
                "provider": "codex",
                "model": "gpt-5.4",
                "message": (f"第 {idx} 路完成：" + "回归与日志比对结论已归档。" * 120),
            }
        )

    combined, label, included = notify.format_coalesced_subagent_wakeup_bounded(entries)

    assert len(combined.encode("utf-8")) <= notify._WAKEUP_HARD_MAX_BYTES
    assert included == list(range(len(entries)))
    assert "[Hub Sub-agent Results (7)]" in combined
    assert "Sub-agent results (7):" in label
    # The salvaged entry keeps its evidence and the pointer it earned by truncating.
    assert SALVAGE_HEAD in combined
    assert "Full output: claude-hub agent result sa-timeout t-timeout" in combined
    for entry in entries:
        assert f"turn {entry['subagent_turn_id']} ---" in combined


async def test_service_timeout_notification_coalesces_with_a_queued_sibling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real timeout lifecycle feeds the real inbox: one batch, delivered, still resumable."""
    submitted: list[ChatMessageEnvelope] = []
    inbox = _inbox(tmp_path, submitted)

    async def notify_parent_tab(tab_id: str, **kwargs: Any) -> str:
        receipt = await inbox.enqueue_subagent_result(tab_id, **kwargs)
        return receipt.message_id

    chats = FakeChats()
    chats.add_tab("parent", cwd=str(tmp_path))

    async def never(tab_id: str, text: str, turn_id: str, timeout: float) -> str:
        await asyncio.Event().wait()
        return ""

    async def collect(record: Any, turn: Any, turn_ids: Any) -> SubagentSalvageDigest:
        return _salvage()

    chats.behavior = never
    runtime = chats.runtime()
    runtime.notify_parent_tab = notify_parent_tab
    runtime.collect_salvage = collect

    service = SubagentService(
        tmp_path / "subagents.json",
        runtime,
        archive_grace_seconds=0,
        timeout_retention_seconds=300,
    )
    await service.start()
    monkeypatch.setattr(subagents_module, "_service", service)
    monkeypatch.setattr(messages_module, "_inbox", inbox, raising=False)
    try:
        # A sibling result is already queued for the same parent Chat.
        await inbox.enqueue_subagent_result(
            "parent",
            subagent_id="sa-sib",
            subagent_name="worker-sib",
            turn_id="t-sib",
            source_tab_id=None,
            call_id="call-sib",
            message=(
                "[Hub Sub-agent Result]\nSubagent: sa-sib\nName: worker-sib\nTurn: t-sib\n"
                "Status: completed\n\nConclusion: Sibling docs pass done\n"
                "Full output: claude-hub agent result sa-sib t-sib"
            ),
            label="Sub-agent result: worker-sib",
            status="completed",
        )

        record, turn = await service.create(
            SubagentCreate(
                agent_type=AgentType.CODEX,
                prompt="migrate the call sites",
                parent_tab_id="parent",
                timeout_seconds=0.1,
                notify_parent="auto",
            )
        )
        await service.wait_turn(record.id, turn.turn_id, 5)
        assert turn.status == SubagentTurnStatus.TIMEOUT
        for _ in range(300):
            if turn.parent_notify_status == "queued":
                break
            await asyncio.sleep(0.01)
        assert turn.parent_notify_status == "queued"
        assert turn.parent_notify_message_id

        await inbox.pump("parent")

        assert len(submitted) == 1
        batch = submitted[0].message
        assert "[Hub Sub-agent Results (2)]" in batch
        assert SALVAGE_HEAD in batch
        assert "7 tool call(s), 1 failed" in batch
        assert f"turn {turn.turn_id} ---" in batch
        assert "turn t-sib ---" in batch
        assert "Full output: claude-hub agent result sa-sib t-sib" in batch
        # The timeout receipt is the batch receipt, so delivery is already visible.
        assert notify.effective_parent_notify_status(turn) == ("delivered", None)

        # Still within its lease: a hot resume finishes the same task in the same Chat.
        chats.behavior = FakeChats.answer
        resumed, resumed_turn = await service.send(
            record.id, SubagentTurnCreate(prompt="finish the migration")
        )
        assert resumed.retain_until is None
        await service.wait_turn(resumed.id, resumed_turn.turn_id, 5)
        assert resumed_turn.status == SubagentTurnStatus.COMPLETED
    finally:
        await service.stop()
