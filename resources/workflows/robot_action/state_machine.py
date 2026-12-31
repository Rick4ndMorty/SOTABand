"""04 执行状态机与对账器（宏观多步调度，零大模型）。

职责：
- 按序执行 `orchestrator.translate_request()` 产出的受限动作序列；
- 共享整轮绝对截止时间 `round_deadline`；
- 命中让渡码（`SUPERSEDED`/`CONTROL_OCCUPIED`/`LOCAL_PRIORITY`）立即中止为
  `INTERRUPTED`，绝不发补停/回中；
- 前置云台动作失败/超时时，仅补发 `ptz_stop`（等待终态防串行撞单，**不擅自回中**），
  跳过依赖它的后续拍照步骤；
- 多模态兄弟拍照互相独立：一路失败或下载失败标 `DEGRADED`，另一路照常完成；
- 任一步 `TIMEOUT` 时只读一次最新状态快照，把客观云台角度写入 `reconciliation`。
"""
from __future__ import annotations

import secrets
import time
from typing import Any, Callable

from resources.tools._robot import caps as caps_mod
from resources.tools._robot import errors as errors_mod
from resources.tools._robot import handlers
from resources.tools._robot import hmtd_ws as hmtd_ws_mod
from resources.tools._robot import local_http as local_http_mod
from resources.tools._robot import state as state_mod

from .orchestrator import OrchestrationError, resolve_relative_ptz
from .trace import _fmt_ptz, format_error_cn, format_policy_cn, format_step_cn

ABORT_CODES = frozenset({"SUPERSEDED", "CONTROL_OCCUPIED", "LOCAL_PRIORITY"})
# TRADEOFF: 调度循环本身是通用的，但 `PTZ_MOTION_ACTIONS`、执行前读取 `ptz_before` 与
# `_run_cleanup_stop` 目前仅面向首批「云台 + 拍照」取证动作域，先不提前抽象钩子注册表 |
# 降低: 只有单个动作域时的过度设计与间接调用成本 |
# 增加: 宏观状态机内含少量云台专属前置读取与失败补停分支 |
# 触发重构条件: `robot_action` 接入第二类控制动作域（如 `route_task_*` 或声光/导航）时，
# 把前置状态读取与失败收尾回调改为按动作域查表挂接
PTZ_MOTION_ACTIONS = frozenset({"ptz_position_set", "ptz_move", "ptz_zoom", "ptz_center"})
_NO_CLEANUP_CODES = frozenset({
    "NOT_ONLINE", "INVALID_PARAMS", "PRECONDITION_FAILED",
    "EXPIRED", "RATE_LIMITED", "ACTION_UNSUPPORTED", "DUPLICATE_REQUEST",
})


def _should_cleanup_stop(res: dict) -> bool:
    """仅在指令可能已送达设备并驱动云台时补发 ptz_stop；前置拒绝/离线/限流跳过。"""
    if res.get("phase") == "REJECTED":
        return False
    return res.get("code") not in _NO_CLEANUP_CODES


def _default_executor(step: dict, step_ctx: dict) -> dict:
    return handlers.dispatch(step["action"], step["params"], step_ctx)


def _step_ok(action: str, res: dict) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if res.get("phase") != "SUCCEEDED":
        reasons.append(f"phase={res.get('phase')}")
    if res.get("final") is not True:
        reasons.append("final=false")
    if res.get("code") != "OK":
        reasons.append(f"code={res.get('code')}")
    rule = state_mod.CompletionRule.for_tool(action)
    ev = res.get("evidence")
    if ev not in rule.terminal_evidence:
        reasons.append(f"evidence={ev} 未达要求（{'/'.join(sorted(rule.terminal_evidence))}）")
    return (not reasons), reasons


def _probe_post_timeout_ptz(ctx: dict) -> dict | None:
    gw = ctx.get("gw")
    if gw is None:
        return None
    try:
        snap = gw.status() or {}
        return caps_mod.ptz_from_snapshot(snap)
    except Exception:
        return None


def _read_current_ptz_detail(
    ctx: dict,
    ptz_reader: Callable[[], dict | None] | None,
) -> tuple[dict | None, dict | None]:
    """读取当前云台角度，并在失败时返回精确诊断（绝不包含令牌）。"""
    if ptz_reader is not None:
        try:
            got = ptz_reader()
            return (dict(got), None) if isinstance(got, dict) else (None, None)
        except Exception as exc:
            return None, {
                "code": "PRECONDITION_FAILED",
                "retryable": True,
                "warning": "ptz_before_unavailable",
                "reason": f"云台角度读取异常：{type(exc).__name__}",
            }

    gw = ctx.get("gw")
    if gw is not None:
        gw_url = str(getattr(gw, "base_url", "") or "").strip() or "未知地址"
        try:
            snap = gw.status()
        except local_http_mod.GatewayError as exc:
            if exc.status_code in (401, 403):
                return None, {
                    "code": "PRECONDITION_FAILED",
                    "retryable": False,
                    "warning": "gateway_auth_failed",
                    "reason": f"网关鉴权失败（HTTP {exc.status_code}，地址 {gw_url}），请检查令牌是否一致",
                }
            if exc.timed_out:
                return None, {
                    "code": "TIMEOUT",
                    "retryable": True,
                    "warning": "gateway_timeout",
                    "reason": f"连接网关超时（{gw_url}），请确认网关服务响应正常",
                }
            return None, {
                "code": "NOT_ONLINE",
                "retryable": True,
                "warning": "gateway_unreachable",
                "reason": f"无法连接网关 {gw_url}（服务未启动或端口不对）",
            }
        except Exception as exc:
            return None, {
                "code": "NOT_ONLINE",
                "retryable": True,
                "warning": "gateway_unreachable",
                "reason": f"读取网关状态失败（{gw_url}：{type(exc).__name__}）",
            }

        if isinstance(snap, dict) and snap.get("robot_online") is False:
            return None, {
                "code": "NOT_ONLINE",
                "retryable": True,
                "warning": "robot_offline",
                "reason": f"网关已连通（{gw_url}），但机器狗当前不在线",
            }

        snap_dict = snap if isinstance(snap, dict) else {}
        ptz = caps_mod.ptz_from_snapshot(snap_dict)
        if ptz is not None:
            return ptz, None
        ws_err = hmtd_ws_mod.LAST_ERROR
        if ws_err:
            return None, {
                "code": "PRECONDITION_FAILED",
                "retryable": True,
                "warning": "ptz_before_unavailable",
                "reason": f"网关已连通（{gw_url}），但云台遥测失败：{ws_err}",
            }
        q_status = caps_mod.position_quality(snap_dict).get("status") or "UNKNOWN"
        return None, {
            "code": "PRECONDITION_FAILED",
            "retryable": True,
            "warning": "ptz_before_unavailable",
            "reason": f"网关已连通（{gw_url}），但未拿到有效云台角度（遥测状态：{q_status}）",
        }

    fallback = ctx.get("current_ptz")
    return (dict(fallback), None) if isinstance(fallback, dict) else (None, None)


def _read_current_ptz(ctx: dict,
                      ptz_reader: Callable[[], dict | None] | None) -> dict | None:
    ptz, _ = _read_current_ptz_detail(ctx, ptz_reader)
    return ptz


def _run_cleanup_stop(step: dict, step_ctx: dict,
                      executor: Callable[[dict, dict], dict]) -> dict | None:
    action = step.get("action")
    if action not in PTZ_MOTION_ACTIONS:
        return None
    params = step.get("params") if isinstance(step.get("params"), dict) else {}
    ch = params.get("channel")
    if ch not in (2, 3):
        return None

    stop_step = {
        "seq": step.get("seq"),
        "action": "ptz_stop",
        "tool_name": "ptz-closed-loop-control",
        "params": {"channel": ch},
    }
    stop_ctx = dict(step_ctx)
    stop_ctx.pop("_policy_decision", None)
    stop_ctx["_wait_stop_final"] = True
    stop_ctx["step_id"] = f"{step_ctx.get('step_id') or 'step'}-stop-{time.time_ns()}"
    try:
        tr = executor(stop_step, stop_ctx)
    except Exception as exc:
        return {
            "channel": ch, "action": "ptz_stop", "phase": "FAILED",
            "final": True, "code": "INTERNAL_ERROR", "accepted": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    data = tr.get("data") if isinstance(tr.get("data"), dict) else {}
    return {
        "channel": ch,
        "action": "ptz_stop",
        "request_id": tr.get("request_id"),
        "phase": tr.get("phase"),
        "final": tr.get("final"),
        "code": tr.get("code"),
        "evidence": tr.get("evidence"),
        "accepted": bool(data.get("accepted")),
    }


def run_plan(plan: dict, *,
             executor: Callable[[dict, dict], dict] | None = None,
             ctx: dict | None = None,
             ptz_reader: Callable[[], dict | None] | None = None,
             log_hook: Callable[[str], None] | None = None,
             round_budget_s: float = 120.0,
             step_interval_s: float = 0.0,
             clock: Callable[[], float] = time.monotonic,
             sleeper: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """执行已校验计划并返回 `run_outcome`（含每步轨迹与对账摘要）。"""
    def _emit_log(msg: str) -> None:
        if log_hook is None:
            return
        try:
            log_hook(msg)
        except Exception:
            pass

    exec_fn = executor or _default_executor
    base_ctx = dict(ctx or {})
    steps_in = list(plan.get("steps") or [])
    base_step_id = plan.get("step_id")
    adhoc_step_prefix = f"adhoc-{time.time_ns()}-{secrets.token_hex(4)}"
    alert_id = plan.get("alert_id")
    mission_id = base_ctx.get("mission_id") or ""
    round_deadline = clock() + max(0.0, float(round_budget_s))

    records: list[dict[str, Any]] = []
    cleanups: list[dict[str, Any]] = []
    warnings: list[str] = []
    aborted = False
    abort_reason: str | None = None
    budget_exhausted = False
    prereq_failed = False
    degraded = False
    timeout_reconciled_count = 0
    post_timeout_ptz: dict | None = None
    saw_timeout = False
    ptz_before: dict | None = None
    ptz_before_read = False
    ptz_probe_err: dict | None = None

    def _skip_remaining(start_idx: int, reason: str) -> None:
        for rest in steps_in[start_idx:]:
            records.append({
                "seq": rest["seq"],
                "action": rest["action"],
                "tool_name": rest.get("tool_name"),
                "params": dict(rest.get("params") or {}),
                "media_type": rest.get("media_type"),
                "depends_on_previous": bool(rest.get("depends_on_previous")),
                "why": rest.get("why", ""),
                "attempted": False,
                "skipped": True,
                "skip_reason": reason,
                "ok": False,
                "result": None,
                "reasons": [reason],
                "elapsed_ms": 0,
            })

    for idx, step in enumerate(steps_in):
        if clock() >= round_deadline:
            budget_exhausted = True
            warnings.append("round_budget_exhausted")
            _skip_remaining(idx, "round_budget_exhausted")
            break

        for pre_w in (step.get("warnings") or []):
            if pre_w not in warnings:
                warnings.append(pre_w)

        rel_adjust = step.get("relative_adjust")
        need_ptz_before = (
            step["action"] in PTZ_MOTION_ACTIONS or isinstance(rel_adjust, dict)
        )
        if need_ptz_before and not ptz_before_read:
            ptz_before, ptz_probe_err = _read_current_ptz_detail(base_ctx, ptz_reader)
            ptz_before_read = True
            if ptz_before is not None:
                _emit_log(f"[2/6 角度读取]  当前 -> {_fmt_ptz(ptz_before)}")
            elif ptz_probe_err is not None:
                _emit_log(f"[2/6 角度读取]  失败 -> {ptz_probe_err['reason']}")
            else:
                _emit_log("[2/6 角度读取]  失败 -> 未能读取当前云台角度")

        exec_step = step
        step_params = step.get("params") if isinstance(step.get("params"), dict) else {}
        if isinstance(rel_adjust, dict) and not any(
                axis in step_params for axis in ("p", "t", "z")):
            try:
                resolved_params, rel_warnings = resolve_relative_ptz(ptz_before, rel_adjust)
            except OrchestrationError as exc:
                if ptz_probe_err is not None:
                    fail_code = str(ptz_probe_err.get("code") or "PRECONDITION_FAILED")
                    fail_msg = str(ptz_probe_err.get("reason") or exc.message)
                    fail_retryable = bool(ptz_probe_err.get("retryable", True))
                    warn_key = ptz_probe_err.get("warning")
                    step_warn = [str(warn_key)] if warn_key else []
                    fail_data = {**dict(exc.detail), "probe_error": dict(ptz_probe_err)}
                else:
                    fail_code = "PRECONDITION_FAILED"
                    fail_msg = exc.message
                    fail_retryable = True
                    step_warn = ["ptz_before_unavailable"]
                    fail_data = dict(exc.detail)
                    _emit_log(f"[2/6 角度换算]  已安全停止 -> {exc.message}")
                fail_res = {
                    "request_id": None,
                    "phase": "REJECTED",
                    "final": True,
                    "code": fail_code,
                    "evidence": "gateway",
                    "message": fail_msg,
                    "data": fail_data,
                    "warnings": step_warn,
                    "retryable": fail_retryable,
                }
                for w in step_warn:
                    if w not in warnings:
                        warnings.append(w)
                records.append({
                    "seq": step["seq"],
                    "action": step["action"],
                    "tool_name": step.get("tool_name"),
                    "params": dict(step_params),
                    "media_type": step.get("media_type"),
                    "depends_on_previous": bool(step.get("depends_on_previous")),
                    "why": step.get("why", ""),
                    "attempted": True,
                    "skipped": False,
                    "skip_reason": "",
                    "ok": False,
                    "result": fail_res,
                    "reasons": [fail_msg],
                    "elapsed_ms": 0,
                })
                prereq_failed = True
                _skip_remaining(idx + 1, "prerequisite_ptz_failed")
                break
            for w in rel_warnings:
                if w not in warnings:
                    warnings.append(w)
            exec_step = dict(step)
            exec_step["params"] = resolved_params
            clamp_txt = f"（已限幅：{', '.join(rel_warnings)}）" if rel_warnings else ""
            _emit_log(f"[2/6 角度换算]  目标 -> {format_step_cn(exec_step['action'], resolved_params)}{clamp_txt}")

        step_ctx = dict(base_ctx)
        step_ctx["deadline"] = round_deadline
        step_ctx.pop("_policy_decision", None)
        if alert_id is not None:
            step_ctx["alert_id"] = alert_id
        if base_step_id:
            step_ctx["step_id"] = f"{base_step_id}-s{int(exec_step['seq']):02d}"
        else:
            step_ctx["step_id"] = f"{adhoc_step_prefix}-s{int(exec_step['seq']):02d}"
        if mission_id:
            step_ctx["mission_id"] = mission_id

        step_label = format_step_cn(exec_step["action"], exec_step.get("params"))
        started = clock()
        try:
            res = exec_fn(exec_step, step_ctx)
            if not isinstance(res, dict):
                res = {
                    "phase": "FAILED", "final": True, "code": "INTERNAL_ERROR",
                    "evidence": "gateway", "message": "executor returned non-dict",
                    "data": {}, "warnings": [],
                }
        except Exception as exc:
            res = {
                "phase": "FAILED", "final": True, "code": "INTERNAL_ERROR",
                "evidence": "gateway", "message": f"{type(exc).__name__}: {exc}",
                "data": {}, "warnings": [],
            }
        elapsed_ms = int(max(0.0, clock() - started) * 1000)
        raw_policy = step_ctx.get("_policy_decision")
        if isinstance(raw_policy, dict):
            policy_info: dict[str, Any] | None = dict(raw_policy)
        elif isinstance(res.get("data"), dict) and isinstance(res["data"].get("policy"), dict):
            policy_info = dict(res["data"]["policy"])
        else:
            policy_info = None
        if not mission_id and isinstance(res.get("mission_id"), str) and res.get("mission_id"):
            mission_id = res["mission_id"]

        step_warnings = list(res.get("warnings") or [])
        for w in step_warnings:
            if w not in warnings:
                warnings.append(w)
        if ("submit_timeout_reconciled" in step_warnings
                or "media_timeout_reconciled" in step_warnings):
            timeout_reconciled_count += 1

        code = res.get("code")
        ok, reasons = _step_ok(step["action"], res)
        if res.get("phase") == "TIMEOUT" or code == "TIMEOUT":
            saw_timeout = True
            if post_timeout_ptz is None:
                post_timeout_ptz = _probe_post_timeout_ptz(base_ctx)

        rec: dict[str, Any] = {
            "seq": exec_step["seq"],
            "action": exec_step["action"],
            "tool_name": exec_step.get("tool_name"),
            "params": dict(exec_step.get("params") or {}),
            "media_type": exec_step.get("media_type"),
            "depends_on_previous": bool(exec_step.get("depends_on_previous")),
            "why": exec_step.get("why", ""),
            "attempted": True,
            "skipped": False,
            "skip_reason": "",
            "ok": ok,
            "result": res,
            "policy": policy_info,
            "reasons": reasons,
            "elapsed_ms": elapsed_ms,
        }
        records.append(rec)
        if policy_info is not None:
            _emit_log(f"[3/6 安全检查]  步骤 {exec_step['seq']} -> {format_policy_cn(policy_info)}")
        _res_data = res.get("data") if isinstance(res.get("data"), dict) else {}
        _elapsed_txt = f"{elapsed_ms / 1000:.2f}s" if elapsed_ms >= 1000 else f"{elapsed_ms}ms"
        if ok:
            _file_txt = f" | 文件: {_res_data['local_path']}" if _res_data.get("local_path") else ""
            _emit_log(f"[4/6 设备执行]  步骤 {exec_step['seq']} {step_label} -> 成功 ({_elapsed_txt}){_file_txt}")
        else:
            _err_txt = format_error_cn(code, warnings=step_warnings, detail=res.get("message"))
            _emit_log(f"[4/6 设备执行]  步骤 {exec_step['seq']} {step_label} -> 失败: {_err_txt} ({_elapsed_txt})")

        if code in ABORT_CODES:
            aborted = True
            abort_reason = str(code)
            warnings.append(f"aborted_{code.lower()}")
            _skip_remaining(idx + 1, f"aborted_by_{code}")
            break

        if not ok:
            if exec_step["action"] in PTZ_MOTION_ACTIONS:
                prereq_failed = True
                if res.get("_cleanup_done"):
                    tool_cleanup = res.get("_tool_cleanup")
                    if isinstance(tool_cleanup, list):
                        cleanups.extend(tool_cleanup)
                        rec["cleanup"] = tool_cleanup
                    elif isinstance(tool_cleanup, dict):
                        cleanups.append(tool_cleanup)
                        rec["cleanup"] = tool_cleanup
                elif _should_cleanup_stop(res):
                    cleanup = _run_cleanup_stop(exec_step, step_ctx, exec_fn)
                    if cleanup is not None:
                        cleanups.append(cleanup)
                        rec["cleanup"] = cleanup
                _skip_remaining(idx + 1, "prerequisite_ptz_failed")
                break
            elif exec_step["action"] == "photo_capture":
                degraded = True
            elif code == "ACTION_UNSUPPORTED":
                degraded = True
        elif exec_step["action"] == "photo_capture":
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            if data.get("download_state") == "FAILED":
                degraded = True

        if idx < len(steps_in) - 1 and step_interval_s > 0:
            rem = round_deadline - clock()
            if rem > 0:
                sleeper(min(step_interval_s, rem))

    photo_records = [r for r in records if r["action"] == "photo_capture"]
    photo_with_file = [
        r for r in photo_records
        if r.get("ok") and isinstance((r.get("result") or {}).get("data"), dict)
        and (r["result"]["data"].get("file_id"))
    ]
    photo_downloaded = [
        r for r in photo_with_file
        if r["result"]["data"].get("download_state") == "DOWNLOADED"
    ]
    succeeded_count = sum(1 for r in records if r["ok"])
    failed_count = sum(1 for r in records if r["attempted"] and not r["ok"])
    skipped_count = sum(1 for r in records if r["skipped"])

    if aborted:
        status = "INTERRUPTED"
    elif prereq_failed:
        status = "FAILED"
    elif photo_records and not photo_downloaded:
        status = "FAILED"
    elif (failed_count > 0 or budget_exhausted) and succeeded_count == 0:
        status = "FAILED"
    elif failed_count > 0 or skipped_count > 0 or degraded or (
        photo_records and len(photo_downloaded) < len(photo_records)
    ):
        status = "DEGRADED"
    else:
        status = "OK"

    error_detail: str | None = None
    if status == "OK":
        error_code: str | None = None
        retryable = False
    elif status == "INTERRUPTED":
        error_code = errors_mod.normalize(abort_reason)
        retryable = False
        error_detail = format_error_cn(error_code)
    else:
        first_bad = next(
            (r for r in records if r["attempted"] and not r["ok"]),
            None,
        )
        has_dl_failed = any(
            isinstance((r.get("result") or {}).get("data"), dict)
            and r["result"]["data"].get("download_state") == "FAILED"
            for r in photo_records
        )
        if first_bad is not None:
            bad_res = first_bad.get("result") or {}
            error_code = errors_mod.normalize(bad_res.get("code"))
            explicit_retryable = bad_res.get("retryable")
            if isinstance(explicit_retryable, bool):
                retryable = explicit_retryable
            elif "ptz_before_unavailable" in (bad_res.get("warnings") or []):
                retryable = True
            else:
                retryable = errors_mod.is_retryable(error_code, dangerous=True)
            msg_val = bad_res.get("message")
            if isinstance(msg_val, str) and msg_val.strip():
                error_detail = msg_val.strip()
            else:
                pol_denied = (first_bad.get("policy") or {}).get("denied")
                if isinstance(pol_denied, dict) and pol_denied.get("reason"):
                    error_detail = str(pol_denied["reason"]).strip()
        elif has_dl_failed:
            error_code = "MEDIA_FAILED"
            retryable = True
        elif budget_exhausted:
            error_code = "TIMEOUT"
            retryable = False
        else:
            error_code = "INTERNAL_ERROR"
            retryable = False

    reconciliation = {
        "planned_steps": len(steps_in),
        "attempted_steps": sum(1 for r in records if r["attempted"]),
        "succeeded_steps": succeeded_count,
        "failed_steps": failed_count,
        "skipped_steps": skipped_count,
        "timeout_seen": saw_timeout,
        "timeout_reconciled_count": timeout_reconciled_count,
        "post_timeout_ptz": post_timeout_ptz,
    }

    return {
        "status": status,
        "error_code": error_code,
        "error_detail": error_detail,
        "retryable": retryable,
        "ptz_before": ptz_before,
        "aborted": aborted,
        "abort_reason": abort_reason,
        "budget_exhausted": budget_exhausted,
        "mission_id": mission_id,
        "steps": records,
        "cleanup": cleanups,
        "reconciliation": reconciliation,
        "warnings": list(dict.fromkeys(warnings)),
    }
