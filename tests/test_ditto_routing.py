"""Regression tests for the fork's host routing contract."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hermes_lark_streaming import controller
from hermes_lark_streaming import patching
from hermes_lark_streaming.patching import adapter, gateway, hooks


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
