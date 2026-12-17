"""CardKit v2.0 — Primitive element builders: panels, footers, helpers."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .i18n import _LOCALES, _T, _i18n, _t
from .md import (
    _downgrade_tables,
    _split_long_text,
    clamp_content,
    optimize_markdown_style,
)
from .theme import get_theme, is_emoji_icon

__all__ = [
    'STREAMING_ELEMENT_ID',
    'ANSWER_ELEMENT_ID',
    'UNIFIED_PANEL_ELEMENT_ID',
    '_LOADING_ELEMENT_ID',
    '_LOADING_HINT_ELEMENT_ID',
    '_LOADING_IMG_KEY',
    '_IMG_MD_PATTERN',
    '_extract_images_from_markdown',
    '_collapsible_panel',
    '_streaming_element',
    '_loading_element',
    '_loading_hint_element',
    '_build_tool_step_elements',
    '_build_tool_step_title',
    '_build_reasoning_round_title',
    '_build_tool_step_detail',
    '_build_tool_step_output',
    '_tool_status_info',
    '_format_code_block',
    '_longest_backtick_run',
    '_escape_md',
    '_build_error_panel',
    '_build_background_review_panel',
    '_build_footer_elements',
    'build_preservative_seal_actions',
    '_render_footer_field',
    '_compact',
    '_format_elapsed',
    '_build_unified_panel_placeholder',
    'build_unified_panel',
    'build_panel_header',
    'build_panel_children',
    '_count_tag_objects',
]

_IMG_MD_PATTERN = re.compile(r"!\[([^\]]*)\]\((img_[^)\s]+)\)")
_RE_MULTI_NEWLINE = re.compile(r"\n{3,}")
_RE_BACKTICK_RUN = re.compile(r"`+")
_RE_MD_SPECIAL = re.compile(r"([`*_{}\[\]<>])")


def _apply_text_size_recursive(obj: Any, text_size: str | None) -> None:
    """Apply one role size to existing text nodes without changing layout."""
    if text_size is None:
        return
    if isinstance(obj, dict):
        if "text_size" in obj:
            obj["text_size"] = text_size
        for value in obj.values():
            _apply_text_size_recursive(value, text_size)
    elif isinstance(obj, list):
        for item in obj:
            _apply_text_size_recursive(item, text_size)


def _extract_images_from_markdown(text: str) -> tuple[str, list[dict]]:
    """提取飞书图片为独立 Card 2.0 img 元素，返回 (清理后的文本, img元素列表)."""
    images: list[dict] = []

    def _replace(m: re.Match) -> str:
        alt = m.group(1)
        img_key = m.group(2)
        images.append({
            "tag": "img",
            "img_key": img_key,
            "scale_type": "fit_horizontal",
            "alt": {"tag": "plain_text", "content": alt},
            "corner_radius": "8px",
            "preview": True,
        })
        return ""

    cleaned = _IMG_MD_PATTERN.sub(_replace, text)
    cleaned = _RE_MULTI_NEWLINE.sub("\n\n", cleaned).strip()
    return cleaned, images

if TYPE_CHECKING:
    from ..state.linear import ReasoningRound

STREAMING_ELEMENT_ID = "streaming_content"
ANSWER_ELEMENT_ID = "answer_content"
UNIFIED_PANEL_ELEMENT_ID = "agent_process_panel"
_LOADING_ELEMENT_ID = "loading_icon"
_LOADING_HINT_ELEMENT_ID = "context_loading_hint"
_LOADING_IMG_KEY = "img_v3_02vb_496bec09-4b43-4773-ad6b-0cdd103cd2bg"
# aiduCAT 对齐: Hermes Agent logo（与 aiduCAT 同一飞书租户，img_key 复用；
# 若被飞书拒绝，header 回退为标准下箭头，绝不让卡片因 icon 失败）。
_AGENT_LOGO_IMG_KEY = "img_v3_02174_39240264-844a-4ac7-8968-e9acc8331c1g"

def _count_tag_objects(obj: Any) -> int:
    """Recursively count JSON objects with tag key. Feishu Card 2.0 caps at 200 elements."""
    count = 0
    if isinstance(obj, dict):
        if "tag" in obj:
            count += 1
        for v in obj.values():
            count += _count_tag_objects(v)
    elif isinstance(obj, list):
        for item in obj:
            count += _count_tag_objects(item)
    return count

def _collapsible_panel(
    *,
    expanded: bool,
    title_el: dict,
    elements: list[dict],
    vertical_spacing: str = "4px",
    icon_position: str = "right",
) -> dict:
    icon_el = {
        "tag": "standard_icon",
        "token": "down-small-ccm_outlined",
        "size": "16px 16px",
    }
    if icon_position == "right":
        icon_el["color"] = "grey"
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": title_el,
            "vertical_align": "center",
            "icon": icon_el,
            "icon_position": icon_position,
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": vertical_spacing,
        "padding": "8px 8px 8px 8px",
        "elements": elements,
    }

def _streaming_element(
    content: str = "",
    *,
    element_id: str = STREAMING_ELEMENT_ID,
    text_size: str | None = None,
) -> dict:
    return {
        "tag": "markdown",
        "content": content,
        "text_align": "left",
        "text_size": text_size or "normal_v2",
        "margin": "0px 0px 0px 0px",
        "element_id": element_id,
    }

def _loading_element(status_word: str = "aiduPOPing") -> dict:
    """aiduCAT 对齐的状态行: 状态词 + 飞书 loading 动图（同一元素 id，便于增量更新）."""
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "element_id": _LOADING_ELEMENT_ID,
        "columns": [
            {
                "tag": "column",
                "width": "auto",
                "vertical_align": "center",
                "elements": [
                    {"tag": "markdown", "content": status_word, "text_size": "notation"},
                ],
            },
            {
                "tag": "column",
                "width": "auto",
                "vertical_align": "center",
                "elements": [
                    {
                        "tag": "div",
                        "icon": {
                            "tag": "custom_icon",
                            "img_key": _LOADING_IMG_KEY,
                            "size": "16px 16px",
                        },
                        "text": {"tag": "plain_text", "content": " "},
                    },
                ],
            },
        ],
    }

def _loading_hint_element() -> dict:
    """上下文加载占位元素 — 首卡创建后插入，首字即显时删除."""
    return {
        "tag": "div",
        "icon": {
            "tag": "standard_icon",
            "token": "time_outlined",
            "size": "16px 16px",
        },
        "text": {
            "tag": "lark_md",
            "content": _T["loading_context"][0],
            "i18n_content": _t("loading_context"),
        },
        "element_id": _LOADING_HINT_ELEMENT_ID,
    }

def _build_unified_panel_placeholder(
    *, expanded: bool = False, panel_text_size: str | None = None,
) -> dict:
    """Build empty unified panel placeholder for initial streaming card."""
    en_title, zh_title = _T["agent_process"]
    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": en_title,
            "i18n_content": _i18n(en_title, zh_title),
            "text_color": "grey",
            "text_size": "notation",
        },
        elements=[{"tag": "markdown", "content": " "}],
    )
    panel["element_id"] = UNIFIED_PANEL_ELEMENT_ID
    _apply_text_size_recursive(panel, panel_text_size)
    return panel


def _format_model_display(model: str | None) -> str | None:
    """嘟嘟定制：模型名显示美化（更干净，不挤）。

    - 去 provider 路径前缀（a/b/model → model）
    - 去日期尾巴（-20250514 / -2025-05-14）
    - 过长截断，避免 panel 标题被长 ID 撑丑
    - 前缀在 aiduCAT 对齐后清空（theme.model_prefix = ""），纯显示模型名
    """
    if not model:
        return None
    name = str(model).strip()
    if not name:
        return None
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    name = re.sub(r"-\d{8}$", "", name)
    name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", name)
    if len(name) > 28:
        name = name[:27] + "…"
    return name


def build_panel_header(
    *,
    reasoning_rounds: list,
    current_reasoning_text: str = "",
    tool_steps: list[dict],
    tool_elapsed_ms: float = 0,
    show_reasoning: bool = True,
    model: str | None = None,
) -> dict:
    """Build header dict for unified panel — aiduCAT 对齐: 纯统计，无状态文字."""
    rounds_count = len(reasoning_rounds) + (1 if current_reasoning_text else 0)
    tools_count = len(tool_steps)
    elapsed_str = _format_elapsed(tool_elapsed_ms)

    # 组装: model · 💭N · 🛠️N · ⏱️elapsed（aiduCAT metaHeader 同款）
    th_panel = get_theme()["panel"]
    parts: list[str] = []
    model_disp = _format_model_display(model)
    if model_disp:
        parts.append(f"{th_panel['model_prefix']}{model_disp}")
    parts.extend([
        f"{th_panel['rounds_icon']}{rounds_count}",
        f"{th_panel['tools_icon']}{tools_count}",
        f"{th_panel['elapsed_icon']}{elapsed_str}",
    ])
    stats = th_panel["separator"].join(parts)

    # aiduCAT: header title 是 markdown（notation 字号），不是 plain_text。
    title_el = {
        "tag": "markdown",
        "content": stats,
        "text_size": "notation",
    }

    # aiduCAT: agent logo 放 header icon 槽，icon_position=left，展开不旋转。
    icon_el = {
        "tag": "custom_icon",
        "img_key": _AGENT_LOGO_IMG_KEY,
        "size": "16px 16px",
    }
    return {
        "title": title_el,
        "vertical_align": "center",
        "icon": icon_el,
        "icon_position": "left",
        "icon_expanded_angle": 0,
    }

_REASONING_DISPLAY_LIMIT = 2000  # 单条推理文本最大显示字数

def _truncate_reasoning(text: str) -> str:
    """截断过长推理文本至 _REASONING_DISPLAY_LIMIT."""
    if len(text) <= _REASONING_DISPLAY_LIMIT:
        return text
    suffix = "\n\n... (已截断，共 {} 字)".format(len(text))
    return text[:_REASONING_DISPLAY_LIMIT - len(suffix)] + suffix


def _reasoning_text_element(text: str) -> dict:
    """aiduCAT 对齐: `💭 思考文本`，无轮次标题、无缩进."""
    return {
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": f"💭 {_truncate_reasoning(text)}",
            "text_size": "notation",
        },
    }

def build_panel_children(*, reasoning_rounds: list, current_reasoning_text: str = "", tool_steps: list[dict], show_reasoning: bool = True, panel_events: list[tuple[str, int]] | None = None, max_tool_steps: int = 20, max_reasoning_rounds: int = 20) -> list[dict]:
    """Build child elements for unified panel body. Renders chronologically (panel_events)
    or sequentially (fallback). Trims to max_* limits (Feishu 200-element cap)."""
    trimmed_rounds = 0
    trimmed_tools = 0

    if len(reasoning_rounds) > max_reasoning_rounds:
        trimmed_rounds = len(reasoning_rounds) - max_reasoning_rounds
        reasoning_rounds = reasoning_rounds[-max_reasoning_rounds:]

    if len(tool_steps) > max_tool_steps:
        trimmed_tools = len(tool_steps) - max_tool_steps
        tool_steps = tool_steps[-max_tool_steps:]

    # ── 【嘟嘟定制 v23.3】panel 全局体积预算（防爆第二层）─────────────────
    # 单块钳制(clamp_content)只防"单工具巨无霸"，防不住 N 个中等输出积少成多。
    # 按 UTF-8 字节计量（中文 3 字节/字），从最老的内容开始收纳：
    # 先折旧工具步骤（保留最近2步），不够再折旧推理轮次（保留最近1轮）。
    # 保证 panel 恒定在安全区内 → 根治溢出断屏。
    _PANEL_BUDGET = 8000    # panel children 总字节预算（answer 另有 24K 字符独立预算）
    def _el_size(el_list) -> int:
        return sum(len(json.dumps(e, ensure_ascii=False).encode("utf-8")) for e in el_list)

    tool_steps = list(tool_steps)   # 拷贝，严禁 pop 上游 state 原始列表
    reasoning_rounds = list(reasoning_rounds)
    while len(tool_steps) > 2 and _el_size(
        [e for s in tool_steps for e in _build_tool_step_elements(s)]
    ) > _PANEL_BUDGET:
        tool_steps.pop(0)
        trimmed_tools += 1

    def _reasoning_bytes() -> int:
        return sum(
            len(json.dumps({"t": r.text[:_REASONING_DISPLAY_LIMIT]}, ensure_ascii=False).encode("utf-8"))
            for r in reasoning_rounds
        )

    while (
        len(reasoning_rounds) > 1
        and _el_size([e for s in tool_steps for e in _build_tool_step_elements(s)]) + _reasoning_bytes() > _PANEL_BUDGET
    ):
        reasoning_rounds.pop(0)
        trimmed_rounds += 1
    # ────────────────────────────────────────────────────────

    num_rounds = len(reasoning_rounds) + (1 if current_reasoning_text else 0)

    # Filter panel_events to match trimmed items (offset mapping).
    if panel_events and (trimmed_rounds > 0 or trimmed_tools > 0):
        round_offset = trimmed_rounds
        tool_offset = trimmed_tools
        filtered_events: list[tuple[str, int]] = []
        for kind, idx in panel_events:
            if kind == "reasoning":
                if idx >= round_offset:
                    filtered_events.append((kind, idx - round_offset))
            elif kind == "tool":
                if idx >= tool_offset:
                    filtered_events.append((kind, idx - tool_offset))
        panel_events = filtered_events if filtered_events else None

    children: list[dict] = []

    if trimmed_rounds > 0 or trimmed_tools > 0:
        collapse_parts: list[str] = []
        if trimmed_rounds > 0:
            collapse_parts.append(f"{trimmed_rounds} 轮早期推理")
        if trimmed_tools > 0:
            collapse_parts.append(f"{trimmed_tools} 步早期操作")
        collapse_text = f"{get_theme()['collapse_icon']} 还有 " + "、".join(collapse_parts) + "已折叠"
        children.append({
            "tag": "markdown",
            "content": collapse_text,
            "text_size": "notation",
        })

    if panel_events:
        rendered_tools: set[int] = set()
        for kind, idx in panel_events:
            if kind == "reasoning" and show_reasoning and idx < len(reasoning_rounds):
                round_ = reasoning_rounds[idx]
                # aiduCAT 对齐: 无轮次标题，思考文本直接 💭 进 panel
                if round_.text.strip():
                    children.append(_reasoning_text_element(round_.text))
            elif kind == "tool" and idx < len(tool_steps):
                if idx not in rendered_tools:
                    step = tool_steps[idx]
                    children.extend(_build_tool_step_elements(step))
                    rendered_tools.add(idx)

        # In-progress reasoning.
        if current_reasoning_text and show_reasoning:
            if current_reasoning_text.strip():
                children.append(_reasoning_text_element(current_reasoning_text))

        # Remaining tool steps not in panel_events.
        for i, step in enumerate(tool_steps):
            if i not in rendered_tools:
                children.extend(_build_tool_step_elements(step))

    else:
        # No timeline, render sequentially.
        has_reasoning = show_reasoning and (
            reasoning_rounds or current_reasoning_text
        )
        if has_reasoning:
            for round_ in reasoning_rounds:
                if round_.text.strip():
                    children.append(_reasoning_text_element(round_.text))

            # In-progress reasoning.
            if current_reasoning_text:
                if current_reasoning_text.strip():
                    children.append(_reasoning_text_element(current_reasoning_text))

        # Tool steps.
        for step in tool_steps:
            children.extend(_build_tool_step_elements(step))

    if not children:
        children.append({"tag": "markdown", "content": " "})

    return children

def build_unified_panel(*, reasoning_rounds: list, current_reasoning_text: str = "", tool_steps: list[dict], tool_elapsed_ms: float = 0, show_reasoning: bool = True, expanded: bool = False, element_id: str | None = None, panel_events: list[tuple[str, int]] | None = None, max_tool_steps: int = 20, max_reasoning_rounds: int = 20, border_color: str = "grey", model: str | None = None, panel_text_size: str | None = None, notice_text_size: str | None = None) -> dict:
    """Build full unified panel — 嘟嘟定制: border_color + model 参数."""
    header = build_panel_header(
        reasoning_rounds=reasoning_rounds,
        current_reasoning_text=current_reasoning_text,
        tool_steps=tool_steps,
        tool_elapsed_ms=tool_elapsed_ms,
        show_reasoning=show_reasoning,
        model=model,
    )
    children = build_panel_children(
        reasoning_rounds=reasoning_rounds,
        current_reasoning_text=current_reasoning_text,
        tool_steps=tool_steps,
        show_reasoning=show_reasoning,
        panel_events=panel_events,
        max_tool_steps=max_tool_steps,
        max_reasoning_rounds=max_reasoning_rounds,
    )
    panel = {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": header,
        "border": {"color": border_color, "corner_radius": "5px"},
        "vertical_spacing": "4px",
        "padding": "6px 8px 6px 8px",
        "elements": children,
    }
    panel["element_id"] = element_id or UNIFIED_PANEL_ELEMENT_ID
    _apply_text_size_recursive(panel, panel_text_size)
    if notice_text_size and children and isinstance(children[0].get("content"), str):
        if "已折叠" in children[0]["content"]:
            children[0]["text_size"] = notice_text_size
    return panel

def _build_tool_step_elements(step: dict) -> list[dict]:
    # aiduCAT 对齐: 每个工具只保留一行式标题（emoji 名字 — 摘要），不再展开
    # detail/Result/Error 代码块。原始输出仍在 Hermes 会话与日志里。
    return [_build_tool_step_title(step)]


def _build_tool_step_title(step: dict) -> dict:
    status = step.get("status", "running")
    status_info = _tool_status_info(status)
    title = step.get("title", step.get("name", "tool"))
    detail = str(step.get("detail") or "").strip()
    state_icon = "❌" if status == "error" else ("⏹" if status == "stopped" else "")
    icon_val = step.get("icon", "tool_02")

    # aiduCAT 行格式: `- 🖥️ **Bash** — git status`（aiduCAT 用 markdown 列表行）
    prefix = f"{icon_val} " if is_emoji_icon(icon_val) else ""
    line = f"- {prefix}<font color='{status_info['color']}'>**{_escape_md(title)}**</font>"
    if detail:
        line += f" — {_escape_md(detail)}"
    if state_icon:
        line += f" {state_icon}"
    return {
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": line,
            "text_size": "notation",
        },
    }

def _build_reasoning_round_title(round_index: int, elapsed_ms: float, finalized: bool, failed: bool = False) -> dict:
    """构建推理轮次标题 div. Colors: 进行中 orange-300, 已完成 green, 失败 red."""
    if failed:
        color = "red"
    elif finalized:
        color = "green"
    else:
        color = "orange-300"

    en_label, zh_label = _T["round_n"]
    text = zh_label.format(round_index)  # 用中文格式
    elapsed = _format_elapsed(elapsed_ms) if elapsed_ms > 0 else ""
    if elapsed:
        text += f" · {elapsed}"

    # v2.2.0 泡波样式: 轮次图标走 theme 层（默认 🌊）；emoji 前置进文本，token 走 standard_icon
    round_icon = get_theme()["round_icon"]
    if is_emoji_icon(round_icon):
        content = f"{round_icon} <font color='{color}'>**{text}**</font>"
        return {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": content,
                "text_size": "notation",
            },
        }
    content = f"<font color='{color}'>**{text}**</font>"
    return {
        "tag": "div",
        "icon": {
            "tag": "standard_icon",
            "token": round_icon,
            "size": "16px 16px",
            "color": "grey",
        },
        "text": {
            "tag": "lark_md",
            "content": content,
            "text_size": "notation",
        },
    }

def _build_tool_step_detail(step: dict) -> dict | None:
    detail = step.get("detail", "").strip()
    if not detail:
        return None
    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "plain_text",
            "content": detail,
            "text_color": "grey",
            "text_size": "notation",
        },
    }

def _build_tool_step_output(step: dict) -> dict | None:
    error_block = step.get("error_block")
    result_block = step.get("result_block")

    lines: list[str] = []
    if error_block:
        lines.append("**Error**")
        # 【嘟嘟定制 v23.3】渲染层兜底钳制 — 纵深防御：无论 block 从哪条路径构造，出卡前必钳
        lines.append(
            clamp_content(
                error_block.get("fenced")
                or _format_code_block(error_block.get("content", ""), error_block.get("language", "text"))
            )
        )
    elif result_block:
        lines.append("**Result**")
        lines.append(
            clamp_content(
                result_block.get("fenced")
                or _format_code_block(result_block.get("content", ""), result_block.get("language", "json"))
            )
        )

    if not lines:
        return None

    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "lark_md",
            "content": "\n".join(lines),
            "text_size": "notation",
        },
    }

def _tool_status_info(status: str) -> dict[str, str]:
    return {
        "running": {"label": "", "color": "orange-300"},
        "success": {"label": "", "color": "green"},
        "error": {"label": "", "color": "red"},
    }.get(status, {"label": "", "color": "grey"})

def _format_code_block(content: str, language: str) -> str:
    normalized = content.replace("\r\n", "\n").strip()
    fence = "`" * max(3, _longest_backtick_run(normalized) + 1)
    return f"{fence}{language}\n{normalized}\n{fence}"

def _longest_backtick_run(value: str) -> int:
    matches = _RE_BACKTICK_RUN.findall(value)
    return max((len(m) for m in matches), default=0)

def _escape_md(value: str) -> str:
    return _RE_MD_SPECIAL.sub(r"\\\1", value.replace("\\", "\\\\"))

def _build_error_panel(error_message: str, *, is_aborted: bool = False, expanded: bool = True, card_trace_id: str = "") -> dict:
    """Build collapsible error/interrupt panel. Error: red border. Interrupt: orange."""
    if is_aborted:
        en_label, zh_label = _T["interrupt_panel"]
        border_color = "orange"
        body_content = error_message
        body_i18n = None  # 中断消息无需 i18n
    else:
        en_label, zh_label = _T["error_panel"]
        border_color = "red"
        friendly_en = "AI encountered an error while replying. Please try again."
        friendly_zh = "AI 回复时出现错误，请重试。"
        if card_trace_id:
            friendly_en += f"\n\nDebug ID: `{card_trace_id}`"
            friendly_zh += f"\n\n调试 ID: `{card_trace_id}`"
            friendly_en += "\n\nIf this keeps happening, report the Debug ID to the developer."
            friendly_zh += "\n\n如果反复出错，请把调试 ID 反馈给开发者。"

        tech_detail = error_message.strip() if error_message else ""
        if tech_detail:
            # 【嘟嘟定制 v23.3】技术详情防爆钳制 — 超长堆栈也会撑爆整卡
            tech_detail = clamp_content(tech_detail)
        if tech_detail:
            body_content = f"{friendly_zh}\n\n---\n**技术详情**\n```\n{tech_detail}\n```"
            body_content_en = f"{friendly_en}\n\n---\n**Technical Details**\n```\n{tech_detail}\n```"
            body_i18n = _i18n(body_content_en, body_content)
        else:
            body_content = friendly_zh
            body_i18n = _i18n(friendly_en, friendly_zh)

    markdown_el: dict[str, Any] = {
        "tag": "markdown",
        "content": body_content,
        "text_size": "notation",
    }
    if body_i18n is not None:
        markdown_el["i18n_content"] = body_i18n

    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": en_label,
            "i18n_content": _i18n(en_label, zh_label),
            "text_color": "red" if not is_aborted else "orange",
            "text_size": "notation",
        },
        elements=[markdown_el],
        vertical_spacing="8px",
    )
    panel["border"]["color"] = border_color
    return panel

def _build_background_review_panel(messages: list[str], *, expanded: bool = True, element_id: str | None = None) -> dict[str, Any]:
    """构建后台审查进度面板."""
    en_title, zh_title = _T["bg_review_panel"]
    children: list[dict] = []
    for msg in messages:
        children.append({
            "tag": "markdown",
            "content": msg,
        })
    if not messages:
        children.append({"tag": "markdown", "content": " "})
    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": en_title,
            "i18n_content": _i18n(en_title, zh_title),
            "text_color": "grey",
            "text_size": "notation",
        },
        elements=children,
    )
    if element_id:
        panel["element_id"] = element_id
    return panel

def _build_footer_elements(
    footer_data: dict | None,
    is_error: bool = False,
    is_aborted: bool = False,
    fields: list[list[str]] | None = None,
    show_label: bool = False,
) -> list[dict]:
    # 嘟嘟定制: model 已移入 panel header；默认不渲染 footer（与 reader._default_footer_fields 一致）
    if fields is None:
        fields = []

    data = footer_data or {}
    en_lines: list[str] = []
    zh_lines: list[str] = []
    for row in fields:
        en_parts: list[str] = []
        zh_parts: list[str] = []
        for field in row:
            en, zh = _render_footer_field(field, data, is_error, is_aborted, show_label)
            if en:
                en_parts.append(en)
                if zh:
                    zh_parts.append(zh)
        if en_parts:
            en_lines.append(" · ".join(en_parts))
            zh_lines.append(" · ".join(zh_parts))

    if not en_lines:
        return []

    en_content = "\n".join(en_lines)
    zh_content = "\n".join(zh_lines)
    if is_error:
        en_content = f"<font color='red'>{en_content}</font>"
        zh_content = f"<font color='red'>{zh_content}</font>"

    return [
        {"tag": "hr"},
        {
            "tag": "markdown",
            "content": en_content,
            "i18n_content": _i18n(en_content, zh_content),
            "text_size": "notation",
        },
    ]

def build_preservative_seal_actions(*, partial: bool = False, footer_data: dict | None = None, is_error: bool = False, is_aborted: bool = False, error_message: str = "", footer_fields: list[list[str]] | None = None, footer_show_label: bool = False, existing_elements: set[str] | None = None, card_trace_id: str = "") -> list[dict]:
    """构建保留式封卡 batch_update actions. Inserts error panel + footer via insert_before
    loading_icon, then deletes loading_hint + loading_icon. existing_elements filters deletes."""
    actions: list[dict] = []

    def _elem_exists(eid: str) -> bool:
        return existing_elements is None or eid in existing_elements

    # Error/interrupt panel.
    if error_message:
        actions.append({
            "action": "add_elements",
            "params": {
                "type": "insert_before",
                "target_element_id": _LOADING_ELEMENT_ID,
                "elements": [_build_error_panel(
                    error_message, is_aborted=is_aborted, expanded=True,
                    card_trace_id=card_trace_id,
                )],
            },
        })

    # Background review panel.
    bg_review_messages = footer_data.get("bg_review_messages") if footer_data else None
    if bg_review_messages:
        actions.append({
            "action": "add_elements",
            "params": {
                "type": "insert_before",
                "target_element_id": _LOADING_ELEMENT_ID,
                "elements": [_build_background_review_panel(
                    bg_review_messages,
                    expanded=True,
                )],
            },
        })

    # Partial indicator or footer.
    if partial:
        en_text, zh_text = _T["partial_continues"]
        partial_elements = [
            {"tag": "hr"},
            {
                "tag": "markdown",
                "content": f"▸ {en_text} ↩",
                "i18n_content": _i18n(f"▸ {en_text} ↩", f"▸ {zh_text} ↩"),
            },
        ]
        actions.append({
            "action": "add_elements",
            "params": {
                "type": "insert_before",
                "target_element_id": _LOADING_ELEMENT_ID,
                "elements": partial_elements,
            },
        })
    else:
        footer_elements = _build_footer_elements(
            footer_data,
            is_error=is_error,
            is_aborted=is_aborted,
            fields=footer_fields,
            show_label=footer_show_label,
        )
        if footer_elements:
            actions.append({
                "action": "add_elements",
                "params": {
                    "type": "insert_before",
                    "target_element_id": _LOADING_ELEMENT_ID,
                    "elements": footer_elements,
                },
            })

    # Delete loading hint (may remain if sealed before answer arrived).
    if _elem_exists(_LOADING_HINT_ELEMENT_ID):
        actions.append({
            "action": "delete_elements",
            "params": {
                "element_ids": [_LOADING_HINT_ELEMENT_ID],
            },
        })

    # Delete loading icon.
    if _elem_exists(_LOADING_ELEMENT_ID):
        actions.append({
            "action": "delete_elements",
            "params": {
                "element_ids": [_LOADING_ELEMENT_ID],
            },
        })

    return actions

def _render_footer_field(
    name: str,
    data: dict,
    is_error: bool,
    is_aborted: bool,
    show_label: bool,
) -> tuple[str | None, str | None]:
    if name == "status":
        if is_error:
            return _T["status_error"]
        if is_aborted:
            return _T["status_stopped"]
        return _T["status_completed"]

    if name == "elapsed":
        duration = data.get("duration", 0)
        if isinstance(duration, (int, float)) and duration > 0:
            val = _format_elapsed(duration * 1000)
            if show_label:
                return _T["elapsed"][0].format(val), _T["elapsed"][1].format(val)
            return val, val
        return None, None

    if name == "model":
        v = _format_model_display(data.get("model") or None)
        if v:
            v = f"{get_theme()['footer']['model_prefix']}{v}"  # ☤ 紧贴 model，无空格（飞书小字号更美观）
        return v, v

    if name == "tokens":
        input_t = data.get("input_tokens", 0) or 0
        output_t = data.get("output_tokens", 0) or 0
        reasoning_t = data.get("reasoning_tokens", 0) or 0
        if input_t or output_t:
            v = f"↑ {_compact(input_t)} ↓ {_compact(output_t)}"
            reasoning_icon = get_theme()["footer"]["reasoning_icon"]
            if reasoning_t:
                v += f" {reasoning_icon} {_compact(reasoning_t)}" if reasoning_icon else f" {_compact(reasoning_t)}"
            return v, v
        return None, None

    if name == "context":
        used = data.get("context_used", 0) or 0
        max_c = data.get("context_max", 0) or 0
        if max_c:
            pct = int(used / max_c * 100)
            val = f"{_compact(used)}/{_compact(max_c)} ({pct}%)"
            if show_label:
                return _T["context"][0].format(val), _T["context"][1].format(val)
            return val, val
        return None, None

    if name == "api_calls":
        v = data.get("api_calls", 0) or 0
        if v:
            en_val, zh_val = _T["api_calls"]
            if show_label:
                return f"{en_val} {v}", f"{zh_val} {v}"
            return str(v), str(v)
        return None, None

    if name == "history_offset":
        v = data.get("history_offset", 0) or 0
        if v:
            en_val, zh_val = _T["history_offset"]
            if show_label:
                return f"{en_val} {v}", f"{zh_val} {v}"
            return str(v), str(v)
        return None, None

    if name == "compression_exhausted":
        v = data.get("compression_exhausted", False)
        if v:
            en_val, zh_val = _T["compression_exhausted"]
            return en_val, zh_val
        return None, None

    if name == "cache":
        cache_read = data.get("cache_read_tokens", 0) or 0
        input_total = data.get("input_tokens", 0) or 0
        if cache_read and input_total:
            hit_pct = int(cache_read / input_total * 100)
            v = f"{_compact(cache_read)}/{_compact(input_total)} ({hit_pct}%)"
            if show_label:
                return _T["cache"][0].format(v), _T["cache"][1].format(v)
            return v, v
        return None, None

    if name == "cost":
        cost_usd = data.get("estimated_cost_usd", 0) or 0
        cost_status = data.get("cost_status", "unknown")
        if cost_status == "included":
            return _T["cost_included"]
        if cost_status in ("actual", "estimated") and cost_usd:
            if cost_usd < 0.01:
                val = f"${cost_usd:.4f}"
            elif cost_usd < 1:
                val = f"${cost_usd:.3f}"
            else:
                val = f"${cost_usd:.2f}"
            key = "cost_actual" if cost_status == "actual" else "cost_estimated"
            en_val, zh_val = _T[key]
            if show_label:
                return f"Cost {en_val.format(val.lstrip('$'))}", f"费用 {zh_val.format(val.lstrip('$'))}"
            return en_val.format(val.lstrip('$')), zh_val.format(val.lstrip('$'))
        return None, None

    return None, None

def _compact(n: int) -> str:
    if n >= 1_000_000:
        m = n / 1_000_000
        return f"{int(m)}M" if m >= 100 else f"{m:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)

def _format_elapsed(ms: float) -> str:
    seconds = ms / 1000
    return f"{seconds:.1f}s" if seconds < 60 else f"{int(seconds // 60)}m {int(seconds % 60)}s"
