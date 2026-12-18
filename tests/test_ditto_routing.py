"""Regression tests for the fork's host routing contract."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hermes_lark_streaming import controller
from hermes_lark_streaming import patching
from hermes_lark_streaming.patching import adapter, callbacks, gateway, hooks


@pytest.mark.parametrize('queued', [False, True])
@pytest.mark.parametrize('thread_id,card_ok', [(None, True), (None, False), ('omt_topic', False)])
async def test_spawn_followup_keeps_correlation_separate_from_host_route(monkeypatch, queued, thread_id, card_ok):
    producer_id = '["async_delegation","deleg_fixture",""]'
    source = SimpleNamespace(platform=SimpleNamespace(value='feishu'), chat_id='oc_fixture', thread_id=thread_id)
    event = SimpleNamespace(message_id=producer_id, internal=True, turn_origin=lambda: 'delegation_result')
    runner = SimpleNamespace(_reply_anchor_for_event=lambda event: None)
    session = SimpleNamespace(_card_ready=asyncio.Event(), card_id='card_fixture' if card_ok else None,
                              card_msg_id='om_card' if card_ok else None, _creation_stages={'answer'})
    session._card_ready.set()
    start, delta, native = Mock(), Mock(return_value=True), Mock()
    done = Mock(return_value=True)
    seal = AsyncMock(return_value=card_ok)
    ctrl = SimpleNamespace(enabled=True, _sess_get=lambda mid: session if mid == producer_id else None,
                           _do_linear_complete=seal, _emergency_close_streaming=AsyncMock(), _cleanup=Mock())
    monkeypatch.setattr(controller, 'get_controller', lambda: ctrl)
    monkeypatch.setattr(hooks, 'on_message_started', start)
    monkeypatch.setattr(hooks, 'on_answer_delta', delta)
    monkeypatch.setattr(hooks, 'on_message_completed', done)
    monkeypatch.setattr(gateway, '_bound_turn_origin', lambda: 'delegation_result', raising=False)

    async def host_agent(self, *args, **kwargs):
        assert args[4] == 'existing_session'
        assert kwargs['event_message_id'] is None
        assert kwargs['inbound_message_id'] == producer_id
        agent = SimpleNamespace(model='fixture', stream_delta_callback=lambda text: native(text))
        callbacks._maybe_wrap_callbacks(agent)
        agent.stream_delta_callback('visible token')
        return {'final_response': 'visible token'}

    run_agent = gateway._wrap_run_agent(host_agent)

    async def host_handle(self, event, source):
        return await run_agent(self, 'fixture', '', [], source, 'existing_session',
                               _interrupt_depth=int(queued), event_message_id=None,
                               inbound_message_id=producer_id)

    if queued:
        opener = {'message_id': 'om_opener', 'event_message_id': 'om_opener', 'card_sent': True}
        token = patching._msg_ctx.set(opener)
        prior_thread_data = getattr(patching._thread_local_ctx, 'data', None)
        try:
            result = await host_handle(runner, event, source)
            assert patching._msg_ctx.get() is opener
        finally:
            patching._msg_ctx.reset(token)
            patching._thread_local_ctx.data = prior_thread_data
    else:
        result = await gateway._wrap_handle_message_with_agent(host_handle)(runner, event, source)

    if thread_id:
        start.assert_not_called()
        delta.assert_not_called()
        native.assert_called_once_with('visible token')
        done.assert_not_called()
    else:
        start.assert_called_once_with(message_id=producer_id, chat_id='oc_fixture', anchor_id=None, thread_id=None)
        delta.assert_called_once_with(message_id=producer_id, text='visible token')
        native.assert_not_called()
        if card_ok:
            assert done.call_args.kwargs['message_id'] == producer_id
            assert done.call_args.kwargs['schedule'] is False
            seal.assert_awaited_once_with(session)
        else:
            seal.assert_not_awaited()
    assert bool(result.get('already_sent')) is card_ok


@pytest.mark.parametrize('seal_ok', [True, False])
async def test_queued_delegation_confirms_opener_delivery_before_child(monkeypatch, seal_ok):
    source = SimpleNamespace(platform=SimpleNamespace(value='feishu'), chat_id='oc_fixture', thread_id=None)
    event = SimpleNamespace(turn_origin=lambda: 'delegation_result')
    turn = SimpleNamespace(source=source, inbound_message_id='om_open', mute_notification_reply=False)
    session = SimpleNamespace(card_id='card_open', card_msg_id='om_card', _card_ready=asyncio.Event(),
                              _creation_stages={'answer'})
    session._card_ready.set()
    seal = AsyncMock(return_value=seal_ok)
    ctrl = SimpleNamespace(enabled=True, _sess_get=lambda mid: session if mid == 'om_open' else None,
                           _do_linear_complete=seal, _emergency_close_streaming=AsyncMock(), _cleanup=Mock())
    monkeypatch.setattr(controller, 'get_controller', lambda: ctrl)
    complete = Mock(return_value=True)
    monkeypatch.setattr(hooks, 'on_message_completed', complete)
    ctx = {'message_id': 'om_open', 'event_message_id': 'om_open', 'card_sent': False, '_msg_start_time': 0.0}
    async def host(self, turn_ctx, transport, pending, pending_event, response, result, stream_task):
        # The opener's delivery occurs inside this host method, before the next _run_agent.
        assert ctx['card_sent'] is seal_ok
        assert ctx.get('_native_queued_dispatch', False) is (not seal_ok)
        return {'final_response': 'child result'}

    wrap = getattr(gateway, '_wrap_run_agent_queued_followup', lambda fn: fn)
    token = patching._msg_ctx.set(ctx)
    try:
        result = await wrap(host)(None, turn, None, 'fixture', event,
                                  {'final_response': 'Dispatched'}, {}, None)
    finally:
        patching._msg_ctx.reset(token)
    complete.assert_called_once()
    assert complete.call_args.kwargs['answer'] == 'Dispatched'
    seal.assert_awaited_once_with(session)
    assert result == {'final_response': 'child result'}
    assert '_native_queued_dispatch' not in ctx


@pytest.mark.parametrize('accepted,seal_ok', [(True, True), (True, False), (False, True)])
async def test_live_redirect_splits_the_card_without_starting_another_agent(monkeypatch, accepted, seal_ok):
    source = SimpleNamespace(platform=SimpleNamespace(value='feishu'), chat_id='oc_fixture',
                             chat_type='dm', thread_id=None)
    opener = SimpleNamespace(message_id='om_open', source=source)
    correction = SimpleNamespace(message_id='om_correction', source=source, internal=False)
    running = SimpleNamespace(model='fixture', stream_delta_callback=lambda _: None)
    state = SimpleNamespace(agent=running, ctx=None)
    self = SimpleNamespace(_session_state=lambda key: SimpleNamespace(turn=state),
                           _reply_anchor_for_event=lambda event: event.message_id)
    starts, aborts, completed = Mock(), Mock(), Mock(return_value=True)
    delta = Mock(return_value=True)
    monkeypatch.setattr(hooks, 'on_message_started', starts)
    monkeypatch.setattr(hooks, 'on_message_aborted', aborts)
    monkeypatch.setattr(hooks, 'on_message_completed', completed)
    monkeypatch.setattr(hooks, 'on_answer_delta', delta)
    monkeypatch.setattr(gateway, '_bound_turn_origin', lambda: None)
    card = SimpleNamespace(card_msg_id='om_card', card_id='card_fixture', _card_ready=asyncio.Event(),
                           _creation_stages={'answer'}, state='streaming')
    card._card_ready.set()
    seal = AsyncMock(return_value=seal_ok)
    monkeypatch.setattr(controller, 'get_controller', lambda: SimpleNamespace(
        enabled=True, _sess_get=lambda _: card, _do_linear_complete=seal,
        _emergency_close_streaming=AsyncMock(), _cleanup=Mock(),
    ))

    def host_build(self, *args, **kwargs):
        return SimpleNamespace(source=source, inbound_message_id='om_open', event_message_id='om_open'), None, None

    def host_redirect(self, agent, text, key, event):
        assert agent is running and key == 'existing_route'
        if accepted:
            state.ctx.inbound_message_id = event.message_id
            state.ctx.event_message_id = event.message_id
        return accepted

    build = getattr(gateway, '_wrap_build_turn_context', lambda fn: fn)(host_build)
    redirect = getattr(gateway, '_wrap_redirect_active_turn', lambda fn: fn)(host_redirect)
    calls = []

    async def host_agent(self, *args, **kwargs):
        calls.append(args[4])
        state.ctx, _, _ = build(self)
        await asyncio.to_thread(callbacks._maybe_wrap_callbacks, running)
        await asyncio.to_thread(running.stream_delta_callback, 'old answer')
        # Incoming correction runs in a separate context from the active turn.
        async def route_correction():
            token = patching._msg_ctx.set(None)
            try:
                return redirect(self, running, 'correction', 'existing_route', correction)
            finally:
                patching._msg_ctx.reset(token)
        assert await asyncio.create_task(route_correction()) is accepted
        await asyncio.to_thread(running.stream_delta_callback, 'revised answer')
        return {'final_response': 'revised answer'}

    async def host_handle(self, event, source):
        result = await gateway._wrap_run_agent(host_agent)(
            self, 'opener', '', [], source, 'existing_session', session_key='existing_route',
            event_message_id='om_open', inbound_message_id='om_open',
        )
        return None if result.get('already_sent') else result['final_response']

    result = await gateway._wrap_handle_message_with_agent(host_handle)(self, opener, source)
    target = 'om_correction' if accepted else 'om_open'
    assert calls == ['existing_session']
    assert [c.kwargs['message_id'] for c in delta.call_args_list] == ['om_open', target]
    assert [c.kwargs['message_id'] for c in starts.call_args_list] == (['om_open', target] if accepted else ['om_open'])
    assert completed.call_args.kwargs['message_id'] == target
    if accepted:
        assert starts.call_args.kwargs['anchor_id'] == 'om_correction'
        aborts.assert_called_once_with(message_id='om_open')
        seal.assert_awaited_once_with(card)
        assert result == (None if seal_ok else 'revised answer')
    else:
        aborts.assert_not_called()
        seal.assert_not_awaited()


@pytest.fixture
def transport(monkeypatch):
    host = AsyncMock(return_value=SimpleNamespace(success=True, message_id='om_host'))
    cards = SimpleNamespace(enabled=True, _do_gateway_deliver=AsyncMock(return_value=('om_card', 'card_id')),
                            _do_cron_deliver=AsyncMock())
    monkeypatch.setattr(controller, 'get_controller', lambda: cards)
    monkeypatch.setattr(adapter, '_get_config', lambda: SimpleNamespace(gateway_cards=True))
    obj = SimpleNamespace()
    monkeypatch.setattr(adapter, '_patched_feishu_classes', {id(type(obj))})
    obj.send = lambda *a, **kw: adapter._wrap_feishu_adapter_send(host)(obj, *a, **kw)
    return obj, host, cards


@pytest.mark.parametrize('reply_to,metadata', [
    ('om_anchor', None), (None, {'thread_id': 'omt_topic'}),
    (None, {'reply_to_message_id': 'om_anchor'}),
])
async def test_anchored_notification_keeps_host_route(transport, reply_to, metadata):
    obj, host, cards = transport
    sent = await obj.send('oc_group', 'notice', reply_to=reply_to, metadata=metadata)
    assert sent.message_id == 'om_host'
    host.assert_awaited_once_with(obj, 'oc_group', 'notice', reply_to=reply_to, metadata=metadata)
    cards._do_gateway_deliver.assert_not_awaited()


async def test_streaming_reply_does_not_duplicate_a_card(transport):
    obj, host, cards = transport
    token = patching._msg_ctx.set({'event_message_id': 'om_turn', 'card_sent': True})
    try:
        await obj.send('oc_group', 'final', reply_to='om_turn', metadata={'thread_id': 'omt_topic'})
    finally:
        patching._msg_ctx.reset(token)
    host.assert_not_awaited()
    cards._do_gateway_deliver.assert_not_awaited()


def test_cron_preserves_host_transport_and_copies_context_to_async_send(transport):
    obj, host, cards = transport
    actual_send = obj.send

    def deliver(job, content, adapters=None, loop=None):
        assert adapters['feishu'].send is actual_send, 'Cron must not replace the live adapter send'

        async def send():
            await asyncio.create_task(obj.send('oc_group', content))
            await asyncio.create_task(obj.send('oc_group', content, metadata={'thread_id': 'omt_topic'}))

        asyncio.run(send())
        return 'original delivery result'

    result = gateway._wrap_cron_deliver(deliver)({'id': 'fixture'}, 'report', adapters={'feishu': obj})
    assert result == 'original delivery result'
    assert host.await_count == 2
    assert host.await_args.kwargs['metadata'] == {'thread_id': 'omt_topic'}
    cards._do_gateway_deliver.assert_not_awaited()
    cards._do_cron_deliver.assert_not_awaited()
    assert obj.send is actual_send
    assert adapter._preserve_host_send_routing.get() is False


def test_cron_context_is_reset_on_failure():
    deliver = Mock(side_effect=RuntimeError('host delivery failed'))
    with pytest.raises(RuntimeError, match='host delivery failed'):
        gateway._wrap_cron_deliver(deliver)({'id': 'fixture'}, 'report')
    assert adapter._preserve_host_send_routing.get() is False


def test_inbound_hook_keeps_host_source_when_raw_thread_is_missing(monkeypatch):
    monkeypatch.setattr(hooks, 'get_controller', lambda: SimpleNamespace(enabled=True))
    source = SimpleNamespace(platform=SimpleNamespace(value='feishu'), thread_id='omt_host')
    event = SimpleNamespace(source=source, raw_message=None)
    hooks.on_feishu_normalize(message_id='om_event', source=source, event=event)
    assert event.source is source and source.thread_id == 'omt_host'
