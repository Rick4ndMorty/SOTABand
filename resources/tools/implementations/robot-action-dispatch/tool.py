# === SOTABand 工具标准模板 ===
import os, sys, json, time
from pathlib import Path
from typing import Any
import requests

# ── 运行目录（由平台注入，禁止写死绝对路径或按 __file__ 层级反推）──
# SOTABAND_ROOT      系统根：代码 + 内置资源，视为只读
# SOTABAND_USER_HOME 当前用户目录：本工具的一切产物写这里
# TOOL_DIR           本工具实现目录
def _env_path(name):
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None

def _find_up(path, marker):
    """兜底：向上找 marker 所在目录。只按特征文件定位，不假定固定层级。"""
    p = path
    for _ in range(12):
        if (p / marker).exists():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None

_tool_dir = _env_path("TOOL_DIR") or (Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd())
_PROJECT_ROOT = _env_path("SOTABAND_ROOT") or _find_up(_tool_dir, "core") or Path.cwd()
# 用户目录：env 缺失时按「SOTABAND_HOME 根 + uid」还原，绝不退回系统根
_USER_HOME = _env_path("SOTABAND_USER_HOME") or (
    (_env_path("SOTABAND_HOME") or _PROJECT_ROOT.parent / "SB-USER")
    / (os.environ.get("SOTABAND_USER_ID", "").strip() or "0")
)
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

def _user_home():
    """当前执行用户目录：平台实现优先（实时身份），env 兜底。

    常驻 Worker 复用同一进程服务多个调用方时，模块级 ``_USER_HOME`` 只是
    进程归属（服务所有者）；需要「每次调用现算」的场景用本函数。
    """
    try:
        from core.user_paths import user_home as _platform_user_home
        return _platform_user_home()
    except Exception:
        return _USER_HOME

# ── 数据目录（产物一律落用户目录，系统根随 git 分发不可写脏）──
# _DATA_DIR 是进程级快照（一次性子进程里等于当前用户；常驻 Worker 里等于
# 服务所有者）。需要跟随当轮身份的代码请走 _out_dir() / _user_home()。
_DATA_DIR = _USER_HOME / "data"
_DOWNLOADS_DIR = _DATA_DIR / "downloads"

def _out_dir(*parts) -> Path:
    """本工具产物目录：user_home()/data/<工具或子目录>/<...>，自动创建。"""
    base = _user_home() / "data"
    d = base.joinpath(*parts) if parts else base
    d.mkdir(parents=True, exist_ok=True)
    return d

# ── API 调用辅助 ──
def _call_api(api_name: str, **params) -> dict:
    """调用系统 API"""
    from core.api import get_api
    api = get_api(api_name)
    return api.call(**params)

# ── LLM 调用辅助（统一走系统配置的 LLM_PROVIDER / LLM_API_KEY / LLM_MODEL） ──
def _llm_chat(messages: list, **kwargs) -> str:
    """同步调用系统统一大模型客户端，返回完整文本。

    跟随全局配置（config/settings.py 的 PROVIDER_PRESETS）自动选择服务商：
    DeepSeek / OpenAI / Kimi / 智谱 / 通义 / 硅基流动 / MiniMax / MiMo / 豆包 等。
    禁止在本工具内直连任何具体服务商端点或硬编码模型名。
    """
    import asyncio
    from core.llm.client import create_llm_client
    client = create_llm_client()
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(client.chat(messages, **kwargs))
        loop.run_until_complete(client.aclose())
        return result
    finally:
        loop.close()

# ── 资源根（私有 + 系统公共层，私有优先）──
def _resource_roots():
    """当前用户私有根 + 系统公共层根，私有在前（覆盖层语义：用户副本覆盖公共版本）。

    优先向 core.resource.paths 询问（平台权威实现）；不可用时按 env 还原。
    """
    try:
        from core.resource import paths as _p
        return list(_p.resource_roots())
    except Exception:
        _sb = _env_path("SOTABAND_HOME") or (_PROJECT_ROOT.parent / "SB-USER")
        return [_USER_HOME,
                _sb / (os.environ.get("SOTABAND_SYSTEM_UID", "100").strip() or "100")]

# ── 工具调用辅助 ──
def _call_tool(tool_name: str, **params) -> dict:
    """调用已注册的工具（通过 registry.json 查找工具 ID 对应的实现目录）"""
    from core.user_paths import is_onboard_mode
    if is_onboard_mode():
        return {"status":"failed","code":"POLICY_FORBIDDEN","message":"请由 Agent 经 ToolGateway 调用"}
    import subprocess as _sp
    roots = list(_resource_roots())  # 私有根在前，优先级更高
    # 从「私有 + 内置」资源根的 registry.json 中查找工具 ID（目录名）
    tool_id = tool_name  # 默认用名称作为 ID
    for _root in roots:
        reg_path = _root / "tools" / "registry.json"
        if not reg_path.exists():
            continue
        try:
            tools = json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        # 先精确匹配 id，再匹配 name
        for t in tools:
            if t.get("id") == tool_name or t.get("name") == tool_name:
                tool_id = t["id"]
        if tool_id != tool_name:
            break
    # 在「私有 + 内置」资源根中定位工具实现
    tool_dir = None
    for _root in roots:
        _cand = _root / "tools" / "implementations" / tool_id
        if (_cand / "tool.py").exists():
            tool_dir = _cand
            break
    if tool_dir is None:
        return {"status": "failed", "message": f"Tool '{tool_name}' (id={tool_id}) not found"}
    tool_file = tool_dir / "tool.py"
    py_exe = sys.executable
    for _rel in (("bin", "python"), ("Scripts", "python.exe")):
        _cand = tool_dir.joinpath(".venv", *_rel)
        if _cand.exists():
            py_exe = str(_cand)
            break
    script = f"import json, sys; sys.path.insert(0, {str(_PROJECT_ROOT)!r}); exec(open({str(tool_file)!r}, encoding='utf-8').read()); print(json.dumps(execute(**{params!r}), default=str, ensure_ascii=False))"
    # encoding/errors 必须显式：工具输出是含中文的 UTF-8 JSON，
    # Windows 下 text=True 默认按 GBK 解码会直接 UnicodeDecodeError
    proc = _sp.run([py_exe, "-c", script], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=30)
    try:
        return json.loads(proc.stdout.strip())
    except:
        return {"status": "failed", "message": proc.stderr[:500]}

# ── 资源空间访问辅助（模型空间 / 数据空间） ──
def _run_async(coro):
    """在同步上下文中执行异步注册中心调用。

    execute() 是同步函数（不能 async/await），而 ModelRegistry / DataRegistry /
    ToolRegistry 的 get / register / list_all 都是 async 方法。直接调用只会拿到
    coroutine 对象，运行时报 'coroutine' object has no attribute 'get'。
    所有注册中心调用必须经过本函数。
    """
    import asyncio, threading
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box = {}
    def _worker():
        try:
            box["value"] = asyncio.run(coro)
        except Exception as exc:
            box["error"] = exc
    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")

def _model_entry(model_id: str) -> dict:
    """从模型空间读取模型登记项（同步封装，永不返回 coroutine）。"""
    from core.resource.registry.model_registry import ModelRegistry
    return _run_async(ModelRegistry().get(model_id)) or {}

def _model_data(model_id: str) -> dict:
    """读取模型空间中的模型产物内容（model.json 的 dict）。

    model_path 是相对「模型资源根」的路径（形如 models/<id>/model.json），
    必须按资源根解析；按项目根解析会命中项目根下残留的同名文件，出现读旧模型的问题。
    """
    entry = _model_entry(model_id)
    rel = (entry or {}).get("model_path") or f"models/{model_id}/model.json"
    candidates = []
    p = Path(rel)
    if p.is_absolute():
        candidates.append(p)
    else:
        roots = []
        try:
            from core.resource import paths as _paths
            roots = list(_paths.resource_roots())
        except Exception:
            roots = []
        # resource_roots() 已私有在前（新建模型只写私有根）
        candidates.extend(Path(str(r)) / "models" / rel for r in roots)
    candidates.append(Path(_resolve_path(f"models/{model_id}/model.json")))
    for cand in candidates:
        for c in (cand, cand / "model.json"):
            try:
                if c.is_file():
                    with open(c, "r", encoding="utf-8") as f:
                        return json.load(f)
            except Exception:
                continue
    return {}

def _dataset_dir(dataset_id: str) -> str:
    """从数据空间取数据集的本地目录（同步封装，永不返回 coroutine）。"""
    from core.resource.registry.data_registry import DataRegistry
    entry = _run_async(DataRegistry().get(dataset_id)) or {}
    return entry.get("data_path", "") or ""

def _dataset_file(dataset_id: str, name: str = "", ext: str = "") -> str:
    """从数据空间取数据集里的**一个具体文件**的绝对路径（找不到返回 ""）。

    name 给定时先按文件名匹配（不区分大小写，可省略扩展名）；否则/找不到时
    按 ext（如 "csv"）取目录下第一个该类型文件；都未指定则取目录下第一个文件。
    数据集目录里有多少文件、叫什么名字是运行期事实，不能在代码里假设。
    """
    import os as _os
    d = _dataset_dir(dataset_id)
    if not d or not _os.path.isdir(d):
        return ""
    files = sorted(
        _os.path.join(d, f) for f in _os.listdir(d)
        if _os.path.isfile(_os.path.join(d, f))
    )
    if ext:
        files = [f for f in files if f.lower().endswith("." + ext.lower().lstrip("."))]
    if name:
        want = _os.path.basename(name).lower()
        want_noext = _os.path.splitext(want)[0]
        for f in files:
            base = _os.path.basename(f).lower()
            if base == want:
                return f
        for f in files:
            base = _os.path.basename(f).lower()
            if _os.path.splitext(base)[0] == want_noext:
                return f
        return ""
    return files[0] if files else ""

# ── 文件路径辅助 ──
def _resolve_path(path: str) -> str:
    """将相对/绝对路径转为绝对路径（基于 _PROJECT_ROOT）。

    跨平台边界统一在此处理：展开 ~ 用户目录、Windows 反斜杠分隔符
    一律归一为 /（posix 与 nt 的 pathlib 均可解析）、消除 . 与 .. 跳转、
    剥离首尾空白与包裹引号。相对路径一律相对 _PROJECT_ROOT 解析。
    """
    s = str(path).strip().strip('"').strip("'").replace("\\", "/")
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    return str(Path(os.path.normpath(str(p))))

# === 头部结束，以下由 LLM 生成 ===

import re

from resources.workflows.robot_action import run_live_action_with_trace

_FLAT_OPTIONAL_FIELDS = (
    "pan", "tilt", "zoom", "step",
    "delta_pan_deg", "delta_tilt_deg", "zoom_factor",
    "modalities", "alert_id", "observation_id", "step_id", "passthrough_json",
)
_ALLOWED_KEYS = {"mode", "intent", "adjust"} | set(_FLAT_OPTIONAL_FIELDS)

_INTENT_CN = {
    "原地复拍": "recapture_here",
    "原地拍": "recapture_here",
    "复拍": "recapture_here",
    "调整角度再拍": "adjust_and_capture",
    "调整复拍": "adjust_and_capture",
    "相对调整": "adjust_and_capture",
    "转云台拍照": "adjust_and_capture",
    "回中复拍": "reset_and_capture",
    "回正复拍": "reset_and_capture",
    "回中": "reset_and_capture",
}
_MODE_VALUES = frozenset({"recapture_here", "adjust_and_capture", "reset_and_capture"})
_PAN_CN = {"左": "left", "向左": "left", "往左": "left", "右": "right", "向右": "right", "往右": "right"}
_TILT_CN = {
    "上": "up", "向上": "up", "往上": "up", "仰拍": "up",
    "下": "down", "向下": "down", "往下": "down", "俯拍": "down",
}
_ZOOM_CN = {"拉近": "in", "放大": "in", "变焦放大": "in", "拉远": "out", "缩小": "out", "变焦缩小": "out"}
_STEP_CN = {"小": "small", "小步": "small", "微调": "small", "中": "medium", "中步": "medium", "适中": "medium", "大": "large", "大步": "large"}
_MODALITY_CN = {"可见光": "visible", "红外": "ir", "热成像": "ir"}


def _map_alias(val: Any, table: dict[str, str]) -> Any:
    if not isinstance(val, str):
        return val
    t = val.strip()
    return table.get(t, t)


def _robot_data_dir() -> Path:
    explicit = _env_path("SOTABAND_USER_HOME")
    if explicit is not None:
        return (explicit / "data" / "robot").resolve()
    return (_user_home() / "data" / "robot").resolve()


def _structured(status: str, message: str, payload: dict, *,
                output_format: str = "table") -> dict:
    return {
        "status": status,
        "output_format": output_format,
        "message": message,
        "data": payload,
    }


def _fail(message: str, payload: dict | None = None) -> dict:
    data = dict(payload or {})
    data.setdefault("text", message)
    return _structured("failed", message, data, output_format="text")


def _parse_json_value(raw: Any, field: str, expected_type: type) -> tuple[Any, str | None]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None
    if isinstance(raw, expected_type):
        return raw, None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None, f"{field} 不是合法 JSON"
        if not isinstance(parsed, expected_type):
            return None, f"{field} 必须是 JSON {expected_type.__name__}"
        return parsed, None
    return None, f"{field} 类型非法"


def _parse_modalities(raw: Any) -> tuple[list[str] | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, (list, tuple)):
        return [str(_map_alias(str(x).strip(), _MODALITY_CN)) for x in raw], None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, None
        if text.startswith("["):
            parsed, err = _parse_json_value(text, "modalities", list)
            if err:
                return None, err
            return [str(_map_alias(str(x).strip(), _MODALITY_CN)) for x in parsed], None
        parts = [str(_map_alias(p.strip(), _MODALITY_CN)) for p in text.replace("，", ",").split(",") if p.strip()]
        return parts or None, None
    return None, "modalities 请填可见光 / 红外（如：可见光,红外）"


def _parse_adjust_text(text: str) -> tuple[dict[str, Any] | None, list[str] | None, str | None]:
    t = text.strip()
    tl = t.lower()
    params: dict[str, Any] = {}
    if "左" in t or "left" in tl:
        params["pan"] = "left"
    elif "右" in t or "right" in tl:
        params["pan"] = "right"

    # 先剥离“一下/拍下/调下”等口语虚词，避免把“随便拍一下”误判成向下俯拍
    tilt_probe = t
    for filler in ("一下子", "一下", "拍下", "调下", "转下", "看下"):
        tilt_probe = tilt_probe.replace(filler, "")
    tilt_l = tilt_probe.lower()
    if any(w in tilt_probe for w in ("上", "仰", "抬")) or "up" in tilt_l:
        params["tilt"] = "up"
    elif any(w in tilt_probe for w in ("下", "俯", "低")) or "down" in tilt_l:
        params["tilt"] = "down"

    if any(w in t for w in ("拉近", "放大", "变大")) or "zoom in" in tl or tl == "in":
        params["zoom"] = "in"
    elif any(w in t for w in ("拉远", "缩小", "变小")) or "zoom out" in tl or tl == "out":
        params["zoom"] = "out"

    step_probe = tl
    for zw in ("放大", "变大", "缩小", "变小"):
        step_probe = step_probe.replace(zw, "")
    if any(w in step_probe for w in ("小步", "小幅", "微调", "一点", "小")) or "small" in step_probe:
        params["step"] = "small"
    elif any(w in step_probe for w in ("大步", "大幅", "大")) or "large" in step_probe:
        params["step"] = "large"
    elif any(w in step_probe for w in ("中步", "适中", "中")) or "medium" in step_probe:
        params["step"] = "medium"

    has_vis = ("可见光" in t) or ("visible" in tl)
    has_ir = ("红外" in t) or ("热成像" in t) or bool(re.search(r"\bir\b", tl))
    mods: list[str] | None = None
    if has_vis and has_ir:
        mods = ["visible", "ir"]
    elif has_ir:
        mods = ["ir"]
    elif has_vis:
        mods = ["visible"]

    if not any(k in params for k in ("pan", "tilt", "zoom")):
        return None, None, "没听出调整方向，请包含方向或变焦词，例如：往下小步、向左俯拍、拉近放大"
    return params, mods, None


def _build_request(kwargs: dict) -> tuple[dict | None, str | None]:
    raw_mode = kwargs.get("mode")
    mode = str(_map_alias(str(raw_mode), _INTENT_CN)).strip() if raw_mode is not None and str(raw_mode).strip() else ""
    raw_intent = kwargs.get("intent")
    intent_text = raw_intent.strip() if isinstance(raw_intent, str) else ""
    raw_adjust = kwargs.get("adjust")
    adjust_text = raw_adjust.strip() if isinstance(raw_adjust, str) else ""

    if intent_text.startswith("{"):
        has_flat = any(
            kwargs.get(k) is not None and (not isinstance(kwargs.get(k), str) or kwargs.get(k).strip() != "")
            for k in _FLAT_OPTIONAL_FIELDS
        )
        if has_flat or adjust_text:
            return None, "传入完整 JSON 对象时，请勿同时传其他方向或步幅参数"
        return _parse_json_value(intent_text, "intent", dict)

    if adjust_text.startswith("{"):
        return _parse_json_value(adjust_text, "adjust", dict)

    if mode:
        if mode not in _MODE_VALUES:
            return None, f"不支持的操作模式：{raw_mode}"
        resolved_intent = mode
    elif intent_text:
        resolved_intent = str(_map_alias(intent_text, _INTENT_CN))
    else:
        return None, "请先选择复拍方式：原地复拍 / 调整角度再拍 / 回中复拍"

    req: dict[str, Any] = {"intent": resolved_intent}
    for key in ("alert_id", "observation_id", "step_id"):
        val = kwargs.get(key)
        if val is not None and str(val).strip():
            req[key] = str(val).strip()

    pt, err = _parse_json_value(kwargs.get("passthrough_json"), "passthrough_json", dict)
    if err:
        return None, err
    if pt is not None:
        req["passthrough"] = pt

    modalities, err = _parse_modalities(kwargs.get("modalities"))
    if err:
        return None, err

    alias_maps = {
        "pan": _PAN_CN,
        "tilt": _TILT_CN,
        "zoom": _ZOOM_CN,
        "step": _STEP_CN,
    }
    params: dict[str, Any] = {}
    for key in ("pan", "tilt", "zoom", "step", "delta_pan_deg", "delta_tilt_deg", "zoom_factor"):
        val = kwargs.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if key in alias_maps:
            val = _map_alias(val, alias_maps[key])
        params[key] = val

    if adjust_text:
        adj_params, adj_mods, err = _parse_adjust_text(adjust_text)
        if err:
            return None, err
        for k, v in (adj_params or {}).items():
            params.setdefault(k, v)
        if modalities is None and adj_mods is not None:
            modalities = adj_mods

    if modalities is not None:
        req["modalities"] = modalities
    if params:
        req["params"] = params
    return req, None


def _execute_impl(kwargs: dict) -> dict:
    unknown = sorted(k for k in kwargs if k not in _ALLOWED_KEYS)
    if unknown:
        return _fail("未知参数：" + ", ".join(unknown))

    req, err = _build_request(kwargs)
    if err:
        return _fail(err)

    res = run_live_action_with_trace(
        req,
        data_dir=_robot_data_dir(),
        dry_run=False,
    )
    bundle = res.get("evidence_bundle") if isinstance(res.get("evidence_bundle"), dict) else {}
    ok = bundle.get("status") == "OK"
    layers = (res.get("layer_trace") or {}).get("layers") or {}
    l5 = layers.get("layer_5_state_machine") or {}
    raw_files = list(bundle.get("files") or [])
    first_img = next(
        (
            str(Path(str(f["local_path"])).resolve())
            for f in raw_files
            if isinstance(f, dict)
            and f.get("download_state") == "DOWNLOADED"
            and f.get("local_path")
        ),
        None,
    )
    data: dict[str, Any] = {
        "columns": res.get("table_columns") or [],
        "rows": res.get("table_rows") or [],
        "status": bundle.get("status") or ("OK" if ok else "FAILED"),
        "error_code": bundle.get("error_code"),
        "error_detail": l5.get("error_detail"),
        "retryable": bool(bundle.get("retryable", False)),
        "gateway_url": res.get("gateway_url"),
        "log_lines": list(res.get("log_lines") or []),
        "layers": layers,
        "trace_id": res["trace_id"],
        "trace_file": str(Path(str(res["trace_file"])).resolve()) if res.get("trace_file") else None,
        "log_file": str(Path(str(res["log_file"])).resolve()) if res.get("log_file") else None,
    }
    output_format = "table"
    if first_img:
        output_format = "image"
        data["image_path"] = first_img
    return _structured(
        "success" if ok else "failed",
        res["chat_message"],
        data,
        output_format=output_format,
    )


def execute(**kwargs) -> dict:
    """顶层兜底：任何异常都返回 failed + message，不把 traceback 或凭据抛给平台。"""
    try:
        return _execute_impl(kwargs)
    except Exception as exc:
        return _fail("执行失败：" + type(exc).__name__, {"reason": type(exc).__name__})
