# ADLiveLink 分层演进与生态平台改造计划：主题订阅（`SET_SUBSCRIPTIONS`）、按需提取与 MCP / UI 扩展边界

> **编制日期**：2026-12-21  
> **目标范围**：在已完成的 `APP_MESSAGE` 与 `app_bus` 基础上，为 `ADLiveLink` 引入**按客户端主题订阅（`SET_SUBSCRIPTIONS`）与 Blender 侧按需懒提取（Lazy Extraction）**，理清 `ADLiveLink` 内部 3 层结构，并明确外围独立插件（`ADMCPBridge` + 大纲薄封装、`ADViewportUI`）与外部进程（ADEV 渲染器、`adlivelink-mcp` 网关）的职责边界。

---

## 1. 背景与核心原则

随着 `ADLiveLink` 从单一服务于 ADEV 渲染器的实时流工具，演进为支撑 **ADEV 渲染器、MCP AI 网关、视窗自定义 UI 及其他 Blender 工具插件** 的统一基础平台，当前架构暴露出两个核心问题：

1. **无差别全量广播**：所有连接的客户端都会被动接收全部事件流（百万级顶点 `MESH_UPDATE`、60Hz `VIEW_UPDATE`、`INSTANCE_UPDATE` 等）。例如外部 MCP 网关只需收发 `APP_MESSAGE`，却会被重型几何/视口洪流占满带宽，甚至可能因消费偏慢触发 `MAX_OUTGOING_BYTES`（4 MiB）断连。
2. **创作态与解算态未分离**：当只有轻量客户端（如 MCP）在线、没有渲染器连接时，Blender 侧依然会执行重型的 `depsgraph.object_instances` 遍历与 `obj_eval.to_mesh()` 网格提取；同时 `runtime.py`（约 88 KB）将传输调度、命令分发与多类场景同步逻辑耦合在单文件内。

### 始终坚守的架构原则
- **对外保持单一 `ad_live_link` 插件**：不拆分为多个需分别安装的 Blender 插件，避免插件加载顺序与热重载复杂度上升。
- **不往 `ADLiveLink` 本体塞业务依赖**：MCP 异步框架（`mcp`/`uvicorn`/`pydantic`）、视窗 UI 绘制（`gpu`/`blf`/Modal 拦截）以及面向 AI 的大纲查询封装，全部放在外围独立插件或外部网关进程中，通过 `APP_MESSAGE` 与 `app_bus` 接入。
- **创作态按需直读原生 `bpy`，解算态按订阅实时推流**：大纲、集合、修改器、形态键、自定义属性等创作态元数据直接由主线程原生 `bpy` 按需查询（1～5 ms，零常驻同步开销）；只有渲染器等真正需要实时画面的客户端才订阅 `depsgraph` 解算流。
- **100% 向后兼容**：保持 `protocol_version = 2`。未发送 `SET_SUBSCRIPTIONS` 的老客户端默认订阅全部主题（`["all"]`）。

---

## 2. 整体分层蓝图

### 2.1 生态外围分层（跨进程 / 跨插件）

| 层级 | 组件 | 形态 | 职责 | 订阅主题 |
| :--- | :--- | :--- | :--- | :--- |
| **基础底座** | `ADLiveLink` | Blender 单插件 + C++/Python SDK | TCP/SHM 传输、会话发现、`app_bus` 总线、通用读写原语、按需场景同步 | — |
| **MCP 平台** | `ADMCPBridge` + `adlivelink-mcp` | 零依赖同进程薄插件 + 外部独立 Python MCP 进程 | 聚合所有 Blender 插件注册的 MCP 工具；内置原生 `bpy` 大纲薄封装；对外提供 `stdio` / `Streamable HTTP` MCP 服务 | `["app_message"]` |
| **视窗 UI** | `ADViewportUI` + 配套 SDK | 独立同进程 Blender 插件 + C++/Python 轻量封装 | 基于 `APP_MESSAGE`（`adui.*`）实现视窗 2D/3D 控件、Gizmo 或离屏贴图合成与输入事件回传 | `["app_message", "viewport"]` |
| **渲染器前端** | `ADEV` 插件 + `ADEV` 渲染器 | 独立 Blender 节点插件 + 独立 C++/Vulkan 进程 | Slang 自定义节点清单同步、实时诊断/Profiler、实时混合/路径追踪渲染 | `["all"]` |

### 2.2 `ADLiveLink` 内部 3 层结构

- **L0：传输与总线层**（`transport.py`、`session_registry.py`、`app_bus.py`）  
  负责 Loopback TCP JSONL、SharedMemory Ring/Mailbox、`client_id` 路由、每客户端订阅集合过滤、`app_bus` Pub/Sub 与生命周期通知。完全不依赖 Blender 场景数据。
- **L1：命令与通用读写层**（`writer.py`、`uuid_registry.py`、命令分发器）  
  负责无状态请求-响应原语（`APP_MESSAGE`、`READ_RNA_PROPERTY`、`WRITE_*`、`EXEC_PYTHON`、`WRITE_ACK`）。
- **L2：按需场景同步层**（后续从 `runtime.py` 拆分为独立 Syncer）  
  `SceneMetaSyncer`、`RenderInstancesSyncer`、`RenderGeometrySyncer`、`ViewportSyncer` 分别对应不同 Topic，仅在 `active_topics` 命中时激活采集与脏检查。

---

## 3. 协议扩展：`SET_SUBSCRIPTIONS`（`protocol/PROTOCOL.md`）

### 3.1 能力宣告（`READY` 扩展）
在 `READY.capabilities` 中新增 `"subscriptions"`：

```json
{
  "event": "READY",
  "protocol_version": 2,
  "control_host": "127.0.0.1",
  "control_port": 8765,
  "shared_memory": "ad-live-link-<uuid>",
  "shared_memory_size": 67108864,
  "capabilities": ["app_message", "subscriptions"]
}
```

### 3.2 订阅主题定义（Topics）

| Topic | 数据源 | 覆盖的下行事件 | 是否触发几何解算 |
| :--- | :--- | :--- | :--- |
| `app_message` | 内存总线 | `APP_MESSAGE`、`WRITE_ACK`（始终允许定向回执） | 否 |
| `scene_meta` | 原始 `bpy.data` | `SCENE_UPDATE`、`FRAME_CHANGE`、`WORLD_UPDATE`、`WORLD_CLEARED`、`SCENE_LOADED` | 否 |
| `render_instances` | `depsgraph` | `INSTANCE_UPDATE`、`OBJECT_TRANSFORM`、`OBJECT_MODIFIERS_UPDATE`、`OBJECT_DELETE`、`SCENE_OBJECT_UPDATE`、`MATERIAL_*`、`LIGHT_*` | 轻量解算（无 `to_mesh`） |
| `render_geometry` | `depsgraph` | `MESH_UPDATE`、`MESH_VERTICES_UPDATE`、`MESH_DELETE` | **是（最重，含 Mailbox）** |
| `viewport` | `SpaceView3D` | `VIEW_UPDATE` | 否（60Hz 高频） |
| `all` | 语法糖 | 等价于以上全部 5 个主题（老客户端默认值） | 是 |

> **说明**：大纲/集合/形态键/修改器等**创作态查询**不作为持续推送 Topic，而是在上层通过 `app_message` 按需调用原生 `bpy` 现查现返，避免每帧扫描与缓存同步开销。

### 3.3 客户端命令：`SET_SUBSCRIPTIONS`

```json
{
  "event": "SET_SUBSCRIPTIONS",
  "topics": ["app_message"],
  "request_id": "sub-1"
}
```

- 建议客户端在收到 `READY` 后、`REQUEST_SNAPSHOT` 之前发送。
- 若携带 `request_id`，Blender 定向返回 `WRITE_ACK`（`command: "SET_SUBSCRIPTIONS"`、`ok: true`、`result: {"topics": [...]}`）。
- `REQUEST_SNAPSHOT` 仅向请求方（或按各客户端订阅集）发送已订阅主题的快照数据；若某客户端仅订阅 `["app_message"]`，即使发送 `REQUEST_SNAPSHOT` 也不会触发网格与实例推送。

---

## 4. `ADLiveLink` 插件侧改造细节

### 4.1 `transport.py`：每客户端主题过滤
1. 为每个连接维护 `_client_topics: dict[socket.socket, frozenset[str]]`，新客户端接入时默认赋值为 `ALL_TOPICS`（兼容老客户端）。
2. 提供接口：
   - `set_client_subscriptions(client, topics: Iterable[str]) -> list[str]`：校验并更新客户端订阅集合，重算当前所有在线客户端的订阅并集 `active_topics`。
   - `get_active_topics() -> frozenset[str]`：供 `runtime.py` 快速判断哪些同步器需要工作。
3. 建立静态映射 `EVENT_TOPIC: dict[str, str]`（将每个事件名映射到对应 Topic）。
4. 修改 `_flush_batch()` / `_send_pending()`：按消息所属 Topic 仅向订阅了该 Topic 的客户端追加出站缓冲，彻底消除向 MCP/轻量客户端发送 `MESH_UPDATE` / `VIEW_UPDATE` 的无效流量。

### 4.2 `runtime.py`：按需懒提取（Lazy Extraction）
1. 在 `timer_tick()` 命令消费循环中新增 `elif event == "SET_SUBSCRIPTIONS":` 分支：
   - 更新 `self.control.set_client_subscriptions(client, topics)` 并按需回复 `WRITE_ACK`。
   - 当某个原本无订阅者的主题首次被激活（例如 ADEV 后连上来激活了 `render_geometry`）时，仅标记对应主题需要补发快照。
2. 在采集路径加入 `active_topics` 门控：
   - **`viewport` 未激活**：`_on_view3d_draw` 与 `publish_view_update()` 直接早退。
   - **`render_geometry` 未激活**：跳过所有 `extract_mesh` / `to_mesh()` / 雕刻顶点提取与 Mailbox 写入。
   - **`render_instances` 未激活**：跳过 `depsgraph.object_instances` 遍历与实例/材质/灯光脏检查。
   - **`scene_meta` 未激活**：跳过 `SCENE_UPDATE` / `WORLD_UPDATE` / `FRAME_CHANGE` 广播。
3. **Phase 2 结构整理（可选延后）**：在 Phase 1 稳定后，将 `runtime.py` 中的 L2 场景采集代码拆分为 `sync_scene.py`、`sync_instances.py`、`sync_geometry.py`、`sync_viewport.py`，使 `runtime.py` 回归纯调度器角色。

---

## 5. 双端 SDK 改造细节

### 5.1 Python SDK（`python/adlivelink/client.py`）
- `LiveLinkClient.__init__` 新增可选参数：
  - `subscriptions: Iterable[str] | None = None`（`None` 表示兼容默认 `all`）
  - `auto_request_snapshot: bool | None = None`（默认当 `subscriptions` 包含场景/几何主题时为 `True`，仅含 `app_message` 时为 `False`）
- 新增方法 `set_subscriptions(self, topics: Iterable[str], *, request_id: str | None = None) -> bool`。
- 在 `_apply_message` 处理 `READY` 时：若配置了 `subscriptions` 且服务端宣告了 `"subscriptions"` 能力，先发送 `SET_SUBSCRIPTIONS`，再按 `auto_request_snapshot` 决定是否发送 `REQUEST_SNAPSHOT`。

### 5.2 C++20 SDK（`cpp/include/adlivelink/client.hpp`）
- 新增 `void set_subscriptions(std::vector<std::string> topics)` / `bool send_subscriptions(const std::vector<std::string>& topics, const std::string& request_id = {})` 与 `void set_auto_request_snapshot(bool enabled)`。
- 在 `READY` 握手分支中自动重放已配置的 `subscriptions`，确保 Blender 重启或切换实例后自动恢复订阅。

---

## 6. 外围生态落地方案（独立插件 / 独立进程）

### 6.1 统一 MCP 平台（`ADMCPBridge` + 外部 `adlivelink-mcp`）
- **外部 MCP 网关 `adlivelink-mcp`（独立 Python 包）**：
  - 使用官方 `mcp` / `FastMCP` 提供标准 `stdio` 或 `Streamable HTTP`，通过 `LiveLinkClient(subscriptions=["app_message"])` 轻量连接 Blender（支持 `discover_sessions()` 多实例切换）。
  - 连上后调用 `mcp.list_tools` 拉取已注册工具列表；监听 `mcp.tools_changed` 并触发 MCP `notifications/tools/list_changed`；AI 调用工具时通过 `send_app_message("mcp.call_tool", ..., request_id=...)` + `wait_for_ack()` 同步拿回结果。
- **Blender 侧薄插件 `ADMCPBridge`（零第三方依赖）**：
  - 向同进程其他 Blender 插件暴露 `register_tool(name, description, input_schema, handler)` 与 `unregister_tool(name)`。
  - **内置原生 `bpy` 大纲薄封装（约 200 行，免去 AI 手写 `EXEC_PYTHON` 脚本）**：
    1. `get_scene_outliner(collection=None, depth=2, only_selected=False, limit=100)`：返回紧凑的场景基础信息、集合树与物体摘要（`uuid`、`name`、`type`、`parent_uuid`、显隐/选中状态，以及 `modifier_count`、`shape_key_count`、`material_count` 计数），防止大场景撑爆上下文。
    2. `inspect_object(target=None)`：一次返回单个物体（默认当前激活物体）的完整创作态细节——变换、包围盒、所属集合与父子层级、完整修改器栈（含几何节点输入）、形态键列表（名称/权重/范围/静音）、材质槽与自定义属性。
    3. `search_datablocks(query, types=["OBJECT", "MATERIAL", "COLLECTION"])`：按关键字快速定位目标数据块。
    4. `update_object_params(target, ...)`：覆盖高频安全编辑（修改形态键权重、开关或调整修改器参数、显隐与自定义属性），将 `EXEC_PYTHON` 保持默认关闭，仅作复杂批量脚本的兜底逃生舱。

### 6.2 视窗自定义 UI（独立插件 `ADViewportUI` + 配套 SDK）
- 通过 `ad_live_link.subscribe("adui.*", ...)`、`publish("adui.event", ...)` 和 `on_client_event("disconnected")` 自动清理残留绘制，零重复传输层代码。
- 外部 SDK 组合持有 `adlivelink::Client` / `LiveLinkClient`，按需订阅 `["app_message", "viewport"]`。
- 支持原生 `gpu`/`blf` 声明式控件与 3D Gizmo，或外部离屏渲染 RGBA 命名共享内存贴图 + 键鼠事件转发两种路线。

---

## 7. 分阶段实施与验收清单

| 阶段 | 范围 | 核心改动 | 验收标准 |
| :--- | :--- | :--- | :--- |
| **Phase 1：主题订阅与懒提取** | `protocol/PROTOCOL.md`<br>`addon/ad_live_link/transport.py`<br>`addon/ad_live_link/runtime.py` | 协议补齐 `SET_SUBSCRIPTIONS` 与 `READY.capabilities: ["app_message", "subscriptions"]`；传输层按 Topic 过滤；`runtime.py` 按 `active_topics` 门控提取 | 仅连接 `["app_message"]` 客户端时，操作复杂场景/移动视口不触发 `to_mesh()` 与 `VIEW_UPDATE` 发送；不发 `SET_SUBSCRIPTIONS` 的老客户端（ADEV）回归零破坏 |
| **Phase 2：双端 SDK 对齐** | `python/adlivelink/client.py`<br>`cpp/include/adlivelink/client.hpp`<br>`README.md` | Python / C++ SDK 支持 `subscriptions`、`auto_request_snapshot` 与断线重连自动重放订阅 | Python `LiveLinkClient(subscriptions=["app_message"])` 连入后能稳定收发 `APP_MESSAGE`，且 `revision` 保持为 `0`、不收无关场景包 |
| **Phase 3：MCP 网关与大纲薄封装** | 新建独立插件 `ADMCPBridge` + 独立包 `adlivelink-mcp` | 实现插件工具动态注册表、4 个原生 `bpy` 大纲查询/轻编辑工具、外部 `stdio`/`HTTP` MCP 网关 | 关闭 `EXEC_PYTHON` 时，AI 可通过 MCP 毫秒级完成大纲浏览、形态键/修改器检查与参数调整；同进程其他插件热重载后工具列表自动刷新 |
| **Phase 4：`runtime.py` L2 拆分与 UI 插件** | `addon/ad_live_link/`（可选重构）<br>新建独立插件 `ADViewportUI` | 将 `runtime.py` 内场景采集拆为 4 个独立 Syncer；基于 `APP_MESSAGE` 启动视窗 UI 插件 | `runtime.py` 瘦身为纯调度器；`ADViewportUI` 热重载或异常不影响 `ADLiveLink` 场景同步与连接稳定性 |
