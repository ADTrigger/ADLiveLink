# ADLiveLink

**ADLiveLink** 是一套开箱即用的 Blender 实时数据桥接与离线 `.blend` 场景读取库。  
它采用 **进程隔离 + 双通道 IPC** 架构：Blender 端作为轻量级场景数据源，将增量几何、变换、材质、灯光、世界环境与视角数据实时推送至外部进程，并提供 **零第三方依赖 C++20 Header-Only SDK** 与 **Python SDK**（支持 `numpy` 与无头离线读取）。

---

## 核心特性

- **双通道高速传输**：
  - **控制通道**：回环 TCP（`127.0.0.1:8765` 起顺延分配），`TCP_NODELAY` + JSONL 增量事件与队列合并（coalescing）。
  - **数据通道**：64 MiB 字节级共享内存环形缓冲（`ad-live-link-<uuid>`，16 字节对齐，多客户端并发只读零拷贝）。
- **全场景资产同步**：
  - **网格与附加属性**：预三角化索引、顶点位置、法线、面材质索引（`material_index`）、活动 UV 层（`uvs` + `triangle_loops`）；拓扑不变时仅传顶点坐标快速路径。
  - **材质与绑定**：`MATERIAL_UPDATE` / `MATERIAL_DELETE`（含基础色、金属度、粗糙度等占位参数）及实例 `material_uuids` 槽位映射。
  - **灯光与世界**：`LIGHT_UPDATE` / `LIGHT_DELETE`（支持 Point / Sun / Spot / Area 参数）与 `WORLD_UPDATE`（背景色、强度、环境贴图路径）。
  - **非网格物体**：`CURVE` / `SURFACE` / `FONT` / `META` 自动求值转网格同步；`CAMERA` / `EMPTY` / `ARMATURE` / `LATTICE` 等通过 `SCENE_OBJECT_UPDATE` 同步。
  - **视角同步**：优先追踪活动 3D 视口（自由视角 / 相机视角 / 正交模式），无视口时回退场景相机。
- **全模式可选同步**：Blender 3D 视口侧边栏提供 `ADLiveLink` 面板，可独立勾选 `编辑模式`、`雕刻模式`、`姿态模式`、`其他模式` 实时同步。
- **多实例与一对多共享**：
  - 一份 Blender 插件可同时向多个外部应用广播数据。
  - 同时打开多个 Blender 项目时，端口按 `8765, 8766, 8767...` 自动顺延，并通过 `%TEMP%\adev-live-link\sessions\<pid>.json` 自动发现与故障转移。
- **实时 / 离线统一数据结构**：Python SDK 除实时连接外，还内置 `load_blend()` 离线无头加载 `.blend` 文件，返回完全一致的 `SceneSnapshot`。

---

## 目录结构

```text
ADLiveLink/
├─ CMakeLists.txt                  # 导出 CMake 目标 ADLiveLink::ADLiveLink
├─ README.md                       # 项目说明文档
├─ .gitignore
├─ protocol/
│  └─ PROTOCOL.md                  # v2 双通道协议与共享内存 6 段二进制规范
├─ addon/
│  ├─ ad_live_link/                # Blender 插件独立源码（零外部依赖）
│  ├─ ad_live_link.zip             # 打包好的 Blender 5.3 插件（直接导入安装）
│  └─ package.py                   # 一键打包脚本：python addon/package.py
├─ cpp/
│  └─ include/adlivelink/
│     └─ client.hpp                # 零第三方依赖 C++20 Header-Only 客户端库
└─ python/
   ├─ pyproject.toml               # 标准 Python 包 (adlivelink)
   └─ adlivelink/                  # 实时客户端、多会话发现与离线 load_blend()
```

---

## 环境要求

- **操作系统**：Windows（使用 Win32 命名共享内存与 Winsock2）
- **Blender**：5.3.0 及以上
- **C++**：支持 C++20 的编译器（如 MSVC 2022/2026）与 CMake ≥ 3.20
- **Python**：3.10 及以上（依赖 `numpy >= 1.24`）

---

## Blender 端插件安装与打包

### 1. 安装插件
1. 打开 Blender，进入 `编辑 -> 偏好设置 -> 插件 -> 从磁盘安装...`。
2. 选择仓库中的 [`addon/ad_live_link.zip`](addon/ad_live_link.zip)。
3. 勾选启用 `System: ADLiveLink`。
4. 启用后可在 3D 视口右侧边栏（按 `N` 键）找到 **`ADLiveLink`** 标签页，查看当前监听端口并按需勾选编辑/雕刻/姿态/其他模式同步。

### 2. 修改源码后重新打包
插件源码位于 [`addon/ad_live_link/`](addon/ad_live_link/)，不依赖任何外部构建框架。修改后在仓库根目录运行：

```bash
python addon/package.py
```

即可重新生成 [`addon/ad_live_link.zip`](addon/ad_live_link.zip)。

---

## 快速上手（C++20）

### 1. CMake 引入
在你的项目 `CMakeLists.txt` 中添加：

```cmake
add_subdirectory(path/to/ADLiveLink)
target_link_libraries(YourApp PRIVATE ADLiveLink::ADLiveLink)
```

### 2. 基础用法

```cpp
#include <adlivelink/client.hpp>
#include <iostream>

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
    client.start(); // 传入端口号可固定连接特定实例，默认 0 为自动发现与故障转移

    // 线程安全读取当前完整场景
    client.read_scene([](const adlivelink::SceneState& scene) {
        std::cout << "Meshes: " << scene.meshes.size()
                  << ", Instances: " << scene.instances.size()
                  << ", Materials: " << scene.materials.size()
                  << ", Lights: " << scene.lights.size() << "\n";
    });

    // 若同时打开了多个 Blender 项目，可随时切换
    // client.switch_next();
    // client.switch_prev();
    // client.switch_to(1);

    client.stop();
}
```

---

## 快速上手（Python）

### 1. 安装包

```bash
# 使用 uv
uv add --path ./ADLiveLink/python

# 或使用 pip
pip install -e ./ADLiveLink/python
```

### 2. 实时连接运行中的 Blender

```python
from adlivelink import LiveLinkClient, discover_sessions

print("当前打开的 Blender 项目:", discover_sessions())

with LiveLinkClient() as client:
    client.wait_for_snapshot(timeout=5.0)
    snap = client.snapshot()
    print(f"Meshes={len(snap.meshes)}, Instances={len(snap.instances)}, Lights={len(snap.lights)}")

    for inst in snap.instances.values():
        mesh = snap.meshes.get(inst.mesh_uuid)
        if mesh is not None:
            print(inst.name, inst.object_type, mesh.positions.shape, mesh.normals.shape, mesh.indices.shape)
```

### 3. 离线读取 `.blend` 文件（同一套数据结构）

无需打开 Blender 界面或手动启用插件，后台无头提取并返回与实时模式完全一致的 `SceneSnapshot`：

```python
from adlivelink import load_blend

snap = load_blend(
    r"D:\path\to\scene.blend",
    blender_exe=r"D:\path\to\blender.exe",
)

for inst in snap.instances.values():
    mesh = snap.meshes[inst.mesh_uuid]
    print(inst.name, inst.object_type, mesh.positions.shape, inst.material_uuids)
```

> 提示：若未显式传入 `blender_exe`，`load_blend()` 会依次尝试读取环境变量 `BLENDER_EXE` / `ADLIVELINK_BLENDER_EXE` 以及系统 `PATH` 中的 `blender`。

---

## 协议与二进制布局

完整的控制事件字段、会话文件格式与共享内存 6 段二进制偏移规范，请参阅 [`protocol/PROTOCOL.md`](protocol/PROTOCOL.md)。
