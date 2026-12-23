"""Deny with reason on the transport Slack approval card.

The card keeps its one-click Deny exactly as it was; a request that takes a reason
also gets a Deny with reason button, whose modal denies the call with the typed
reason. The reason is checked as the dashboard's is, the presser as a Deny press
is, and the ``TurnDriver`` sends it with the reject only to a request that takes
one. Real reserved ``SlackApprovalDecider`` prompts are decided here.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from slack_interactions_coverage_helpers import _mock_aiohttp_fixture  # noqa: F401
from slack_interactions_coverage_helpers import _restore_module_globals  # noqa: F401
from slack_interactions_coverage_helpers import orch_fixture  # noqa: F401
from slack_interactions_coverage_helpers import sel_log_fixture  # noqa: F401
from slack_interactions_coverage_helpers import _action_payload

from kiro_crew.acp.types import EVENT_COMPLETE, EVENT_PERMISSION_REQUEST, AcpEvent
from kiro_crew.deny_notice import decider_reject_kwargs, person_reject_kwargs
from kiro_crew.messaging import APPROVAL_INTERACTIVE, TurnDriver
from kiro_crew.messaging.renderer import Renderer
from kiro_crew.messaging.transport import TransportCapabilities
from kiro_crew.rejection_reason import REJECTION_REASON_MAX_CHARS
from kiro_crew.slack import interactions as ix
from kiro_crew.slack.approval_reason import (
    DENY_REASON_CALLBACK_ID,
    REASON_ACTION_ID,
    REASON_BLOCK_ID,
    TOOL_DENY_REASON_ACTION_PREFIX,
    deny_reason_modal,
    keep_person_reason,
)
from kiro_crew.slack.renderer import (
    TOOL_APPROVE_ACTION_PREFIX,
    TOOL_DENY_ACTION_PREFIX,
    TOOL_TRUST_ACTION_PREFIX,
    SlackApprovalDecider,
    build_approval_blocks,
)
from kiro_crew.testing.wait import await_until

#: The transport card's buttons as they were before Deny with reason existed.
_ORIGINAL_ACTIONS = {
    "type": "actions",
    "elements": [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Approve"},
            "style": "primary",
            "action_id": f"{TOOL_APPROVE_ACTION_PREFIX}sess1:7",
            "value": "sess1:7|n1",
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Trust session"},
            "action_id": f"{TOOL_TRUST_ACTION_PREFIX}sess1:7",
            "value": "sess1:7|n1",
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Deny"},
            "style": "danger",
            "action_id": f"{TOOL_DENY_ACTION_PREFIX}sess1:7",
            "value": "sess1:7|n1",
        },
    ],
}


class TestCardButtons:
    def test_a_request_without_a_reason_keeps_the_card_byte_for_byte(self) -> None:
        blocks = build_approval_blocks("Running: ls", 7, "sess1", "n1")
        assert json.dumps(blocks[-1]) == json.dumps(_ORIGINAL_ACTIONS)

    def test_a_request_that_takes_a_reason_adds_deny_with_reason_last(self) -> None:
        actions = build_approval_blocks("Running: ls", 7, "sess1", "n1", takes_reason=True)[-1]
        assert actions["elements"][:3] == _ORIGINAL_ACTIONS["elements"]
        extra = actions["elements"][3]
        assert extra["text"]["text"] == "Deny with reason"
        assert extra["action_id"] == f"{TOOL_DENY_REASON_ACTION_PREFIX}sess1:7"
        assert extra["value"] == "sess1:7|n1"
        # Never routed as a plain Deny by the transport branch's prefix test.
        assert not extra["action_id"].startswith(TOOL_DENY_ACTION_PREFIX)

    def test_the_modal_box_holds_at_most_the_reason_cap(self) -> None:
        modal = deny_reason_modal("sess1:7|n1", channel="C1", message_ts="m1", thread_ts="t1")
        assert modal["callback_id"] == DENY_REASON_CALLBACK_ID
        element = modal["blocks"][0]["element"]
        assert element["max_length"] == REJECTION_REASON_MAX_CHARS
        assert json.loads(modal["private_metadata"]) == {
            "token": "sess1:7|n1",
            "channel": "C1",
            "ts": "m1",
            "thread": "t1",
        }


def _prompt(session_key: str, rid: str, requester: str = "") -> tuple[Any, str, asyncio.Task]:
    dec = SlackApprovalDecider(session_key, requester=requester)
    nonce = dec.reserve(rid)
    waiter = asyncio.ensure_future(dec(SimpleNamespace(request_id=rid)))
    return dec, nonce, waiter


def _submission(token: str, reason: Any, user: str = "U1") -> dict[str, Any]:
    view = deny_reason_modal(token, channel="C1", message_ts="m1", thread_ts="t1")
    view["state"] = {"values": {REASON_BLOCK_ID: {REASON_ACTION_ID: {"value": reason}}}}
    return {"type": "view_submission", "user": {"id": user}, "view": view}


class TestDenyWithReason:
    @pytest.fixture(autouse=True)
    def _registry(self, _floor_monkeypatch: pytest.MonkeyPatch) -> None:
        _floor_monkeypatch.setattr(SlackApprovalDecider, "_REGISTRY", {})
        _floor_monkeypatch.setattr(SlackApprovalDecider, "_NONCES", {})
        _floor_monkeypatch.setattr(SlackApprovalDecider, "_AWAITED", set())

    @pytest.mark.asyncio
    async def test_the_press_opens_the_modal_for_a_live_prompt(self, orch: MagicMock) -> None:
        orch.slack.views_open = AsyncMock()
        dec, nonce, waiter = _prompt("sess1", "7")
        payload = _action_payload(f"{TOOL_DENY_REASON_ACTION_PREFIX}sess1:7", f"sess1:7|{nonce}")
        payload["trigger_id"] = "trig1"
        await ix.dispatch(payload)
        trigger, view = orch.slack.views_open.await_args.args
        assert trigger == "trig1"
        assert json.loads(view["private_metadata"])["token"] == f"sess1:7|{nonce}"
        # Opening the modal decides nothing: the prompt still waits.
        assert not waiter.done()
        waiter.cancel()

    @pytest.mark.asyncio
    async def test_submit_denies_and_hands_the_reason_to_the_reject_once(
        self, orch: MagicMock, sel_log: MagicMock
    ) -> None:
        dec, nonce, waiter = _prompt("sess1", "7")
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "  use the staging bucket  "))
        assert await await_until(waiter) is False
        event = SimpleNamespace(request_id="7", takes_rejection_reason=True)
        assert decider_reject_kwargs(event, dec) == {"reason": "use the staging bucket"}
        # Handed over once: a later reject of the same id carries nothing.
        assert decider_reject_kwargs(event, dec) == {}
        assert orch.slack.update_message.await_args.kwargs["text"] == "🚫 Denied"
        audit = sel_log.log_api_access.call_args.kwargs
        assert (audit["outcome"], audit["resources"]) == (
            "denied",
            "approval_key=sess1:7 with_reason=1",
        )

    @pytest.mark.asyncio
    async def test_a_reason_over_the_cap_is_refused_and_the_prompt_keeps_waiting(
        self, orch: MagicMock
    ) -> None:
        dec, nonce, waiter = _prompt("sess1", "7")
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "r" * (REJECTION_REASON_MAX_CHARS + 1)))
        assert not waiter.done()
        assert dec.take_person_reason("7") == ""
        orch.slack.update_message.assert_not_awaited()
        waiter.cancel()

    @pytest.mark.asyncio
    async def test_a_shared_user_cannot_deny_someone_elses_prompt_with_a_reason(
        self, orch: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ix, "is_shared_listed", lambda uid: uid == "U2")
        monkeypatch.setattr(ix, "is_shared_user", lambda uid: uid == "U2")
        dec, nonce, waiter = _prompt("sess1", "7", requester="U3")
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "no", user="U2"))
        assert not waiter.done()
        assert dec.take_person_reason("7") == ""
        waiter.cancel()

    @pytest.mark.asyncio
    async def test_a_stale_modal_keeps_no_reason(self, orch: MagicMock) -> None:
        dec, nonce, waiter = _prompt("sess1", "7")
        await ix.dispatch(_submission("sess1:7|not-the-nonce", "too late"))
        assert not waiter.done()
        assert dec.take_person_reason("7") == ""
        orch.slack.update_message.assert_not_awaited()
        waiter.cancel()

    @pytest.mark.asyncio
    async def test_a_submit_after_another_answer_leaves_that_answer_on_the_card(
        self, orch: MagicMock, sel_log: MagicMock
    ) -> None:
        dec, nonce, waiter = _prompt("sess1", "7")
        # Someone approved while the modal was open.
        assert SlackApprovalDecider.resolve_global("sess1:7", True, nonce=nonce)
        assert await await_until(waiter) is True
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "too late"))
        assert dec.take_person_reason("7") == ""
        orch.slack.update_message.assert_not_awaited()
        channel, user, text = orch.slack.post_ephemeral.await_args.args
        assert (channel, user, text) == ("C1", "U1", ix.APPROVAL_NOT_WAITING_TEXT)
        assert sel_log.log_api_access.call_args.kwargs["outcome"] == "expired"

    @pytest.mark.asyncio
    async def test_a_losing_submit_leaves_the_winners_reason(self, orch: MagicMock) -> None:
        dec, nonce, waiter = _prompt("sess1", "7")
        token = f"sess1:7|{nonce}"
        # Two open modals for one prompt, both submitted before the wait resumes.
        await asyncio.gather(
            ix.dispatch(_submission(token, "use the staging bucket")),
            ix.dispatch(_submission(token, "something else", user="U2")),
        )
        assert await await_until(waiter) is False
        event = SimpleNamespace(request_id="7", takes_rejection_reason=True)
        assert decider_reject_kwargs(event, dec) == {"reason": "use the staging bucket"}

    @pytest.mark.asyncio
    async def test_a_channels_policy_that_now_refuses_slack_keeps_the_words_out(
        self, orch: MagicMock, sel_log: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ix, "channel_inbound_permitted", AsyncMock(return_value=False))
        dec, nonce, waiter = _prompt("sess1", "7")
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "use the staging bucket"))
        # Still a Deny, as a Deny press is under the policy, with no reason.
        assert await await_until(waiter) is False
        event = SimpleNamespace(request_id="7", takes_rejection_reason=True)
        assert decider_reject_kwargs(event, dec) == {}
        assert sel_log.log_api_access.call_args.kwargs["resources"] == (
            "approval_key=sess1:7 with_reason=dropped_channels_policy"
        )

    @pytest.mark.asyncio
    async def test_a_shared_user_opens_the_modal_on_their_own_prompt(
        self, orch: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orch.slack.views_open = AsyncMock()
        monkeypatch.setattr(ix, "is_allowed_user", lambda uid: False)
        monkeypatch.setattr(ix, "is_shared_listed", lambda uid: uid == "U2")
        monkeypatch.setattr(ix, "is_shared_user", lambda uid: uid == "U2")
        dec, nonce, waiter = _prompt("sess1", "7", requester="U2")
        payload = _action_payload(
            f"{TOOL_DENY_REASON_ACTION_PREFIX}sess1:7", f"sess1:7|{nonce}", user={"id": "U2"}
        )
        payload["trigger_id"] = "trig1"
        await ix.dispatch(payload)
        orch.slack.views_open.assert_awaited_once()
        assert not waiter.done()
        waiter.cancel()

    @pytest.mark.asyncio
    async def test_the_owners_reason_on_a_shared_users_turn_sends_its_prompts_to_the_owner(
        self, orch: MagicMock
    ) -> None:
        dec, nonce, waiter = _prompt("sess1", "7", requester="U3")
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "not this file"))
        assert await await_until(waiter) is False
        assert dec.requester == ""

    @pytest.mark.asyncio
    async def test_a_shared_requester_refused_in_the_cards_channel_cannot_submit(
        self, orch: MagicMock, sel_log: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.slack.code_channels import routing

        monkeypatch.setattr(ix, "is_allowed_user", lambda uid: False)
        monkeypatch.setattr(ix, "is_shared_listed", lambda uid: uid == "U2")
        monkeypatch.setattr(ix, "is_shared_user", lambda uid: uid == "U2")
        # The card's channel became a code channel, or its binding was revoked, while
        # the modal was open: a press there is refused, and so is the submit.
        monkeypatch.setattr(routing, "shared_user_refused_here", AsyncMock(return_value=True))
        told = AsyncMock()
        monkeypatch.setattr(routing, "tell_owner_only", told)
        dec, nonce, waiter = _prompt("sess1", "7", requester="U2")
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "use the staging bucket", user="U2"))
        assert not waiter.done()
        assert dec.take_person_reason("7") == ""
        told.assert_awaited_once_with(orch.slack, "C1", "U2", throttle=False)
        assert sel_log.log_api_access.call_args.kwargs["error"] == "code channel is owner-only"
        waiter.cancel()

    @pytest.mark.asyncio
    async def test_a_shared_requester_is_told_when_the_owner_answered_first(
        self, orch: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ix, "is_allowed_user", lambda uid: False)
        monkeypatch.setattr(ix, "is_shared_listed", lambda uid: uid == "U2")
        monkeypatch.setattr(ix, "is_shared_user", lambda uid: uid == "U2")
        dec, nonce, waiter = _prompt("sess1", "7", requester="U2")
        # The owner approved while the requester typed: the wait is over, and gone.
        assert SlackApprovalDecider.resolve_global("sess1:7", True, nonce=nonce)
        assert await await_until(waiter) is True
        await ix.dispatch(_submission(f"sess1:7|{nonce}", "too late", user="U2"))
        assert dec.take_person_reason("7") == ""
        orch.slack.update_message.assert_not_awaited()
        orch.slack.post_ephemeral.assert_awaited_once_with(
            "C1", "U2", ix.APPROVAL_NOT_WAITING_TEXT, thread_ts="t1"
        )


class _Provider:
    def __init__(self, events: list[Any]) -> None:
        self._events = events
        self.rejected: list[tuple[Any, dict[str, Any]]] = []

    async def stream(self, message: str) -> Any:
        for ev in self._events:
            yield ev

    async def approve_tool(self, request_id: Any, *, always: bool = False) -> None:
        raise AssertionError("nothing is approved here")

    async def reject_tool(self, request_id: Any, **kwargs: Any) -> None:
        self.rejected.append((request_id, kwargs))


class _PressingRenderer(Renderer):
    """Draws nothing; on the prompt, a person denies it with *reason*, as the modal does."""

    def __init__(self, decider: SlackApprovalDecider, reason: str) -> None:
        super().__init__(TransportCapabilities())
        self.decider = decider
        self.reason = reason
        self.offered: list[bool] = []

    async def on_text_chunk(self, text: str) -> None:
        pass

    async def on_thinking(self, text: str) -> None:
        pass

    async def on_tool_call(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def on_tool_result(self, tool_call_id: str, tool_status: str) -> None:
        pass

    async def on_compaction(self, pct: float) -> None:
        pass

    async def on_steer_consumed(self, summary: str = "") -> None:
        pass

    async def on_prompt_choice(self, options: Any, request_id: Any, *args: Any) -> None:
        self.offered.append(self.prompt_takes_reason)
        nonce = self.decider.reserve(request_id)
        keep_person_reason(self.decider, request_id, self.reason)
        key = f"{self.decider.session_key}:{request_id}"
        assert SlackApprovalDecider.resolve_global(key, False, nonce=nonce)

    async def on_done(self, stop_reason: str = "") -> None:
        pass


class TestTheDriverSendsTheReason:
    @pytest.fixture(autouse=True)
    def _registry(self, _floor_monkeypatch: pytest.MonkeyPatch) -> None:
        _floor_monkeypatch.setattr(SlackApprovalDecider, "_REGISTRY", {})
        _floor_monkeypatch.setattr(SlackApprovalDecider, "_NONCES", {})
        _floor_monkeypatch.setattr(SlackApprovalDecider, "_AWAITED", set())

    async def _run(self, takes_reason: bool, reason: str) -> tuple[_Provider, _PressingRenderer]:
        ask = AcpEvent(
            kind=EVENT_PERMISSION_REQUEST,
            request_id="rq1",
            title="bash: rm -rf build",
            options=[{"id": "approve"}],
            takes_rejection_reason=takes_reason,
        )
        provider = _Provider([ask, AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn")])
        decider = SlackApprovalDecider("sess1")
        renderer = _PressingRenderer(decider, reason)
        await TurnDriver(
            provider, renderer, approval_mode=APPROVAL_INTERACTIVE, decider=decider
        ).run("hi")
        return provider, renderer

    @pytest.mark.asyncio
    async def test_a_request_that_takes_a_reason_is_offered_one_and_rejected_with_it(self) -> None:
        provider, renderer = await self._run(True, "build is shared, do not delete it")
        assert renderer.offered == [True]
        assert provider.rejected == [("rq1", {"reason": "build is shared, do not delete it"})]

    @pytest.mark.asyncio
    async def test_any_other_request_is_offered_none_and_gets_the_bare_reject(self) -> None:
        provider, renderer = await self._run(False, "build is shared, do not delete it")
        assert renderer.offered == [False]
        assert provider.rejected == [("rq1", {})]


class TestRejectKwargs:
    def test_a_persons_reason_goes_only_to_a_request_that_takes_one(self) -> None:
        takes = SimpleNamespace(request_id="1", takes_rejection_reason=True)
        bare = SimpleNamespace(request_id="1", takes_rejection_reason=False)
        assert person_reject_kwargs(takes, "why") == {"reason": "why"}
        assert person_reject_kwargs(bare, "why") == {}
        assert person_reject_kwargs(takes, "") == {}
        # A mock's truthy attribute is not taken for the capability.
        assert person_reject_kwargs(MagicMock(), "why") == {}

    def test_a_decider_without_a_reason_hand_off_gives_the_bare_reject(self) -> None:
        takes = SimpleNamespace(request_id="1", takes_rejection_reason=True)
        assert decider_reject_kwargs(takes, None) == {}
        assert decider_reject_kwargs(takes, SimpleNamespace()) == {}
        assert decider_reject_kwargs(takes, MagicMock()) == {}
