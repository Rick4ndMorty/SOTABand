---
id: robot-action-dispatch
name: 机器狗云台复拍
version: 0.3.0
type: function
language: python
status: active
created: 2026-12-30
updated: 2026-12-30
---

# 机器狗云台复拍

## 1. 功能概述

通过 3 种直观方式调用 04 规则式全链路控制机器狗云台复拍照片（零大模型编排）：

1. **原地复拍**（`recapture_here`）：不动云台，直接重新拍照。
2. **调整角度再拍**（`adjust_and_capture`）：先按方向、幅度或变焦调整云台，再重新拍照。
3. **回中复拍**（`reset_and_capture`）：云台回到初始位置并恢复 1.0x 变焦后再重新拍照。

## 2. 模式定义

### 模式 1：原地复拍（recapture_here）

不动云台，直接按指定画面模态重新拍照。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| modalities | string | 否 | visible | 拍摄画面：可见光（visible，默认）、红外（ir），或两者都要（visible,ir / 可见光,红外） |
| alert_id | string | 否 | - | 关联事件编号（alert_id，可选） |
| step_id | string | 否 | - | 本轮复拍编号（step_id，可选，与 alert_id 同填时 60 秒内防重复执行） |

#### 输出规范

返回结构见第 3 节「输出规范」：有已下载图片时返回 `output_format="image"`（含 `image_path`），无图时返回 `output_format="table"`，入口校验或异常失败时返回 `output_format="text"`（含 `data.text`）。

### 模式 2：调整角度再拍（adjust_and_capture）

先按自然语言或英文方向、步幅与变焦参数相对调整云台，确认到位后再拍照。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| adjust | string | 是 | - | 怎么调云台？中英文都支持，如：往下小步（down / small）、向左俯拍（left / down）、拉近放大（zoom in）、往右大步拍可见光和红外（right / large / visible,ir） |
| modalities | string | 否 | visible | 拍摄画面：可见光（visible，默认）、红外（ir），或两者都要（visible,ir / 可见光,红外） |
| alert_id | string | 否 | - | 关联事件编号（alert_id，可选） |
| step_id | string | 否 | - | 本轮复拍编号（step_id，可选，与 alert_id 同填时 60 秒内防重复执行） |

#### 输出规范

返回结构见第 3 节「输出规范」。

### 模式 3：回中复拍（reset_and_capture）

云台回到初始位置并恢复 1.0x 变焦后再重新拍照。

#### 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| modalities | string | 否 | visible | 拍摄画面：可见光（visible，默认）、红外（ir），或两者都要（visible,ir / 可见光,红外） |
| alert_id | string | 否 | - | 关联事件编号（alert_id，可选） |
| step_id | string | 否 | - | 本轮复拍编号（step_id，可选，与 alert_id 同填时 60 秒内防重复执行） |

#### 输出规范

返回结构见第 3 节「输出规范」。

## 3. 输出规范

- 统一外层返回：`{"status": "success" | "failed", "output_format": "image" | "table" | "text", "message": "...", "data": {...}}`。
- 有已下载照片时 `output_format="image"`，`data` 携带绝对路径 `image_path`（由平台自动登记文件凭证并渲染预览）；无照片时 `output_format="table"`，`data` 携带 6 行中文阶段表 `columns` / `rows`；入口参数校验或异常失败时 `output_format="text"`，`data` 携带 `text` 失败原因。
- 执行后 `data` 同时提供排障字段：`status`（`OK` / `DEGRADED` / `FAILED` / `INTERRUPTED`）、`error_code`、`error_detail`、`retryable`、`gateway_url`、`log_lines`（当次逐行日志）、`layers`（6 层明细）、`trace_id`、`trace_file`、`log_file`。

## 4. 依赖环境

- 第三方依赖（精确锁定于 `requirements.txt`）：`requests==2.34.2`、`websocket-client==1.9.2`。
- 本地网关配置：从项目根独立忽略文件 `.env.robot.local` 按需读取 `ROBOT_GATEWAY_URL` 与 `ROBOT_TOKEN`（不进入根 `.env` 或进程环境变量）。
- 仓库同版本依赖：业务实现复用 `resources/workflows/robot_action` 与 `resources/tools/_robot`，**不支持跨旧版本单独导入 `.sotatool.zip` 迁移包**。

## 5. 运行机制

1. 入口接收模式或自然语言参数（也兼容通过 `intent` / `adjust` 传入完整 03 请求 JSON），校验后组装请求体。
2. 调用 `resources.workflows.robot_action.run_live_action_with_trace()` 串联 6 层纯规则流水线：意图查表翻译 → 实时角度读取与相对角换算 → 安全门检查 → 网关执行与遥测到位确认 → 宏观状态机对账（前置拒绝/离线/限流不盲发补停）→ 标准新证据包组装。
3. 回中复拍模式显式在 `ptz_center` 后补发 `ptz_position_set(channel=2, z=1.0)`（2026-12-30 真机实测 `ptz_center` 不重置变焦倍率）。
4. 分段中文执行日志与完整 JSON 轨迹落盘到 `<SOTABAND_USER_HOME>/data/robot/robot_action.log`（超 1MB 自动滚动保留 `.1`）及 `<SOTABAND_USER_HOME>/data/robot/traces/`。

## 6. 版本历史

- `0.3.0`（2026-12-30）：按平台 `ToolCodeBuilder` 规范补齐六章节与多模式「输入规范」/「输出规范」；`reset_and_capture` 补显式 `z=1.0` 归倍；修复 `visible,ir` 逗号分隔解析与 `_fail()` 缺 `data.text` 契约问题。
