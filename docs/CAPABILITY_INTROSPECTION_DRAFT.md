# ADLiveLink 插件自描述能力发现与 RPC 契约草案（v0.1 Draft）

> **定位**：为每个接入 `ADLiveLink` 的插件/对端提供统一的“自检（`--help` / `sys.describe`）+ 最小 Request/Response”契约，同时解决两个问题：
> 1. AI 与开发者无需翻阅数万行源码即可精确获取插件当前生效的功能、节点/端口契约、参数列表与诊断入口。
> 2. 与 **MCP (`tools/list`, `resources/list`, `tools/call`)** 保持 1:1 结构同构，未来只需一个极薄的通用 `ADLiveLink-MCP Bridge` 即可零适配暴露所有插件能力。

---

## 1. 现状复用：基于现有 `app_bus.py` 最小增量演进

当前 `ADLiveLink/addon/ad_live_link/app_bus.py` 已经具备：
- `dispatch(channel, payload, client_id) -> (ok, error, result)`（原生支持返回可 JSON 序列化的 `result`）；
- 精确频道订阅 + 单层通配订阅（如 `adev.*`）；
- ≥ 256 KB 的大 JSON 自动走共享内存 Ring Buffer（`LARGE_APP_MESSAGE_THRESHOLD`）。

因此**不需要新建传输层**，只需在 `app_bus` 之上约定：
1. 统一的 **系统保留频道前缀**（如 `sys.*` 或 `<plugin_prefix>.*`）。
2. 统一的 **能力清单 JSON Schema**（静态契约 + 动态资源分离）。
3. 统一的 **在线自描述契约**（聚焦纯在线 `app_bus` 实时交互，暂不考虑离线导出适配）。

---

## 2. 必选最小接口（Mandatory Contract）

每个接入 `ADLiveLink` 的插件（如 `adev.blender_addon`、`adev.renderer` 等）**至少**实现以下 1 个在线频道（等价于“插件版 `--help`”）：

### 2.1 在线查询：`sys.describe`（或按插件命名 `<prefix>.help`）
- **Request**（经 `APP_MESSAGE` 发送）：
  ```json
  {
    "schema_version": 1,
    "request_id": "req-0001",
    "target": "adev.blender_addon",
    "scope": "summary"
  }
  ```
  - `target`（可选）：指定某个插件 ID；省略或 `"*"` 时返回所有已注册插件的摘要。
  - `scope`（可选，默认 `"summary"`）：
    - `"summary"`：仅返回元信息、能力哈希、Tools 列表、Resources 列表与 CLI/入口索引（轻量，适合首轮加载与缓存）。
    - `"full"`：额外展开 `catalog`（如完整节点/Socket 维度/枚举值列表，体积大时自动走 SHM）。
    - `"text"`：返回由结构化清单自动格式化的人类可读 `--help` 纯文本。

- **Response**（直接利用 `app_bus.dispatch` 的 `(ok, error, result)`）：
  ```json
  {
    "schema_version": 1,
    "request_id": "req-0001",
    "ok": true,
    "plugin": {
      "id": "adev.blender_addon",
      "name": "ADEV Blender Add-on",
      "version": "0.2.0",
      "prefix": "adev",
      "manifest_hash": "sha256:9f2c...",
      "mode": "online"
    },
    "tools": [
      {
        "name": "adev.validate_pipeline",
        "description": "校验 Pipeline Graph 的强类型端口、History Set 与 Render Bundle PSR 协商结果",
        "read_only": true,
        "idempotent": true,
        "input_schema": {
          "type": "object",
          "properties": {
            "tree_name": { "type": "string", "description": "为空时校验当前场景激活管线" }
          }
        }
      },
      {
        "name": "adev.export_node_catalog",
        "description": "导出当前已注册的全部 Node、Socket 名称/类型/维度与枚举项",
        "read_only": true,
        "idempotent": true,
        "input_schema": { "type": "object", "properties": {} }
      }
    ],
    "resources": [
      {
        "uri": "adev://catalog/nodes",
        "name": "Node & Socket Catalog",
        "description": "静态契约清单（随 manifest_hash 变化）",
        "mime_type": "application/json",
        "volatile": false
      },
      {
        "uri": "adev://scene/diagnostics",
        "name": "Active Pipeline Diagnostics",
        "description": "当前激活管线与材质的实时诊断/编译报错",
        "mime_type": "application/json",
        "volatile": true
      }
    ],
    "conventions": [
      "ADEVSocketColor default_value 为 3 维 RGB (r, g, b)，非 4 维 RGBA",
      "禁止将节点图 JSON 写入 Blender IDProperty，统一走 ADLiveLink app_bus"
    ]
  }
  ```

### 2.2 可选扩展：资源读取与工具调用
当插件愿意进一步开放可控能力时，实现以下两个标准频道即可直接对接 MCP：
- **`sys.read_resource`**：入参 `{ "uri": "adev://scene/diagnostics" }` → 返回 `{ "uri": "...", "mime_type": "application/json", "data": ... }`。
- **`sys.call_tool`**：入参 `{ "name": "adev.validate_pipeline", "arguments": { ... } }` → 返回 `{ "ok": true, "result": ... }` 或标准错误对象。

### 2.3 标准错误结构
```json
{
  "code": "INVALID_PARAMS",
  "message": "ADEVSocketColor expects 3 floats (r, g, b), got 4",
  "retryable": false
}
```
建议保留错误码：`NOT_FOUND`、`INVALID_PARAMS`、`TIMEOUT`、`UNSUPPORTED`、`INTERNAL_ERROR`、`PERMISSION_DENIED`。

---

## 3. 静态契约与动态状态分离（缓存原则）

- **静态部分**（`tools`、`resources` 元信息、`conventions`、`catalog/nodes`）：由 `manifest_hash` 标识。调用方首次拉取后可按 `(plugin.id, manifest_hash)` 本地缓存；只要代码/节点库没变，后续查询零开销。
- **动态部分**（当前激活管线、黑板值、编译报错、GPU Profiler）：仅通过 `volatile: true` 的 `resources` 按需拉取，避免塞进 `sys.describe` 响应体。

---

## 4. 纯在线交互边界（Online-Only）

当前 `ADLiveLink` 与 `ADEV` 的设计重心已完全聚焦于**纯在线实时协作**，因此本契约仅要求实现 `app_bus` 在线频道（`sys.describe` 及可选的 `sys.read_resource` / `sys.call_tool`）：
- 不要求各插件或渲染器额外维护离线 `--help-json` CLI 导出入口或静态快照文件。
- 运行时动态注册的自定义节点库、能力开关与当前激活场景状态均可直接通过在线查询实时反映。

---

## 5. 向 MCP 演进的 1:1 映射表

| ADLiveLink 能力发现契约 | 未来 MCP 协议原语 | 转换工作量 |
|---|---|---|
| `sys.describe` → `tools[]` | `tools/list` | 字段直映（`name / description / input_schema`） |
| `sys.describe` → `resources[]` | `resources/list` | 字段直映（`uri / name / description / mime_type`） |
| `sys.read_resource` | `resources/read` | 透传 `uri` |
| `sys.call_tool` | `tools/call` | 透传 `name` + `arguments`，按 `read_only` 做权限策略 |
| `conventions[]` | MCP `instructions` / prompt 上下文 | 自动拼入助手上下文 |

未来只需实现一个独立的 `ad_live_link_mcp_bridge` 进程：连接 `ADLiveLink` → 广播 `sys.describe` → 动态注册 MCP Tools/Resources → 将调用转发给 `sys.call_tool` / `sys.read_resource`，无需改动任何具体业务插件。

---

## 6. 建议的渐进落地路径

1. **阶段 1（ADLiveLink 核心）**：在 `app_bus.py` 新增极薄的插件注册辅助函数 `register_plugin_descriptor(plugin_id, describe_fn)` 与全局聚合回调 `sys.describe`（当多个插件同时注册时按 `plugin_id` 合并返回）。
2. **阶段 2（ADEV 首个参考实现）**：在 `ADEV/test/blender_addon/` 新增 `describe.py`，自动反射导出已注册 `ADEV*Node`、Socket 类型/维度（直接消除 `3-tuple` vs `4-tuple` 类猜错问题）、Pipeline 预设与核心 `conventions`，接入在线 `sys.describe`。
3. **阶段 3（C++ 渲染器侧）**：为 `ADEV_Test.exe` 补充在线 `sys.describe` 响应，列出编译期特性开关（NRD / DLSS / OIDN / Slang 版本）、运行时能力与已支持的 Pass 类型。
4. **阶段 4（MCP Bridge）**：按需新增通用 MCP Server 桥接层，零代码适配所有实现了本契约的插件。
