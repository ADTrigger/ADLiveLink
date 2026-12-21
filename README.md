# ADLiveLink

**ADLiveLink** 是一套开箱即用的 Blender 实时双向数据桥接与离线 `.blend` 场景读取库。  
它采用 **进程隔离 + 双通道 IPC** 架构：Blender 端作为轻量级场景服务端，可将增量几何、变换、材质（含自定义属性）、灯光、世界环境与视角数据实时推送至外部进程，并支持外部客户端将**材质参数、自定义 `IDProperty` 以及网格顶点坐标**实时回写到 Blender；同时提供 **零第三方依赖 C++20 Header-Only SDK** 与 **Python SDK**（支持 `numpy` 与无头离线读取）。

## 核心特性

- **双通道高速双向传输**：
  - **控制通道**：回环 TCP（`127.0.0.1`，默认端口 `8765` 起顺延最多 64 个端口，若全部占用则由系统分配空闲端口），`TCP_NODELAY` + UTF-8 JSONL 增量事件与队列合并（coalescing），同时接收客户端发出的回写与快照指令。
  - **下行数据通道（Blender → Client）**：64 MiB 字节级命名共享内存环形缓冲（`ad-live-link-<uuid>`，16 字节对齐，多客户端并发只读）。
  - **上行数据通道（Client → Blender）**：客户端按需创建 32 MiB（大网格自动扩容）命名共享内存环形缓冲（`ad-live-link-in-*`，16 字节对齐），Blender 端缓存只读映射并在客户端断开时自动释放。
- **全场景资产同步（Blender → Client）**：
  - **网格与附加属性**：预三角化索引、顶点位置、法线、面材质索引（`material_index`）、活动 UV 层（`uvs` + `triangle_loops`）；非对象模式下拓扑不变时走仅传顶点坐标的 `MESH_VERTICES_UPDATE` 快速路径（直接读取 `position` 属性 C 指针，不可用时回退 `foreach_get`）。
  - **材质与自定义属性**：`MATERIAL_UPDATE` / `MATERIAL_DELETE`（含 `base_color`、`metallic`、`roughness`、`use_nodes` 及材质上的用户自定义 `IDProperty` 字段 `custom_properties`，自动忽略 `_` 开头内部键），配合实例 `material_uuids` 槽位映射。
  - **灯光与世界**：`LIGHT_UPDATE` / `LIGHT_DELETE`（协议与 Python SDK 含 Point / Sun / Spot / Area 类型专属参数；C++ SDK `LightData` 当前解析通用字段 `color`、`energy`、`light_type`、`matrix_world`）与 `WORLD_UPDATE`（背景色、强度、环境贴图路径）。
  - **非网格物体**：`CURVE` / `SURFACE` / `FONT` / `META` 自动求值转网格同步；`CAMERA` / `EMPTY` / `ARMATURE` / `LATTICE` 等通过 `SCENE_OBJECT_UPDATE` 同步（Python SDK 的 `SceneObjectData.camera` 额外保留相机参数）。
  - **视角、时间轴与场景元数据同步**：优先追踪活动 3D 视口（自由视角 / 相机视角 / 正交模式），无视口时回退场景相机；切帧时推送 `FRAME_CHANGE`（含 `frame_subframe`）；通过 `SCENE_UPDATE` 同步场景帧率（`fps` / `fps_base` / `effective_fps`）、帧范围与渲染片段时长（`frame_start` / `frame_end` / `frame_step` / `frame_count` / `duration_seconds` / 预览范围）、输出分辨率与像素宽高比、渲染引擎、活动相机 UUID、单位制、色彩管理与场景自定义属性。
  - **物体修改器栈同步与回写**：通过 `OBJECT_MODIFIERS_UPDATE` 同步物体上挂载的修改器栈（顺序、类型、视口/渲染开关、RNA 反射属性、Datablock `$ref` 引用以及 Geometry Nodes 输入参数），并通过 `WRITE_MODIFIER` 支持新增、删除、调整顺序与批量参数回写。
- **双向实时回写（Client → Blender）**：
  - **材质回写（`WRITE_MATERIAL_DATA`）**：修改 Blender 中指定 UUID 材质的 `name`、`base_color`、`metallic`、`roughness`、`use_nodes` 及自定义 `IDProperty`（将键设为 `null`/`None` 可删除该属性）；支持 `create_if_missing` 按需新建材质。
  - **网格顶点高速回写（`WRITE_MESH_VERTICES`）**：通过客户端共享内存将连续 `float32[V * 3]` 顶点坐标直接 `memmove` 写入 Blender 网格的 `position` 属性缓冲（不可用时回退 `foreach_set`），可选是否更新法线（`update_normals`，默认 `true`）；若网格处于编辑模式或顶点数不匹配将安全拒绝。
  - **自回声抑制与回执**：回写默认 `echo=false` 以避免触发重复推送；携带 `request_id` 时，Blender 端会定向向请求客户端返回 `WRITE_ACK`（含 `ok`、`command`、`uuid`、`request_id`、`error`）。
- **通用瞬态应用层消息通道（`APP_MESSAGE`）与插件总线**：
  - 不修改任何 `bpy.data` 数据块、不入 Undo 栈、不递增 `SceneState.revision`；`READY.capabilities` 宣告 `["app_message", "subscriptions"]`。
  - Blender 端通过 `ad_live_link.subscribe / unsubscribe / publish / on_client_event / get_connected_clients` 向同进程其他插件提供线程安全、异常隔离、主线程投递的 Pub/Sub 总线（支持精确频道与 `prefix.*` 单级通配）。
  - C++20 与 Python SDK 提供 `send_app_message` / `set_on_app_message`（`on_app_message`），超过 256 KiB 自动切换共享内存传输。
- **按客户端主题订阅（`SET_SUBSCRIPTIONS`）与按需懒提取**：
  - 支持 `app_message`、`scene_meta`、`render_instances`、`render_geometry`、`viewport` 与 `all`（默认，100% 兼容老客户端）6 个主题。
  - 传输层按每客户端订阅集精准过滤广播流量；Blender 侧按所有在线客户端的订阅并集门控 `depsgraph` 遍历、`to_mesh()` 提取与 60Hz 视口回调，仅连接轻量 `["app_message"]` 客户端时零几何提取与视口推送开销。
  - Python SDK 支持 `LiveLinkClient(subscriptions=["app_message"], auto_request_snapshot=...)` 与 `set_subscriptions()`；C++20 SDK 支持 `set_subscriptions()` / `send_subscriptions()` / `set_auto_request_snapshot()`，断线重连后自动重放订阅。
- **全模式实时同步**：插件在对象、编辑、雕刻、姿态及其他模式下默认同步全部场景数据，并保留增量提取与高频更新节流。
- **多实例与一对多共享**：
  - 一份 Blender 插件可同时向多个外部应用广播数据，并独立管理各客户端的回写共享内存映射。
  - 同时打开多个 Blender 项目时，端口自动顺延，并通过 `%TEMP%\adev-live-link\sessions\<pid>.json` 实现自动发现、会话切换与故障转移。
- **实时 / 离线统一数据结构**：Python SDK 除实时连接外，还内置 `load_blend()` 离线无头加载 `.blend` 文件，返回结构完全一致的 `SceneSnapshot`（含 `custom_properties`）。

## 目录结构

```text
ADLiveLink/
├─ CMakeLists.txt                  # 导出 CMake 目标 ADLiveLink::ADLiveLink
├─ LICENSE                         # MIT 开源许可证
├─ README.md                       # 项目说明文档
├─ .gitignore
├─ protocol/
│  └─ PROTOCOL.md                  # v2 双向双通道协议、回写指令与共享内存二进制规范
├─ addon/
│  ├─ ad_live_link/                # Blender 插件独立源码（含实时同步与 writer.py 回写模块）
│  ├─ ad_live_link.zip             # 打包好的 Blender 5.3 插件（直接导入安装）
│  └─ package.py                   # 一键打包脚本：python addon/package.py
├─ cpp/
│  └─ include/adlivelink/
│     └─ client.hpp                # 零第三方依赖 C++20 Header-Only 双向客户端库
└─ python/
   ├─ pyproject.toml               # 标准 Python 包 (adlivelink)
   └─ adlivelink/                  # 实时双向客户端、多会话发现与离线 load_blend()
```

## 环境要求

- **操作系统**：Windows（使用 Win32 命名共享内存、Winsock2 与进程存活探测）
- **Blender**：5.3.0 及以上
- **C++**：支持 C++20 的编译器（如 MSVC 2022 / 2026）与 CMake ≥ 3.20
- **Python**：3.10 及以上（依赖 `numpy >= 1.24`）

## Blender 端插件安装与打包

### 1. 安装插件

1. 打开 Blender，进入 `编辑 -> 偏好设置 -> 插件 -> 从磁盘安装...`。
2. 选择仓库中的 [addon/ad_live_link.zip](addon/ad_live_link.zip)。
3. 勾选启用 `System: ADLiveLink`。
4. 启用后插件自动启动并同步所有模式下的场景数据，客户端通过会话自动发现连接。远程脚本执行选项位于插件偏好设置中，默认关闭。

### 2. 修改源码后重新打包

插件源码位于 [addon/ad_live_link/](addon/ad_live_link/)，不依赖任何外部构建框架。修改后在仓库根目录运行：

```bash
python addon/package.py
```

即可重新生成 [addon/ad_live_link.zip](addon/ad_live_link.zip)。

## 快速上手（C++20）

### 1. CMake 引入

在你的项目 `CMakeLists.txt` 中添加：

```cmake
add_subdirectory(path/to/ADLiveLink)
target_link_libraries(YourApp PRIVATE ADLiveLink::ADLiveLink)
```

### 2. 基础用法与双向回写

```cpp
#include <adlivelink/client.hpp>
#include <iostream>
#include <vector>

int main() {
    // 列出当前正在运行的所有 Blender Live Link 会话
    for (const auto& s : adlivelink::discover_sessions()) {
        std::cout << "Found Blender: " << s.blend_name
                  << " (" << s.scene_name << ") on :" << s.port << "\n";
    }

    adlivelink::Client client;
    client.set_on_update([](uint64_t rev) {
        std::cout << "Scene updated, revision=" << rev << "\n";
    });
    client.set_on_write_ack([](const adlivelink::WriteAck& ack) {
        std::cout << "WriteAck [" << ack.request_id << "] "
                  << ack.command << " ok=" << ack.ok
                  << (ack.error.empty() ? "" : (" error=" + ack.error)) << "\n";
    });

    client.start(); // 传入端口号可固定连接特定实例，默认 0 为自动发现与故障转移

    // 线程安全读取当前完整场景
    std::string target_mat_uuid;
    std::string target_mesh_uuid;
    std::vector<float> positions;
    client.read_scene([&](const adlivelink::SceneState& scene) {
        std::cout << "Meshes: " << scene.meshes.size()
                  << ", Instances: " << scene.instances.size()
                  << ", Materials: " << scene.materials.size()
                  << ", Lights: " << scene.lights.size() << "\n";
        if (!scene.materials.empty()) {
            const auto& mat = scene.materials.begin()->second;
            target_mat_uuid = mat.material_uuid;
            // 自定义属性以原始 JSON 字符串形式保存在 mat.custom_properties_json
        }
        if (!scene.meshes.empty()) {
            const auto& mesh = scene.meshes.begin()->second;
            target_mesh_uuid = mesh.mesh_uuid;
            positions = mesh.positions;
        }
    });

    // 回写材质属性与自定义 IDProperty
    if (!target_mat_uuid.empty()) {
        adlivelink::MaterialWrite req;
        req.material_uuid = target_mat_uuid;
        req.base_color = {0.9f, 0.2f, 0.2f, 1.0f};
        req.roughness = 0.35f;
        req.custom_properties_json = R"({"shader_tag":"npr_toon","weight":1.5})";
        req.request_id = "mat-1";
        client.write_material(req);
    }

    // 通过共享内存高速回写网格顶点（需与原顶点数一致，且网格未处于编辑模式）
    if (!target_mesh_uuid.empty() && !positions.empty()) {
        for (size_t i = 2; i < positions.size(); i += 3) {
            positions[i] += 0.1f; // 所有顶点沿 Z 轴抬高 0.1
        }
        client.write_mesh_vertices(
            target_mesh_uuid,
            positions.data(),
            positions.size() / 3,
            /*update_normals=*/true,
            /*echo=*/false,
            /*request_id=*/"mesh-1"
        );
    }

    // 多 Blender 会话切换 / 主动拉取快照
    // client.switch_next();
    // client.switch_prev();
    // client.switch_to(1);
    // client.request_snapshot();

    client.stop();
}
```

> 说明：C++ SDK 仅依赖标准库与 Windows 系统库（`ws2_32`、Win32 API），零第三方依赖。其中 `MaterialData::custom_properties_json` 与 `MaterialWrite::custom_properties_json` 采用原始 JSON 字符串以便接入任意 JSON 库；`LightData` 与 `SceneObjectData` 当前仅解析通用属性字段。

## 快速上手（Python）

### 1. 安装包

```bash
# 使用 uv
uv add --path ./ADLiveLink/python

# 或使用 pip
pip install -e ./ADLiveLink/python
```

### 2. 实时连接与双向回写

```python
import numpy as np
from adlivelink import LiveLinkClient, WriteAck, discover_sessions

print("当前打开的 Blender 项目:", discover_sessions())

def on_ack(ack: WriteAck) -> None:
    print(f"WriteAck [{ack.request_id}] {ack.command} ok={ack.ok} err={ack.error}")

with LiveLinkClient(on_write_ack=on_ack) as client:
    client.wait_for_snapshot(timeout=5.0)
    snap = client.snapshot()
    print(f"Meshes={len(snap.meshes)}, Instances={len(snap.instances)}, Lights={len(snap.lights)}")

    for inst in snap.instances.values():
        mesh = snap.meshes.get(inst.mesh_uuid)
        if mesh is not None:
            print(inst.name, inst.object_type, mesh.positions.shape, mesh.normals.shape, mesh.indices.shape)

    # 回写材质参数与自定义 IDProperty（值设为 None 可删除对应键）
    if snap.materials:
        mat = next(iter(snap.materials.values()))
        client.write_material(
            mat.material_uuid,
            base_color=(0.9, 0.2, 0.2, 1.0),
            roughness=0.35,
            custom_properties={"shader_tag": "npr_toon", "weight": 1.5},
            request_id="mat-1",
        )

    # 通过共享内存回写网格顶点（shape=(V, 3), float32）
    if snap.meshes:
        mesh = next(iter(snap.meshes.values()))
        new_pos = mesh.positions.copy()
        new_pos[:, 2] += 0.1
        client.write_mesh_vertices(
            mesh.mesh_uuid,
            new_pos,
            update_normals=True,
            echo=False,
            request_id="mesh-1",
        )
```

### 3. 离线读取 `.blend` 文件（同一套数据结构）

无需打开 Blender 界面或手动启用插件，后台无头提取并返回与实时模式完全一致的 `SceneSnapshot`：

```python
from adlivelink import load_blend

snap = load_blend(
    r"D:\path\to\scene.blend",
    blender_exe=r"C:\Program Files\Blender Foundation\Blender 5.3\blender.exe",
)

for inst in snap.instances.values():
    mesh = snap.meshes.get(inst.mesh_uuid)
    if mesh is not None:
        print(inst.name, inst.object_type, mesh.positions.shape, inst.material_uuids)
```

> 提示：若未显式传入 `blender_exe`，`load_blend()` 会依次尝试读取环境变量 `BLENDER_EXE` / `ADLIVELINK_BLENDER_EXE` 以及系统 `PATH` 中的 `blender`。

## 协议与二进制布局

完整的控制事件字段、客户端回写指令（`WRITE_MATERIAL_DATA` / `WRITE_MESH_VERTICES` / `WRITE_ACK`）、会话文件格式与共享内存 6 段二进制偏移规范，请参阅 [protocol/PROTOCOL.md](protocol/PROTOCOL.md)。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
