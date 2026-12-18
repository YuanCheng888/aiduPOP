"""GatewayRunner method wrappers and cron delivery interception."""

from __future__ import annotations

import asyncio
import functools
import time
from typing import Any, Callable

from .. import __version__
from ..state.phase import TERMINAL_PHASES
from . import (
    _msg_ctx,
    _started_msg_ids,
    _started_msg_ids_lock,
    _thread_local_ctx,
    _logger,
)

# ── GatewayRunner method wrappers ──────────────────────────────────


def _bound_turn_origin() -> str | None:
    try:
        from gateway.session_context import bound_turn_origin
    except ImportError:
        return None
    return bound_turn_origin()


def _is_feishu_source(source) -> bool:
    return getattr(getattr(source, "platform", None), "value", "").lower() in ("feishu", "lark")


def _silent_delegation(result, answer):
    try:
        from gateway.response_filters import (
            is_autonomous_silence_response, is_intentional_silence_agent_result,
        )
    except ImportError:
        return answer.strip().upper() in {"SILENT", "NO_REPLY", "NO REPLY"} or answer.lstrip().upper().startswith("[SILENT]")
    return is_intentional_silence_agent_result(result, answer) or is_autonomous_silence_response(answer)


async def _seal_confirmed_card(message_id, result, ctx):
    from .hooks import on_message_completed
    from ..controller import get_controller

    ctrl = get_controller()
    session = ctrl._sess_get(message_id) if ctrl.enabled and message_id else None
    if session is None:
        return False
    answer = result.get("final_response") or ""
    try:
        await asyncio.wait_for(session._card_ready.wait(), timeout=10)
        if (session.card_id and session.card_msg_id and not result.get("failed")
                and isinstance(answer, str) and answer.strip() and not _silent_delegation(result, answer)):
            ready = on_message_completed(
                message_id=message_id, answer=answer, model=result.get("model", ""),
                duration=time.monotonic() - ctx["_msg_start_time"], schedule=False,
            )
            if ready and await ctrl._do_linear_complete(session):
                # A successful close alone can still leave an empty card when
                # the answer element failed creation. Let Hermes send in that case.
                if "answer" in session._creation_stages:
                    return True
    except Exception:
        _logger.debug("delegation card could not finalize; yielding to native delivery", exc_info=True)
    await ctrl._emergency_close_streaming(session)
    ctrl._cleanup(message_id)
    return False


def _wrap_build_turn_context(orig):
    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        built = orig(self, *args, **kwargs)
        ctx = _msg_ctx.get()
        if ctx is not None and _is_feishu_source(built[0].source):
            # The correction arrives in another task; the executor and the
            # original gateway task still hold this same per-turn dictionary.
            built[0]._hls_card_context = ctx
        return built

    return wrapper


def _wrap_redirect_active_turn(orig):
    @functools.wraps(orig)
    def wrapper(self, running_agent, text, session_key, event):
        accepted = orig(self, running_agent, text, session_key, event)
        if not accepted:
            return accepted
        try:
            source = event.source
            if (not _is_feishu_source(source) or source.chat_type != "dm"
                    or getattr(source, "thread_id", None) or getattr(event, "internal", False)):
                return accepted
            turn = self._session_state(session_key).turn
            host_ctx = turn.ctx
            ctx = getattr(host_ctx, "_hls_card_context", None)
            if turn.agent is not running_agent or not ctx or ctx.get("_no_card"):
                return accepted
            new_id = str(event.message_id or "")
            anchor = host_ctx.event_message_id
            old_id = ctx.get("message_id")
            if (not old_id or not new_id or new_id == old_id or not anchor
                    or host_ctx.inbound_message_id != new_id
                    or host_ctx.source.chat_id != source.chat_id):
                return accepted
            from .hooks import on_message_aborted, on_message_started

            # Start the new card and switch the shared routing key. Do not
            # register an old->new completion alias: delayed old work must
            # never be able to finalize the new card.
            on_message_started(message_id=new_id, chat_id=source.chat_id, anchor_id=anchor,
                               thread_id=None, independent=True)
            ctx.update(message_id=new_id, event_message_id=new_id, anchor_id=anchor,
                       card_sent=False, _hls_redirected=True, _msg_start_time=time.monotonic())
            on_message_aborted(message_id=old_id)
        except Exception:
            _logger.debug("Feishu redirect card handoff failed", exc_info=True)
        return accepted

    return wrapper


async def _finish_redirect_card(ctx, result):
    owns_final = (isinstance(result, dict) and not result.get("already_sent")
                  and not result.get("_notification_reply_muted")
                  and result.get("queued_terminal_inbound_id") in (None, ctx["message_id"]))
    if await _seal_confirmed_card(ctx["message_id"], result if owns_final else {}, ctx):
        result["already_sent"] = True
        ctx["card_sent"] = True
    return result


def _wrap_run_agent_queued_followup(orig):
    @functools.wraps(orig)
    async def wrapper(self, turn_ctx, adapter, pending, pending_event, response, result, stream_task):
        ctx = _msg_ctx.get()
        origin = getattr(pending_event, "turn_origin", None)
        if (ctx is None or not _is_feishu_source(turn_ctx.source)
                or ctx.get("message_id") != turn_ctx.inbound_message_id
                or not callable(origin) or origin() != "delegation_result"
                or not isinstance(response, dict) or not isinstance(result, dict)
                or result.get("interrupted") or turn_ctx.mute_notification_reply):
            return await orig(self, turn_ctx, adapter, pending, pending_event, response, result, stream_task)
        # Hermes delivers the dispatch acknowledgment before it enters the next
        # _run_agent. Don't let an existing placeholder impersonate delivery.
        ctx["card_sent"] = await _seal_confirmed_card(ctx["message_id"], response, ctx)
        ctx["_native_queued_dispatch"] = not ctx["card_sent"]
        try:
            return await orig(self, turn_ctx, adapter, pending, pending_event, response, result, stream_task)
        finally:
            ctx.pop("_native_queued_dispatch", None)

    return wrapper


async def _run_delegation_card(invoke, source, card_key, anchor, display_metadata):
    """Use the producer ID for card state, never as a transport anchor."""
    from .adapter import _preserve_host_send_routing
    from .hooks import on_message_started
    from ..controller import get_controller

    parent = _msg_ctx.get()
    if parent is not None:
        parent["_delegation_followup"] = True
    chat_id = getattr(source, "chat_id", None)
    # Create-by-chat cannot preserve an explicit anchor or topic. Diagnostic
    # wakes and no-reply turns stay under the host's visibility policy.
    can_card = (bool(card_key and chat_id) and not anchor and not getattr(source, "thread_id", None)
                and display_metadata.get("notification_category") != "diagnostic"
                and display_metadata.get("reply_expected") is not False
                and not _preserve_host_send_routing.get())
    if can_card:
        can_card = get_controller().enabled
    ctx = {"message_id": card_key, "event_message_id": card_key if can_card else "",
           "_no_card": not can_card, "_msg_start_time": time.monotonic()}
    token = _msg_ctx.set(ctx)
    previous_thread = getattr(_thread_local_ctx, "data", None)
    _thread_local_ctx.data = ctx
    route_token = _preserve_host_send_routing.set(not can_card or _preserve_host_send_routing.get())
    try:
        if can_card:
            on_message_started(message_id=card_key, chat_id=chat_id, anchor_id=None, thread_id=None)
        try:
            result = await invoke()
        except BaseException:
            if can_card:
                await _seal_confirmed_card(ctx["message_id"], {}, ctx)
            raise
        if not can_card:
            return result
        if ctx.get("_hls_redirected"):
            return await _finish_redirect_card(ctx, result)
        owns_final = (isinstance(result, dict) and not result.get("already_sent")
                      and not result.get("_notification_reply_muted")
                      and result.get("queued_terminal_inbound_id") in (None, card_key))
        if await _seal_confirmed_card(card_key, result if owns_final else {}, ctx):
            result["already_sent"] = True
        return result
    finally:
        _preserve_host_send_routing.reset(route_token)
        _msg_ctx.reset(token)
        _thread_local_ctx.data = previous_thread


def _context_max_from(ctx, result) -> int:
    """v1.8.3 (issue #12): context max lives ONLY on agent.context_compressor.

    result dict never carries context_length in current hermes, so the old
    result.get("context_length") always rendered 0 and the footer lost its
    context field. Prefer the live compressor; fall back to the result dict.
    """
    agent = (ctx or {}).get("_agent_ref") if isinstance(ctx, dict) else None
    compressor = getattr(agent, "context_compressor", None) if agent else None
    live = getattr(compressor, "context_length", 0) or 0
    if live:
        return int(live)
    res = result if isinstance(result, dict) else {}
    return int(res.get("context_length", 0) or 0)

def _wrap_handle_message(orig: Callable) -> Callable:
    """Inject NORMALIZE hook at the top of GatewayRunner._handle_message."""

    @functools.wraps(orig)
    async def wrapper(self, event, *args, **kwargs):
        # NORMALIZE hook — fires before any message processing
        try:
            from .hooks import on_feishu_normalize

            on_feishu_normalize(
                message_id=event.message_id,
                source=event.source,
                event=event,
                reply_anchor_id=self._reply_anchor_for_event(event),
            )
        except Exception:
            _logger.warning("HLS: suppressed exception", exc_info=True)

        try:
            _text = (getattr(event, "text", "") or "").strip()
            if _text.lower().startswith("/aowen"):
                _source = getattr(event, "source", None)
                _platform = getattr(getattr(_source, "platform", None), "value", "")
                if _platform == "feishu" and hasattr(self, "_running_agents"):
                    _quick_key = None
                    try:
                        _quick_key = self._session_key_for_source(_source)
                    except Exception:
                        _logger.debug("HLS: _session_key_for_source failed", exc_info=True)
                    if _quick_key and _quick_key in self._running_agents:
                        # Agent is running — send interrupt hint card
                        from ..aowen import build_interrupt_hint_card, _send_card_async
                        _chat_id = getattr(_source, "chat_id", "") if _source else ""
                        if _chat_id:
                            _logger.info(
                                "HLS: /aowen during active agent (session=%s), "
                                "sending interrupt hint card",
                                str(_quick_key)[:12],
                            )
                            _send_card_async(_chat_id, build_interrupt_hint_card(), "interrupt_hint")
                            return ""
        except Exception:
            _logger.debug("HLS: /aowen interrupt hint check failed", exc_info=True)

        return await orig(self, event, *args, **kwargs)

    return wrapper

def _wrap_handle_message_with_agent(orig: Callable) -> Callable:
    """Inject START hook at entry and ABORT/INTERRUPT detection on return."""

    @functools.wraps(orig)
    async def wrapper(self, event, source, *args, **kwargs):
        mid = event.message_id
        anchor_id = self._reply_anchor_for_event(event)
        chat_id = source.chat_id if hasattr(source, "chat_id") else ""
        # Use the topic ID resolved by the host adapter, without rewriting it.
        thread_id = getattr(source, "thread_id", None)
        # v1.8.1 (P1): START 钩子只对飞书渠道生效。此前无平台过滤：QQ/
        # Telegram 等其它渠道的消息也会创建流式卡会话，卡片创建时对
        # 非 om_ 消息 id 调 reply 必然失败，会话停在 CREATION_FAILED（终
        # 态、无泄漏，但每次都刷错误日志且纯飞书部署外的多渠道部署不可
        # 用）。源头堵：非飞书消息不建会话；下游回调包装器因查不到会话
        # 自然放行纯文本回复，行为不变。
        _platform_name = getattr(getattr(source, "platform", None), "value", "").lower()
        _is_feishu = _platform_name in ("feishu", "lark")

        origin = getattr(event, "turn_origin", None)
        if _is_feishu and callable(origin) and origin() == "delegation_result":
            # This card belongs to the agent wrapper, not the inbound hook.
            return await orig(self, event, source, *args, **kwargs)

        # Track this message as started (for interrupt detection)
        with _started_msg_ids_lock:
            _started_msg_ids.add(mid)

        # ── START hook ──
        if _is_feishu:
            try:
                from .hooks import on_message_started

                on_message_started(
                    message_id=mid,
                    chat_id=chat_id,
                    anchor_id=anchor_id,
                    thread_id=thread_id,
                )
            except Exception:
                _logger.warning("HLS: suppressed exception", exc_info=True)
        msg_context = {
            "message_id": mid,
            "chat_id": chat_id,
            "anchor_id": anchor_id,
            "event_message_id": "",  # filled by _wrap_run_agent
            "card_sent": False,
            "_msg_start_time": time.monotonic(),  # 自计时：替代无法获取的 _response_time 局部变量
        }
        _msg_ctx.set(msg_context)

        # v1.3.4 fix (P1): 确保 orig() 抛异常时 _msg_ctx / _started_msg_ids
        # 导致 _msg_ctx 保留 stale event_message_id，下一条消息的
        # FeishuAdapter.send() 被静默抑制（"卡片不出现" bug）。
        def _hls_cleanup_ctx() -> None:
            with _started_msg_ids_lock:
                _started_msg_ids.discard(mid)
            _msg_ctx.set(None)
            _thread_local_ctx.data = None

        try:
            result = await orig(self, event, source, *args, **kwargs)
        except BaseException:
            _hls_cleanup_ctx()
            raise

        # point to the new message's context. We must use the original
        ctx = msg_context
        if ctx.get("_delegation_followup") or ctx.get("_hls_redirected"):
            _hls_cleanup_ctx()
            return result

        # AST injection, so we return None to simulate "stale agent result",
        if result is not None:
            if ctx and ctx.get("card_sent"):
                _logger.info(
                    "card already sent for msg=%s, suppressing gateway reply",
                    mid[:12],
                )
                _hls_cleanup_ctx()
                return None
            try:
                from ..controller import get_controller
                _ctrl = get_controller()
                if _ctrl and _ctrl.enabled:
                    _eid = ctx.get("event_message_id", "") if ctx else ""
                    if _eid:
                        _sess = _ctrl._sess_get(_eid)
                        if _sess and _sess.card_msg_id:
                            _logger.info(
                                "card session exists for msg=%s (state=%s), suppressing gateway reply",
                                mid[:12], _sess.state,
                            )
                            ctx["card_sent"] = True
                            _hls_cleanup_ctx()
                            return None
            except Exception:
                _logger.warning("HLS: suppressed exception", exc_info=True)
        # None (the "Discarding stale agent result" path or the
        if result is None:
            if ctx and ctx.get("card_sent"):
                # Bug fix: Hermes returns None when already_sent=True (our
                # interrupt. Without the session-active check, stale message
                with _started_msg_ids_lock:
                    others = _started_msg_ids - {mid}
                _real_interrupt = False
                if others:
                    # Verify the "other" message is genuinely active:
                    # it must have an active (non-terminal) card session.
                    try:
                        from ..controller import get_controller
                        _ctrl = get_controller()
                        if _ctrl and _ctrl.enabled:
                            for _other_mid in others:
                                _other_sess = _ctrl._sess_get(_other_mid)
                                if _other_sess and _other_sess.state not in TERMINAL_PHASES and _other_sess.state != "completing":
                                    _real_interrupt = True
                                    _interrupt_new_mid = _other_mid
                                    break
                        else:
                            # No controller — fall back to old behavior
                            _real_interrupt = True
                            _interrupt_new_mid = next(iter(others))
                    except Exception:
                        _real_interrupt = bool(others)
                        _interrupt_new_mid = next(iter(others)) if others else None
                if _real_interrupt:
                    try:
                        from .hooks import on_message_interrupted

                        on_message_interrupted(
                            message_id=mid,
                            new_message_id=_interrupt_new_mid,
                            chat_id=chat_id,
                            anchor_id=anchor_id,
                            thread_id=thread_id,
                        )
                    except Exception:
                        _logger.warning("HLS: suppressed exception", exc_info=True)
                # else: card completed normally, Hermes returned None
                #       to suppress text reply — NOT an abort.
            else:
                # Card was never sent — real abort (error, reset, /stop, etc.)
                try:
                    from .hooks import on_message_aborted

                    on_message_aborted(message_id=mid)
                except Exception:
                    _logger.warning("HLS: suppressed exception", exc_info=True)
        elif ctx and ctx.get("card_sent"):
            try:
                from ..controller import get_controller
                _ctrl = get_controller()
                if _ctrl and _ctrl.enabled:
                    _eid = ctx.get("event_message_id", "")
                    if _eid:
                        _sess = _ctrl._sess_get(_eid)
                        if _sess and _sess.state not in TERMINAL_PHASES and _sess.state != "completing":
                            _logger.info(
                                "card session stuck in non-terminal state for msg=%s "
                                "(state=%s, card_sent=%s), firing abort",
                                mid[:12], _sess.state, ctx.get("card_sent"),
                            )
                            try:
                                from .hooks import on_message_aborted
                                on_message_aborted(message_id=mid)
                            except Exception:
                                _logger.warning("HLS: suppressed exception", exc_info=True)
            except Exception:
                _logger.warning("HLS: suppressed exception", exc_info=True)
        # v1.3.4 fix (P1): cleanup on normal exit path (early returns and
        # exceptions handled by _hls_cleanup_ctx above).
        _hls_cleanup_ctx()

        return result

    return wrapper

def _wrap_run_agent(orig: Callable) -> Callable:
    """Inject COMPLETE hook after agent runs; propagate event_message_id."""

    @functools.wraps(orig)
    async def wrapper(
        self,
        message,
        context_prompt,
        history,
        source,
        session_id,
        session_key=None,
        run_generation=None,
        _interrupt_depth=0,
        event_message_id=None,
        channel_prompt=None,
        **kwargs,
    ):
        async def invoke():
            return await orig(
                self, message, context_prompt, history, source, session_id,
                session_key=session_key, run_generation=run_generation,
                _interrupt_depth=_interrupt_depth, event_message_id=event_message_id,
                channel_prompt=channel_prompt, **kwargs,
            )

        if _is_feishu_source(source) and _bound_turn_origin() == "delegation_result":
            return await _run_delegation_card(
                invoke, source, kwargs.get("inbound_message_id"), event_message_id,
                {**(kwargs.get("persist_user_display_metadata") or {}),
                 "reply_expected": kwargs.get("reply_expected")},
            )
        # message's ID. We must create a fresh context for the recursive call
        _saved_parent_ctx = None  # Will hold parent context for restoration
        _original_msg_context_ref = None  # Reference to the original msg_context dict
        ctx = _msg_ctx.get()
        if ctx is not None and event_message_id:
            if _interrupt_depth > 0 and ctx.get("event_message_id") != event_message_id:
                # BUG FIX (v0.15.4): We must keep a reference to the original
                _original_msg_context_ref = ctx.get("_original_msg_context_ref") or ctx
                _saved_parent_ctx = dict(ctx)  # Save a copy for restoration after orig()
                ctx = {
                    "message_id": event_message_id,
                    "chat_id": ctx.get("chat_id", ""),
                    "anchor_id": ctx.get("anchor_id"),
                    "event_message_id": event_message_id,
                    "card_sent": False,
                    "_msg_start_time": time.monotonic(),
                    "_agent_ref": None,
                    "_agent_model": "",
                    "_interrupt_depth": _interrupt_depth,
                    "_parent_message_id": ctx.get("message_id"),  # Track parent for cleanup
                    "_original_msg_context_ref": _original_msg_context_ref,  # Propagate ref to original
                }
                _msg_ctx.set(ctx)
                _thread_local_ctx.data = dict(ctx)

                # anchor_id fix: use event_message_id as the new card's
                # v1.8.1 (P1): interrupt 链路同样传递话题隔离键，新卡归入
                # 新消息所属话题。
                _src_thread_id = getattr(source, "thread_id", None)
                try:
                    from .hooks import on_message_interrupted
                    on_message_interrupted(
                        message_id=_saved_parent_ctx.get("message_id", ""),
                        new_message_id=event_message_id,
                        chat_id=ctx["chat_id"],
                        anchor_id=event_message_id,
                        thread_id=_src_thread_id,
                    )
                except Exception:
                    _logger.debug("run_agent: interrupt hook failed", exc_info=True)

                # Fire START hook for the new (interrupted-into) message
                try:
                    from .hooks import on_message_started
                    on_message_started(
                        message_id=event_message_id,
                        chat_id=ctx["chat_id"],
                        anchor_id=event_message_id,
                        thread_id=_src_thread_id,
                    )
                except Exception:
                    _logger.warning("HLS: suppressed exception", exc_info=True)
            else:
                ctx["event_message_id"] = event_message_id
            # Copy to thread-local for thread-pool workers
            _thread_local_ctx.data = dict(ctx)

        # v1.3.4 fix (P1): 确保 orig() 抛异常时 _saved_parent_ctx 被恢复。
        # 错误的 message_id（"wrong card gets completion" bug）。
        try:
            result = await invoke()
        except BaseException:
            if _saved_parent_ctx is not None:
                _msg_ctx.set(_saved_parent_ctx)
                _thread_local_ctx.data = dict(_saved_parent_ctx)
            raise

        if ctx is not None and ctx.get("_hls_redirected") and not ctx.get("_delegation_followup"):
            try:
                return await _finish_redirect_card(ctx, result)
            finally:
                if _saved_parent_ctx is not None:
                    if _original_msg_context_ref is not None:
                        # Keep the outer placeholder from vetoing native fallback.
                        _original_msg_context_ref["_hls_redirected"] = True
                    _msg_ctx.set(_saved_parent_ctx)
                    _thread_local_ctx.data = dict(_saved_parent_ctx)

        # v1.8.1 (P1): hermes _run_agent 的 except 分支直接返回错误字符串
        # 而非 result dict。回合已结束但 message.completed 从未触发——若不
        # 在这里封卡，流式卡永转圈、会话非终态永不回收（泄漏）。用错误
        # 字符串作为 error_message 封卡，语义与 dict 路径的 error 字段
        # 一致。封卡成功置 card_sent，外层 _handle_message_with_agent 的
        # 既有抑制机制自然接管（错误文本已上卡，不再重复发纯文本）。
        if isinstance(result, str):
            _ctx_for_error = ctx or _saved_parent_ctx
            if _ctx_for_error is not None:
                try:
                    from .hooks import on_message_completed

                    _err_elapsed = time.monotonic() - _ctx_for_error.get(
                        "_msg_start_time", time.monotonic()
                    )
                    _sealed = on_message_completed(
                        message_id=_ctx_for_error.get("message_id", ""),
                        answer="",
                        duration=_err_elapsed,
                        error_message=result,
                        aborted=False,
                    )
                    if _sealed:
                        _ctx_for_error["card_sent"] = True
                        _logger.info(
                            "run_agent: sealed card with error string result "
                            "msg=%s len=%d",
                            (_ctx_for_error.get("message_id") or "?")[:12],
                            len(result),
                        )
                except Exception:
                    _logger.warning("run_agent: error string seal failed", exc_info=True)
            if _saved_parent_ctx is not None:
                _msg_ctx.set(_saved_parent_ctx)
                _thread_local_ctx.data = dict(_saved_parent_ctx)
            return result

        # We must fire B's COMPLETE hook first (with B's result), then
        # Previous bug: only A's ABORTED COMPLETE was fired, leaving
        # - B's card quotes A's text (stale session content)
        ctx = _msg_ctx.get()
        if ctx is not None and ctx.get("_delegation_followup"):
            # A queued delegation's body is not the opener's answer. Its
            # delivery receipt (or absence) belongs to that terminal turn.
            if _saved_parent_ctx is not None:
                _saved_parent_ctx["_delegation_followup"] = True
                if _original_msg_context_ref is not None:
                    _original_msg_context_ref["_delegation_followup"] = True
                _msg_ctx.set(_saved_parent_ctx)
                _thread_local_ctx.data = dict(_saved_parent_ctx)
            return result
        if _saved_parent_ctx is not None:
            # Step 1: Fire B's (child) COMPLETE hook normally
            if ctx is not None:
                try:
                    from .hooks import on_message_completed

                    _elapsed_child = time.monotonic() - ctx.get("_msg_start_time", time.monotonic())
                    is_interrupted_child = result.get("interrupted", False) or result.get("partial", False)

                    _finish_reason_child = result.get("finish_reason", "")
                    _error_msg_child = result.get("error") or result.get("interrupt_message", "")
                    if _finish_reason_child and _finish_reason_child != "stop":
                        _logger.warning(
                            "hermes-lark-streaming v%s: child non-stop finish_reason=%s model=%s msg=%s",
                            __version__,
                            _finish_reason_child,
                            result.get("model", "?"),
                            (ctx["message_id"] or "?")[:12],
                        )
                    if _error_msg_child:
                        _logger.warning(
                            "hermes-lark-streaming v%s: child agent error: %s model=%s msg=%s",
                            __version__,
                            _error_msg_child[:200],
                            result.get("model", "?"),
                            (ctx["message_id"] or "?")[:12],
                        )

                    _agent_ref_child = ctx.get("_agent_ref")
                    cache_read_child = getattr(_agent_ref_child, "session_cache_read_tokens", 0) if _agent_ref_child else 0
                    cache_write_child = getattr(_agent_ref_child, "session_cache_write_tokens", 0) if _agent_ref_child else 0
                    reasoning_tokens = getattr(_agent_ref_child, "session_reasoning_tokens", 0) if _agent_ref_child else 0
                    estimated_cost_usd = getattr(_agent_ref_child, "session_estimated_cost_usd", 0) if _agent_ref_child else 0
                    cost_status = getattr(_agent_ref_child, "session_cost_status", "unknown") if _agent_ref_child else "unknown"

                    card_sent_child = on_message_completed(
                        message_id=ctx["message_id"],
                        answer=result.get("final_response", ""),
                        duration=_elapsed_child,
                        model=result.get("model", ""),
                        tokens={
                            "input_tokens": result.get("input_tokens", 0),
                            "output_tokens": result.get("output_tokens", 0),
                            "cache_read_tokens": cache_read_child,
                            "cache_write_tokens": cache_write_child,
                        },
                        context={
                            "used_tokens": result.get("last_prompt_tokens", 0),
                            "max_tokens": _context_max_from(ctx, result),
                        },
                        api_calls=result.get("api_calls", 0),
                        history_offset=result.get("history_offset", 0),
                        compression_exhausted=result.get("compression_exhausted", False),
                        aborted=is_interrupted_child,
                        error_message=_error_msg_child,
                        reasoning_tokens=reasoning_tokens,
                        estimated_cost_usd=estimated_cost_usd,
                        cost_status=cost_status,
                    )
                    if card_sent_child:
                        result["already_sent"] = True
                        ctx["card_sent"] = True
                        _logger.info(
                            "run_agent: child COMPLETE hook fired for msg=%s card_sent=True",
                            (ctx["message_id"] or "?")[:12],
                        )
                except Exception:
                    _logger.debug("run_agent: child COMPLETE hook failed", exc_info=True)

            try:
                # Step 2: Fire A's (parent) ABORTED COMPLETE
                from .hooks import on_message_completed
                on_message_completed(
                    message_id=_saved_parent_ctx["message_id"],
                    answer="",
                    duration=time.monotonic() - _saved_parent_ctx.get("_msg_start_time", time.monotonic()),
                    aborted=True,
                    error_message="Interrupted by new message",
                )
                _saved_parent_ctx["card_sent"] = True
                # BUG FIX (v0.15.4): Also set card_sent on the original
                if _original_msg_context_ref is not None:
                    _original_msg_context_ref["card_sent"] = True
                # Also mark already_sent so Hermes's gateway doesn't send text reply
                if isinstance(result, dict):
                    result["already_sent"] = True
            except Exception:
                _logger.debug("run_agent: parent ABORTED completion failed", exc_info=True)
        elif ctx is not None:
            try:
                from .hooks import on_message_completed

                _elapsed = time.monotonic() - ctx.get("_msg_start_time", time.monotonic())

                is_interrupted = result.get("interrupted", False) or result.get("partial", False)

                _finish_reason = result.get("finish_reason", "")
                _error_msg = result.get("error") or result.get("interrupt_message", "")
                if _finish_reason and _finish_reason != "stop":
                    _logger.warning(
                        "hermes-lark-streaming v%s: non-stop finish_reason=%s model=%s msg=%s",
                        __version__,
                        _finish_reason,
                        result.get("model", "?"),
                        (ctx["message_id"] or "?")[:12],
                    )
                if _error_msg:
                    _logger.warning(
                        "hermes-lark-streaming v%s: agent error: %s model=%s msg=%s",
                        __version__,
                        _error_msg[:200],
                        result.get("model", "?"),
                        (ctx["message_id"] or "?")[:12],
                    )

                _agent_ref = ctx.get("_agent_ref")
                cache_read = getattr(_agent_ref, "session_cache_read_tokens", 0) if _agent_ref else 0
                cache_write = getattr(_agent_ref, "session_cache_write_tokens", 0) if _agent_ref else 0
                reasoning_tokens = getattr(_agent_ref, "session_reasoning_tokens", 0) if _agent_ref else 0
                estimated_cost_usd = getattr(_agent_ref, "session_estimated_cost_usd", 0) if _agent_ref else 0
                cost_status = getattr(_agent_ref, "session_cost_status", "unknown") if _agent_ref else "unknown"

                card_sent = on_message_completed(
                    message_id=ctx["message_id"],
                    answer=result.get("final_response", ""),
                    duration=_elapsed,
                    model=result.get("model", ""),
                    tokens={
                        "input_tokens": result.get("input_tokens", 0),
                        "output_tokens": result.get("output_tokens", 0),
                        "cache_read_tokens": cache_read,
                        "cache_write_tokens": cache_write,
                    },
                    context={
                        "used_tokens": result.get("last_prompt_tokens", 0),
                        "max_tokens": _context_max_from(ctx, result),
                    },
                    api_calls=result.get("api_calls", 0),
                    history_offset=result.get("history_offset", 0),
                    compression_exhausted=result.get("compression_exhausted", False),
                    aborted=is_interrupted,
                    error_message=_error_msg,
                    reasoning_tokens=reasoning_tokens,
                    estimated_cost_usd=estimated_cost_usd,
                    cost_status=cost_status,
                )
                if card_sent:
                    result["already_sent"] = True
                    ctx["card_sent"] = True
            except Exception:
                _logger.warning("HLS: suppressed exception", exc_info=True)
        # _msg_ctx now points to the child message's context. We must
        if _saved_parent_ctx is not None:
            _msg_ctx.set(_saved_parent_ctx)
            _thread_local_ctx.data = dict(_saved_parent_ctx)

        return result

    return wrapper

def _wrap_run_conversation(orig: Callable) -> Callable:
    """Wrap all 6 streaming callbacks right before run_conversation executes."""
    # Lazy import to avoid circular dependency at module load time
    from .callbacks import _maybe_wrap_callbacks  # noqa: F811

    # v1.3.4 fix (P1): inspect.signature 可能对 C 扩展函数/wrapped callable
    import inspect
    try:
        _has_persist_ts = "persist_user_timestamp" in inspect.signature(orig).parameters
    except (ValueError, TypeError):
        _has_persist_ts = False

    @functools.wraps(orig)
    def wrapper(
        self,
        user_message,
        system_message=None,
        conversation_history=None,
        task_id=None,
        stream_callback=None,
        persist_user_message=None,
        persist_user_timestamp=None,
        **kwargs,
    ):
        # v1.3.0: inject_time removed — Hermes v0.17.0+ has built-in
        # gateway.message_timestamps.enabled for this purpose.

        _maybe_wrap_callbacks(self)
        try:
            # 用关键字参数传递，兼容有/无 persist_user_timestamp 的 Hermes 版本
            call_kwargs = {
                "system_message": system_message,
                "conversation_history": conversation_history,
                "task_id": task_id,
                "stream_callback": stream_callback,
                "persist_user_message": persist_user_message,
            }
            if _has_persist_ts:
                call_kwargs["persist_user_timestamp"] = persist_user_timestamp
            call_kwargs.update(kwargs)
            return orig(self, user_message, **call_kwargs)
        finally:
            pass  # v1.3.0: inject_time guard removed

    return wrapper

# ── Background task wrapper ───────────────────────────────────────

def _wrap_run_background_task(orig: Callable) -> Callable:
    """Inject START/COMPLETE hooks for ``/background`` tasks so they get streaming cards."""

    @functools.wraps(orig)
    async def wrapper(self, prompt, source, task_id, **kwargs):
        # v1.8.1 (P2): hermes 把用户命令消息的 om_ id 作为 event_message_id
        # 传给 _run_background_task（用于回复锚）。接收该参数作为卡片回复
        # 锚（此前丢弃该参数只能拿合成 task_id 调 reply，对非消息 id 必
        # 败，/bg 流式卡从未成功过）。
        event_message_id = kwargs.pop("event_message_id", None)
        thread_id = getattr(source, "thread_id", None)

        # Only intercept Feishu platform
        platform_name = getattr(getattr(source, "platform", None), "value", "").lower()
        if platform_name not in ("feishu", "lark"):
            return await orig(
                self, prompt, source, task_id,
                event_message_id=event_message_id, **kwargs,
            )

        chat_id = getattr(source, "chat_id", "")

        # Set up message context so _maybe_wrap_callbacks works
        _msg_ctx.set({
            "message_id": task_id,
            "chat_id": chat_id,
            "anchor_id": event_message_id,  # 回复锚点对齐用户命令消息
            "event_message_id": task_id,  # Use task_id so callbacks find a valid eid
            "card_sent": False,
            "_msg_start_time": time.monotonic(),
            "_agent_ref": None,  # Will be filled by _maybe_wrap_callbacks
            "_agent_model": "",  # Will be filled by _maybe_wrap_callbacks
        })
        _thread_local_ctx.data = dict(_msg_ctx.get())

        # ── Fire START hook ──
        try:
            from .hooks import on_message_started
            on_message_started(
                message_id=task_id,
                chat_id=chat_id,
                anchor_id=event_message_id,
                thread_id=thread_id,
            )
        except Exception:
            _logger.debug("background task START hook failed", exc_info=True)

        # ── Wrap adapter.send to suppress duplicate text delivery ──
        adapter = None
        original_send = None

        try:
            if hasattr(self, "adapters") and source.platform:
                adapter = self.adapters.get(source.platform)
        except Exception:
            _logger.warning("HLS: suppressed exception", exc_info=True)
        _wrapper_send = None
        if adapter:
            original_send = adapter.send

            async def _intercepting_send(chat_id, content, **send_kwargs):
                """Suppress plain text delivery when our card was sent."""
                ctx = _msg_ctx.get()
                if ctx and ctx.get("card_sent"):
                    try:
                        from gateway.platforms.base import SendResult
                        return SendResult(success=True)
                    except (ImportError, AttributeError):
                        return None
                return await original_send(chat_id, content, **send_kwargs)

            _wrapper_send = _intercepting_send
            adapter.send = _intercepting_send
            # run concurrently on the same adapter, the first to finish must
            adapter._hls_bg_sending = getattr(adapter, '_hls_bg_sending', 0) + 1

        # v1.3.4 fix (P1): orig() + COMPLETE hook 都在 try 块内，finally
        try:
            result = await orig(
                self, prompt, source, task_id,
                event_message_id=event_message_id, **kwargs,
            )

            # ── Fire COMPLETE hook ──
            ctx = _msg_ctx.get()
            if ctx is not None:
                try:
                    from .hooks import on_message_completed

                    _elapsed = time.monotonic() - ctx.get("_msg_start_time", time.monotonic())

                    # Extract cache tokens from agent reference (set by _maybe_wrap_callbacks)
                    _agent_ref = ctx.get("_agent_ref")
                    cache_read = getattr(_agent_ref, "session_cache_read_tokens", 0) if _agent_ref else 0
                    cache_write = getattr(_agent_ref, "session_cache_write_tokens", 0) if _agent_ref else 0
                    reasoning_tokens = getattr(_agent_ref, "session_reasoning_tokens", 0) if _agent_ref else 0
                    estimated_cost_usd = getattr(_agent_ref, "session_estimated_cost_usd", 0) if _agent_ref else 0
                    cost_status = getattr(_agent_ref, "session_cost_status", "unknown") if _agent_ref else "unknown"

                    card_sent = on_message_completed(
                        message_id=task_id,
                        answer=(result or {}).get("final_response", ""),
                        duration=_elapsed,
                        model=(result or {}).get("model", ""),
                        tokens={
                            "input_tokens": (result or {}).get("input_tokens", 0),
                            "output_tokens": (result or {}).get("output_tokens", 0),
                            "cache_read_tokens": cache_read,
                            "cache_write_tokens": cache_write,
                        },
                        context={
                            "used_tokens": (result or {}).get("last_prompt_tokens", 0),
                            "max_tokens": _context_max_from(ctx, result),
                        },
                        api_calls=(result or {}).get("api_calls", 0),
                        history_offset=(result or {}).get("history_offset", 0),
                        compression_exhausted=(result or {}).get("compression_exhausted", False),
                        aborted=False,
                        error_message=(result or {}).get("error") or "",
                        reasoning_tokens=reasoning_tokens,
                        estimated_cost_usd=estimated_cost_usd,
                        cost_status=cost_status,
                    )

                    if card_sent:
                        ctx["card_sent"] = True
                        # Mark result so upstream knows card was sent
                        if result is not None and isinstance(result, dict):
                            result["_hls_card_sent"] = True
                except Exception:
                    _logger.debug("background task COMPLETE hook failed", exc_info=True)

            return result
        finally:
            if original_send and adapter:
                # v1.7.0 (R1-08): restore only what WE installed. With two
                # concurrent background tasks on one adapter, task A's old
                # `adapter.send = original_send` clobbered task B's still-live
                # wrapper mid-flight (B's interception silently died). Only
                # restore when our wrapper is still the active attribute.
                if getattr(adapter, "send", None) is _wrapper_send:
                    adapter.send = original_send
                # v1.3.2 fix (B3-06): default to 0 (not 1) for consistency —
                # a counter should never default to 1 when decrementing.
                adapter._hls_bg_sending = getattr(adapter, '_hls_bg_sending', 0) - 1
            # v1.3.4 fix (P1): clear context in finally — runs on ALL paths
            _msg_ctx.set(None)
            _thread_local_ctx.data = None

    return wrapper

# ── Cron delivery wrapper ──────────────────────────────────────────

def _wrap_cron_deliver(orig: Callable) -> Callable:
    """Keep Cron on the host transport, without replacing the live adapter."""

    @functools.wraps(orig)
    def wrapper(job, content, adapters=None, loop=None, **kwargs):
        from .adapter import _preserve_host_send_routing

        # The host schedules Cron sends with this context; unrelated turns keep
        # their own context and never see a replaced adapter or send method.
        token = _preserve_host_send_routing.set(True)
        try:
            return orig(job, content, adapters=adapters, loop=loop, **kwargs)
        finally:
            _preserve_host_send_routing.reset(token)

    return wrapper
