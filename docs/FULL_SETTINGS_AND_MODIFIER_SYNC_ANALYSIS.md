# ADLiveLink 全量设置同步与修改器读写可行性分析报告

**适用项目**：ADLiveLink（Protocol v2）  
**评估日期**：2026-12-19  
**评估范围**：Blender 全量设置同步与双向回写、几何（原始/求值）读取、物体修改器栈及修改器参数（含 Geometry Nodes）同步与回写。

---

## 1. 结论摘要

将 ADLiveLink 扩展至“修改器栈读写”与“全量 Blender 设置实时双向同步”在工程复杂度上属于**两个完全不同的量级**：

- **修改器栈读取、参数反射与增删调序回写**属于**中低难度（1–5 天可落地）**，能够直接复用 ADLiveLink 现有的控制通道、`WRITE_RNA_PROPERTY` / `READ_RNA_PROPERTY` 机制以及 `custom_properties_json` 设计范式。
- **全量 Blender 设置实时双向同步**属于**高难度（2–4 周+ 且长期维护成本高）**，核心瓶颈不在于数据序列化本身，而在于 **Blender 缺乏统一的全局变更事件源、RNA 属性图存在循环引用与上下文限制、双向回 Echo/Undo 冲突，以及 C++ 零依赖客户端的强类型维护爆炸**。

因此，最优架构策略为 **“热路径强类型 + 长尾属性通用 RNA 反射 + 按需订阅（`bpy.msgbus`）”** 的三阶段渐进演进路线，而非一次性全量强类型推送。

---

## 2. 现有能力基线（ADLiveLink 当前状态）

基于当前代码库（`addon/ad_live_link/`、`cpp/include/adlivelink/client.hpp`、`python/adlivelink/`），项目已具备以下关键基础：

1. **双通道 IPC 与事件合并**：TCP JSONL 控制通道支持按事件类型 + UUID 进行队列合并（coalescing），共享内存环形缓冲与独立大块 blob 支撑高速网格二进制传输。
2. **核心场景状态同步**：已覆盖 Mesh（求值三角化网格 + 顶点快速路径）、Instance、Material（含 `custom_properties`）、Light、World、Camera/Non-Mesh Object、ViewState、SceneInfo（帧率、时间轴、分辨率、色彩管理、单位制等）与 `FRAME_CHANGE`。
3. **通用回写基础设施**：`writer.py` 已实现 `WRITE_RNA_PROPERTY`、`READ_RNA_PROPERTY`（支持 `attr` / `['key']` / `[index]` 路径及 `{"$ref": {"target_type": ..., "uuid": ...}}` Datablock 指针解析）、`WRITE_CUSTOM_PROPERTIES`、`WRITE_TEXT_BLOCK`、`WRITE_BINARY_BLOB` 与可选 `EXEC_PYTHON`。

---

## 3. 分模块难度与工作量评估

| 能力模块 | 实现难度 | 预估工作量 | 现有复用度 | 核心技术难点 |
|---|---|---|---|---|
| 修改器栈读取与参数反射（含 Geometry Nodes） | **中低** | 1–2 天 | 高 | 常规修改器可反射 `bl_rna.properties`；`NODES` 需解析 `node_group.interface.items_tree` 与 `mod[identifier]` |
| 修改器增删、调序与改参回写 | **中低** | 1–2 天 | 高 | 补充 `WRITE_MODIFIER` 集合操作，改参复用 `WRITE_RNA_PROPERTY` 并补充回声抑制 |
| 原始网格 vs 求值网格双轨读取 | **中等** | 2–3 天 | 中高 | 共享内存带宽与拓扑缓存分层（`mesh_uuid` 区分 base / evaluated） |
| 任意 Scene / Render / Object 设置按需读写与 Schema 检查 | **中等** | 3–5 天 | 中高 | 批量 RNA 读取、元数据（类型/范围/枚举项）导出与 `bpy.msgbus` 定向订阅 |
| 节点树（Shader / Geometry Nodes）拓扑级实时双向同步 | **中高** | 1–2 周 | 低 | 有向无环图（Nodes / Sockets / Links / 嵌套 NodeGroup）增量 diff 与 ID 稳定性 |
| 全量 Blender 设置全自动实时双向同步 | **高** | 2–4 周+ | 低 | 变更监听盲区、RNA 循环引用、Context 强依赖操作、Undo 栈管理、跨版本兼容性 |

---

## 4. 四大核心工程难点深度分析

### 4.1 变更监听盲区（最大瓶颈）
- Blender 的 `depsgraph_update_post` **仅覆盖依赖图求值相关的变更**。
- 大量设置（输出路径、渲染采样、部分 UI 开关、偏好设置、未触发网格重算的修改器字段等）修改时不会触发 depsgraph。
- 若在 `timer_tick` 中对全量 RNA 树做递归反射比对，在复杂场景下会显著拖慢 Blender 主线程帧率。
- **应对方案**：
  - 高频核心资产继续走 `depsgraph_update_post`；
  - 轻量场景/修改器摘要走节流签名比对（如 0.1s 周期）；
  - 长尾设置走 **`bpy.msgbus` 定向订阅 + 客户端按需拉取（`INSPECT_RNA` / `READ_RNA_PROPERTY`）**。

### 4.2 Blender RNA 的“非完全一致性”
- **常规修改器**：`mod.bl_rna.properties` 可覆盖绝大多数标量、布尔、枚举、向量与 Datablock 指针属性，但包含只读属性（`is_readonly`）、运行时字段、内部字段（`rna_type`）以及可能导致无限递归的指针引用。
- **Geometry Nodes (`NODES`)**：暴露给修改器面板的输入参数不在 `bl_rna.properties` 中，而是以 `mod["Socket_2"]` 等 IDProperty 形式存储，且输出属性映射使用 `Socket_X_attribute_name` / `Socket_X_use_attribute`。必须结合 `mod.node_group.interface.items_tree` 才能还原参数名称、Socket 类型、默认值与上下限。
- **复杂子结构**：`Bevel` 的 `custom_profile`、`Cloth`/`Fluid` 物理缓存、曲线映射（`CurveMapping`）等嵌套集合无法通过单层扁平键值对完整表达。
- **上下文依赖（Context-sensitive Ops）**：部分修改器操作（如 `modifier_apply`、`modifier_move_to_index` 在旧版本或特殊模式下、或部分编辑模式操作）依赖特定 `bpy.context` 区域或模式，需谨慎处理或使用 Data API（如 `obj.modifiers.move(from_index, to_index)`）。

### 4.3 双向回写的回声循环与撤销栈（Undo）
- **自回声抖动**：外部客户端拖动滑块回写参数 → Blender 修改属性并触发 depsgraph/msgbus → 插件再次向客户端广播更新。若回声抑制窗口处理不当，外部 UI 滑块会出现跳变或双向死循环。
- **Undo 栈污染**：外部 60Hz 拖拽回写若每次都调用 `bpy.ops.ed.undo_push()`，会瞬间冲爆 Blender 的 Undo 历史；若完全不记录 Undo，用户按 `Ctrl+Z` 将无法撤销外部修改。理想方案是在协议中区分“连续拖动中”与“提交结束（commit）”，仅在提交点推送一次 Undo。

### 4.4 C++20 零依赖客户端的架构取舍
- `cpp/include/adlivelink/client.hpp` 采用零第三方依赖的手写流式 JSON 解析器。
- Blender 内置超过 50 种修改器与上万个 RNA 属性，且每个版本（如 Blender 5.x 系列）均可能增删字段。
- **结论**：C++ 端不应为每种修改器硬编码独立 struct。应延续 `MaterialData::custom_properties_json` 与 `SceneInfo::custom_properties_json` 的成功模式——**公共元数据强类型 + 修改器参数表以原始 JSON 字符串保存**，由上层应用按需用各自偏好的 JSON 库解析。

---

## 5. 推荐的三阶段演进路线

1. **第一阶段（优先落地，投入产出比最高）：物体修改器栈同步与回写**
   - 完整同步每个物体的修改器栈（顺序、名称、类型、视口/渲染开关、反射属性字典、Geometry Nodes 输入参数映射）；
   - 支持修改器新增、删除、移动顺序、开关切换与参数回写（含 Geometry Nodes 输入回写）；
   - 同步覆盖 Blender 插件、C++20 SDK、Python 实时客户端及 `load_blend()` 离线提取。
2. **第二阶段（通用扩展）：RNA Schema 反射与 `bpy.msgbus` 按需订阅**
   - 新增 `INSPECT_RNA` 指令，按路径返回任意 Datablock 的可读写属性列表、类型、枚举项与数值范围，支持外部工具动态生成参数面板；
   - 新增 `SUBSCRIBE_RNA` / `UNSUBSCRIBE_RNA` 指令，利用 `bpy.msgbus` 按需监听客户端关心的特定设置路径，避免全量轮询开销。
3. **第三阶段（深度几何工作流）：原始/求值双轨网格与节点图同步**
   - 按需提供“修改器前原始底模（base mesh）”与“修改器后求值网格（evaluated mesh）”双轨读取，支持外部工具编辑底模并实时观察 Blender 修改器栈结果；
   - 视实际需求决定是否引入 Shader / Geometry Nodes 节点树拓扑同步。
