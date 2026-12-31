"""04 新证据包组装器（纯组装、零网络、零编造）。

把 `ExecutionPlan` 与 `run_outcome` 组装成 03 可直接消费的标准证据包，
严格区分物理实测来源与 03 透传关联信息，不写入令牌/下载票据/图片 Base64。
"""
from __future__ import annotations

import os
from typing import Any

_EVIDENCE_RANK = {
    "gateway": 1,
    "sdk": 2,
    "server": 3,
    "telemetry": 4,
}
_FORBIDDEN_RESULT_KEYS = frozenset({"token", "download_url", "url", "base64"})


def _safe_file_size(local_path: str | None, data: dict) -> int | None:
    size = data.get("size_bytes", data.get("size"))
    if isinstance(size, int) and not isinstance(size, bool):
        return size
    if isinstance(local_path, str) and local_path:
        try:
            return os.path.getsize(local_path)
        except OSError:
            return None
    return None


def _pick_evidence_level(records: list[dict]) -> str | None:
    best: str | None = None
    best_rank = 0
    for rec in records:
        res = rec.get("result")
        if not rec.get("ok") or not isinstance(res, dict):
            continue
        ev = res.get("evidence")
        rank = _EVIDENCE_RANK.get(ev, 0) if isinstance(ev, str) else 0
        if rank > best_rank:
            best_rank = rank
            best = ev
    return best


_MAX_SANITIZE_DEPTH = 6


def _sanitize_data(obj: Any, depth: int = 0) -> Any:
    if depth >= _MAX_SANITIZE_DEPTH:
        return obj
    if isinstance(obj, dict):
        return {
            k: _sanitize_data(v, depth + 1)
            for k, v in obj.items()
            if k not in _FORBIDDEN_RESULT_KEYS
            and not (isinstance(k, str) and k.startswith("_"))
        }
    if isinstance(obj, list):
        return [_sanitize_data(item, depth + 1) for item in obj]
    return obj


def _build_files(records: list[dict]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("action") != "photo_capture" or not rec.get("attempted"):
            continue
        res = rec.get("result")
        if not isinstance(res, dict):
            continue
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        file_id = data.get("file_id")
        dl_state = data.get("download_state")
        if not file_id and not dl_state:
            continue
        exif = data.get("exif") if isinstance(data.get("exif"), dict) else {}
        frame_ts = exif.get("ts") if isinstance(exif.get("ts"), int) else res.get("observed_at")
        local_path = data.get("local_path")
        files.append({
            "file_id": file_id,
            "file_name": data.get("file_name"),
            "media_type": rec.get("media_type"),
            "local_path": local_path,
            "sha256": data.get("sha256"),
            "size_bytes": _safe_file_size(local_path, data),
            "download_state": dl_state,
            "upload_state": data.get("upload_state"),
            "ptz": data.get("ptz"),
            "pose": data.get("pose"),
            "pose_source": data.get("pose_source"),
            "frame_ts": frame_ts,
            "quality": data.get("quality") or res.get("quality"),
            "synthetic": bool(data.get("synthetic")),
        })
    return files


def _pick_primary_file(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not files:
        return None
    for item in files:
        if item.get("media_type") == "visible" and item.get("download_state") == "DOWNLOADED":
            return item
    for item in files:
        if item.get("download_state") == "DOWNLOADED":
            return item
    return files[0]


def assemble_evidence(plan: dict, run_outcome: dict) -> dict[str, Any]:
    """把计划与执行结果汇总成 03 可直接消费的标准新证据包。"""
    records = list(run_outcome.get("steps") or [])
    request_ids: list[str] = []
    tool_results: list[dict[str, Any]] = []
    thermal: dict[str, Any] | None = None
    last_ptz_reported: dict | None = None

    for rec in records:
        res = rec.get("result")
        if not isinstance(res, dict):
            tool_results.append({
                "seq": rec.get("seq"),
                "action": rec.get("action"),
                "tool_name": rec.get("tool_name"),
                "skipped": bool(rec.get("skipped")),
                "skip_reason": rec.get("skip_reason") or "",
                "ok": False,
            })
            continue
        rid = res.get("request_id")
        if isinstance(rid, str) and rid and rid not in request_ids:
            request_ids.append(rid)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        if rec.get("action") in ("ptz_position_set", "ptz_center") and isinstance(
                data.get("reported"), dict):
            last_ptz_reported = data["reported"]
        if rec.get("action") == "thermal_measure_once":
            thermal = {
                "request_id": rid,
                "phase": res.get("phase"),
                "code": res.get("code"),
                "min": data.get("min"),
                "max": data.get("max"),
                "average": data.get("average"),
                "sample_count": data.get("sample_count"),
                "evidence_source": data.get("evidence_source"),
            }
        tool_results.append({
            "seq": rec.get("seq"),
            "action": rec.get("action"),
            "tool_name": rec.get("tool_name"),
            "request_id": rid,
            "phase": res.get("phase"),
            "final": res.get("final"),
            "code": res.get("code"),
            "evidence": res.get("evidence"),
            "ok": bool(rec.get("ok")),
            "elapsed_ms": rec.get("elapsed_ms"),
            "warnings": list(res.get("warnings") or []),
            "data": _sanitize_data(data),
        })

    files = _build_files(records)
    primary = _pick_primary_file(files)
    reconciliation = dict(run_outcome.get("reconciliation") or {})

    if primary is not None:
        top_pose = primary.get("pose")
        top_pose_source = primary.get("pose_source")
        top_ptz = primary.get("ptz") or reconciliation.get("post_timeout_ptz") or last_ptz_reported
        top_frame_ts = primary.get("frame_ts")
    else:
        top_pose = None
        top_pose_source = None
        top_ptz = reconciliation.get("post_timeout_ptz") or last_ptz_reported
        top_frame_ts = None

    return {
        "alert_id": plan.get("alert_id"),
        "observation_id": plan.get("observation_id"),
        "step_id": plan.get("step_id"),
        "mission_id": run_outcome.get("mission_id") or "",
        "intent": plan.get("intent"),
        "request_ids": request_ids,
        "status": run_outcome.get("status", "FAILED"),
        "error_code": run_outcome.get("error_code"),
        "retryable": bool(run_outcome.get("retryable", False)),
        "evidence": _pick_evidence_level(records),
        "files": files,
        "pose": top_pose,
        "pose_source": top_pose_source,
        "ptz_before": run_outcome.get("ptz_before"),
        "ptz": top_ptz,
        "frame_ts": top_frame_ts,
        "thermal": thermal,
        "passthrough": dict(plan.get("passthrough") or {}),
        "reconciliation": reconciliation,
        "cleanup": list(run_outcome.get("cleanup") or []),
        "tool_results": tool_results,
        "warnings": list(run_outcome.get("warnings") or []),
        "abort_reason": run_outcome.get("abort_reason"),
    }
