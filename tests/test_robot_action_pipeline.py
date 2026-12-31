"""04 纯规则流水线测试：意图翻译、显式词条、状态机与对账、证据包组装。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from resources.workflows.robot_action import (
    INTENT_TEMPLATES,
    STEP_PRESETS,
    OrchestrationError,
    build_live_context,
    make_ptz_tool_executor,
    resolve_relative_ptz,
    run_action_request,
    run_live_action_request,
    translate_request,
)


def _ok_result(action: str, seq: int, *, evidence: str = "telemetry",
               data: dict | None = None, warnings: list[str] | None = None) -> dict:
    return {
        "request_id": f"req-{seq}-{action}",
        "mission_id": "M-20261230-0001",
        "step_id": f"recheck-s{seq:02d}",
        "tool": action,
        "phase": "SUCCEEDED",
        "final": True,
        "code": "OK",
        "message": "ok",
        "evidence": evidence,
        "observed_at": 1798500000000 + seq,
        "data": dict(data or {}),
        "quality": {"status": "LIVE", "age_ms": 100},
        "retryable": False,
        "warnings": list(warnings or []),
    }


def _photo_data(file_id: str, media_type: str, *, download_state: str = "DOWNLOADED",
                pose_valid: bool = True, pose_source: str = "exif") -> dict:
    z = 2.0 if media_type == "visible" else None
    return {
        "file_id": file_id,
        "file_name": f"{file_id}.jpg",
        "local_path": f"/tmp/{file_id}.jpg" if download_state == "DOWNLOADED" else None,
        "sha256": f"sha-{file_id}" if download_state == "DOWNLOADED" else None,
        "size": 12345 if download_state == "DOWNLOADED" else None,
        "download_state": download_state,
        "pose": {"x": 1.0, "y": 2.0, "z": 0.0, "yaw": 0.3,
                 "valid": pose_valid, "map_id": "map-1" if pose_valid else None},
        "pose_source": pose_source,
        "ptz": {"p": 10.0, "t": -25.0, "z": z},
        "quality": {"status": "LIVE", "age_ms": 120},
        "exif": {"ts": 1798500001234},
        "synthetic": False,
    }


def test_three_orthogonal_intents_and_step_presets():
    assert set(INTENT_TEMPLATES) == {
        "recapture_here", "adjust_and_capture", "reset_and_capture",
    }
    assert set(STEP_PRESETS) == {"small", "medium", "large"}

    p1 = translate_request({"intent": "recapture_here", "modalities": ["visible", "ir"]})
    assert [s["action"] for s in p1["steps"]] == ["photo_capture", "photo_capture"]
    assert [s["params"]["camera_channel"] for s in p1["steps"]] == [1, 2]
    assert all(not s["depends_on_previous"] for s in p1["steps"])

    # 单轴默认档（medium）
    p2 = translate_request({"intent": "adjust_and_capture", "params": {"tilt": "down"}})
    assert [s["action"] for s in p2["steps"]] == ["ptz_position_set", "photo_capture"]
    assert p2["steps"][0]["params"] == {"channel": 2}
    assert p2["steps"][0]["relative_adjust"] == {
        "channel": 2, "step": "medium", "delta_p": None, "delta_t": -20.0,
        "zoom_op": None, "zoom_factor": None,
    }
    assert p2["steps"][1]["depends_on_previous"] is True

    # 对角 + 变焦组合（small / large）
    p_diag_small = translate_request(
        {
            "intent": "adjust_and_capture",
            "modalities": ["visible", "ir"],
            "params": {"pan": "left", "tilt": "up", "zoom": "in", "step": "small"},
        },
        current_ptz={"p": 5.0, "t": 10.0, "z": 2.0},
    )
    assert p_diag_small["steps"][0]["params"] == {
        "channel": 2, "p": 355.0, "t": 20.0, "z": 3.0,
    }
    assert [s["params"]["camera_channel"] for s in p_diag_small["steps"][1:]] == [1, 2]

    p_diag_large = translate_request(
        {
            "intent": "adjust_and_capture",
            "params": {"pan": "right", "tilt": "down", "zoom": "out", "step": "large"},
        },
        current_ptz={"p": 340.0, "t": 5.0, "z": 6.0},
    )
    assert p_diag_large["steps"][0]["params"] == {
        "channel": 2, "p": 15.0, "t": -30.0, "z": 2.0,
    }

    # 显式 delta 覆盖
    p_explicit = translate_request(
        {
            "intent": "adjust_and_capture",
            "params": {
                "delta_pan_deg": -12.5,
                "delta_tilt_deg": 7.5,
                "zoom": "in",
                "zoom_factor": 2.5,
            },
        },
        current_ptz={"p": 20.0, "t": -10.0, "z": 2.0},
    )
    assert p_explicit["steps"][0]["params"] == {
        "channel": 2, "p": 7.5, "t": -2.5, "z": 5.0,
    }

    p_reset = translate_request({"intent": "reset_and_capture", "modalities": ["ir"]})
    assert [s["action"] for s in p_reset["steps"]] == [
        "ptz_center", "ptz_position_set", "photo_capture",
    ]
    assert p_reset["steps"][0]["params"] == {"channel": 2}
    assert p_reset["steps"][1]["params"] == {"channel": 2, "z": 1.0}
    assert p_reset["steps"][1]["depends_on_previous"] is True
    assert p_reset["steps"][2]["params"] == {"camera_channel": 2}
    assert p_reset["steps"][2]["depends_on_previous"] is True


def test_resolve_relative_ptz_wrap_and_clamp():
    # p 跨零点正负圆周取模
    p_pos, w_pos = resolve_relative_ptz(
        {"p": 350.0, "t": 0.0, "z": 1.0},
        {"channel": 2, "delta_p": 25.0, "delta_t": None, "zoom_op": None, "zoom_factor": None},
    )
    assert p_pos == {"channel": 2, "p": 15.0}
    assert w_pos == []

    p_neg, w_neg = resolve_relative_ptz(
        {"p": 359.995, "t": 0.0, "z": 1.0},
        {"channel": 2, "delta_p": 0.004, "delta_t": None, "zoom_op": None, "zoom_factor": None},
    )
    assert p_neg == {"channel": 2, "p": 0.0}
    assert w_neg == []

    # t/z 上下限限幅并输出告警
    clamped_hi, w_hi = resolve_relative_ptz(
        {"p": 10.0, "t": 80.0, "z": 20.0},
        {"channel": 2, "delta_p": None, "delta_t": 20.0, "zoom_op": "in", "zoom_factor": 2.0},
    )
    assert clamped_hi == {"channel": 2, "t": 90.0, "z": 32.0}
    assert w_hi == ["tilt_clamped", "zoom_clamped"]

    clamped_lo, w_lo = resolve_relative_ptz(
        {"p": 10.0, "t": -80.0, "z": 1.2},
        {"channel": 2, "delta_p": None, "delta_t": -20.0, "zoom_op": "out", "zoom_factor": 2.0},
    )
    assert clamped_lo == {"channel": 2, "t": -90.0, "z": 1.0}
    assert w_lo == ["tilt_clamped", "zoom_clamped"]


def test_missing_current_ptz_refuses_relative_adjust_without_calling_executor():
    calls = []

    def exec_fn(step, ctx):
        calls.append(step)
        return _ok_result(step["action"], step["seq"])

    bundle = run_action_request(
        {
            "alert_id": "a-no-ptz",
            "intent": "adjust_and_capture",
            "params": {"pan": "left", "tilt": "down"},
        },
        executor=exec_fn,
        ptz_reader=lambda: None,
    )
    assert bundle["status"] == "FAILED"
    assert bundle["error_code"] == "PRECONDITION_FAILED"
    assert bundle["retryable"] is True
    assert bundle["ptz_before"] is None
    assert "ptz_before_unavailable" in bundle["warnings"]
    assert calls == []
    assert bundle["reconciliation"]["skipped_steps"] == 1

    # 缺少某个所需轴也拒绝
    bundle_partial = run_action_request(
        {
            "intent": "adjust_and_capture",
            "params": {"zoom": "in"},
        },
        executor=exec_fn,
        ptz_reader=lambda: {"p": 10.0, "t": -5.0, "z": None},
    )
    assert bundle_partial["status"] == "FAILED"
    assert bundle_partial["error_code"] == "PRECONDITION_FAILED"
    assert bundle_partial["retryable"] is True
    assert "ptz_before_unavailable" in bundle_partial["warnings"]
    assert calls == []


def test_explicit_actions_tier_supports_chinese_aliases_without_auto_center():
    plan = translate_request({
        "alert_id": "a1",
        "actions": [
            {"seq": 2, "action": "拍照", "params": {"camera_channel": 2}},
            {"seq": 1, "action": "定位", "params": {"channel": 2, "t": -15.0}},
            {"seq": 3, "action": "photo_capture", "params": {"camera_channel": 1}},
        ],
    })
    assert [s["seq"] for s in plan["steps"]] == [1, 2, 3]
    assert [s["action"] for s in plan["steps"]] == [
        "ptz_position_set", "photo_capture", "photo_capture"]
    # 不补可选轴默认值（未给 p/z 就不出现）
    assert plan["steps"][0]["params"] == {"channel": 2, "t": -15.0}
    assert "ptz_center" not in [s["action"] for s in plan["steps"]]


def test_invalid_requests_rejected_before_executor_called():
    calls = []

    def exec_fn(step, ctx):
        calls.append(step)
        return _ok_result(step["action"], step["seq"])

    bad_requests = [
        {},
        {"intent": "adjust_and_capture", "actions": [{"action": "拍照", "params": {"camera_channel": 1}}]},
        {"intent": "unknown_intent"},
        {"intent": "adjust_and_capture", "params": {}},
        {"intent": "adjust_and_capture", "params": {"pan": "left", "delta_pan_deg": -10}},
        {"intent": "adjust_and_capture", "params": {"tilt": "down", "delta_tilt_deg": -15}},
        {"intent": "adjust_and_capture", "params": {"zoom_factor": 2.0}},
        {"intent": "adjust_and_capture", "params": {"delta_tilt_deg": -200}},
        {"intent": "adjust_and_capture", "params": {"delta_pan_deg": 0}},
        {"intent": "adjust_and_capture", "params": {"pan": "left", "step": "huge"}},
        {"intent": "recapture_here", "modalities": ["thermal"]},
        {"actions": [{"seq": 1, "action": "定位", "params": {"channel": 3, "z": 2.0}}]},
    ]
    for req in bad_requests:
        with pytest.raises(OrchestrationError):
            translate_request(req)
        bundle = run_action_request(req, executor=exec_fn)
        assert bundle["status"] == "FAILED"
        assert bundle["error_code"] == "INVALID_PARAMS"
        assert bundle["retryable"] is False
        assert bundle["ptz_before"] is None
        assert "invalid_request" in bundle["warnings"]
    assert calls == []


@pytest.mark.parametrize("abort_code", ["LOCAL_PRIORITY", "CONTROL_OCCUPIED", "SUPERSEDED"])
def test_abort_codes_interrupt_without_stop_or_center(abort_code):
    seen = []

    def exec_fn(step, ctx):
        seen.append(step["action"])
        return {
            "request_id": f"req-{step['seq']}",
            "phase": "REJECTED",
            "final": True,
            "code": abort_code,
            "evidence": "gateway",
            "data": {},
            "warnings": [],
        }

    bundle = run_action_request(
        {
            "alert_id": "a1",
            "intent": "adjust_and_capture",
            "modalities": ["visible", "ir"],
            "params": {"tilt": "down"},
        },
        executor=exec_fn,
        ptz_reader=lambda: {"p": 10.0, "t": 0.0, "z": 1.0},
    )
    assert bundle["status"] == "INTERRUPTED"
    assert bundle["error_code"] == abort_code
    assert bundle["retryable"] is False
    assert bundle["abort_reason"] == abort_code
    assert bundle["ptz_before"] == {"p": 10.0, "t": 0.0, "z": 1.0}
    assert seen == ["ptz_position_set"]  # 不发补停、不发回中、不继续拍照
    assert bundle["cleanup"] == []
    assert bundle["reconciliation"]["skipped_steps"] == 2


def test_prerequisite_ptz_failure_sends_only_stop_not_center():
    seen = []

    class _FakeGw:
        def status(self):
            return {"osd": {"extensions": {"hmtd": {"measurements": {
                "position": {"status": "LIVE", "value": {"p": 12.5, "t": -4.0, "z": 1.0}}
            }}}}}

    def exec_fn(step, ctx):
        seen.append(step["action"])
        if step["action"] == "ptz_position_set":
            return {
                "request_id": "req-pos",
                "phase": "TIMEOUT",
                "final": True,
                "code": "TIMEOUT",
                "evidence": "telemetry",
                "data": {"settled": False},
                "warnings": ["submit_timeout_reconciled"],
            }
        assert step["action"] == "ptz_stop"
        assert ctx.get("_wait_stop_final") is True
        return _ok_result("ptz_stop", 99, evidence="sdk", data={"accepted": True})

    bundle = run_action_request(
        {
            "alert_id": "a1",
            "intent": "adjust_and_capture",
            "modalities": ["visible", "ir"],
            "params": {"tilt": "down"},
        },
        executor=exec_fn,
        ctx={"gw": _FakeGw()},
    )
    assert bundle["status"] == "FAILED"
    assert bundle["error_code"] == "TIMEOUT"
    assert bundle["retryable"] is False
    assert bundle["ptz_before"] == {"p": 12.5, "t": -4.0, "z": 1.0}
    assert seen == ["ptz_position_set", "ptz_stop"]
    assert "ptz_center" not in seen
    assert bundle["reconciliation"]["skipped_steps"] == 2
    assert bundle["reconciliation"]["timeout_seen"] is True
    assert bundle["reconciliation"]["timeout_reconciled_count"] == 1
    assert bundle["reconciliation"]["post_timeout_ptz"] == {"p": 12.5, "t": -4.0, "z": 1.0}
    assert bundle["ptz"] == {"p": 12.5, "t": -4.0, "z": 1.0}


def test_dual_modality_partial_failure_degrades_gracefully():
    def exec_fn(step, ctx):
        if step["action"] == "ptz_position_set":
            assert step["params"] == {"channel": 2, "t": -25.0}
            return _ok_result("ptz_position_set", step["seq"], evidence="telemetry",
                              data={"reported": {"p": 10.0, "t": -25.0, "z": 1.0}, "settled": True})
        if step["params"]["camera_channel"] == 1:
            return _ok_result("photo_capture", step["seq"], evidence="gateway",
                              data=_photo_data("vis-1", "visible"))
        return _ok_result("photo_capture", step["seq"], evidence="gateway",
                          data=_photo_data("ir-1", "ir", download_state="FAILED"))

    passthrough = {"note": "opaque-03-key"}
    bundle = run_action_request(
        {
            "alert_id": "alert-001",
            "observation_id": "obs-001",
            "step_id": "recheck-01",
            "intent": "adjust_and_capture",
            "modalities": ["visible", "ir"],
            "params": {"delta_tilt_deg": -20.0},
            "passthrough": passthrough,
        },
        executor=exec_fn,
        ptz_reader=lambda: {"p": 10.0, "t": -5.0, "z": 1.0},
    )
    assert bundle["status"] == "DEGRADED"
    assert bundle["error_code"] == "MEDIA_FAILED"
    assert bundle["retryable"] is True
    assert bundle["ptz_before"] == {"p": 10.0, "t": -5.0, "z": 1.0}
    assert bundle["evidence"] == "telemetry"
    assert len(bundle["files"]) == 2
    assert bundle["files"][0]["media_type"] == "visible"
    assert bundle["files"][0]["download_state"] == "DOWNLOADED"
    assert bundle["files"][1]["media_type"] == "ir"
    assert bundle["files"][1]["download_state"] == "FAILED"
    assert bundle["pose_source"] == "exif"
    assert bundle["ptz"] == {"p": 10.0, "t": -25.0, "z": 2.0}
    assert bundle["frame_ts"] == 1798500001234
    assert bundle["passthrough"] == passthrough
    # 不含令牌/下载链接/base64
    dumped = json.dumps(bundle, ensure_ascii=False)
    assert "base64" not in dumped and "download_url" not in dumped


def test_round_budget_exhaustion_skips_remaining_steps():
    now = [0.0]

    def clock():
        return now[0]

    def exec_fn(step, ctx):
        now[0] += 10.0
        return _ok_result(step["action"], step["seq"], evidence="gateway",
                          data=_photo_data("vis-1", "visible"))

    bundle = run_action_request(
        {"intent": "recapture_here", "modalities": ["visible", "ir"]},
        executor=exec_fn,
        round_budget_s=5.0,
        clock=clock,
    )
    assert bundle["status"] == "DEGRADED"
    assert bundle["reconciliation"]["attempted_steps"] == 1
    assert bundle["reconciliation"]["skipped_steps"] == 1
    assert "round_budget_exhausted" in bundle["warnings"]


def test_make_ptz_tool_executor_maps_operate_kwargs():
    captured = []

    def fake_tool_execute(**kwargs):
        captured.append(kwargs)
        step_res = _ok_result("ptz_position_set", 1, evidence="telemetry",
                              data={"reported": {"p": 0.0, "t": -25.0, "z": 1.0}})
        return {
            "status": "success",
            "output_format": "text",
            "message": "ok",
            "data": {"text": json.dumps({"steps": [{"result": step_res}]})},
        }

    executor = make_ptz_tool_executor(fake_tool_execute)
    out = executor(
        {"action": "ptz_position_set", "params": {"channel": 2, "t": -25.0}},
        {"alert_id": "alert-x", "step_id": "s-01"},
    )
    assert out["phase"] == "SUCCEEDED"
    assert captured == [{
        "mode": "operate",
        "action": "position",
        "channel": 2,
        "tilt_deg": -25.0,
        "alert_id": "alert-x",
        "step_id": "s-01",
    }]


def test_orchestrator_rejects_duplicate_seq_unknown_intent_params_and_readonly_actions():
    with pytest.raises(OrchestrationError):
        translate_request({
            "actions": [
                {"seq": 1, "action": "定位", "params": {"channel": 2, "t": -10}},
                {"seq": 1, "action": "拍照", "params": {"camera_channel": 1}},
            ]
        })

    with pytest.raises(OrchestrationError):
        translate_request({
            "intent": "recapture_here",
            "params": {"tilt_deg": -25},
        })

    with pytest.raises(OrchestrationError):
        translate_request({
            "actions": [{"seq": 1, "action": "robot_capabilities_get", "params": {}}],
        })

    # 字符串镜头号 "2" 正确解析 media_type="ir"
    plan_ir = translate_request({
        "actions": [{"seq": 1, "action": "拍照", "params": {"camera_channel": "2"}}],
    })
    assert plan_ir["steps"][0]["media_type"] == "ir"


def test_ptz_failure_skips_all_remaining_steps_including_later_ptz():
    seen = []

    def exec_fn(step, ctx):
        seen.append(step["action"])
        if step["seq"] == 1:
            return {
                "request_id": "req-fail-1",
                "phase": "FAILED",
                "final": True,
                "code": "SDK_REJECTED",
                "evidence": "gateway",
                "data": {},
                "warnings": [],
            }
        return _ok_result("ptz_stop", 99, evidence="sdk", data={"accepted": True})

    bundle = run_action_request(
        {
            "alert_id": "a-skip-all",
            "actions": [
                {"seq": 1, "action": "定位", "params": {"channel": 2, "t": -20}},
                {"seq": 2, "action": "定位", "params": {"channel": 2, "p": 30}},
                {"seq": 3, "action": "拍照", "params": {"camera_channel": 1}},
            ],
        },
        executor=exec_fn,
    )
    assert bundle["status"] == "FAILED"
    assert seen == ["ptz_position_set", "ptz_stop"]
    assert bundle["reconciliation"]["skipped_steps"] == 2


def test_evidence_upload_state_not_fabricated_and_nested_secrets_stripped():
    def exec_fn(step, ctx):
        data = _photo_data("vis-sec", "visible")
        data["image"] = {"base64": "AAAA"}
        data["nested"] = {"token": "secret-tok", "ok": True}
        data["download_url"] = "http://127.0.0.1:8088/media-library/download/x"
        data["_cleanup_done"] = True
        return _ok_result("photo_capture", step["seq"], evidence="gateway", data=data)

    bundle = run_action_request(
        {"intent": "recapture_here", "modalities": ["visible"]},
        executor=exec_fn,
    )
    assert bundle["status"] == "OK"
    assert bundle["error_code"] is None
    assert bundle["retryable"] is False
    assert bundle["files"][0]["upload_state"] is None
    dumped = json.dumps(bundle["tool_results"], ensure_ascii=False)
    assert "AAAA" not in dumped
    assert "secret-tok" not in dumped
    assert "download_url" not in dumped
    assert "_cleanup_done" not in dumped


def test_make_ptz_tool_executor_avoids_duplicate_cleanup_stop():
    calls = []

    def fake_tool_execute(**kwargs):
        calls.append(kwargs)
        step_res = {
            "request_id": "req-fail-pos",
            "phase": "FAILED",
            "final": True,
            "code": "SDK_REJECTED",
            "evidence": "gateway",
            "data": {},
            "warnings": [],
        }
        return {
            "status": "failed",
            "output_format": "text",
            "message": "failed",
            "data": {"text": json.dumps({
                "steps": [{"result": step_res}],
                "cleanup": [{"channel": 2, "accepted": True, "restored": True}],
            })},
        }

    bundle = run_action_request(
        {"intent": "adjust_and_capture", "modalities": ["visible"], "params": {"tilt": "down"}},
        executor=make_ptz_tool_executor(fake_tool_execute),
        ptz_reader=lambda: {"p": 0.0, "t": 0.0, "z": 1.0},
    )
    assert bundle["status"] == "FAILED"
    assert bundle["error_code"] == "SDK_REJECTED"
    assert bundle["retryable"] is False
    assert bundle["ptz_before"] == {"p": 0.0, "t": 0.0, "z": 1.0}
    assert len(calls) == 1  # 工具层已做收尾，状态机不再二次补发 ptz_stop
    assert bundle["cleanup"] == [{"channel": 2, "accepted": True, "restored": True}]


def test_build_live_context_isolates_user_home_and_reuses_mission(tmp_path, monkeypatch):
    env_file = tmp_path / ".env.robot.local"
    env_file.write_text(
        "ROBOT_GATEWAY_URL=http://127.0.0.1:18088\n"
        "ROBOT_TOKEN=test-secret-token\n",
        encoding="utf-8",
    )
    user_home = tmp_path / "isolated-home"
    monkeypatch.setenv("SOTABAND_USER_HOME", str(user_home))
    monkeypatch.delenv("ROBOT_TOKEN", raising=False)
    monkeypatch.delenv("ROBOT_GATEWAY_URL", raising=False)

    ctx1 = build_live_context(alert_id="alert-live-01", env_file=env_file, hmtd_ws=False)
    assert ctx1["gw"].base_url == "http://127.0.0.1:18088"
    assert ctx1["store"] is not None
    assert ctx1["caps"] is not None
    assert ctx1["mission_id"].startswith("M-")
    assert ctx1["alert_id"] == "alert-live-01"
    expected_dir = user_home / "data" / "robot"
    assert ctx1["out_dir"] == str(expected_dir / "evidence")
    assert (expected_dir / "adapter.db").is_file()
    assert "ROBOT_TOKEN" not in os.environ
    assert "ROBOT_GATEWAY_URL" not in os.environ

    # 同 alert_id 复用同一个 mission_id
    ctx2 = build_live_context(alert_id="alert-live-01", env_file=env_file, hmtd_ws=False)
    assert ctx2["mission_id"] == ctx1["mission_id"]

    # 未传 alert_id 生成独立一次性编号
    ctx3 = build_live_context(env_file=env_file, hmtd_ws=False)
    ctx4 = build_live_context(env_file=env_file, hmtd_ws=False)
    assert ctx3["alert_id"] != ctx4["alert_id"]
    assert ctx3["alert_id"].startswith("adhoc:robot-action:")


def test_run_live_action_request_error_boundaries(tmp_path):
    missing_env = tmp_path / "missing.env.robot.local"
    isolated_data = tmp_path / "data-dir"

    # 参数非法：在读取配置文件和创建数据库/目录前直接拒绝
    bad_bundle = run_live_action_request(
        {"intent": "unknown_intent"},
        env_file=missing_env,
        data_dir=isolated_data,
    )
    assert bad_bundle["status"] == "FAILED"
    assert bad_bundle["error_code"] == "INVALID_PARAMS"
    assert bad_bundle["retryable"] is False
    assert "invalid_request" in bad_bundle["warnings"]
    assert not isolated_data.exists()

    # 配置缺失：返回标准 CONFIG_SCOPE_ERROR，不抛未捕获异常
    cfg_bundle = run_live_action_request(
        {"intent": "recapture_here", "modalities": ["visible"]},
        env_file=missing_env,
        data_dir=isolated_data,
    )
    assert cfg_bundle["status"] == "FAILED"
    assert cfg_bundle["error_code"] == "CONFIG_SCOPE_ERROR"
    assert cfg_bundle["retryable"] is False
    assert "config_error" in cfg_bundle["warnings"]
    assert not isolated_data.exists()


def test_omitted_step_id_generates_unique_step_ids_per_round_avoiding_dedup_collision():
    from resources.tools._robot import dedup

    seen_step_ids: list[str] = []

    def exec_fn(step, ctx):
        seen_step_ids.append(ctx["step_id"])
        return _ok_result("photo_capture", step["seq"], evidence="gateway",
                          data=_photo_data("vis-1", "visible"))

    # 同一 alert_id 且省略 step_id 连续两轮复拍：每轮生成不同 step_id，不撞幂等键
    run_action_request(
        {"alert_id": "alert-same", "intent": "recapture_here", "modalities": ["visible"]},
        executor=exec_fn,
    )
    run_action_request(
        {"alert_id": "alert-same", "intent": "recapture_here", "modalities": ["visible"]},
        executor=exec_fn,
    )
    assert len(seen_step_ids) == 2
    assert seen_step_ids[0] != seen_step_ids[1]
    assert dedup.biz_key("alert-same", seen_step_ids[0], "photo_capture") != dedup.biz_key(
        "alert-same", seen_step_ids[1], "photo_capture"
    )

    # 显式传入 step_id 时保持确定性（支持真实业务幂等重放）
    seen_step_ids.clear()
    run_action_request(
        {
            "alert_id": "alert-same",
            "step_id": "r01",
            "intent": "recapture_here",
            "modalities": ["visible"],
        },
        executor=exec_fn,
    )
    assert seen_step_ids == ["r01-s01"]


def test_non_photo_single_step_failure_returns_failed_not_degraded():
    calls = []

    def exec_fn(step, ctx):
        calls.append(step["action"])
        return {
            "request_id": "req-thermal-fail",
            "phase": "FAILED",
            "final": True,
            "code": "SDK_REJECTED",
            "evidence": "gateway",
            "data": {},
            "warnings": [],
        }

    bundle = run_action_request(
        {
            "alert_id": "alert-thermal",
            "actions": [
                {
                    "seq": 1,
                    "action": "thermal_measure_once",
                    "params": {"type": "point", "points": [{"x": 500, "y": 500}]},
                }
            ],
        },
        executor=exec_fn,
    )
    assert calls == ["thermal_measure_once"]
    assert bundle["status"] == "FAILED"
    assert bundle["error_code"] == "SDK_REJECTED"
    assert bundle["retryable"] is False


def test_single_photo_download_failure_returns_failed_and_preserves_reported_ptz():
    def exec_fn(step, ctx):
        if step["action"] == "ptz_position_set":
            return _ok_result(
                "ptz_position_set",
                step["seq"],
                evidence="telemetry",
                data={"reported": {"p": 10.0, "t": -20.0, "z": 1.0}, "settled": True},
            )
        return _ok_result(
            "photo_capture",
            step["seq"],
            evidence="gateway",
            data={
                "file_id": "vis-dl-fail",
                "file_name": "vis-dl-fail.jpg",
                "local_path": None,
                "sha256": None,
                "size": None,
                "download_state": "FAILED",
                "pose": None,
                "pose_source": "unavailable",
                "ptz": None,
                "quality": {"status": "LIVE", "age_ms": 100},
                "exif": None,
                "synthetic": False,
            },
        )

    bundle = run_action_request(
        {
            "alert_id": "alert-dl-fail",
            "intent": "adjust_and_capture",
            "modalities": ["visible"],
            "params": {"tilt": "down"},
        },
        executor=exec_fn,
        ptz_reader=lambda: {"p": 10.0, "t": 0.0, "z": 1.0},
    )
    assert bundle["status"] == "FAILED"
    assert bundle["error_code"] == "MEDIA_FAILED"
    assert bundle["retryable"] is True
    assert bundle["ptz"] == {"p": 10.0, "t": -20.0, "z": 1.0}
    assert bundle["files"][0]["file_id"] == "vis-dl-fail"
    assert bundle["files"][0]["download_state"] == "FAILED"


def test_ptz_pre_motion_reject_or_offline_skips_cleanup_stop():
    """前置拒绝、离线或限流未驱动云台时，不盲发 ptz_stop 补停。"""
    cases = [
        ("RATE_LIMITED", "FAILED"),
        ("NOT_ONLINE", "FAILED"),
        ("PRECONDITION_FAILED", "FAILED"),
        ("INVALID_PARAMS", "REJECTED"),
        ("EXPIRED", "REJECTED"),
        ("ACTION_UNSUPPORTED", "FAILED"),
        ("SDK_REJECTED", "REJECTED"),
    ]
    for code, phase in cases:
        seen = []

        def exec_fn(step, ctx, _code=code, _phase=phase):
            seen.append(step["action"])
            if step["action"] == "ptz_position_set":
                return {
                    "request_id": f"req-{_code}",
                    "phase": _phase,
                    "final": True,
                    "code": _code,
                    "evidence": "gateway",
                    "data": {},
                    "warnings": [],
                }
            raise AssertionError(f"{_phase}/{_code} 不应补发 {step['action']}")

        bundle = run_action_request(
            {
                "alert_id": f"a-no-stop-{code}-{phase}",
                "actions": [
                    {"seq": 1, "action": "ptz_position_set", "params": {"channel": 2, "t": -15}},
                    {"seq": 2, "action": "photo_capture", "params": {"camera_channel": 1}},
                ],
            },
            executor=exec_fn,
        )
        assert bundle["status"] == "FAILED"
        assert seen == ["ptz_position_set"]
        assert bundle["cleanup"] == []
        assert bundle["reconciliation"]["skipped_steps"] == 1


def test_default_robot_data_dir_matches_platform_user_layout(tmp_path, monkeypatch):
    """对齐平台 core/user_paths.py：<SOTABAND_HOME>/<uid>/data/robot，不重复拼 SB-USER。"""
    from resources.workflows.robot_action import pipeline as pipeline_mod

    monkeypatch.delenv("SOTABAND_USER_HOME", raising=False)
    monkeypatch.delenv("SOTABAND_HOME", raising=False)
    monkeypatch.delenv("SOTABAND_USER_ID", raising=False)

    # 1. 显式 SOTABAND_USER_HOME
    uh = tmp_path / "custom-user"
    monkeypatch.setenv("SOTABAND_USER_HOME", str(uh))
    assert pipeline_mod._default_robot_data_dir() == (uh / "data" / "robot").resolve()

    # 2. 仅 SOTABAND_HOME（+ SOTABAND_USER_ID），不重复拼 SB-USER
    monkeypatch.delenv("SOTABAND_USER_HOME", raising=False)
    sb_root = tmp_path / "SB-USER"
    monkeypatch.setenv("SOTABAND_HOME", str(sb_root))
    assert pipeline_mod._default_robot_data_dir() == (sb_root / "0" / "data" / "robot").resolve()
    monkeypatch.setenv("SOTABAND_USER_ID", "100")
    assert pipeline_mod._default_robot_data_dir() == (sb_root / "100" / "data" / "robot").resolve()

    # 3. 均未设置：落到仓库父目录的 SB-USER/<uid>/data/robot，不落进仓库内
    monkeypatch.delenv("SOTABAND_HOME", raising=False)
    monkeypatch.delenv("SOTABAND_USER_ID", raising=False)
    expected = (Path(pipeline_mod.__file__).resolve().parents[4] / "SB-USER" / "0" / "data" / "robot").resolve()
    assert pipeline_mod._default_robot_data_dir() == expected
