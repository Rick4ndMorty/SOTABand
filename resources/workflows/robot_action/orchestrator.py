"""04 行动编排层（纯规则查表翻译器，零大模型、零网络）。

双层确定性输入（`intent` 与 `actions` 互斥二选一）：
- 默认层（面向 03 常规取证）：3 个正交意图（`recapture_here` / `adjust_and_capture` /
  `reset_and_capture`）+ 透明步长档位表 `STEP_PRESETS` + `modalities`，屏蔽硬件三套通道号；
- 进阶层（显式逃生口）：上游直接给带 `seq` 的原子 `actions[]`（支持英文内部名与
  12-25 草案中文词条别名），严格按序映射，不重排、不插回中、不补可选默认值。

每步展开后立即经 `resources.tools._robot.actions.validate_detail` 校验（相对调整步骤在
`resolve_relative_ptz` 结合实时 `current_ptz` 换算为绝对目标后再校验），非法参数在进入
安全门与网关前直接抛出 `OrchestrationError`。
"""
from __future__ import annotations

import math
from typing import Any

from resources.tools._robot import actions as robot_actions

# 2026-12-30 真机实测已 100% 坐实四方向正负号与 PAN_SIGN/TILT_SIGN 一致；
# STEP_PRESETS 档位数值留待现场垃圾双光样图视觉复核后按需微调（只改常量、不动结构）。
PAN_SIGN: dict[str, float] = {"right": 1.0, "left": -1.0}
TILT_SIGN: dict[str, float] = {"up": 1.0, "down": -1.0}
STEP_PRESETS: dict[str, dict[str, float]] = {
    "small": {"pan_deg": 10.0, "tilt_deg": 10.0, "zoom_factor": 1.5},
    "medium": {"pan_deg": 20.0, "tilt_deg": 20.0, "zoom_factor": 2.0},
    "large": {"pan_deg": 35.0, "tilt_deg": 35.0, "zoom_factor": 3.0},
}

MODALITY_TO_CAMERA_CHANNEL: dict[str, int] = {
    "visible": 1,
    "ir": 2,
}
CAMERA_CHANNEL_TO_MODALITY: dict[int, str] = {
    1: "visible",
    2: "ir",
}

INTENT_TEMPLATES = (
    "recapture_here",
    "adjust_and_capture",
    "reset_and_capture",
)

PTZ_MOTION_ACTIONS = frozenset({
    "ptz_position_set", "ptz_move", "ptz_zoom", "ptz_center",
})

# 共享动作词条别名（英文内部名 + 12-25 草案中文词条） -> (规范动作名, 对应工具名)
# 仅收录 7 个 HM 云台/拍照/测温控制动作，与 12-25 草案 §2.3 及 ptz-closed-loop-control 对齐。
ACTION_ALIASES: dict[str, tuple[str, str]] = {
    "ptz_position_set": ("ptz_position_set", "ptz-closed-loop-control"),
    "定位": ("ptz_position_set", "ptz-closed-loop-control"),
    "ptz_move": ("ptz_move", "ptz-closed-loop-control"),
    "方向短转": ("ptz_move", "ptz-closed-loop-control"),
    "ptz_zoom": ("ptz_zoom", "ptz-closed-loop-control"),
    "变焦": ("ptz_zoom", "ptz-closed-loop-control"),
    "ptz_center": ("ptz_center", "ptz-closed-loop-control"),
    "回中": ("ptz_center", "ptz-closed-loop-control"),
    "ptz_stop": ("ptz_stop", "ptz-closed-loop-control"),
    "停止": ("ptz_stop", "ptz-closed-loop-control"),
    "photo_capture": ("photo_capture", "ptz-closed-loop-control"),
    "拍照": ("photo_capture", "ptz-closed-loop-control"),
    "thermal_measure_once": ("thermal_measure_once", "ptz-closed-loop-control"),
    "单次测温": ("thermal_measure_once", "ptz-closed-loop-control"),
}

_INTENT_ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "recapture_here": frozenset(),
    "reset_and_capture": frozenset(),
    "adjust_and_capture": frozenset({
        "pan", "tilt", "zoom", "step",
        "delta_pan_deg", "delta_tilt_deg", "zoom_factor",
    }),
}


def _finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


class OrchestrationError(ValueError):
    """行动翻译或参数边界校验失败（结构化退回 03，不触碰网关）。"""

    def __init__(self, message: str, *, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = dict(detail) if isinstance(detail, dict) else {"message": message}


def _normalize_modalities(raw: Any) -> list[str]:
    if raw is None:
        return ["visible"]
    if not isinstance(raw, (list, tuple)):
        raise OrchestrationError(
            "modalities 必须是数组（取值子集：visible / ir）",
            detail={"field": "modalities", "value": raw,
                    "expected": {"subset_of": ["visible", "ir"]}},
        )
    if not raw:
        raise OrchestrationError(
            "modalities 不能为空",
            detail={"field": "modalities", "value": raw,
                    "expected": {"min_items": 1, "subset_of": ["visible", "ir"]}},
        )
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise OrchestrationError(
                "modalities 元素必须是字符串（visible / ir）",
                detail={"field": "modalities", "value": item,
                        "expected": {"enum": ["visible", "ir"]}},
            )
        key = item.strip().lower()
        if key not in MODALITY_TO_CAMERA_CHANNEL:
            raise OrchestrationError(
                f"不支持的模态：{item}（仅支持 visible / ir）",
                detail={"field": "modalities", "value": item,
                        "expected": {"enum": ["visible", "ir"]}},
            )
        if key not in out:
            out.append(key)
    return out


def _make_step(seq: int, action: str, tool_name: str, params: dict, *,
               media_type: str | None = None,
               depends_on_previous: bool = False,
               why: str = "") -> dict[str, Any]:
    detail = robot_actions.validate_detail(action, params)
    if detail is not None:
        msg = detail.get("message") or f"步骤 {seq} 参数非法"
        raise OrchestrationError(
            f"第 {seq} 步 {action} 参数校验失败：{msg}",
            detail={"step_seq": seq, "action": action, **detail},
        )
    return {
        "seq": seq,
        "action": action,
        "tool_name": tool_name,
        "params": dict(params),
        "media_type": media_type,
        "depends_on_previous": bool(depends_on_previous),
        "why": why,
    }


def _photo_steps(start_seq: int, modalities: list[str], *,
                 depends_on_ptz: bool) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for offset, mod in enumerate(modalities):
        cam = MODALITY_TO_CAMERA_CHANNEL[mod]
        steps.append(_make_step(
            start_seq + offset,
            "photo_capture",
            "ptz-closed-loop-control",
            {"camera_channel": cam},
            media_type=mod,
            # 多模态兄弟拍照互相独立：一路失败不阻断另一路
            depends_on_previous=depends_on_ptz,
            why=f"拍摄{mod}模态图像",
        ))
    return steps


def _expand_intent(intent: str, params: dict, modalities: list[str]) -> list[dict[str, Any]]:
    if intent not in INTENT_TEMPLATES:
        raise OrchestrationError(
            f"不支持的意图：{intent}（可选：{' / '.join(INTENT_TEMPLATES)}）",
            detail={"field": "intent", "value": intent,
                    "expected": {"enum": list(INTENT_TEMPLATES)}},
        )
    allowed = _INTENT_ALLOWED_PARAMS[intent]
    unknown = sorted(k for k in params if k not in allowed)
    if unknown:
        raise OrchestrationError(
            f"intent={intent} 包含未允许的参数：{', '.join(unknown)}",
            detail={"field": "params", "unknown": unknown,
                    "allowed": sorted(allowed)},
        )

    steps: list[dict[str, Any]] = []
    if intent == "recapture_here":
        steps.extend(_photo_steps(1, modalities, depends_on_ptz=False))
        return steps

    if intent == "adjust_and_capture":
        raw_step = params.get("step")
        if raw_step is None:
            step_name = "medium"
        else:
            if not isinstance(raw_step, str) or raw_step.strip().lower() not in STEP_PRESETS:
                raise OrchestrationError(
                    f"step 必须是 {' / '.join(STEP_PRESETS)} 之一",
                    detail={"field": "params.step", "value": raw_step,
                            "expected": {"enum": list(STEP_PRESETS)}},
                )
            step_name = raw_step.strip().lower()
        preset = STEP_PRESETS[step_name]

        pan_raw = params.get("pan")
        delta_pan_raw = params.get("delta_pan_deg")
        if pan_raw is not None and delta_pan_raw is not None:
            raise OrchestrationError(
                "pan 与 delta_pan_deg 互斥，请二选一",
                detail={"expected": {"xor": ["params.pan", "params.delta_pan_deg"]}},
            )
        delta_p: float | None = None
        if pan_raw is not None:
            if not isinstance(pan_raw, str) or pan_raw.strip().lower() not in PAN_SIGN:
                raise OrchestrationError(
                    "params.pan 必须是 left 或 right",
                    detail={"field": "params.pan", "value": pan_raw,
                            "expected": {"enum": list(PAN_SIGN)}},
                )
            delta_p = PAN_SIGN[pan_raw.strip().lower()] * preset["pan_deg"]
        elif delta_pan_raw is not None:
            val = _finite_number(delta_pan_raw)
            if val is None or val == 0.0 or val < -180.0 or val > 180.0:
                raise OrchestrationError(
                    "params.delta_pan_deg 必须是 [-180, 180] 内的非零有限数字",
                    detail={"field": "params.delta_pan_deg", "value": delta_pan_raw,
                            "expected": {"min": -180, "max": 180, "non_zero": True}},
                )
            delta_p = val

        tilt_raw = params.get("tilt")
        delta_tilt_raw = params.get("delta_tilt_deg")
        if tilt_raw is not None and delta_tilt_raw is not None:
            raise OrchestrationError(
                "tilt 与 delta_tilt_deg 互斥，请二选一",
                detail={"expected": {"xor": ["params.tilt", "params.delta_tilt_deg"]}},
            )
        delta_t: float | None = None
        if tilt_raw is not None:
            if not isinstance(tilt_raw, str) or tilt_raw.strip().lower() not in TILT_SIGN:
                raise OrchestrationError(
                    "params.tilt 必须是 up 或 down",
                    detail={"field": "params.tilt", "value": tilt_raw,
                            "expected": {"enum": list(TILT_SIGN)}},
                )
            delta_t = TILT_SIGN[tilt_raw.strip().lower()] * preset["tilt_deg"]
        elif delta_tilt_raw is not None:
            val = _finite_number(delta_tilt_raw)
            if val is None or val == 0.0 or val < -90.0 or val > 90.0:
                raise OrchestrationError(
                    "params.delta_tilt_deg 必须是 [-90, 90] 内的非零有限数字",
                    detail={"field": "params.delta_tilt_deg", "value": delta_tilt_raw,
                            "expected": {"min": -90, "max": 90, "non_zero": True}},
                )
            delta_t = val

        zoom_raw = params.get("zoom")
        zoom_factor_raw = params.get("zoom_factor")
        if zoom_factor_raw is not None and zoom_raw is None:
            raise OrchestrationError(
                "params.zoom_factor 仅在指定 params.zoom（in/out）时允许使用",
                detail={"field": "params.zoom_factor", "value": zoom_factor_raw,
                        "expected": {"requires": "params.zoom"}},
            )
        zoom_dir: str | None = None
        zoom_factor: float | None = None
        if zoom_raw is not None:
            if not isinstance(zoom_raw, str) or zoom_raw.strip().lower() not in ("in", "out"):
                raise OrchestrationError(
                    "params.zoom 必须是 in 或 out",
                    detail={"field": "params.zoom", "value": zoom_raw,
                            "expected": {"enum": ["in", "out"]}},
                )
            zoom_dir = zoom_raw.strip().lower()
            if zoom_factor_raw is None:
                zoom_factor = preset["zoom_factor"]
            else:
                val = _finite_number(zoom_factor_raw)
                if val is None or val <= 1.0 or val > 10.0:
                    raise OrchestrationError(
                        "params.zoom_factor 必须是 (1, 10] 内的有限数字",
                        detail={"field": "params.zoom_factor", "value": zoom_factor_raw,
                                "expected": {"gt": 1, "max": 10}},
                    )
                zoom_factor = val

        if delta_p is None and delta_t is None and zoom_dir is None:
            raise OrchestrationError(
                "intent=adjust_and_capture 至少需要指定 pan/delta_pan_deg、tilt/delta_tilt_deg 或 zoom 之一",
                detail={"field": "params",
                        "expected": {"any_of": ["pan", "delta_pan_deg", "tilt", "delta_tilt_deg", "zoom"]}},
            )

        desc_parts: list[str] = []
        if delta_p is not None:
            desc_parts.append(f"p{delta_p:+.1f}°")
        if delta_t is not None:
            desc_parts.append(f"t{delta_t:+.1f}°")
        if zoom_dir is not None and zoom_factor is not None:
            op = "×" if zoom_dir == "in" else "÷"
            desc_parts.append(f"z{op}{zoom_factor:g}")
        steps.append({
            "seq": 1,
            "action": "ptz_position_set",
            "tool_name": "ptz-closed-loop-control",
            "params": {"channel": 2},
            "relative_adjust": {
                "channel": 2,
                "step": step_name,
                "delta_p": delta_p,
                "delta_t": delta_t,
                "zoom_op": zoom_dir,
                "zoom_factor": zoom_factor,
            },
            "media_type": None,
            "depends_on_previous": False,
            "why": f"相对调整云台（{', '.join(desc_parts)}）",
        })
        steps.extend(_photo_steps(2, modalities, depends_on_ptz=True))
        return steps

    # reset_and_capture
    steps.append(_make_step(
        1, "ptz_center", "ptz-closed-loop-control", {"channel": 2},
        why="云台回设备初始位",
    ))
    steps.append(_make_step(
        2, "ptz_position_set", "ptz-closed-loop-control", {"channel": 2, "z": 1.0},
        depends_on_previous=True,
        why="变焦恢复默认 1.0x（真机 ptz_center 不重置倍率）",
    ))
    steps.extend(_photo_steps(3, modalities, depends_on_ptz=True))
    return steps


def resolve_relative_ptz(current_ptz: dict | None,
                         adjust: dict) -> tuple[dict[str, Any], list[str]]:
    """根据实时当前云台角把相对调整描述换算为经校验的绝对 `ptz_position_set` 参数。"""
    if not isinstance(adjust, dict):
        raise OrchestrationError(
            "relative_adjust 必须是对象",
            detail={"field": "relative_adjust", "value": adjust},
        )
    delta_p = adjust.get("delta_p")
    delta_t = adjust.get("delta_t")
    zoom_op = adjust.get("zoom_op")
    zoom_factor = adjust.get("zoom_factor")

    missing_axes: list[str] = []
    if not isinstance(current_ptz, dict):
        if delta_p is not None:
            missing_axes.append("p")
        if delta_t is not None:
            missing_axes.append("t")
        if zoom_op is not None:
            missing_axes.append("z")
        raise OrchestrationError(
            "无法读取当前云台角度，拒绝执行相对调整",
            detail={"field": "current_ptz", "missing_axes": missing_axes},
        )

    cur_p = _finite_number(current_ptz.get("p")) if delta_p is not None else None
    cur_t = _finite_number(current_ptz.get("t")) if delta_t is not None else None
    cur_z = _finite_number(current_ptz.get("z")) if zoom_op is not None else None
    if delta_p is not None and cur_p is None:
        missing_axes.append("p")
    if delta_t is not None and cur_t is None:
        missing_axes.append("t")
    if zoom_op is not None and cur_z is None:
        missing_axes.append("z")
    if missing_axes:
        raise OrchestrationError(
            f"当前云台角度缺少所需轴（{', '.join(missing_axes)}），拒绝执行相对调整",
            detail={"field": "current_ptz", "missing_axes": missing_axes},
        )

    canonical: dict[str, Any] = {"channel": adjust.get("channel", 2)}
    warnings: list[str] = []

    if delta_p is not None and cur_p is not None:
        p_val = round((cur_p + float(delta_p)) % 360.0, 2)
        if p_val >= 360.0:
            p_val = 0.0
        canonical["p"] = p_val

    if delta_t is not None and cur_t is not None:
        t_raw = cur_t + float(delta_t)
        if t_raw < -90.0:
            t_val = -90.0
            warnings.append("tilt_clamped")
        elif t_raw > 90.0:
            t_val = 90.0
            warnings.append("tilt_clamped")
        else:
            t_val = round(t_raw, 2)
        canonical["t"] = t_val

    if zoom_op is not None and cur_z is not None:
        if zoom_op not in ("in", "out") or _finite_number(zoom_factor) is None:
            raise OrchestrationError(
                "relative_adjust.zoom_op / zoom_factor 非法",
                detail={"field": "relative_adjust", "zoom_op": zoom_op,
                        "zoom_factor": zoom_factor},
            )
        factor = float(zoom_factor)
        z_raw = (cur_z * factor) if zoom_op == "in" else (cur_z / factor)
        if z_raw < 1.0:
            z_val = 1.0
            warnings.append("zoom_clamped")
        elif z_raw > 32.0:
            z_val = 32.0
            warnings.append("zoom_clamped")
        else:
            z_val = round(z_raw, 2)
        canonical["z"] = z_val

    detail = robot_actions.validate_detail("ptz_position_set", canonical)
    if detail is not None:
        msg = detail.get("message") or "相对调整换算后参数非法"
        raise OrchestrationError(
            f"相对调整参数校验失败：{msg}",
            detail={"action": "ptz_position_set", **detail},
        )
    return canonical, warnings


def _expand_actions(raw_actions: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_actions, list) or not raw_actions:
        raise OrchestrationError(
            "actions 必须是非空数组",
            detail={"field": "actions", "value": raw_actions,
                    "expected": {"type": "array", "min_items": 1}},
        )

    indexed: list[tuple[int, int, dict]] = []
    seen_seqs: set[int] = set()
    for idx, item in enumerate(raw_actions, start=1):
        if not isinstance(item, dict):
            raise OrchestrationError(
                f"actions[{idx - 1}] 必须是对象",
                detail={"field": f"actions[{idx - 1}]", "value": item},
            )
        raw_seq = item.get("seq", idx)
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 1:
            raise OrchestrationError(
                f"actions[{idx - 1}].seq 必须是正整数",
                detail={"field": f"actions[{idx - 1}].seq", "value": raw_seq,
                        "expected": {"type": "int", "min": 1}},
            )
        if raw_seq in seen_seqs:
            raise OrchestrationError(
                f"actions 存在重复 seq：{raw_seq}",
                detail={"field": f"actions[{idx - 1}].seq", "value": raw_seq,
                        "expected": {"unique": True}},
            )
        seen_seqs.add(raw_seq)
        indexed.append((raw_seq, idx, item))

    indexed.sort(key=lambda pair: (pair[0], pair[1]))

    steps: list[dict[str, Any]] = []
    seen_motion = False
    for seq, _idx, item in indexed:
        raw_name = item.get("action")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise OrchestrationError(
                f"第 {seq} 步缺少 action",
                detail={"step_seq": seq, "field": "action", "value": raw_name},
            )
        key = raw_name.strip()
        mapped = ACTION_ALIASES.get(key) or ACTION_ALIASES.get(key.lower())
        if mapped is None:
            raise OrchestrationError(
                f"第 {seq} 步动作不在词条表白名单：{raw_name}",
                detail={"step_seq": seq, "field": "action", "value": raw_name,
                        "expected": {"enum": sorted(ACTION_ALIASES)}},
            )
        canonical, tool_name = mapped
        raw_params = item.get("params")
        if raw_params is None:
            raw_params = {}
        if not isinstance(raw_params, dict):
            raise OrchestrationError(
                f"第 {seq} 步 params 必须是对象",
                detail={"step_seq": seq, "field": "params", "value": raw_params},
            )
        depends_on_prev = (canonical == "photo_capture" and seen_motion)
        step = _make_step(
            seq, canonical, tool_name, raw_params,
            media_type=None,
            depends_on_previous=depends_on_prev,
            why=str(item.get("why") or f"显式词条：{canonical}"),
        )
        if canonical == "photo_capture":
            cam_raw = raw_params.get("camera_channel", 1)
            cam = (1 if cam_raw is None else int(str(cam_raw).strip()))
            step["media_type"] = CAMERA_CHANNEL_TO_MODALITY.get(cam)
        steps.append(step)
        if canonical in PTZ_MOTION_ACTIONS:
            seen_motion = True
    return steps


def translate_request(request: dict | None, *,
                      current_ptz: dict | None = None) -> dict[str, Any]:
    """把 03 下发的意图或显式 actions[] 翻译为已校验的执行计划（ExecutionPlan）。

    当传入 `current_ptz` 时，立即把 `adjust_and_capture` 的 `relative_adjust`
    解析为绝对目标 `params`（保留 `relative_adjust` 元数据）；未传入时留给执行期
    `state_machine.run_plan` 读取实时云台角度后解析。
    """
    if not isinstance(request, dict):
        raise OrchestrationError(
            "请求必须是 JSON 对象",
            detail={"field": "request", "value": request, "expected": {"type": "object"}},
        )

    has_intent = request.get("intent") is not None and str(request.get("intent")).strip() != ""
    has_actions = request.get("actions") is not None
    if has_intent and has_actions:
        raise OrchestrationError(
            "intent 与 actions 互斥，请二选一",
            detail={"expected": {"xor": ["intent", "actions"]}},
        )
    if not has_intent and not has_actions:
        raise OrchestrationError(
            "必须提供 intent 或 actions 之一",
            detail={"expected": {"xor": ["intent", "actions"]}},
        )

    passthrough = request.get("passthrough")
    if passthrough is None:
        passthrough = {}
    elif not isinstance(passthrough, dict):
        raise OrchestrationError(
            "passthrough 必须是对象",
            detail={"field": "passthrough", "value": passthrough},
        )

    if has_intent:
        intent = str(request["intent"]).strip()
        raw_params = request.get("params")
        if raw_params is None:
            raw_params = {}
        if not isinstance(raw_params, dict):
            raise OrchestrationError(
                "params 必须是对象",
                detail={"field": "params", "value": raw_params},
            )
        modalities = _normalize_modalities(request.get("modalities"))
        steps = _expand_intent(intent, raw_params, modalities)
        if current_ptz is not None:
            for step in steps:
                rel = step.get("relative_adjust")
                if isinstance(rel, dict):
                    resolved, rel_warnings = resolve_relative_ptz(current_ptz, rel)
                    step["params"] = resolved
                    if rel_warnings:
                        step["warnings"] = list(rel_warnings)
    else:
        intent = None
        modalities = []
        steps = _expand_actions(request.get("actions"))
        for step in steps:
            mt = step.get("media_type")
            if mt and mt not in modalities:
                modalities.append(mt)

    def _opt_str(key: str) -> str | None:
        val = request.get(key)
        if val is None:
            return None
        text = str(val).strip()
        return text or None

    return {
        "alert_id": _opt_str("alert_id"),
        "observation_id": _opt_str("observation_id"),
        "step_id": _opt_str("step_id"),
        "intent": intent,
        "modalities": modalities,
        "passthrough": dict(passthrough),
        "steps": steps,
    }
