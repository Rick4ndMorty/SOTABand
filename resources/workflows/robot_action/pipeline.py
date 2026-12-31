"""04 规则式流水线唯一纯函数入口（无大模型、无子进程壳）。

串联：translate_request → run_plan → assemble_evidence。
后续无论 03 走 Python 直调、Workflow 挂接，还是包一层薄 TASK Agent 走总线，
都只需复用 `run_action_request()`，无需改动核心逻辑。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from resources.tools._robot import (
    caps as caps_mod,
    config as config_mod,
    local_http,
    store as store_mod,
)

from .evidence import assemble_evidence
from .orchestrator import OrchestrationError, translate_request
from .state_machine import run_plan
from .trace import (
    _ACTION_CN,
    _INTENT_CN_LABEL,
    _MODALITY_CN_LABEL,
    _STATUS_CN,
    _fmt_ptz,
    append_action_log,
    build_layer_trace,
    build_result_table,
    format_chat_message,
    format_detailed_report,
    save_trace,
)

_ACTION_TO_OPERATE: dict[str, str] = {
    "ptz_position_set": "position",
    "ptz_move": "move",
    "ptz_zoom": "zoom",
    "ptz_center": "center",
    "ptz_stop": "stop",
    "photo_capture": "photo",
    "thermal_measure_once": "thermal",
}


def make_ptz_tool_executor(tool_execute_fn: Callable[..., dict]) -> Callable[[dict, dict], dict]:
    """把 `ptz-closed-loop-control` 的 `execute()` 包装成 `run_plan` 执行回调。"""

    def _exec(step: dict, step_ctx: dict) -> dict:
        action = step.get("action")
        op = _ACTION_TO_OPERATE.get(action)
        if op is None:
            return {
                "phase": "REJECTED",
                "final": True,
                "code": "ACTION_UNSUPPORTED",
                "evidence": "gateway",
                "message": f"ptz-closed-loop-control 不支持动作：{action}",
                "data": {},
                "warnings": [],
            }
        params = step.get("params") if isinstance(step.get("params"), dict) else {}
        kwargs: dict[str, Any] = {"mode": "operate", "action": op}
        if action == "ptz_position_set":
            kwargs["channel"] = params.get("channel", 2)
            if "p" in params:
                kwargs["pan_deg"] = params["p"]
            if "t" in params:
                kwargs["tilt_deg"] = params["t"]
            if "z" in params:
                kwargs["zoom"] = params["z"]
        elif action == "ptz_move":
            kwargs["channel"] = params.get("channel", 2)
            kwargs["direction"] = params.get("direction")
            if "duration_ms" in params:
                kwargs["duration_ms"] = params["duration_ms"]
            if "speed" in params:
                kwargs["speed"] = params["speed"]
        elif action == "ptz_zoom":
            kwargs["channel"] = params.get("channel", 2)
            kwargs["direction"] = params.get("direction")
            if "duration_ms" in params:
                kwargs["duration_ms"] = params["duration_ms"]
        elif action in ("ptz_center", "ptz_stop"):
            kwargs["channel"] = params.get("channel", 2)
        elif action == "photo_capture":
            kwargs["camera_channel"] = params.get("camera_channel", 1)
        elif action == "thermal_measure_once":
            kwargs["type"] = params.get("type")
            kwargs["points"] = params.get("points")

        if step_ctx.get("alert_id"):
            kwargs["alert_id"] = step_ctx["alert_id"]
        if step_ctx.get("step_id"):
            kwargs["step_id"] = step_ctx["step_id"]

        raw = tool_execute_fn(**kwargs)
        text = ((raw or {}).get("data") or {}).get("text")
        try:
            parsed = json.loads(text) if isinstance(text, str) and text else {}
        except ValueError:
            parsed = {}
        steps = parsed.get("steps") if isinstance(parsed, dict) else None
        if isinstance(steps, list) and steps and isinstance(steps[0], dict) and isinstance(
                steps[0].get("result"), dict):
            step_res = dict(steps[0]["result"])
            # TRADEOFF: 工具层 ptz-closed-loop-control 内部失败收尾保留其既有 stop+center，
            # 这里仅透出 _cleanup_done/_tool_cleanup 避免状态机二次重复补发 ptz_stop；
            # 直调 _robot.handlers.dispatch 时仍采用仅补停 ptz_stop 不擅自回中策略 |
            # 降低: 失败收尾双发 ptz_stop 撞单任务串行 | 增加: 两条执行路径收尾语义略有差异 |
            # 触发重构条件: 若 03/业务确认 ptz-closed-loop-control operate 也不再自动回中时统一收口
            tool_cleanup = parsed.get("cleanup")
            if isinstance(tool_cleanup, list) and tool_cleanup:
                step_res["_cleanup_done"] = True
                step_res["_tool_cleanup"] = tool_cleanup
            return step_res
        return {
            "phase": "FAILED",
            "final": True,
            "code": "INTERNAL_ERROR",
            "evidence": "gateway",
            "message": (raw or {}).get("message") or "工具未返回步骤结果",
            "data": {},
            "warnings": [],
        }

    return _exec


def _default_robot_data_dir() -> Path:
    """机器人运行数据目录：优先 SOTABAND_USER_HOME，其次 SOTABAND_HOME/<uid>，最后项目父目录 SB-USER/<uid>。"""
    user_home = (os.environ.get("SOTABAND_USER_HOME") or "").strip()
    if user_home:
        return (Path(user_home).expanduser() / "data" / "robot").resolve()
    uid = (os.environ.get("SOTABAND_USER_ID") or "0").strip() or "0"
    home = (os.environ.get("SOTABAND_HOME") or "").strip()
    if home:
        return (Path(home).expanduser() / uid / "data" / "robot").resolve()
    return (Path(__file__).resolve().parents[4] / "SB-USER" / uid / "data" / "robot").resolve()


def _failed_bundle(request: dict | Any, *,
                   error_code: str,
                   warning: str,
                   error_detail: dict) -> dict[str, Any]:
    req = request if isinstance(request, dict) else {}
    pt = req.get("passthrough") if isinstance(req.get("passthrough"), dict) else {}
    return {
        "alert_id": req.get("alert_id"),
        "observation_id": req.get("observation_id"),
        "step_id": req.get("step_id"),
        "mission_id": "",
        "intent": req.get("intent"),
        "request_ids": [],
        "status": "FAILED",
        "error_code": error_code,
        "retryable": False,
        "evidence": None,
        "files": [],
        "pose": None,
        "pose_source": None,
        "ptz_before": None,
        "ptz": None,
        "frame_ts": None,
        "thermal": None,
        "passthrough": dict(pt),
        "reconciliation": {
            "planned_steps": 0,
            "attempted_steps": 0,
            "succeeded_steps": 0,
            "failed_steps": 0,
            "skipped_steps": 0,
            "timeout_seen": False,
            "timeout_reconciled_count": 0,
            "post_timeout_ptz": None,
            "error": error_detail,
        },
        "cleanup": [],
        "tool_results": [],
        "warnings": [warning],
        "abort_reason": None,
    }


def build_live_context(*,
                       alert_id: str | None = None,
                       env_file: str | Path | None = None,
                       data_dir: str | Path | None = None,
                       hmtd_ws: bool | None = None) -> dict[str, Any]:
    """装配直连真机网关所需的运行上下文（gw / store / caps / mission_id / out_dir）。

    TRADEOFF: 复用 `_robot` 共享库的 `config.load`、`LocalGateway`、`Caps` 与 `Store`，
    不单独重写连接/存储层，也不把配置写入 `os.environ` |
    降低: 真机直连协议、幂等与审计语义和工具层漂移的风险 |
    增加: 装配入口依赖 `_robot` 包（仍零平台公共启动代码侵入） |
    触发重构条件: 03 明确改为通过 HTTP/MCP 远程调用 04 工具且不再直调 Python 入口时
    """
    cfg = config_mod.load(env_file=env_file, hmtd_ws=hmtd_ws)
    gw = local_http.LocalGateway(cfg.gateway_url, cfg.token, hmtd_ws=cfg.hmtd_ws)
    base_dir = (Path(data_dir) if data_dir is not None else _default_robot_data_dir()).resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    db = store_mod.Store(str(base_dir / "adapter.db"))
    caps_obj = caps_mod.Caps(gw)
    eff_alert_id = (
        alert_id.strip()
        if isinstance(alert_id, str) and alert_id.strip()
        else f"adhoc:robot-action:{time.time_ns()}"
    )
    mission_id = db.ensure_mission(eff_alert_id)
    out_path = base_dir / "evidence"
    out_path.mkdir(parents=True, exist_ok=True)
    return {
        "gw": gw,
        "store": db,
        "caps": caps_obj,
        "mission_id": mission_id,
        "alert_id": eff_alert_id,
        "out_dir": str(out_path),
        "warnings": ["mission_placeholder"],
    }


def run_action_request(request: dict, *,
                       executor: Callable[[dict, dict], dict] | None = None,
                       ctx: dict | None = None,
                       ptz_reader: Callable[[], dict | None] | None = None,
                       round_budget_s: float = 120.0,
                       step_interval_s: float = 0.0,
                       clock: Callable[[], float] = time.monotonic,
                       sleeper: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """执行一次 03 -> 04 意图/词条请求，返回标准化新证据包。"""
    try:
        plan = translate_request(request)
    except OrchestrationError as exc:
        return _failed_bundle(
            request,
            error_code="INVALID_PARAMS",
            warning="invalid_request",
            error_detail=exc.detail,
        )

    outcome = run_plan(
        plan,
        executor=executor,
        ctx=ctx,
        ptz_reader=ptz_reader,
        round_budget_s=round_budget_s,
        step_interval_s=step_interval_s,
        clock=clock,
        sleeper=sleeper,
    )
    return assemble_evidence(plan, outcome)


def run_live_action_request(request: dict, *,
                            env_file: str | Path | None = None,
                            data_dir: str | Path | None = None,
                            hmtd_ws: bool | None = None,
                            round_budget_s: float = 120.0,
                            step_interval_s: float = 0.0,
                            clock: Callable[[], float] = time.monotonic,
                            sleeper: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """直连真机网关执行一次 03 -> 04 请求，返回标准化新证据包。

    先做纯规则校验，参数非法时不读 `.env.robot.local`、不建库/目录；
    配置缺失或非法时返回标准 `FAILED`（`CONFIG_SCOPE_ERROR`），不抛未捕获异常。
    """
    try:
        plan = translate_request(request)
    except OrchestrationError as exc:
        return _failed_bundle(
            request,
            error_code="INVALID_PARAMS",
            warning="invalid_request",
            error_detail=exc.detail,
        )

    try:
        ctx = build_live_context(
            alert_id=plan.get("alert_id"),
            env_file=env_file,
            data_dir=data_dir,
            hmtd_ws=hmtd_ws,
        )
    except config_mod.ConfigError as exc:
        return _failed_bundle(
            request,
            error_code="CONFIG_SCOPE_ERROR",
            warning="config_error",
            error_detail={"message": str(exc)},
        )

    outcome = run_plan(
        plan,
        ctx=ctx,
        round_budget_s=round_budget_s,
        step_interval_s=step_interval_s,
        clock=clock,
        sleeper=sleeper,
    )
    return assemble_evidence(plan, outcome)


def run_live_action_with_trace(request: dict, *,
                               env_file: str | Path | None = None,
                               data_dir: str | Path | None = None,
                               hmtd_ws: bool | None = None,
                               dry_run: bool = False,
                               mock_current_ptz: dict | None = None,
                               round_budget_s: float = 120.0,
                               step_interval_s: float = 0.0,
                               clock: Callable[[], float] = time.monotonic,
                               sleeper: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """执行一次 03 -> 04 请求（支持 dry_run 演练）并生成/落盘完整 6 层执行轨迹与实时日志。"""
    base_dir = (Path(data_dir) if data_dir is not None else _default_robot_data_dir()).resolve()
    traces_dir = base_dir / "traces"
    log_file = base_dir / "robot_action.log"
    run_log_lines: list[str] = []
    gw_url: str | None = None

    def _log(line: str) -> None:
        if isinstance(line, str) and line.strip():
            run_log_lines.append(f"{time.strftime('%H:%M:%S')}  {line}")
        try:
            append_action_log(log_file, [line])
        except Exception:
            pass

    def _log_raw(line: str) -> None:
        try:
            append_action_log(log_file, [line], raw=True)
        except Exception:
            pass

    def _finish_result(*, ok: bool, trace_id: str, trace_file: str,
                       layer_trace: dict, plan_obj: dict | None,
                       bundle_obj: dict | None, dry_flag: bool) -> dict[str, Any]:
        detailed_report = format_detailed_report(
            layer_trace, trace_id=trace_id, log_file=str(log_file), bundle=bundle_obj,
        )
        chat_message = format_chat_message(
            layer_trace, log_file=str(log_file), bundle=bundle_obj,
        )
        table_columns, table_rows = build_result_table(layer_trace, bundle=bundle_obj)
        if not dry_flag and bundle_obj is not None:
            l5 = ((layer_trace or {}).get("layers") or {}).get("layer_5_state_machine") or {}
            rec = l5.get("reconciliation") or {}
            st_txt = _STATUS_CN.get(str(bundle_obj.get("status")), str(bundle_obj.get("status")))
            retry_txt = "，可重试" if bundle_obj.get("retryable") else ""
            files = list(bundle_obj.get("files") or [])
            dl_n = sum(1 for f in files if isinstance(f, dict) and f.get("download_state") == "DOWNLOADED")
            photo_tail = f" | 照片: {dl_n}/{len(files)} 张 | 拍摄后: {_fmt_ptz(bundle_obj.get('ptz'))}" if files or ok else ""
            _log(
                f"[结果汇总]      {st_txt}（{rec.get('succeeded_steps', 0)}/{rec.get('planned_steps', 0)} 步完成{retry_txt}）"
                f"{photo_tail} | 记录号: {trace_id}"
            )
        _log_raw("====================================================================")
        return {
            "ok": ok,
            "dry_run": dry_flag,
            "gateway_url": gw_url,
            "trace_id": trace_id,
            "trace_file": trace_file,
            "log_file": str(log_file),
            "log_lines": list(run_log_lines),
            "human_summary": layer_trace["human_summary"],
            "chat_message": chat_message,
            "detailed_report": detailed_report,
            "table_columns": table_columns,
            "table_rows": table_rows,
            "layer_trace": layer_trace,
            "plan": plan_obj,
            "evidence_bundle": bundle_obj,
        }

    req_summary = request if isinstance(request, dict) else {}
    _banner_ts = time.strftime("%Y-%m-%d %H:%M:%S")
    _intent_raw = req_summary.get("intent")
    _intent_txt = _INTENT_CN_LABEL.get(_intent_raw, str(_intent_raw) if _intent_raw else "自定义动作列表")
    _mods_raw = req_summary.get("modalities") or ["visible"]
    _mods_txt = "、".join(_MODALITY_CN_LABEL.get(m, str(m)) for m in _mods_raw) if isinstance(_mods_raw, list) else str(_mods_raw)
    run_log_lines.append(f"[{_banner_ts}] 复拍任务开始 | 意图: {_intent_txt}（画面: {_mods_txt}）")
    _log_raw("")
    _log_raw("====================================================================")
    _log_raw(f"[{_banner_ts}] 复拍任务开始")
    _log_raw(f"  意图  : {_intent_txt}（画面: {_mods_txt}）")

    if mock_current_ptz is not None and not dry_run:
        err_detail = {
            "field": "mock_current_ptz",
            "message": "mock_current_ptz 仅允许在 dry_run=true 时使用",
        }
        bundle = _failed_bundle(
            request,
            error_code="INVALID_PARAMS",
            warning="mock_current_ptz_forbidden_in_live",
            error_detail=err_detail,
        )
        layer_trace = build_layer_trace(
            request=request,
            bundle=bundle,
            dry_run=False,
            orchestration_error=err_detail,
        )
        trace_id, trace_file = save_trace(traces_dir, {
            "ok": False,
            "dry_run": False,
            "layer_trace": layer_trace,
            "evidence_bundle": bundle,
        })
        _log_raw("--------------------------------------------------------------------")
        _log(f"[1/6 意图解析]  失败 -> {err_detail['message']}")
        return _finish_result(
            ok=False, trace_id=trace_id, trace_file=trace_file,
            layer_trace=layer_trace, plan_obj=None, bundle_obj=bundle, dry_flag=False,
        )

    try:
        plan = translate_request(
            request,
            current_ptz=mock_current_ptz if dry_run else None,
        )
    except OrchestrationError as exc:
        bundle = _failed_bundle(
            request,
            error_code="INVALID_PARAMS",
            warning="invalid_request",
            error_detail=exc.detail,
        )
        layer_trace = build_layer_trace(
            request=request,
            bundle=bundle,
            dry_run=dry_run,
            mock_current_ptz=mock_current_ptz,
            orchestration_error={"message": exc.message, **exc.detail},
        )
        trace_id, trace_file = save_trace(traces_dir, {
            "ok": False,
            "dry_run": dry_run,
            "layer_trace": layer_trace,
            "evidence_bundle": bundle,
        })
        _log_raw("--------------------------------------------------------------------")
        _log(f"[1/6 意图解析]  失败 -> {exc.message}")
        return _finish_result(
            ok=False, trace_id=trace_id, trace_file=trace_file,
            layer_trace=layer_trace, plan_obj=None, bundle_obj=bundle, dry_flag=dry_run,
        )

    steps_brief = " -> ".join(
        _ACTION_CN.get(str(s.get("action")), str(s.get("action")))
        for s in (plan.get("steps") or [])
    )

    if dry_run:
        _log_raw("--------------------------------------------------------------------")
        _log(f"[1/6 意图解析]  通过 -> {steps_brief or '无'}")
        layer_trace = build_layer_trace(
            request=request,
            plan=plan,
            dry_run=True,
            mock_current_ptz=mock_current_ptz,
        )
        trace_id, trace_file = save_trace(traces_dir, {
            "ok": True,
            "dry_run": True,
            "layer_trace": layer_trace,
            "plan": plan,
            "evidence_bundle": None,
        })
        _log(f"[结果汇总]      演练完成 | 记录号: {trace_id}")
        return _finish_result(
            ok=True, trace_id=trace_id, trace_file=trace_file,
            layer_trace=layer_trace, plan_obj=plan, bundle_obj=None, dry_flag=True,
        )

    try:
        ctx = build_live_context(
            alert_id=plan.get("alert_id"),
            env_file=env_file,
            data_dir=base_dir,
            hmtd_ws=hmtd_ws,
        )
    except config_mod.ConfigError as exc:
        bundle = _failed_bundle(
            request,
            error_code="CONFIG_SCOPE_ERROR",
            warning="config_error",
            error_detail={"message": str(exc)},
        )
        layer_trace = build_layer_trace(
            request=request,
            plan=plan,
            bundle=bundle,
            dry_run=False,
            config_error=str(exc),
        )
        trace_id, trace_file = save_trace(traces_dir, {
            "ok": False,
            "dry_run": False,
            "layer_trace": layer_trace,
            "plan": plan,
            "evidence_bundle": bundle,
        })
        _log_raw("--------------------------------------------------------------------")
        _log(f"[1/6 意图解析]  通过 -> {steps_brief or '无'}")
        _log(f"[2/6 网关配置]  失败 -> {exc}")
        return _finish_result(
            ok=False, trace_id=trace_id, trace_file=trace_file,
            layer_trace=layer_trace, plan_obj=plan, bundle_obj=bundle, dry_flag=False,
        )

    gw_url = str(getattr(ctx.get("gw"), "base_url", "") or "").strip() or None
    if gw_url:
        run_log_lines.append(f"  网关  : {gw_url}")
        _log_raw(f"  网关  : {gw_url}")
    _log_raw("--------------------------------------------------------------------")
    _log(f"[1/6 意图解析]  通过 -> {steps_brief or '无'}")

    db_obj = ctx.get("store")
    db_path = getattr(db_obj, "db_path", None)
    outcome = run_plan(
        plan,
        ctx=ctx,
        round_budget_s=round_budget_s,
        step_interval_s=step_interval_s,
        clock=clock,
        sleeper=sleeper,
        log_hook=_log,
    )
    bundle = assemble_evidence(plan, outcome)
    layer_trace = build_layer_trace(
        request=request,
        plan=plan,
        outcome=outcome,
        bundle=bundle,
        dry_run=False,
        db_path=db_path,
        gateway_url=gw_url,
    )
    ok = bundle.get("status") == "OK"
    trace_id, trace_file = save_trace(traces_dir, {
        "ok": ok,
        "dry_run": False,
        "layer_trace": layer_trace,
        "plan": plan,
        "evidence_bundle": bundle,
    })
    return _finish_result(
        ok=ok, trace_id=trace_id, trace_file=trace_file,
        layer_trace=layer_trace, plan_obj=plan, bundle_obj=bundle, dry_flag=False,
    )
