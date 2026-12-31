"""04 动作适配链路（纯规则、零大模型）：意图翻译、状态机对账与新证据包组装。"""

from .evidence import assemble_evidence
from .orchestrator import (
    INTENT_TEMPLATES,
    STEP_PRESETS,
    OrchestrationError,
    resolve_relative_ptz,
    translate_request,
)
from .pipeline import (
    build_live_context,
    make_ptz_tool_executor,
    run_action_request,
    run_live_action_request,
    run_live_action_with_trace,
)
from .state_machine import run_plan
from .trace import (
    append_action_log,
    build_layer_trace,
    format_chat_message,
    format_detailed_report,
    list_traces,
    load_trace,
)

__all__ = [
    "INTENT_TEMPLATES",
    "STEP_PRESETS",
    "OrchestrationError",
    "resolve_relative_ptz",
    "translate_request",
    "run_plan",
    "assemble_evidence",
    "append_action_log",
    "build_live_context",
    "build_layer_trace",
    "format_chat_message",
    "format_detailed_report",
    "list_traces",
    "load_trace",
    "make_ptz_tool_executor",
    "run_action_request",
    "run_live_action_request",
    "run_live_action_with_trace",
]
