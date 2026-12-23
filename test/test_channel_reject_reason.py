"""A reason typed with Reject on a channel approval card reaches the model.

The approve endpoint takes the reason only with a rejection, refuses it (before
any side effect) when it is not text or is over the cap, and keeps it on the agent
just before it settles the pending Future. A press names its card, and one from a
card the agent has since replaced answers nothing. The stream task takes it with the Future
and sends it with the reject only to a request that takes one
(``AcpEvent.takes_rejection_reason``), and the card is told so in its meta. With no
reason, both sides behave as they did before.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kiro_crew.channel import _stream_task
from kiro_crew.dashboard.handlers_channel import api_channel_approve_agent
from kiro_crew.providers.base import EVENT_COMPLETE, EVENT_PERMISSION_REQUEST
from kiro_crew.rejection_reason import REJECTION_REASON_MAX_CHARS


def _pending_agent():
    agent = MagicMock()
    agent.id = "a1"
    agent.session_key = "channel:ch1:a1"
    agent._pending_approval_command = ""
    agent._rejection_reason = ""
    agent._approval_message_id = "m2"  # the card the stream task posted for this approval
    agent._trusted_commands = set()
    agent._approval_future = asyncio.get_running_loop().create_future()
    return agent


async def _approve(body: dict, agent):
    ch = MagicMock(id="ch1", members={"a1": agent}, trusted=False)
    request = MagicMock()
    request.match_info = {"id": "ch1", "aid": "a1"}
    request.json = AsyncMock(return_value=body)
    request.app = {"state": MagicMock()}
    with (
        patch(
            "kiro_crew.dashboard.handlers_channel._mgr",
            return_value=MagicMock(get=MagicMock(return_value=ch)),
        ),
        patch("kiro_crew.dashboard.handlers_channel.sel", return_value=MagicMock()),
    ):
        return await api_channel_approve_agent(request)


class TestApproveEndpoint:
    @pytest.mark.asyncio
    async def test_a_rejection_keeps_its_cleaned_reason_before_the_future_settles(self):
        agent = _pending_agent()
        seen: list[str] = []
        agent._approval_future.add_done_callback(lambda _f: seen.append(agent._rejection_reason))
        body = {"action": "rejected", "reason": "  list /var\u0007 instead ", "message_id": "m2"}
        resp = await _approve(body, agent)
        assert resp.status == 200
        assert agent._approval_future.result() == "rejected"
        # The waiter the settlement wakes runs after the endpoint returns, and finds it.
        await asyncio.sleep(0)
        assert seen == ["list /var instead"]

    @pytest.mark.asyncio
    async def test_a_rejection_with_no_reason_keeps_none(self):
        agent = _pending_agent()
        resp = await _approve({"action": "rejected"}, agent)
        assert resp.status == 200
        assert agent._approval_future.result() == "rejected"
        assert agent._rejection_reason == ""

    @pytest.mark.parametrize(
        "body",
        [
            {"action": "approved", "reason": "why"},
            {"action": "trust", "reason": "why"},
            {"action": "rejected", "reason": "r" * (REJECTION_REASON_MAX_CHARS + 1)},
            {"action": "rejected", "reason": ["not", "text"]},
        ],
        ids=["approve", "trust", "over-cap", "not-text"],
    )
    @pytest.mark.asyncio
    async def test_a_reason_it_cannot_send_is_refused_before_any_side_effect(self, body):
        agent = _pending_agent()
        resp = await _approve({**body, "message_id": "m2"}, agent)
        assert resp.status == 400
        assert json.loads(resp.body)["code"] == "invalid_rejection_reason"
        assert not agent._approval_future.done()
        assert agent._rejection_reason == ""

    @pytest.mark.parametrize(
        "body",
        [
            {"action": "rejected", "reason": "list /var instead", "message_id": "m1"},
            {"action": "rejected", "reason": "list /var instead"},
            {"action": "rejected", "message_id": "m1"},
            {"action": "approved", "message_id": "m1"},
            {"action": "trust_command", "pattern": "ls", "message_id": "m1"},
        ],
        ids=[
            "replaced-card-reason",
            "reason-naming-no-card",
            "replaced-card-reject",
            "replaced-card-approve",
            "replaced-card-trust-command",
        ],
    )
    @pytest.mark.asyncio
    async def test_a_press_from_a_card_that_was_replaced_answers_nothing(self, body):
        # Card m1 was answered and the agent then posted m2 for its next call: m1's
        # press, still open in another reader's view, must not settle m2's call.
        agent = _pending_agent()
        agent._pending_approval_command = "ls"
        resp = await _approve(body, agent)
        assert resp.status == 400
        assert json.loads(resp.body) == {
            "error": "no pending approval",
            "code": "approval_not_pending",
        }
        assert not agent._approval_future.done()
        assert agent._rejection_reason == ""
        assert agent._trusted_commands == set()

    @pytest.mark.asyncio
    async def test_a_press_naming_the_pending_card_answers_it(self):
        agent = _pending_agent()
        resp = await _approve({"action": "approved", "message_id": "m2"}, agent)
        assert resp.status == 200
        assert agent._approval_future.result() == "approved"


def _agent():
    return SimpleNamespace(
        id="a1",
        role="dev",
        agent_name="dev",
        session_key="channel:test",
        _approval_future=None,
        _trusted_commands=set(),
        _trusted_bases=set(),
        _pending_approval_command="",
        _rejection_reason="",
        _approval_message_id="",
    )


def _channel(agent, reason: str):
    """A channel whose approval post is answered as the endpoint answers a Reject."""
    ch = SimpleNamespace(id="c1", trusted=False, members={})

    async def _post(*_args, **kw):
        if kw.get("msg_type") == "approval" and not agent._approval_future.done():
            agent._rejection_reason = reason
            agent._approval_future.set_result("rejected")

    ch.post = AsyncMock(side_effect=_post)
    return ch


def _client(event):
    async def _stream(_message):
        for ev in (event, SimpleNamespace(kind=EVENT_COMPLETE)):
            yield ev

    return SimpleNamespace(stream=_stream, approve_tool=AsyncMock(), reject_tool=AsyncMock())


def _ask(takes_reason: bool):
    return SimpleNamespace(
        kind=EVENT_PERMISSION_REQUEST,
        text="",
        title="Read notes.txt",
        request_id=7,
        tool_input="",
        is_shell=False,
        tool_input_redacted=False,
        shell_command=None,
        takes_rejection_reason=takes_reason,
    )


async def _reject_with(reason: str, *, takes_reason: bool):
    agent = _agent()
    ch = _channel(agent, reason)
    client = _client(_ask(takes_reason))
    await _stream_task(agent, ch, client, "hi")
    (meta,) = [kw["meta"] for _a, kw in ch.post.call_args_list if kw.get("msg_type") == "approval"]
    return client.reject_tool, meta, agent


class TestStreamTask:
    @pytest.mark.asyncio
    async def test_the_reason_rides_the_reject_where_the_request_takes_one(self):
        reject, meta, agent = await _reject_with("read docs/ instead", takes_reason=True)
        reject.assert_awaited_once_with(7, reason="read docs/ instead")
        assert meta["rejection_reason_accepted"] == "1"
        assert agent._rejection_reason == ""

    @pytest.mark.asyncio
    async def test_a_request_that_takes_no_reason_keeps_the_bare_reject_and_meta(self):
        reject, meta, _agent_ = await _reject_with("read docs/ instead", takes_reason=False)
        reject.assert_awaited_once_with(7)
        assert "rejection_reason_accepted" not in meta

    @pytest.mark.asyncio
    async def test_an_empty_reason_is_the_bare_reject(self):
        reject, _meta, _agent_ = await _reject_with("", takes_reason=True)
        reject.assert_awaited_once_with(7)

    @pytest.mark.asyncio
    async def test_the_posted_card_names_the_pending_approval_until_it_settles(self):
        agent = _agent()
        ch = SimpleNamespace(id="c1", trusted=False, members={})
        seen: list[str] = []

        def _press():
            # A press reaches the endpoint only once the stream task yields.
            seen.append(agent._approval_message_id)
            agent._approval_future.set_result("rejected")

        async def _post(*_args, **kw):
            if kw.get("msg_type") == "approval":
                asyncio.get_running_loop().call_soon(_press)
                return SimpleNamespace(id="m7")
            return None

        ch.post = AsyncMock(side_effect=_post)
        await _stream_task(agent, ch, _client(_ask(True)), "hi")
        assert seen == ["m7"]
        assert agent._approval_message_id == ""
