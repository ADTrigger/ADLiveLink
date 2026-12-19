# 第一阶段实现计划：物体修改器栈同步与双向回写

**目标范围**：为 ADLiveLink 全栈（Blender 插件、Protocol v2、C++20 SDK、Python 实时/离线 SDK）补齐物体修改器栈（Modifiers）的完整读取、增量同步、Geometry Nodes 输入参数映射，以及修改器增删、调序与参数回写能力。

---

## 1. 协议设计（`protocol/PROTOCOL.md`）

### 1.1 新增下行事件：`OBJECT_MODIFIERS_UPDATE`（Blender → Client）
当物体首次同步、修改器列表增删/调序、修改器开关或任意参数变化时推送，并在 `transport.py` 中按 `("OBJECT_MODIFIERS_UPDATE", object_uuid)` 启用事件合并（coalescing）。

```json
{
  "event": "OBJECT_MODIFIERS_UPDATE",
  "object_uuid": "<object-uuid>",
  "object_name": "Cube",
  "modifiers": [
    {
      "index": 0,
      "name": "Subdivision",
      "type": "SUBSURF",
      "show_viewport": true,
      "show_render": true,
      "show_in_editmode": true,
      "show_on_cage": false,
      "is_active": true,
      "properties": {
        "subdivision_type": "CATMULL_CLARK",
        "levels": 2,
        "render_levels": 3,
        "uv_smooth": "PRESERVE_BOUNDARIES",
        "boundary_smooth": "ALL",
        "use_creases": true
      }
    },
    {
      "index": 1,
      "name": "GeometryNodes",
      "type": "NODES",
      "show_viewport": true,
      "show_render": true,
      "show_in_editmode": true,
      "show_on_cage": false,
      "is_active": false,
      "node_group_uuid": "<node-tree-uuid>",
      "node_group_name": "ScatterNodes",
      "properties": {},
      "node_inputs": [
        {
          "identifier": "Socket_2",
          "name": "Density",
          "socket_type": "NodeSocketFloat",
          "value": 12.5,
          "use_attribute": false,
          "attribute_name": ""
        }
      ]
    }
  ]
}
```

**指针引用编码规范**：
- 修改器属性中指向其他 Blender Datablock（如 `Mirror.mirror_object`、`Boolean.object`、`Armature.object`、`Nodes.node_group`）的 `POINTER` 类型属性，统一编码为：
  `{"$ref": {"target_type": "OBJECT", "uuid": "<uuid>", "name": "<name>"}}`（为空时为 `null`）。
- 与现有 `WRITE_RNA_PROPERTY` 的 `{"$ref": ...}` 格式完全对称，客户端读取后可直接原样回传。

### 1.2 新增上行指令：`WRITE_MODIFIER`（Client → Blender）
用于修改器栈的结构与参数回写，通过 `WRITE_ACK` 返回结果（`result` 携带更新后的修改器摘要或索引）：

| `action` | 必填字段 | 可选字段 | 行为说明 |
|---|---|---|---|
| `"ADD"` | `object_uuid`, `modifier_type` | `name`, `index`, `properties`, `node_inputs`, `echo`, `request_id` | 调用 `obj.modifiers.new(name, type)`；若指定 `index` 则移动到目标位置；可选同时写入初始参数 |
| `"REMOVE"` | `object_uuid`, `name`（或 `index`） | `echo`, `request_id` | 移除指定修改器 |
| `"MOVE"` | `object_uuid`, `name`（或 `from_index`）, `to_index` | `echo`, `request_id` | 调用 `obj.modifiers.move(from_idx, to_idx)` 调整修改器栈顺序 |
| `"UPDATE"` | `object_uuid`, `name`（或 `index`） | `new_name`, `show_viewport`, `show_render`, `show_in_editmode`, `show_on_cage`, `is_active`, `properties`, `node_inputs`, `echo`, `request_id` | 批量更新修改器通用开关、RNA 属性及 Geometry Nodes 输入参数 |

> 注：单项属性微调依然可直接调用已有的 `WRITE_RNA_PROPERTY`（如 `data_path="modifiers['Subdivision'].levels"`），`WRITE_MODIFIER` 负责补齐集合结构操作与原子批量更新。

---

## 2. 分层模块改动清单

### 2.1 Blender 插件端（`addon/ad_live_link/`）

1. **`uuid_registry.py`**
   - 将 `bpy.data.node_groups` 纳入 `_all_data_blocks()` 与 `data_block_kind()`（映射为 `"NODE_TREE"`），确保 Geometry Nodes 修改器引用的 `node_group` 拥有稳定持久化 UUID。

2. **`extractor.py`**
   - 新增 `_serialize_rna_value(value, prop)`：安全序列化 `BOOLEAN` / `INT` / `FLOAT` / `STRING` / `ENUM` / 向量数组 / `POINTER`（转为 `{"$ref": ...}`，跳过无法序列化的内部集合与只读运行时字段）。
   - 新增 `_collect_geometry_nodes_inputs(modifier)`：遍历 `modifier.node_group.interface.items_tree`，筛选 `in_out == "INPUT"` 且非 `NodeSocketGeometry` 的项，提取 `identifier`、`name`、`socket_type`、`value`（从 `modifier[identifier]` 读取并转换 `{"$ref": ...}`）、`use_attribute` 与 `attribute_name`。
   - 新增 `collect_object_modifiers_update(obj) -> dict`：按顺序提取 `obj.modifiers`，返回符合协议的 `OBJECT_MODIFIERS_UPDATE` payload。

3. **`transport.py`**
   - 在 `ControlChannel.publish()` 的 coalescing 集合中加入 `"OBJECT_MODIFIERS_UPDATE"`，使用 `object_uuid` 作为合并键。

4. **`writer.py`**
   - 新增 `apply_modifier_write(command, uuid_owners, scene)`：
     - 解析目标物体（按 `object_uuid`）；
     - 实现 `ADD` / `REMOVE` / `MOVE` / `UPDATE` 四种 `action`；
     - 在 `UPDATE` / `ADD` 中支持：
       - 通用开关字段写入；
       - `properties` 字典写入（复用 `_resolve_ref` 解析 `{"$ref": ...}` 指针引用）；
       - `node_inputs` 字典/列表写入（按 `identifier` 或 `name` 定位 Socket，写入 `mod[identifier]` 及 `use_attribute`/`attribute_name`，并调用 `obj.update_tag()` 触发求值刷新）。

5. **`runtime.py`**
   - 新增状态字段：`_known_modifiers: dict[str, str]`（保存 `object_uuid -> canonical_json_signature`）、`_dirty_modifiers: bool`、`_last_modifiers_poll: float`。
   - 在 `stop()`、`on_load_post()`、`on_undo_redo_post()` 中清理上述状态。
   - 新增 `_sync_modifiers(scene, full_snapshot=False)`：
     - 遍历 `scene.objects`（仅检查支持修改器的物体类型或已有修改器的物体，避免无修改器场景浪费开销）；
     - 对比签名，仅在新增/删除/参数变动时发布 `OBJECT_MODIFIERS_UPDATE`；当物体所有修改器被清空时推送空列表 `modifiers: []`；物体删除时由 `OBJECT_DELETE` 联动清理。
   - 触发时机：
     - `publish_scene_snapshot()`：`full_snapshot=True`；
     - `publish_scene_structure_changes()` 与 `_flush_auxiliary_updates()`：`full_snapshot=False`；
     - `publish_scene_updates()`：检测到 `Object` 几何/依赖变化或 `NodeTree` 变化时置 `_dirty_modifiers = True`；
     - `timer_tick()`：每 0.15s 对有修改器的物体做轻量签名检测，兜底捕获不触发 depsgraph 的修改器面板 UI 操作（如切换 `show_render`）。
   - 命令分发：将 `"WRITE_MODIFIER"` 加入 `_WRITE_COMMAND_EVENTS`，在 `_process_write_commands()` 中调用 `apply_modifier_write()`，按 `echo` 参数更新 `_known_modifiers` 抑制回声，并标记对应物体需要刷新求值网格（以便外部同步拿到修改后的几何结果）。

---

### 2.2 Python SDK（`python/adlivelink/`）

1. **`types.py` & `__init__.py`**
   - 新增 `ModifierData` dataclass：
     - `index: int`
     - `name: str`
     - `type: str`
     - `show_viewport: bool = True`
     - `show_render: bool = True`
     - `show_in_editmode: bool = True`
     - `show_on_cage: bool = False`
     - `is_active: bool = False`
     - `node_group_uuid: str | None = None`
     - `node_group_name: str | None = None`
     - `properties: dict[str, Any] = field(default_factory=dict)`
     - `node_inputs: list[dict[str, Any]] = field(default_factory=list)`
   - 在 `SceneSnapshot` 中新增 `modifiers: dict[str, list[ModifierData]] = field(default_factory=dict)`（key 为 `object_uuid`）。
   - 在 `__init__.py` 中导出 `ModifierData`。

2. **`client.py`**
   - `_apply_message()` 中处理 `OBJECT_MODIFIERS_UPDATE` 更新 `self._scene.modifiers[object_uuid]`；在 `OBJECT_DELETE` 中同步 `pop(object_uuid, None)`。
   - `snapshot()` 中浅拷贝返回 `modifiers={k: list(v) for k, v in s.modifiers.items()}`。
   - 新增客户端回写方法：
     - `add_modifier(object_uuid, modifier_type, *, name=None, index=None, properties=None, node_inputs=None, echo=False, request_id=None)`
     - `update_modifier(object_uuid, name, *, ..., echo=False, request_id=None)`
     - `remove_modifier(object_uuid, name, *, echo=False, request_id=None)`
     - `move_modifier(object_uuid, name, to_index, *, echo=False, request_id=None)`

3. **`loader.py`**
   - 在 `_HEADLESS_EXTRACT_SCRIPT` 中同步提取每个物体的 `modifiers` 到 `manifest["modifiers"]`，并在 `load_blend()` 中还原到 `snap.modifiers`，保持实时与离线数据结构 100% 一致。

---

### 2.3 C++20 Header-Only SDK（`cpp/include/adlivelink/client.hpp`）

1. **数据结构**
   - 新增 `struct ModifierData`：
     ```cpp
     struct ModifierData {
         int index = 0;
         std::string name;
         std::string type;
         bool show_viewport = true;
         bool show_render = true;
         bool show_in_editmode = true;
         bool show_on_cage = false;
         bool is_active = false;
         std::string node_group_uuid;
         std::string node_group_name;
         std::string properties_json;   // 原始 JSON 对象字符串
         std::string node_inputs_json;  // 原始 JSON 数组字符串（Geometry Nodes）
     };
     ```
   - 在 `SceneState` 中新增：
     - `std::unordered_map<std::string, std::vector<ModifierData>> modifiers;`
     - `uint64_t modifier_revision = 0;`
     - 在 `clear_scene()` 中清空并递增 `modifier_revision`。
   - 新增 `struct ModifierWrite` 及 `Client::write_modifier(const ModifierWrite& req)` 方法。

2. **零依赖 JSON 解析**
   - 在 `detail::ParsedMessage` 中新增 `std::vector<ModifierData> modifiers;` 与 `bool has_modifiers = false;`。
   - 新增 `detail::parse_modifiers_array(p, end, out)`：逐项解析数组元素中的固定元数据字段，并将 `properties` 与 `node_inputs` 按原始 JSON 子串切片保存，避免为 50+ 修改器类型硬编码解析分支。
   - 在 `apply_message()` 中处理 `OBJECT_MODIFIERS_UPDATE` 与 `OBJECT_DELETE` 清理。

---

## 3. 边界情况与风险控制

1. **只读 / 抛出异常的 RNA 属性**：部分修改器属性在特定模式或未绑定目标时访问会抛 `AttributeError` / `RuntimeError`，反射读取必须逐属性 `try/except` 容错跳过，不能中断整个物体提取。
2. **黑名单过滤**：反射 `mod.bl_rna.properties` 时跳过基础重复字段（`rna_type`、`name`、`type`、`show_viewport`、`show_render`、`show_in_editmode`、`show_on_cage`、`is_active`、`execution_time`、`is_override_data`），避免冗余与高频抖动（尤其是 `execution_time` 每次求值都会变，**必须过滤**，否则会导致死循环推送）。
3. **编辑模式安全性**：修改器结构变更（`ADD`/`REMOVE`/`MOVE`）或回写时若网格处于不兼容状态，需捕获异常并通过 `WRITE_ACK(ok=False, error=...)` 安全返回。
4. **回写后网格同步**：回写修改器参数后，即使 `echo=False` 抑制了 `OBJECT_MODIFIERS_UPDATE` 自身回声，物体求值后的几何体已经改变，需确保 `MESH_UPDATE` 正常推送给客户端以保持画面一致。

---

## 4. 实施顺序与验收清单

### 实施顺序
1. **Step 1**：更新 `uuid_registry.py`、`extractor.py`、`transport.py`、`writer.py`、`runtime.py`（Blender 端闭环）。
2. **Step 2**：更新 Python SDK（`types.py`、`__init__.py`、`client.py`、`loader.py`）并编写端到端测试脚本。
3. **Step 3**：更新 C++20 SDK（`client.hpp`）并验证 C++20 编译与解析。
4. **Step 4**：更新 `protocol/PROTOCOL.md`、`README.md`，运行 `python addon/package.py` 重新打包 `addon/ad_live_link.zip`。

### 验收测试用例
- [ ] **基础读取**：给默认立方体挂载 `Subdivision` + `Bevel` + `Mirror`（指定 `mirror_object`），客户端能完整收到修改器顺序、开关状态、标量参数与 `{"$ref": ...}` 物体引用。
- [ ] **Geometry Nodes 读取与回写**：挂载 `Geometry Nodes` 修改器并暴露 Float / Int / Bool / Vector / Object 外部输入，客户端能正确读取参数名与当前值，并通过 `WRITE_MODIFIER` 成功修改后看到实时几何变化。
- [ ] **结构回写**：通过客户端依次执行 `ADD`（添加 `SOLIDIFY`）→ `UPDATE`（修改 `thickness`）→ `MOVE`（调整顺序）→ `REMOVE`（删除），均收到 `WRITE_ACK(ok=True)` 且 Blender 视口与求值网格实时同步。
- [ ] **无死循环验证**：启用 `Subdivision` / `Geometry Nodes` 时静止等待 5 秒，确认 `execution_time` 等动态字段不会触发持续的 `OBJECT_MODIFIERS_UPDATE` 刷屏。
- [ ] **离线一致性**：对包含多个修改器的 `.blend` 文件执行 `load_blend()`，确认返回的 `snap.modifiers` 与实时模式结构完全一致。
