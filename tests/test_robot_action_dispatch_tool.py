"""「机器狗云台复拍」工具（3 个可点模式）与人类可读日志/提示单元测试。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from pathlib import Path

import pytest

from resources.workflows.robot_action import pipeline as pipeline_mod
from resources.workflows.robot_action.trace import format_error_cn, format_policy_cn

ROOT = Path(__file__).resolve().parents[1]
TOOL_ID = "robot-action-dispatch"
TOOL_PY = ROOT / "resources" / "tools" / "implementations" / TOOL_ID / "tool.py"
DEF_MD = ROOT / "resources" / "tools" / "definitions" / f"{TOOL_ID}.md"
SPEC_MD = ROOT / "resources" / "tools" / "implementations" / TOOL_ID / "spec.md"
REGISTRY = ROOT / "resources" / "tools" / "registry.json"


def _load_tool():
    spec = importlib.util.spec_from_file_location("robot_action_dispatch_tool", TOOL_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_body(outer: dict) -> dict:
    assert outer["output_format"] in ("image", "table", "text")
    data = outer["data"]
    assert isinstance(data, dict)
    assert "text" not in data
    return data


def _mock_live(monkeypatch, tmp_path, *, final_status="OK", error_code=None, denied=False):
    class _FakeStore:
        db_path = str(tmp_path / "data" / "robot" / "adapter.db")

    def fake_build_ctx(**kwargs):
        return {
            "gw": None,
            "store": _FakeStore(),
            "caps": None,
            "mission_id": "M-20261230-0001",
            "alert_id": kwargs.get("alert_id") or "a1",
            "out_dir": str(tmp_path / "data" / "robot" / "evidence"),
            "warnings": [],
        }

    def fake_run_plan(plan, *, ctx, log_hook=None, **kwargs):
        pol = {
            "action": "photo_capture",
            "risk": "R1",
            "allowed": not denied,
            "denied": {"check": "capability", "reason": "设备能力快照读取失败"} if denied else None,
            "checks": [
                {"name": "risk", "status": "pass", "detail": "风险级别 R1 允许"},
                {"name": "capability", "status": "deny" if denied else "pass",
                 "detail": "读取设备能力失败" if denied else "设备已声明所需能力"},
            ],
        }
        if log_hook:
            log_hook("[2/6 角度读取]  当前 -> （水平 10.0°，俯仰 0.0°，变焦 1.0x）")
            log_hook(f"[3/6 安全检查]  步骤 1 -> {format_policy_cn(pol)}")
            if final_status == "OK":
                log_hook("[4/6 设备执行]  步骤 1 拍照（可见光） -> 成功 (120ms)")
            else:
                log_hook(f"[4/6 设备执行]  步骤 1 拍照（可见光） -> 失败: {format_error_cn(error_code)} (2.02s)")
        return {
            "status": final_status,
            "error_code": error_code,
            "retryable": final_status in ("DEGRADED", "FAILED"),
            "ptz_before": {"p": 10.0, "t": 0.0, "z": 1.0},
            "aborted": final_status == "INTERRUPTED",
            "abort_reason": error_code if final_status == "INTERRUPTED" else None,
            "budget_exhausted": False,
            "mission_id": "M-20261230-0001",
            "steps": [
                {
                    "seq": 1,
                    "action": "photo_capture",
                    "tool_name": "ptz-closed-loop-control",
                    "params": {"camera_channel": 1},
                    "media_type": "visible",
                    "depends_on_previous": False,
                    "why": "拍摄visible模态图像",
                    "attempted": True,
                    "skipped": False,
                    "skip_reason": "",
                    "ok": final_status == "OK",
                    "elapsed_ms": 120,
                    "policy": pol,
                    "result": {
                        "request_id": "req-1",
                        "phase": "SUCCEEDED" if final_status == "OK" else "FAILED",
                        "final": True,
                        "code": "OK" if final_status == "OK" else error_code,
                        "evidence": "gateway",
                        "data": {
                            "file_id": "f1",
                            "local_path": str(tmp_path / "f1.jpg") if final_status == "OK" else None,
                            "download_state": "DOWNLOADED" if final_status == "OK" else "FAILED",
                            "token": "should-be-stripped",
                            "download_url": "http://127.0.0.1:8088/dl/secret",
                            "base64": "AAAA",
                        },
                        "warnings": [],
                    },
                    "reasons": [],
                }
            ],
            "cleanup": [],
            "reconciliation": {
                "planned_steps": 1,
                "attempted_steps": 1,
                "succeeded_steps": 1 if final_status == "OK" else 0,
                "failed_steps": 0 if final_status == "OK" else 1,
                "skipped_steps": 0,
                "timeout_seen": False,
                "timeout_reconciled_count": 0,
                "post_timeout_ptz": None,
            },
            "warnings": [],
        }

    monkeypatch.setattr(pipeline_mod, "build_live_context", fake_build_ctx)
    monkeypatch.setattr(pipeline_mod, "run_plan", fake_run_plan)


def _load_trace(body: dict) -> dict:
    assert "layer_trace" not in body
    assert "evidence_bundle" not in body
    trace_file = Path(body["trace_file"])
    assert trace_file.is_absolute()
    assert trace_file.is_file()
    return json.loads(trace_file.read_text(encoding="utf-8"))


def test_three_clickable_modes_and_natural_chinese_adjust(tmp_path, monkeypatch):
    monkeypatch.setenv("SOTABAND_USER_HOME", str(tmp_path))
    _mock_live(monkeypatch, tmp_path, final_status="OK")
    tool = _load_tool()

    # 模式 1：原地复拍
    o1 = tool.execute(mode="recapture_here", modalities="可见光")
    assert o1["status"] == "success"
    assert "\n" not in o1["message"]
    assert "原地复拍" in o1["message"]

    # 模式 2：调整角度再拍（自然中文短语）
    o2 = tool.execute(mode="adjust_and_capture", adjust="往下小步拍可见光和红外")
    assert o2["status"] == "success"
    l1 = _load_trace(_parse_body(o2))["layer_trace"]["layers"]["layer_1_orchestrator"]
    assert l1["intent"] == "adjust_and_capture"
    assert l1["modalities"] == ["visible", "ir"]
    rel = l1["planned_steps"][0]["relative_adjust"]
    assert rel["step"] == "small"
    assert rel["delta_t"] == -10.0

    # 模式 2 变体：对角 + 变焦 + 大步
    o3 = tool.execute(mode="adjust_and_capture", adjust="向左仰拍拉近大步")
    assert o3["status"] == "success"
    rel3 = _load_trace(_parse_body(o3))["layer_trace"]["layers"]["layer_1_orchestrator"]["planned_steps"][0]["relative_adjust"]
    assert rel3["delta_p"] == -35.0
    assert rel3["delta_t"] == 35.0
    assert rel3["zoom_op"] == "in"
    assert rel3["step"] == "large"

    # 单独说“放大”不应误判成大步
    o_zoom = tool.execute(mode="adjust_and_capture", adjust="放大")
    assert o_zoom["status"] == "success"
    rel_z = _load_trace(_parse_body(o_zoom))["layer_trace"]["layers"]["layer_1_orchestrator"]["planned_steps"][0]["relative_adjust"]
    assert rel_z["zoom_op"] == "in"
    assert rel_z["step"] == "medium"

    # 模式 3：回中复拍
    o4 = tool.execute(mode="reset_and_capture")
    assert o4["status"] == "success"
    assert "回中复拍" in o4["message"]

    # 无法识别的调整短语给出友好提示
    bad = tool.execute(mode="adjust_and_capture", adjust="随便拍一下")
    assert bad["status"] == "failed"
    assert "没听出调整方向" in bad["message"]


@pytest.mark.parametrize(
    ("final_status", "error_code", "expected_outer", "expected_reason"),
    [
        ("OK", None, "success", None),
        ("FAILED", "NOT_ONLINE", "failed", "设备不在线或网关未连通"),
        ("DEGRADED", "MEDIA_FAILED", "failed", "照片下载失败"),
        ("INTERRUPTED", "LOCAL_PRIORITY", "failed", "人工已接管，自动让渡中止"),
    ],
)
def test_chat_message_single_line_and_clean_human_log(
    tmp_path, monkeypatch, final_status, error_code, expected_outer, expected_reason
):
    monkeypatch.setenv("SOTABAND_USER_HOME", str(tmp_path))
    _mock_live(
        monkeypatch,
        tmp_path,
        final_status=final_status,
        error_code=error_code,
        denied=(error_code == "NOT_ONLINE"),
    )

    tool = _load_tool()
    outer = tool.execute(mode="recapture_here", modalities="可见光")
    assert outer["status"] == expected_outer
    # 单行中文 message，前端卡片不会把换行压成一坨
    assert "\n" not in outer["message"]
    if expected_reason:
        assert expected_reason in outer["message"]

    body = _parse_body(outer)
    assert body["columns"] == ["阶段", "状态", "详情"]
    assert len(body["rows"]) == 6
    assert "当前 （" not in body["rows"][1][2]
    if error_code == "NOT_ONLINE":
        assert body["rows"][2][1] == "拦截"
        assert "设备能力快照读取失败" in body["rows"][2][2]
    else:
        assert "风险 R1" in body["rows"][2][2]
    assert "(120ms)" in body["rows"][3][2]
    if final_status == "OK":
        assert outer["output_format"] == "image"
        assert body["image_path"] == str((tmp_path / "f1.jpg").resolve())
        assert Path(body["image_path"]).is_absolute()
    else:
        assert outer["output_format"] == "table"
        assert "image_path" not in body

    trace_doc = _load_trace(body)
    assert isinstance(body["log_lines"], list) and body["log_lines"]
    joined_log_lines = "\n".join(body["log_lines"])
    assert "[1/6 意图解析]" in joined_log_lines
    assert "[结果汇总]" in joined_log_lines
    assert set(body["layers"].keys()) == {
        "layer_1_orchestrator",
        "layer_2_action_adapter",
        "layer_3_policy_safety",
        "layer_4_tool_adapter",
        "layer_5_state_machine",
        "layer_6_evidence_bundle",
    }
    assert "message" in body["layers"]["layer_4_tool_adapter"]["steps"][0]
    assert "gateway_url" in body["layers"]["layer_4_tool_adapter"]
    assert isinstance(body["layers"]["layer_6_evidence_bundle"]["files"], list)

    log_text = Path(body["log_file"]).read_text(encoding="utf-8")
    assert "====================================================================" in log_text
    assert "复拍任务开始" in log_text
    assert "[1/6 意图解析]" in log_text
    assert "[3/6 安全检查]" in log_text
    assert "[4/6 设备执行]" in log_text
    assert "[结果汇总]" in log_text
    # 日志中不应再出现 Python 原始 dict 噪声或凭据泄漏
    assert "{'name':" not in log_text
    for secret in ("should-be-stripped", "download_url", "AAAA"):
        assert secret not in log_text
        assert secret not in joined_log_lines
        assert secret not in json.dumps(body, ensure_ascii=False)
        assert secret not in json.dumps(trace_doc, ensure_ascii=False)
    if expected_reason:
        assert expected_reason in log_text
        assert expected_reason in joined_log_lines


def test_ptz_probe_error_reports_real_root_cause(tmp_path, monkeypatch):
    from resources.tools._robot import local_http as local_http_mod

    monkeypatch.setenv("SOTABAND_USER_HOME", str(tmp_path))

    class _FakeStore:
        db_path = str(tmp_path / "data" / "robot" / "adapter.db")

    def _run_with_gw(gw_obj):
        monkeypatch.setattr(
            pipeline_mod,
            "build_live_context",
            lambda **kwargs: {
                "gw": gw_obj,
                "store": _FakeStore(),
                "caps": None,
                "mission_id": "M-ERR-01",
                "alert_id": "a-err",
                "out_dir": str(tmp_path / "data" / "robot" / "evidence"),
                "warnings": [],
            },
        )
        tool = _load_tool()
        return tool.execute(mode="adjust_and_capture", adjust="往右大步")

    # 1. 端口不可达 -> NOT_ONLINE, retryable=True, 报具体地址而不是“未能读取当前云台角度”
    class _UnreachableGw:
        base_url = "http://127.0.0.1:8088"

        def status(self):
            raise local_http_mod.GatewayError("GET /api/status 请求失败：ConnectionError")

    o1 = _run_with_gw(_UnreachableGw())
    assert o1["status"] == "failed"
    assert o1["output_format"] == "table"
    assert "无法连接网关 http://127.0.0.1:8088" in o1["message"]
    assert "未能读取当前云台角度" not in o1["message"]
    b1 = _parse_body(o1)
    assert b1["error_code"] == "NOT_ONLINE"
    assert b1["retryable"] is True
    assert "无法连接网关 http://127.0.0.1:8088" in (b1["error_detail"] or "")
    assert b1["gateway_url"] == "http://127.0.0.1:8088"
    assert b1["layers"]["layer_4_tool_adapter"]["gateway_url"] == "http://127.0.0.1:8088"
    assert any("无法连接网关 http://127.0.0.1:8088" in line for line in b1["log_lines"])
    assert _load_trace(b1)["evidence_bundle"]["error_code"] == "NOT_ONLINE"
    log1 = Path(b1["log_file"]).read_text(encoding="utf-8")
    assert "网关  : http://127.0.0.1:8088" in log1
    assert "无法连接网关 http://127.0.0.1:8088" in log1
    assert log1.count("无法连接网关 http://127.0.0.1:8088") == 1

    # 2. 令牌错误 (401) -> PRECONDITION_FAILED, retryable=False, 报鉴权失败
    class _AuthFailGw:
        base_url = "http://127.0.0.1:8099"

        def status(self):
            raise local_http_mod.GatewayError("HTTP 401", status_code=401)

    o2 = _run_with_gw(_AuthFailGw())
    assert o2["status"] == "failed"
    assert "网关鉴权失败（HTTP 401" in o2["message"]
    assert "未能读取当前云台角度" not in o2["message"]
    b2 = _parse_body(o2)
    assert b2["error_code"] == "PRECONDITION_FAILED"
    assert b2["retryable"] is False
    assert "HTTP 401" in (b2["error_detail"] or "")
    assert any("HTTP 401" in line for line in b2["log_lines"])
    assert _load_trace(b2)["evidence_bundle"]["error_code"] == "PRECONDITION_FAILED"

    # 3. 网关连通但机器狗离线 -> NOT_ONLINE, retryable=True, 报机器狗不在线
    class _OfflineRobotGw:
        base_url = "http://127.0.0.1:8099"

        def status(self):
            return {"robot_online": False}

    o3 = _run_with_gw(_OfflineRobotGw())
    assert o3["status"] == "failed"
    assert "机器狗当前不在线" in o3["message"]
    assert "未能读取当前云台角度" not in o3["message"]
    b3 = _parse_body(o3)
    assert b3["error_code"] == "NOT_ONLINE"
    assert b3["retryable"] is True
    assert "机器狗当前不在线" in (b3["error_detail"] or "")
    assert any("机器狗当前不在线" in line for line in b3["log_lines"])
    assert _load_trace(b3)["evidence_bundle"]["error_code"] == "NOT_ONLINE"


def test_accepts_full_03_json_via_intent_or_adjust(tmp_path, monkeypatch):
    monkeypatch.setenv("SOTABAND_USER_HOME", str(tmp_path))
    _mock_live(monkeypatch, tmp_path, final_status="OK")
    tool = _load_tool()

    req = {
        "alert_id": "alert-json-01",
        "actions": [{"seq": 1, "action": "photo_capture", "params": {"camera_channel": 1}}],
    }
    out = tool.execute(intent=json.dumps(req))
    assert out["status"] == "success"
    assert _load_trace(_parse_body(out))["layer_trace"]["layers"]["layer_1_orchestrator"]["input_mode"] == "actions"


def test_image_path_is_absolute_and_registers_file_id(tmp_path, monkeypatch):
    from core import user_files, user_paths

    monkeypatch.setenv("SOTABAND_USER_HOME", str(tmp_path))
    monkeypatch.setattr(user_files, "user_home", lambda: tmp_path)
    monkeypatch.setattr(user_paths, "platform_db", lambda uid=None: tmp_path / "platform.db")
    conns: dict = {}
    monkeypatch.setattr(user_files._pool, "_conns", conns)
    img_path = tmp_path / "f1.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0test-jpeg")

    _mock_live(monkeypatch, tmp_path, final_status="OK")
    try:
        tool = _load_tool()
        out = tool.execute(mode="recapture_here", modalities="可见光")
        assert out["status"] == "success"
        assert out["output_format"] == "image"
        body = _parse_body(out)
        assert Path(body["image_path"]).is_absolute()
        recs = user_files.register_result_paths(body, kind="tool")
        assert recs
        assert body.get("image_path_id", "").startswith("f_")
        assert body.get("imageId") == body["image_path_id"]
    finally:
        for conn in conns.values():
            conn.close()


def test_three_mode_registry_and_spec_consistency():
    def_text = DEF_MD.read_text(encoding="utf-8")
    spec_text = SPEC_MD.read_text(encoding="utf-8")
    assert def_text == spec_text

    items = json.loads(REGISTRY.read_text(encoding="utf-8"))
    entry = next(t for t in items if t["id"] == TOOL_ID)
    assert entry["name"] == "机器狗云台复拍"
    assert "04" not in entry["name"] and "03" not in entry["name"]
    assert [m["id"] for m in entry["modes"]] == [
        "recapture_here",
        "adjust_and_capture",
        "reset_and_capture",
    ]
    adjust_meta = next(
        p for p in entry["param_meta"]
        if p.get("mode") == "adjust_and_capture" and p["name"] == "adjust"
    )
    assert adjust_meta["required"] is True
    pm_names = {x["name"] for x in entry["param_meta"]}
    md_names = set(re.findall(r"^\|\s*`?([a-zA-Z_][a-zA-Z0-9_]*)`?\s*\|", def_text, flags=re.M))
    assert not (pm_names - md_names)

    from core.resource.builder.tool_builder import ToolCodeBuilder

    builder = ToolCodeBuilder()
    assert asyncio.run(builder.validate_spec({"raw_md": def_text})) is True
    assert [m["id"] for m in builder.parse_modes(def_text)] == [
        "recapture_here",
        "adjust_and_capture",
        "reset_and_capture",
    ]
    parsed_inputs = {
        (p["mode"], p["name"], bool(p["required"]))
        for p in builder._parse_spec_inputs(def_text)
    }
    expected_inputs = {
        (p["mode"], p["name"], bool(p["required"]))
        for p in entry["param_meta"]
    }
    assert parsed_inputs == expected_inputs


def test_parse_adjust_text_comma_separated_ir_and_word_boundary():
    tool = _load_tool()
    params, mods, err = tool._parse_adjust_text("right / large / visible,ir")
    assert err is None
    assert params == {"pan": "right", "step": "large"}
    assert mods == ["visible", "ir"]

    params2, mods2, err2 = tool._parse_adjust_text("first right")
    assert err2 is None
    assert params2 == {"pan": "right"}
    assert mods2 is None


def test_fail_returns_text_output_contract():
    tool = _load_tool()
    out = tool.execute(unknown_param="x")
    assert out["status"] == "failed"
    assert out["output_format"] == "text"
    assert "unknown_param" in out["data"]["text"]
