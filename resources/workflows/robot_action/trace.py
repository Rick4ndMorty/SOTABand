"""04 全链路 6 层执行轨迹（纯结构化组装 + 脱敏落盘 + 只读查询，零大模型）。

供演示与调试查看每一层的真实执行情况：
- layer_1_orchestrator（行动编排）
- layer_2_action_adapter（动作适配与参数换算）
- layer_3_policy_safety（Policy & Safety 安全门）
- layer_4_tool_adapter（网关收发与媒体落盘）
- layer_5_state_machine（宏观执行状态机与对账）
- layer_6_evidence_bundle（新证据包组装）

所有落盘与返回内容均经过 `_sanitize_data` 递归脱敏，绝不写入令牌、下载票据或 Base64。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from .evidence import _sanitize_data

_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_MAX_TRACES = 50


def _build_human_summary(layers: dict[str, Any], *, dry_run: bool) -> str:
    l1 = layers["layer_1_orchestrator"]
    l2 = layers["layer_2_action_adapter"]
    l3 = layers["layer_3_policy_safety"]
    l4 = layers["layer_4_tool_adapter"]
    l5 = layers["layer_5_state_machine"]
    l6 = layers["layer_6_evidence_bundle"]

    n_steps = len(l1.get("planned_steps") or [])
    l1_desc = (
        f"通过（mode={l1.get('input_mode')}, intent={l1.get('intent') or '-'}, 规划 {n_steps} 步）"
        if l1.get("status") == "ok"
        else f"拒绝（{(l1.get('error') or {}).get('message') or '参数非法'}）"
    )
    l2_desc = (
        f"通过（ptz_before={l2.get('ptz_before')}, 校验 {len(l2.get('steps') or [])} 步）"
        if l2.get("status") == "ok"
        else f"{l2.get('status')}"
    )
    if l3.get("status") == "dry_run_skipped":
        l3_desc = "dry_run 跳过（未连网关）"
    elif l3.get("status") == "passed":
        l3_desc = f"放行（{len(l3.get('steps') or [])} 步）"
    elif l3.get("status") == "denied":
        l3_desc = "拦截（安全门拒绝）"
    else:
        l3_desc = "未到达"

    if l4.get("status") == "dry_run_skipped":
        l4_desc = "dry_run 跳过（未发指令）"
    elif l4.get("status") == "config_error":
        l4_desc = f"配置错误（{l4.get('config_error')}）"
    elif l4.get("status") == "executed":
        l4_desc = f"已执行 {len(l4.get('steps') or [])} 步"
    else:
        l4_desc = "未到达"

    l5_desc = f"{l5.get('status')}"
    if l5.get("error_code"):
        l5_desc += f" / error_code={l5.get('error_code')} / retryable={l5.get('retryable')}"

    if dry_run and l6.get("status") == "DRY_RUN":
        l6_desc = "dry_run 未组装真实证据包"
    else:
        l6_desc = (
            f"{l6.get('status')}（图 {l6.get('downloaded_count')}/{l6.get('file_count')}, "
            f"ptz={l6.get('ptz')}, pose_source={l6.get('pose_source')}）"
        )

    return "\n".join([
        f"[1. 行动编排] {l1_desc}",
        f"[2. 动作适配] {l2_desc}",
        f"[3. 安全门] {l3_desc}",
        f"[4. Tool Adapter] {l4_desc}",
        f"[5. 状态机与对账] {l5_desc}",
        f"[6. 新证据包] {l6_desc}",
    ])


def build_layer_trace(*,
                      request: Any,
                      plan: dict | None = None,
                      outcome: dict | None = None,
                      bundle: dict | None = None,
                      dry_run: bool = False,
                      mock_current_ptz: dict | None = None,
                      config_error: str | None = None,
                      orchestration_error: dict | None = None,
                      db_path: str | None = None,
                      gateway_url: str | None = None) -> dict[str, Any]:
    """根据一次执行的真实中间态组装 6 层结构化轨迹与中文摘要。"""
    req = request if isinstance(request, dict) else {}
    if plan is not None:
        input_mode = "intent" if plan.get("intent") else "actions"
        planned_steps = [
            {
                "seq": s.get("seq"),
                "action": s.get("action"),
                "tool_name": s.get("tool_name"),
                "media_type": s.get("media_type"),
                "depends_on_previous": bool(s.get("depends_on_previous")),
                "relative_adjust": _sanitize_data(s.get("relative_adjust")),
                "params": _sanitize_data(s.get("params") or {}),
                "why": s.get("why", ""),
            }
            for s in (plan.get("steps") or [])
        ]
        l1: dict[str, Any] = {
            "status": "ok",
            "input_mode": input_mode,
            "intent": plan.get("intent"),
            "modalities": list(plan.get("modalities") or []),
            "alert_id": plan.get("alert_id"),
            "observation_id": plan.get("observation_id"),
            "step_id": plan.get("step_id"),
            "planned_steps": planned_steps,
            "error": None,
        }
    else:
        l1 = {
            "status": "rejected",
            "input_mode": "invalid",
            "intent": req.get("intent"),
            "modalities": req.get("modalities"),
            "alert_id": req.get("alert_id"),
            "observation_id": req.get("observation_id"),
            "step_id": req.get("step_id"),
            "planned_steps": [],
            "error": _sanitize_data(orchestration_error or {"message": "请求校验失败"}),
        }

    # Layer 2: 动作适配与参数换算
    ptz_before = (
        outcome.get("ptz_before") if isinstance(outcome, dict)
        else (dict(mock_current_ptz) if isinstance(mock_current_ptz, dict) else None)
    )
    l2_steps: list[dict[str, Any]] = []
    if plan is not None:
        outcome_by_seq = {
            r.get("seq"): r for r in ((outcome or {}).get("steps") or [])
            if isinstance(r, dict)
        }
        for s in (plan.get("steps") or []):
            seq = s.get("seq")
            rec = outcome_by_seq.get(seq)
            resolved_params = (
                rec.get("params") if isinstance(rec, dict) and isinstance(rec.get("params"), dict)
                else (s.get("params") or {})
            )
            rel = s.get("relative_adjust")
            resolved_flag = (
                any(axis in resolved_params for axis in ("p", "t", "z"))
                if isinstance(rel, dict) else None
            )
            l2_steps.append({
                "seq": seq,
                "action": s.get("action"),
                "tool_name": s.get("tool_name"),
                "whitelist_ok": True,
                "relative_resolved": resolved_flag,
                "resolved_params": _sanitize_data(resolved_params),
                "warnings": list(s.get("warnings") or []),
            })
        l2_status = "ok"
        l2_error: str | None = None
        if isinstance(outcome, dict) and any(
            s.get("relative_resolved") is False for s in l2_steps
        ):
            first_rel_fail = next(
                (r for r in (outcome.get("steps") or []) if isinstance(r, dict) and not r.get("ok")),
                None,
            )
            if first_rel_fail is not None and not (first_rel_fail.get("result") or {}).get("request_id"):
                l2_status = "rejected"
                l2_error = outcome.get("error_detail") or (first_rel_fail.get("result") or {}).get("message")
    else:
        l2_status = "skipped"
        l2_error = None
    l2: dict[str, Any] = {
        "status": l2_status,
        "ptz_before": _sanitize_data(ptz_before),
        "error": l2_error,
        "steps": l2_steps,
    }

    # Layer 3: Policy & Safety 安全门
    l3_steps: list[dict[str, Any]] = []
    if dry_run and plan is not None:
        l3_status = "dry_run_skipped"
    elif isinstance(outcome, dict):
        any_denied = False
        for rec in (outcome.get("steps") or []):
            if not isinstance(rec, dict) or not rec.get("attempted"):
                continue
            pol = rec.get("policy")
            if isinstance(pol, dict):
                allowed = bool(pol.get("allowed", False))
                if not allowed:
                    any_denied = True
                l3_steps.append({
                    "seq": rec.get("seq"),
                    "action": rec.get("action"),
                    "allowed": allowed,
                    "risk": pol.get("risk"),
                    "denied": _sanitize_data(pol.get("denied")),
                    "checks": _sanitize_data(pol.get("checks") or []),
                })
        if l3_steps:
            l3_status = "denied" if any_denied else "passed"
        else:
            l3_status = "not_reached"
    else:
        l3_status = "not_reached"
    l3: dict[str, Any] = {
        "status": l3_status,
        "steps": l3_steps,
    }

    # Layer 4: Tool Adapter（网关通信与落盘）
    l4_steps: list[dict[str, Any]] = []
    if config_error:
        l4_status = "config_error"
    elif dry_run and plan is not None:
        l4_status = "dry_run_skipped"
    elif isinstance(outcome, dict):
        for rec in (outcome.get("steps") or []):
            if not isinstance(rec, dict) or not rec.get("attempted"):
                continue
            res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            l4_steps.append({
                "seq": rec.get("seq"),
                "action": rec.get("action"),
                "request_id": res.get("request_id"),
                "phase": res.get("phase"),
                "final": res.get("final"),
                "code": res.get("code"),
                "evidence": res.get("evidence"),
                "message": res.get("message"),
                "warnings": list(res.get("warnings") or []),
                "verify": data.get("verify"),
                "reported_ptz": data.get("reported"),
                "raw_diagnostic": data.get("raw_diagnostic"),
                "download_state": data.get("download_state"),
                "local_path": data.get("local_path"),
                "sha256": data.get("sha256"),
                "pose_source": data.get("pose_source"),
            })
        l4_status = "executed" if l4_steps else "not_reached"
    else:
        l4_status = "not_reached"
    l4: dict[str, Any] = {
        "status": l4_status,
        "gateway_url": gateway_url,
        "db_path": db_path,
        "config_error": config_error,
        "steps": _sanitize_data(l4_steps),
    }

    # Layer 5: 宏观执行状态机与对账
    if dry_run and plan is not None:
        l5: dict[str, Any] = {
            "status": "DRY_RUN",
            "error_code": None,
            "retryable": False,
            "abort_reason": None,
            "budget_exhausted": False,
            "reconciliation": {
                "planned_steps": len(plan.get("steps") or []),
                "attempted_steps": 0,
                "succeeded_steps": 0,
                "failed_steps": 0,
                "skipped_steps": 0,
                "timeout_seen": False,
                "timeout_reconciled_count": 0,
                "post_timeout_ptz": None,
            },
            "cleanup": [],
            "step_timings_ms": [],
        }
    elif isinstance(outcome, dict):
        timings = [
            {
                "seq": r.get("seq"),
                "action": r.get("action"),
                "attempted": bool(r.get("attempted")),
                "skipped": bool(r.get("skipped")),
                "ok": bool(r.get("ok")),
                "elapsed_ms": r.get("elapsed_ms", 0),
                "skip_reason": r.get("skip_reason") or "",
            }
            for r in (outcome.get("steps") or [])
            if isinstance(r, dict)
        ]
        l5 = {
            "status": outcome.get("status", "FAILED"),
            "error_code": outcome.get("error_code"),
            "error_detail": outcome.get("error_detail"),
            "retryable": bool(outcome.get("retryable", False)),
            "abort_reason": outcome.get("abort_reason"),
            "budget_exhausted": bool(outcome.get("budget_exhausted", False)),
            "reconciliation": _sanitize_data(outcome.get("reconciliation") or {}),
            "cleanup": _sanitize_data(outcome.get("cleanup") or []),
            "step_timings_ms": timings,
        }
    else:
        l5 = {
            "status": "FAILED",
            "error_code": (bundle or {}).get("error_code"),
            "error_detail": None,
            "retryable": bool((bundle or {}).get("retryable", False)),
            "abort_reason": None,
            "budget_exhausted": False,
            "reconciliation": _sanitize_data((bundle or {}).get("reconciliation") or {}),
            "cleanup": [],
            "step_timings_ms": [],
        }

    # Layer 6: 新证据包
    if isinstance(bundle, dict):
        files = list(bundle.get("files") or [])
        dl_count = sum(
            1 for f in files
            if isinstance(f, dict) and f.get("download_state") == "DOWNLOADED"
        )
        compact_files = [
            {
                "file_id": f.get("file_id"),
                "file_name": f.get("file_name"),
                "media_type": f.get("media_type"),
                "download_state": f.get("download_state"),
                "size_bytes": f.get("size_bytes"),
                "sha256": f.get("sha256"),
                "local_path": f.get("local_path"),
                "pose_source": f.get("pose_source"),
                "synthetic": f.get("synthetic"),
            }
            for f in files
            if isinstance(f, dict)
        ]
        l6: dict[str, Any] = {
            "status": bundle.get("status", "FAILED"),
            "error_code": bundle.get("error_code"),
            "retryable": bool(bundle.get("retryable", False)),
            "file_count": len(files),
            "downloaded_count": dl_count,
            "files": _sanitize_data(compact_files),
            "ptz_before": _sanitize_data(bundle.get("ptz_before")),
            "ptz": _sanitize_data(bundle.get("ptz")),
            "pose": _sanitize_data(bundle.get("pose")),
            "pose_source": bundle.get("pose_source"),
            "frame_ts": bundle.get("frame_ts"),
            "warnings": list(bundle.get("warnings") or []),
        }
    elif dry_run and plan is not None:
        l6 = {
            "status": "DRY_RUN",
            "error_code": None,
            "retryable": False,
            "file_count": 0,
            "downloaded_count": 0,
            "files": [],
            "ptz_before": _sanitize_data(mock_current_ptz),
            "ptz": None,
            "pose": None,
            "pose_source": None,
            "frame_ts": None,
            "warnings": [],
        }
    else:
        l6 = {
            "status": "FAILED",
            "error_code": None,
            "retryable": False,
            "file_count": 0,
            "downloaded_count": 0,
            "files": [],
            "ptz_before": None,
            "ptz": None,
            "pose": None,
            "pose_source": None,
            "frame_ts": None,
            "warnings": [],
        }

    layers = {
        "layer_1_orchestrator": l1,
        "layer_2_action_adapter": l2,
        "layer_3_policy_safety": l3,
        "layer_4_tool_adapter": l4,
        "layer_5_state_machine": l5,
        "layer_6_evidence_bundle": l6,
    }
    return {
        "human_summary": _build_human_summary(layers, dry_run=dry_run),
        "layers": layers,
    }


def _prune_traces(traces_dir: Path, keep: int) -> None:
    try:
        files = sorted(
            traces_dir.glob("trace-*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def save_trace(traces_dir: Path, payload: dict, *,
               keep: int = _MAX_TRACES) -> tuple[str, str]:
    """原子落盘单次 6 层轨迹 JSON，并滚动保留最近 keep 份。"""
    traces_dir.mkdir(parents=True, exist_ok=True)
    trace_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    target = traces_dir / f"trace-{trace_id}.json"
    tmp = traces_dir / f".trace-{trace_id}.tmp"
    doc = {
        "trace_id": trace_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        **_sanitize_data(payload),
    }
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, target)
    _prune_traces(traces_dir, keep=max(1, int(keep)))
    return trace_id, str(target)


def list_traces(traces_dir: Path, *, limit: int = 10) -> list[dict[str, Any]]:
    """按最新时间倒序返回最近 limit 份轨迹摘要。"""
    if not traces_dir.is_dir():
        return []
    try:
        files = sorted(
            traces_dir.glob("trace-*.json"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
    except OSError:
        return []
    items: list[dict[str, Any]] = []
    for path in files[: max(1, int(limit))]:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        layers = (doc.get("layer_trace") or {}).get("layers") or {}
        l1 = layers.get("layer_1_orchestrator") or {}
        l5 = layers.get("layer_5_state_machine") or {}
        items.append({
            "trace_id": doc.get("trace_id"),
            "created_at": doc.get("created_at"),
            "dry_run": bool(doc.get("dry_run")),
            "intent": l1.get("intent"),
            "status": l5.get("status"),
            "error_code": l5.get("error_code"),
            "alert_id": l1.get("alert_id"),
            "step_id": l1.get("step_id"),
            "trace_file": str(path),
        })
    return items


def load_trace(traces_dir: Path, trace_id: str) -> dict[str, Any] | None:
    """按 trace_id 安全读取完整轨迹 JSON；非法 ID（如路径穿越）直接返回 None。"""
    if not isinstance(trace_id, str):
        return None
    tid = trace_id.strip()
    if not _TRACE_ID_RE.fullmatch(tid):
        return None
    target = traces_dir / f"trace-{tid}.json"
    if not target.is_file():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def append_action_log(log_path: Path, lines: list[str], *,
                      raw: bool = False,
                      max_bytes: int = 1_048_576) -> str:
    """实时追加易读脱敏日志到 `robot_action.log`（超 1MB 滚动保留 `.1`）。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file():
        try:
            if log_path.stat().st_size > max_bytes:
                os.replace(log_path, log_path.with_name(log_path.name + ".1"))
        except OSError:
            pass
    ts = time.strftime("%H:%M:%S")
    if raw:
        cleaned = [line for line in lines if isinstance(line, str)]
    else:
        cleaned = [f"  {ts}  {line}" for line in lines if isinstance(line, str) and line.strip()]
    if cleaned:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(cleaned) + "\n")
    return str(log_path)


_STATUS_CN = {
    "OK": "成功",
    "DEGRADED": "部分完成（降级）",
    "FAILED": "失败",
    "INTERRUPTED": "已中止（人工或高优任务接管）",
    "DRY_RUN": "演练完成",
}
_ERROR_CN = {
    "NOT_ONLINE": "设备不在线或网关未连通",
    "PRECONDITION_FAILED": "前置条件不满足",
    "UNAUTHORIZED": "网关鉴权失败，请检查令牌是否一致",
    "CONFIG_SCOPE_ERROR": "未配置网关地址或令牌",
    "INVALID_PARAMS": "参数有误",
    "LOCAL_PRIORITY": "人工已接管，自动让渡中止",
    "CONTROL_OCCUPIED": "控制权被占用，自动让渡中止",
    "SUPERSEDED": "被更高优指令取代",
    "MEDIA_FAILED": "照片下载失败",
    "TIMEOUT": "执行超时",
    "SDK_REJECTED": "设备拒绝执行",
    "ACTION_UNSUPPORTED": "设备不支持该动作",
    "RATE_LIMITED": "指令过于频繁，请稍后重试",
    "INTERNAL_ERROR": "内部执行异常",
}
_ACTION_CN = {
    "ptz_position_set": "云台定位",
    "ptz_move": "云台微调",
    "ptz_zoom": "镜头变焦",
    "ptz_center": "云台回中",
    "ptz_stop": "云台停止",
    "photo_capture": "拍照",
    "thermal_measure_once": "单次测温",
}
_INTENT_CN_LABEL = {
    "recapture_here": "原地复拍",
    "adjust_and_capture": "调整角度再拍",
    "reset_and_capture": "回中复拍",
}
_MODALITY_CN_LABEL = {"visible": "可见光", "ir": "红外"}


def _fmt_ptz(ptz: Any) -> str:
    if not isinstance(ptz, dict):
        return "未获取"
    parts: list[str] = []
    if ptz.get("p") is not None:
        parts.append(f"水平 {ptz['p']}°")
    if ptz.get("t") is not None:
        parts.append(f"俯仰 {ptz['t']}°")
    if ptz.get("z") is not None:
        parts.append(f"变焦 {ptz['z']}x")
    return f"（{'，'.join(parts)}）" if parts else "未获取"


def format_error_cn(error_code: str | None, *,
                    warnings: list[str] | None = None,
                    detail: str | None = None) -> str:
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    if warnings and "ptz_before_unavailable" in warnings:
        return "未能读取当前云台角度，已安全停止"
    if isinstance(error_code, str) and error_code in _ERROR_CN:
        return _ERROR_CN[error_code]
    return str(error_code) if error_code else "无"


def format_step_cn(action: str, params: dict | None = None) -> str:
    label = _ACTION_CN.get(str(action), str(action))
    p = params if isinstance(params, dict) else {}
    if action == "photo_capture":
        cam = p.get("camera_channel", 1)
        cam_label = "红外" if str(cam) == "2" else "可见光"
        return f"{label}（{cam_label}）"
    if action == "ptz_position_set":
        return f"{label}{_fmt_ptz(p)}" if any(k in p for k in ("p", "t", "z")) else label
    return label


def format_policy_cn(policy_info: dict | None) -> str:
    if not isinstance(policy_info, dict):
        return "未记录"
    allowed = bool(policy_info.get("allowed"))
    checks = policy_info.get("checks") or []
    if allowed:
        notes = [
            str(c.get("detail")) for c in checks
            if isinstance(c, dict) and c.get("status") == "pass" and c.get("detail")
        ]
        return f"通过（{'；'.join(notes)}）" if notes else "通过"
    denied = policy_info.get("denied")
    if isinstance(denied, dict) and denied.get("reason"):
        return f"拦截（{denied['reason']}）"
    deny_notes = [
        str(c.get("detail")) for c in checks
        if isinstance(c, dict) and c.get("status") == "deny" and c.get("detail")
    ]
    return f"拦截（{'；'.join(deny_notes)}）" if deny_notes else "拦截"


def format_chat_message(layer_trace: dict, *,
                        log_file: str | None = None,
                        bundle: dict | None = None) -> str:
    """生成适合前端卡片单行展示的简洁中文结果（不依赖换行）。"""
    layers = (layer_trace or {}).get("layers") or {}
    l1 = layers.get("layer_1_orchestrator") or {}
    l4 = layers.get("layer_4_tool_adapter") or {}
    l5 = layers.get("layer_5_state_machine") or {}
    l6 = layers.get("layer_6_evidence_bundle") or {}

    status = l5.get("status") or (bundle or {}).get("status") or "FAILED"
    status_cn = _STATUS_CN.get(status, str(status))
    err = l5.get("error_code")
    intent_raw = l1.get("intent")
    intent_label = _INTENT_CN_LABEL.get(intent_raw, "自定义动作" if not intent_raw else str(intent_raw))
    mods = [_MODALITY_CN_LABEL.get(m, str(m)) for m in (l1.get("modalities") or [])]
    mod_txt = "、".join(mods) if mods else "可见光"

    parts = [f"「{intent_label} · {mod_txt}」{status_cn}"]
    if status == "OK":
        parts.append(f"照片 {l6.get('downloaded_count', 0)}/{l6.get('file_count', 0)} 张")
        if l6.get("ptz"):
            parts.append(f"拍摄后云台{_fmt_ptz(l6.get('ptz'))}")
    else:
        reason = format_error_cn(
            err,
            warnings=l6.get("warnings") or [],
            detail=l5.get("error_detail") or l4.get("config_error") or (l1.get("error") or {}).get("message"),
        )
        parts.append(f"原因：{reason}")
        if l5.get("retryable"):
            parts.append("可重试")
    if log_file:
        parts.append(f"日志：{log_file}")
    return " ｜ ".join(parts)


def build_result_table(layer_trace: dict, *,
                       bundle: dict | None = None) -> tuple[list[str], list[list[str]]]:
    """生成前端卡片表格可直接渲染的 6 行简洁阶段摘要表。"""
    layers = (layer_trace or {}).get("layers") or {}
    l1 = layers.get("layer_1_orchestrator") or {}
    l2 = layers.get("layer_2_action_adapter") or {}
    l3 = layers.get("layer_3_policy_safety") or {}
    l4 = layers.get("layer_4_tool_adapter") or {}
    l5 = layers.get("layer_5_state_machine") or {}
    l6 = layers.get("layer_6_evidence_bundle") or {}

    rows: list[list[str]] = []
    # 1. 意图解析
    if l1.get("status") == "ok":
        steps = l1.get("planned_steps") or []
        plan_desc = " -> ".join(_ACTION_CN.get(str(s.get("action")), str(s.get("action"))) for s in steps) or "无"
        intent_raw = l1.get("intent")
        intent_label = _INTENT_CN_LABEL.get(intent_raw, "自定义动作" if not intent_raw else str(intent_raw))
        mods = [_MODALITY_CN_LABEL.get(m, str(m)) for m in (l1.get("modalities") or [])]
        mod_desc = "、".join(mods) if mods else "可见光"
        rows.append(["意图解析", "通过", f"{intent_label}（{mod_desc}）：{plan_desc}"])
    else:
        rows.append(["意图解析", "失败", str((l1.get("error") or {}).get("message") or "参数有误")])

    # 2. 角度读取与换算
    if l2.get("status") == "ok":
        before = _fmt_ptz(l2.get("ptz_before"))
        targets = []
        for s in (l2.get("steps") or []):
            p = s.get("resolved_params") or {}
            if any(k in p for k in ("p", "t", "z")):
                targets.append(f"{_ACTION_CN.get(str(s.get('action')), str(s.get('action')))}{_fmt_ptz(p)}")
        detail = f"调整前{before}" + (f" -> 目标 {'、'.join(targets)}" if targets else "")
        rows.append(["角度读取与换算", "通过", detail])
    elif l2.get("status") == "rejected":
        err_txt = str(l2.get("error") or l5.get("error_detail") or "未能读取当前云台角度")
        rows.append(["角度读取与换算", "失败", err_txt])
    else:
        rows.append(["角度读取与换算", "未执行", "—"])

    # 3. 安全检查
    l3_steps = l3.get("steps") or []
    if l3.get("status") == "passed":
        risks = sorted({str(s.get("risk")) for s in l3_steps if isinstance(s, dict) and s.get("risk")})
        risk_tail = f"（风险 {'/'.join(risks)}）" if risks else ""
        rows.append(["安全检查", "通过", f"已放行 {len(l3_steps)} 步{risk_tail}"])
    elif l3.get("status") == "denied":
        deny_reason = next(
            (str((s.get("denied") or {}).get("reason")) for s in l3_steps if not s.get("allowed") and (s.get("denied") or {}).get("reason")),
            "未通过安全或能力检查",
        )
        rows.append(["安全检查", "拦截", deny_reason])
    elif l3.get("status") == "dry_run_skipped":
        rows.append(["安全检查", "跳过", "演练模式"])
    else:
        rows.append(["安全检查", "未执行", "—"])

    # 4. 设备执行
    l4_steps = l4.get("steps") or []
    timings_by_seq = {
        t.get("seq"): t.get("elapsed_ms")
        for t in (l5.get("step_timings_ms") or [])
        if isinstance(t, dict) and t.get("seq") is not None
    }
    if l4.get("config_error"):
        rows.append(["设备执行", "失败", f"配置错误：{l4.get('config_error')}"])
    elif l4_steps and l2.get("status") != "rejected":
        parts = []
        all_ok = True
        for s in l4_steps:
            name = _ACTION_CN.get(str(s.get("action")), str(s.get("action")))
            ms = timings_by_seq.get(s.get("seq"))
            if isinstance(ms, (int, float)):
                ms_txt = f" ({ms / 1000:.2f}s)" if ms >= 1000 else f" ({int(ms)}ms)"
            else:
                ms_txt = ""
            if s.get("phase") == "SUCCEEDED" and s.get("code") == "OK":
                parts.append(f"{name}成功{ms_txt}")
            else:
                all_ok = False
                parts.append(f"{name}失败（{s.get('code') or s.get('phase')}）{ms_txt}")
        rows.append(["设备执行", "通过" if all_ok else "失败", "；".join(parts)])
    elif l4.get("status") == "dry_run_skipped":
        rows.append(["设备执行", "跳过", "演练模式"])
    else:
        rows.append(["设备执行", "未执行", "—"])

    # 5. 执行统计
    rec = l5.get("reconciliation") or {}
    retry_txt = "，可重试" if l5.get("retryable") else ""
    stat_txt = (
        f"完成 {rec.get('succeeded_steps', 0)}/{rec.get('planned_steps', 0)} 步"
        f"（失败 {rec.get('failed_steps', 0)}，跳过 {rec.get('skipped_steps', 0)}）{retry_txt}"
    )
    status_cn = _STATUS_CN.get(str(l5.get("status") or (bundle or {}).get("status") or "FAILED"), "失败")
    rows.append(["执行统计", status_cn, stat_txt])

    # 6. 拍照结果
    dl_n = l6.get("downloaded_count", 0)
    total_n = l6.get("file_count", 0)
    photo_status = "通过" if (total_n > 0 and dl_n == total_n) else ("部分" if dl_n > 0 else "无")
    saved_names = [
        str(f.get("file_name") or Path(str(f.get("local_path"))).name)
        for f in ((bundle or {}).get("files") or [])
        if isinstance(f, dict) and f.get("download_state") == "DOWNLOADED" and (f.get("file_name") or f.get("local_path"))
    ]
    names_txt = f"（{'、'.join(saved_names)}）" if saved_names else ""
    ptz_val = l6.get("ptz")
    ptz_tail = f"拍摄后{_fmt_ptz(ptz_val)}" if isinstance(ptz_val, dict) else "拍摄后云台未获取"
    rows.append(["拍照结果", photo_status, f"已保存 {dl_n}/{total_n} 张{names_txt}，{ptz_tail}"])

    return ["阶段", "状态", "详情"], rows


def format_detailed_report(layer_trace: dict, *,
                           trace_id: str,
                           log_file: str | None = None,
                           bundle: dict | None = None) -> str:
    """把执行轨迹格式化为对话里一眼能看懂的 6 步中文报告。"""
    layers = (layer_trace or {}).get("layers") or {}
    l1 = layers.get("layer_1_orchestrator") or {}
    l2 = layers.get("layer_2_action_adapter") or {}
    l3 = layers.get("layer_3_policy_safety") or {}
    l4 = layers.get("layer_4_tool_adapter") or {}
    l5 = layers.get("layer_5_state_machine") or {}
    l6 = layers.get("layer_6_evidence_bundle") or {}

    status = l5.get("status") or (bundle or {}).get("status") or "FAILED"
    status_cn = _STATUS_CN.get(status, str(status))
    err = l5.get("error_code")
    reason_cn = format_error_cn(
        err,
        warnings=l6.get("warnings") or [],
        detail=l5.get("error_detail") or l4.get("config_error") or (l1.get("error") or {}).get("message"),
    ) if err else ""
    head = f"执行结果：{status_cn}" + (f"（{reason_cn}）" if reason_cn else "")
    lines = [head]

    # 1. 意图解析
    if l1.get("status") == "ok":
        steps = l1.get("planned_steps") or []
        plan_desc = " → ".join(_ACTION_CN.get(str(s.get("action")), str(s.get("action"))) for s in steps) or "无"
        intent_raw = l1.get("intent")
        intent_label = _INTENT_CN_LABEL.get(intent_raw, "自定义动作列表" if not intent_raw else str(intent_raw))
        mods = [_MODALITY_CN_LABEL.get(m, str(m)) for m in (l1.get("modalities") or [])]
        mod_desc = "、".join(mods) if mods else "可见光"
        lines.append(f"1. 意图解析：已识别「{intent_label}」（画面：{mod_desc}；步骤：{plan_desc}）")
    else:
        lines.append(f"1. 意图解析：未通过（{(l1.get('error') or {}).get('message') or '参数有误'}）")

    # 2. 角度换算
    if l2.get("status") == "ok":
        before = _fmt_ptz(l2.get("ptz_before"))
        targets = []
        for s in (l2.get("steps") or []):
            p = s.get("resolved_params") or {}
            if any(k in p for k in ("p", "t", "z")):
                targets.append(f"{_ACTION_CN.get(str(s.get('action')), str(s.get('action')))}{_fmt_ptz(p)}")
        target_desc = "；目标：" + "、".join(targets) if targets else ""
        lines.append(f"2. 角度换算：通过（调整前云台：{before}{target_desc}）")
    elif l2.get("status") == "rejected":
        err_txt = str(l2.get("error") or reason_cn or "未能读取当前云台角度")
        lines.append(f"2. 角度读取与换算：未通过（{err_txt}）")
    else:
        lines.append("2. 角度换算：已跳过")

    # 3. 安全检查
    l3_steps = l3.get("steps") or []
    if l3.get("status") == "passed":
        lines.append(f"3. 安全检查：已放行（共检查 {len(l3_steps)} 步）")
    elif l3.get("status") == "denied":
        lines.append("3. 安全检查：已拦截（未通过安全条件或设备能力检查）")
    elif l3.get("status") == "dry_run_skipped":
        lines.append("3. 安全检查：演练跳过")
    else:
        lines.append("3. 安全检查：未执行到这一步")

    # 4. 设备执行
    l4_steps = l4.get("steps") or []
    if l4.get("config_error"):
        lines.append(f"4. 设备执行：未连接网关（{l4.get('config_error')}）")
    elif l4_steps:
        exec_parts = []
        for s in l4_steps:
            name = _ACTION_CN.get(str(s.get("action")), str(s.get("action")))
            ok_txt = "成功" if s.get("phase") == "SUCCEEDED" and s.get("code") == "OK" else f"未成功（{s.get('code') or s.get('phase')}）"
            exec_parts.append(f"{name}{ok_txt}")
        lines.append(f"4. 设备执行：{'；'.join(exec_parts)}")
    elif l4.get("status") == "dry_run_skipped":
        lines.append("4. 设备执行：演练跳过")
    else:
        lines.append("4. 设备执行：未执行到这一步")

    # 5. 执行统计
    rec = l5.get("reconciliation") or {}
    retry_txt = "（可重试）" if l5.get("retryable") else ""
    lines.append(
        f"5. 执行统计：共 {rec.get('planned_steps', 0)} 步，"
        f"成功 {rec.get('succeeded_steps', 0)} 步，"
        f"失败 {rec.get('failed_steps', 0)} 步，"
        f"跳过 {rec.get('skipped_steps', 0)} 步{retry_txt}"
    )

    # 6. 拍照结果
    lines.append(
        f"6. 拍照结果：已拿到 {l6.get('downloaded_count', 0)}/{l6.get('file_count', 0)} 张照片，"
        f"拍摄后云台 {_fmt_ptz(l6.get('ptz'))}"
    )

    if log_file:
        lines.append(f"详细日志：{log_file}")
    return "\n".join(lines)

