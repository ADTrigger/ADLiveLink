# ADLiveLink 静态审查报告

- 审查日期：2026-12-25
- 审查范围：`ADLiveLink/` 全量源码（Blender 插件端 `addon/ad_live_link/*`、Python SDK `python/adlivelink/*`、C++20 SDK `cpp/include/adlivelink/client.hpp`、`protocol/PROTOCOL.md`、`README.md`、`CMakeLists.txt`）
- 审查方式：纯静态阅读 + 与工作区本地 Blender C 源码（`Reference/BIKINI/source/blender`）交叉核对 + 本机 Python 3.12 / setuptools 只读验证
- 说明：全程未修改项目任何代码；已排除 `addon/ad_live_link.zip` 过期误报（zip 内 18 个文件与磁盘源码仅 CRLF/LF 换行符差异，内容一致）

---

## 总体判断

整体架构思路（进程隔离 + 双通道 IPC、共享内存零拷贝、按主题订阅与懒提取、跨会话持久 UUID）是合理的，增量提取和发送端签名去重也基本闭环。但存在**四个系统性根因**，衍生出大量高危数据一致性问题：

1. **主线程 timer 无异常兜底**：`_timer_tick` 及 `_process_write_commands` 对多条可抛异常的代码路径没有 `try/except` 隔离，而 Blender 会在 timer 回调抛异常时**自动注销该定时器**。此后插件面板仍显示运行中、TCP 仍接受连接发 `READY`，但同步与回写永久假死（`_timer_registered` 仍为 True）。
2. **“增量基线缓存”被三种冲突职责混用且无客户端维度**：同一组字典同时承担增量广播 diff 基线、`echo=false` 回声抑制缓存、部分/全量快照基线。单客户端的快照请求、订阅变更、默认 `echo=false` 回写都会篡改全局基线，导致**其他无辜客户端永久漏事件**。
3. **邮箱（Mailbox）数据写入与元数据/回收顺序跨线程割裂**：邮箱在主线程立即写入并推进 `seq`，元数据却经异步队列合并（coalescing）发送；且 `MESH_UPDATE` 与 `MESH_VERTICES_UPDATE` 共用同一邮箱序号空间。seqlock 协议赖以成立的“`seq > revision` 说明有等价的新消息紧随其后”假设被多处代码打破，客户端静默丢帧或网格数据错位。
4. **上行共享内存（Client→Blender）缺少“未读槽位保护”**：客户端 ring 写满直接回卷、C++ 扩容直接销毁旧映射，而服务端收到 TCP 命令时**并不立即拷贝共享内存**（只在主线程执行时才读），跨 tick 积压时新数据会覆盖旧数据并被写入 Blender，最终返回 `WRITE_ACK ok=True` 造成静默数据损坏。

---

## 一、高严重度 Bug（潜在崩溃、死锁、静默数据损坏）

### 1. 主线程 timer 可被单条畸形命令永久打停，且面板误报运行中
- 位置：
  - `addon/ad_live_link/runtime.py:1231-1248`
  - `addon/ad_live_link/runtime.py:1427-1428`
  - `addon/ad_live_link/runtime.py:987-1135`
  - `addon/ad_live_link/transport.py:1139-1143`
- 可触发异常且均无外层捕获的具体路径：
  - 客户端发送合法非对象 JSON（如 `[1]\n`）：`transport.py` 原样入队，`command.get("event")` 抛 `AttributeError`。
  - 客户端发送 `"metallic":"abc"`（`float()` 在 `writer.py:176-186` 的 try 外抛 `ValueError`）、`matrix_world` 含非数值（`writer.py:45-49`）、自定义属性传超大整数 `2**40`（`writer.py:38-41` 只捕 `TypeError/ValueError`，漏 `OverflowError`）。
  - 客户端自带伪造的 `"_client_id":"abc"`：`setdefault` 不覆盖，后续 `int(client_id)`（`runtime.py:1189-1192`）抛 `ValueError`（同时伪造他人 `_client_id` 存在发送者身份欺骗）。
  - `_payload_buffer` 不检查负 `offset`（`writer.py:1082-1087`），后续 `np.frombuffer(..., offset=负值)` 抛 `ValueError`。
  - `BufferError`（非 `OSError`）在 `IncomingSharedMemoryCache.release_owner`（`transport.py:170-175`）和 `memory.close()`（`transport.py:276-280`）中均未被捕获。
- 后果：Blender 注销 `_timer_tick`，且无恢复机制（仅 `on_load_post` 会重注册）；抛异常前该批已出队的写命令丢失、客户端收不到 ACK。

### 2. `MESH_UPDATE` 与 `MESH_VERTICES_UPDATE` 共用邮箱导致拓扑更新丢失、顶点与索引长度错位（甚至 C++ 越界读）
- 位置：
  - `addon/ad_live_link/sync_geometry.py:133-156`
  - `addon/ad_live_link/transport.py:567-587`
  - `python/adlivelink/client.py:1303-1304`、`python/adlivelink/client.py:1558-1562`
  - `cpp/include/adlivelink/client.hpp:2701-2705`、`cpp/include/adlivelink/client.hpp:3341-3349`
- 过程：Tick N 拓扑变化提交全量 `MESH_UPDATE`（邮箱 rev=2）；Tick N+1 拓扑不变仅移动顶点，写 `MESH_VERTICES_UPDATE`（同邮箱 rev=4，payload 仅位置）。两种事件 coalesce key 不同不会合并。客户端读 rev=2 发现 `seq=4 > 2` 静默跳过（**两个 SDK 都不触发快照恢复**），随后处理 `MESH_VERTICES_UPDATE`：
  - 若是新网格：客户端 `meshes` 里还没有它，直接忽略（C++ `find` 失败、Python `mesh is None` return），该网格一直不出现。
  - 若顶点数从 500 变为 100：客户端 `positions` 更新为 100 行，而 `indices` 仍是含索引 499 的旧拓扑。C++ 下游按 `indices` 索引 `positions` 会发生**越界内存读取**。

### 3. 邮箱 seqlock 恢复契约的其他失效点与 Python 端恢复缺失
- 位置：
  - `addon/ad_live_link/sync_geometry.py:123-156`
  - `addon/ad_live_link/transport.py:233-239`、`addon/ad_live_link/transport.py:588-607`
  - `python/adlivelink/client.py:1277-1312`
- 三种已核实的静默丢帧场景：
  1. **先 commit 邮箱、后因哈希未变丢弃消息**：雕刻模式 `collect_mesh_payload` 先写邮箱并 `commit()`（seq 递增 2），随后外层才检查 `sculpt_payload_hashes` 发现内容没变而不发消息。客户端拿旧消息 `seq > revision` 丢弃自己，而新 revision 的消息根本不存在。
  2. **写中止（`abort`）把 header seq 写成 0**：旧消息已入队未读时发生一次中止写入，客户端读到 `seq=0 < revision` 静默丢弃，但旧字节已被部分覆盖。
  3. **队列满丢弃非关键事件**：4096 条发布队列满时 `MESH_UPDATE` 可被丢弃，但邮箱可能已被后续写入覆盖。
- 补充：Python `_read_mailbox_slice` 除“打不开映射”外，16 次重试失败、`seq<revision`、`payload_size` 越界**全部不调用 `_request_slice_recovery()`**（C++ 至少对后两者会触发恢复），且 `size` 参数未用于校验返回字节数（`read_image_pixels` 下游 `reshape` 会因此抛异常）。

### 4. Coalescing 原地替换槽位 + 非合并删除事件导致乱序覆盖，产生幽灵/丢失对象
- 位置：`addon/ad_live_link/transport.py:583-611`、`addon/ad_live_link/transport.py:1225-1278`
- 两类可复现乱序：
  - `OBJECT_TRANSFORM`（键 `object_uuid`）先占槽位 1（矩阵 M1）；材质变化发 `INSTANCE_UPDATE` 占槽位 2（矩阵 M2）；随后物体移到 M3 合并进槽位 1。客户端先收 `TRANSFORM(M3)` 再收 `INSTANCE_UPDATE(M2)`，而 `INSTANCE_UPDATE` 会覆盖 `matrix_world`，最终停留在旧矩阵 M2，服务端基线已是 M3 不再重发。
  - `MESH_UPDATE`（可合并）在槽位 1，随后发非合并 `MESH_DELETE` 在尾部，随后 Undo 恢复同名网格的新 `MESH_UPDATE` 又合并进槽位 1。客户端先收新网格再收旧删除（误删存活网格）；且服务端在 `_send_pending` 处理 `MESH_DELETE` 时还会 `mailboxes.release(mesh_uuid)`，把新网格正在复用的邮箱退休，后续客户端读新网格消息时邮箱名字已失效（10 秒后销毁）。

### 5. `SCENE_LOADED` 重复清空邮箱 + 被绑在 `scene_meta` 主题导致旧场景残留
- 位置：
  - `addon/ad_live_link/runtime.py:1481-1484`
  - `addon/ad_live_link/transport.py:1255-1258`、`addon/ad_live_link/transport.py:86`
  - `python/adlivelink/client.py:1587-1599`
- `on_load_post`（主线程）先 `mailboxes.clear()` 再 `publish_scene_snapshot()` 写入新邮箱块；控制线程稍后出队 `SCENE_LOADED` **再次执行 `self.mailboxes.clear()`**，把刚写好的新场景邮箱全部退休，10 秒后即销毁，但服务端基线认为已同步。
- `SCENE_LOADED` 只属于 `scene_meta` 主题，服务端和 Python 客户端本地都按此过滤。只订阅 `render_geometry`/`render_instances` 的客户端在加载新 `.blend` 后，既收不到 `SCENE_LOADED` 清空旧状态，也收不到旧 UUID 的 `*_DELETE`（服务端 reset 已清掉旧基线），**旧场景数据永久残留并与新场景混杂**。

### 6. 上行 32 MiB 写环回卷覆盖与 10s 超时块“打开不存在节返回全零”
- 位置：
  - `python/adlivelink/client.py:636-677`
  - `cpp/include/adlivelink/client.hpp:761-809`
  - `addon/ad_live_link/runtime.py:1163-1165`
  - `addon/ad_live_link/writer.py:1072-1088`
  - `addon/ad_live_link/transport.py:155`
- 两个 SDK 在 <256 KiB 时都直接写 32 MiB 环并无保护地回卷到 `offset=0`（C++ 连 ≥256 KiB 的大写和扩容也全走这个环，扩容时 `ensure_open` 立即 `UnmapViewOfFile`+`CloseHandle` 销毁旧映射，且默认不带 `request_id`，失败后连 ACK 都没有——违反 `PROTOCOL.md §3` 第 76 行规范）。
- 服务端正常路径下只在 `_process_write_commands` 按 16ms 预算逐个执行时才映射读取共享内存；超预算剩余的命令（`runtime.py:1163-1165`）**不调用 `_materialize_deferred_payloads()`** 直接留到下一 tick（与 Python 客户端 `client.py:641` 注释“the add-on copies those out as soon as the command is deferred”不符）。因此突发写入回卷后，Blender 会把后一个物体的顶点写进前一个物体并回 `ok=True`。
- **更严重的零值写入**：Python 大 payload 专用块 10s 未收到 ACK 就关闭释放。若 Blender 主线程卡顿 >10s（渲染/断点），命名 section 在客户端关闭后因句柄归零被销毁；Blender 恢复后用 `mmap.mmap(-1, size, tagname=name)` 打开不存在的 tagname，**Windows 不会报错而是新建一个全零节**，于是把全零顶点坐标写进网格并返回成功 ACK。

### 7. 回写默认 `echo=false` 实为“全局广播抑制”：写入后所有客户端（含自己）快照都不更新
- 位置：
  - `addon/ad_live_link/runtime.py:989-1078`
  - `addon/ad_live_link/sync_geometry.py:49-64`
  - `python/adlivelink/client.py:344-366`
- 协议（`PROTOCOL.md:69/71`）写的是 `suppresses self-echo`，但实现是把新值签名写进全局 `known_materials`/`object_matrices`/`last_world_signature` 或按 mesh 指针全局屏蔽 0.25s。结果是任一客户端默认参数写入后，**其他所有在线客户端也收不到这次变更**；同时 Python SDK 写入成功后不更新本地 `_scene` 也不拉快照，用户按默认参数写完立刻 `snapshot()` 看到的还是旧值。

### 8. `_UUID_INDEX` 全局跨类型索引：返回错类型数据块或把 UUID 永久指向已改号的副本
- 位置：`addon/ad_live_link/writer.py:52-93`、`addon/ad_live_link/uuid_registry.py:56-100`
- `_UUID_INDEX` 混存所有类型对象，`_find_in_collection` 命中缓存后**只测 `as_pointer()`，不校验是否属于传入的 collection，也不校验该对象的 `_live_link_uuid` 是否仍是此 UUID**。
  - 把 Object 的 UUID 传给 `_find_material_by_uuid` 会直接改名这个 Object，随后在 `material.use_nodes` 抛 `AttributeError` 触发第 1 条的 timer 注销。
  - 材质 Shift+D 复制继承 UUID，在 `ensure_unique_uuid` 去重前 `_UUID_INDEX` 已把原 UUID 索引到副本；去重给副本分配新 UUID 后**不更新 `_UUID_INDEX`**，此后原材质的 `WRITE_MATERIAL_DATA` 会静默写进副本。另外 `rebuild_uuid_index` 对重复 UUID“后到覆盖”与 `ensure_unique_uuid`“先到保留”规则相反。

### 9. `WRITE_MESH_VERTICES` 的 `memmove` 绕过脏标记，包围盒/三角剖分/BVH 缓存不失效
- 位置：`addon/ad_live_link/writer.py:241-268`
- 已核对 Blender C 源码：正常 `vertices.foreach_set("co", ...)` 会触发 `rna_MeshVertex_co_set` → `mesh->tag_positions_changed()`；而直接 `ctypes.memmove` 到 `position` 属性缓冲绕过该回调。随后调用的 `mesh.update()`（`rna_Mesh_update`，`rna_mesh_api.cc:198-222`）只把法线缓存标脏，**不会调用 `tag_positions_changed_no_normals()`**（不会 `bounds_cache.tag_dirty()`、`corner_tris_cache.tag_dirty()`、`free_bvh_caches()`）。
- 后果：写入顶点后面板/视锥裁剪/拾取仍用旧包围盒，ngon 三角剖分缓存可能不更新，BVH 不释放；`update_normals=False` 时连法线缓存都不标脏。应改用 `foreach_set("co", ...)` 或保证触发位置变更标记，并评估性能开销。

### 10. C++ `read_scene` 持锁执行用户回调导致自死锁；回调异常或回调内 `stop()` 直接 `std::terminate`
- 位置：
  - `cpp/include/adlivelink/client.hpp:2459-2464`
  - `cpp/include/adlivelink/client.hpp:2484-2515`
  - `cpp/include/adlivelink/client.hpp:1907-1912`
- `read_scene` 持有普通 `std::mutex mutex_` 调用 `fn(scene_)`。回调内再调 `has_capability`/`set_subscriptions`/`read_scene` 会锁重入；调 `stop()` 会在持锁状态下 `thread_.join()`，与正等待 `mutex_` 的接收线程永久互等。
- 整个 3544 行头文件**没有任何 `try/catch`**。三个回调都在接收线程上同步调用：回调抛异常 → 逃逸出 `std::thread` → `std::terminate`；回调内调 `stop()` → `running_` 先置 false 后 `thread_.join()` 自身 → MSVC 抛 `std::system_error` → 未捕获即 terminate。若用户 catch 住该异常，`running_` 已为 false，后续 `~Client()` 中的 `stop()` 直接提前返回不 join，`std::thread` 析构再次触发 `std::terminate`（若在回调中销毁对象还会 use-after-free）。

### 11. Python SDK 安装直接失败：`pyproject.toml` 的 `readme` 指向包目录外（已实测）
- 位置：`python/pyproject.toml:9`
- `readme = "../README.md"`，已用 `uv run --with "setuptools>=68"` 实测 `setuptools.config.expand.read_files` 抛出：
  `distutils.errors.DistutilsOptionError: Cannot access '...python\\../README.md' (or anything outside '...python')`
- 按 README 执行 `pip install ./python` / `uv add --path ./ADLiveLink/python` 在准备元数据阶段即失败。

### 12. Python 离线 `load_blend()` 两个确定 Bug：UUID 引用全面断裂 + 每次非空加载永久泄漏 `scene.bin`（均已实测/核实）
- 位置：
  - `python/adlivelink/loader.py:37-41`、`137`、`242`
  - `python/adlivelink/loader.py:391-424`、`477-478`
- `uid(block)` 在无 `_live_link_uuid` 时生成随机 UUID **但不写回 `block`**。材质表 `mu = uid(mat)` 生成 UUID A，实例 `material_uuids: [uid(s.material)...]` 对同一材质再生成 UUID B → `inst.material_uuids` 全部查不到 `snap.materials`；`object_uuid`、修改器 key、`active_camera_uuid` 同样各生成各的。对任何未启用插件保存过的普通 `.blend`，离线快照交叉引用基本全断。
- `_SceneBinOwner.close()` 在 `__del__` 中执行时，根 `np.memmap`（`scene_bin`）本身仍持有底层 mmap 的 `Py_buffer` 导出引用（CPython 先析构 `__dict__` 再调 `ndarray` 的 dealloc），因此 `mmap.close()` **必抛 `BufferError`**（已在本机 Windows Python 实测）；代码注释以为“之后 `__del__` 会再跑一次”——Python 对每个实例只调一次 `__del__`。实测 `shutil.rmtree` 后目录里残留 `scene.bin` 文件，永久留在 `%TEMP%`（每次可达数百 MB）。

---

## 二、中严重度问题与业务逻辑不符

1. **部分快照污染全局增量基线，波及其他客户端**
   - 位置：`addon/ad_live_link/runtime.py:708-711`、`1283-1295`、`1234-1241`
   - 任一客户端 `REQUEST_SNAPSHOT` 或触发新主题快照，服务端会清全局 `_pending_source_updates`、取消全局 `_undo_diff_pending`（可能正在 80ms 防抖窗口内），并无条件重写 `inst.object_matrices`/`known_instances` 等基线。若该快照不含 `instances` 主题，其他订阅 `render_instances` 的客户端将永久丢失这期间的对象删除/解绑差异。

2. **上行一次性大共享内存块在服务端被长期缓存到客户端断连，句柄与内存线性增长**
   - 位置：`addon/ad_live_link/writer.py:1072-1088`、`addon/ad_live_link/transport.py:139-175`
   - `materialize_payload` 明确区分了 `is_one_off` 临时映射并立即关闭，但正常执行路径 `_payload_buffer` 不走它，直接 `shm_cache.get_mapping` 按 `name` 永久缓存。Python SDK 每次大写都生成唯一名 `-b-<uuid4>` 块并在收到 ACK 后关闭，而服务端仍持有映射视图和句柄钉住内核 section，直到客户端断开才释放。

3. **`MESH_VERTICES_UPDATE` 在 EDIT/SCULPT/POSE 模式下只发位置，不发法线/UV/锐边，UV 编辑被静默丢弃**
   - 位置：`addon/ad_live_link/sync_geometry.py:229-267`、`python/adlivelink/client.py:1556-1563`、`cpp/include/adlivelink/client.hpp:3341-3347`
   - 拓扑不变时只推 `positions`，两个 SDK 只更新 `positions` 不更新 `normals`（下游渲染器若复用非空 normals 会一直用旧法线渲染，雕刻/变形明暗失真）。
   - EDIT 模式下默认 UV 层 `"UVMap"` 被 `_has_user_mesh_attributes` 排除，导致在 UV 编辑器里移动 `"UVMap"` 或切换 Mark Sharp/Shade Smooth 时既不改拓扑也不走全量更新，**修改完全不推送给客户端**（其他名字的 UV 层反而会被当用户属性禁用快路径，逻辑不一致）。

4. **`:eval` 网格回写映射错误**
   - 位置：`addon/ad_live_link/writer.py:108-116`、`addon/ad_live_link/extractor.py:683-694`
   - 服务端给带修改器/Shape Keys 的 MESH 及 CURVE/FONT 等对象发的 `mesh_uuid` 是 `<obj_uuid>:eval`。回写时 CURVE 等非 MESH 类型直接报 `Mesh not found`；带 Shape Keys/不变顶点数修改器的对象会把已求值顶点写进原始基网格 `obj.data`（污染 rest mesh）；带 Subdivision 的永远因顶点数不符被拒绝。

5. **增量删除只靠 `len()` 变化检测：同批“删一增一”漏发 `*_DELETE`**
   - 位置：`addon/ad_live_link/sync_instances.py:492-502`
   - 同一 flush 间隔内删除一个材质并新建一个材质，`len(bpy.data.materials)` 不变，走定向分支只发 `MATERIAL_UPDATE` 不发 `MATERIAL_DELETE`，客户端残留幽灵材质（light/image/armature/scene object 同理），需等偶然的全量同步自愈。

6. **MESH 对象重命名不会增量推送**
   - 位置：`addon/ad_live_link/runtime.py:695-699`、`addon/ad_live_link/sync_instances.py:341-345`
   - `INSTANCE_UPDATE` 仅在新建/换网格/换材质时发（纯改名不在条件内），而 `SCENE_OBJECT_UPDATE` 又跳过网格实例，导致重命名在下次全量快照前客户端不可见。

7. **写回非原子且部分接口存在明显错误返回值/参数忽略**
   - 位置：`addon/ad_live_link/writer.py:150-198`、`338-353`、`761-768`、`630-680`、`addon/ad_live_link/view_state.py:176-209`
   - `apply_material_write` 先改 `name`/`diffuse_color`/`use_nodes`，若最后 `custom_properties` 失败直接 `return False` 并跳过 `material.update_tag()`；`apply_modifier_write` 在 `ADD` 参数失败时不回滚新建的修改器。
   - `WRITE_MESH_DATA` 在参数校验前先 `bpy.data.meshes.new` 并登记 UUID，校验失败留下绑定该 UUID 的空孤儿网格。回滚备份只存顶点/面/材质索引/UV，不存自定义法线、平滑、顶点权重、颜色属性（与 `PROTOCOL.md:75`“restores previous geometry”承诺不符）。
   - `apply_custom_properties_write` 对 `target_type=="SCENE"` 忽略传入 `uuid`，永远写当前活动场景。
   - `apply_world_write` 在 `world.use_nodes=False` 时静默忽略 `strength` 和 `environment_texture` 却返回 `ok=True`。
   - `apply_view_state_write` 在无视口时先把场景相机矩阵移好，再返回 `False, "No 3D viewport"`。

8. **`WRITE_RNA_PROPERTY` 可篡改 `_live_link_uuid`；UUID 分配遗漏 Text/Collection 且新建不查重**
   - 位置：`addon/ad_live_link/writer.py:1003-1018`、`addon/ad_live_link/uuid_registry.py:38-53`、`addon/ad_live_link/writer.py:1115-1124`
   - `WRITE_RNA_PROPERTY` 直接 `container[key] = value` 无保留键检查，传 `data_path='["_live_link_uuid"]'` 即可绕过 `_apply_custom_properties` 的保护篡改 UUID。
   - `_all_data_blocks()` 漏掉 `bpy.data.texts` 和 `bpy.data.collections`（但 `data_block_kind` 又支持它们）。
   - `apply_text_block_write` 按新 `text_uuid` 找不到时回退按 `name` 匹配已有 Text 并覆盖其内容。

9. **正交视图 `ortho_scale` 提取与回写公式均错且互不往返一致（已核对 Blender C 源码）**
   - 位置：`addon/ad_live_link/view_state.py:226-231`、`290-321`
   - Blender `BKE_camera_params_from_view3d` 公式为 `ortho_scale = view_distance * sensor_size / lens`（默认 `lens=50, sensor=36` 时 `ortho_scale ≈ 1.389 * view_distance`）。提取端直接令 `ortho_scale = view_distance`；回写端令 `view_distance = 0.5 * ortho_scale`。写 10 再读回变成 5，真实正交缩放约为请求值的 0.36 倍。自由视角 FOV 还硬编码 `sensor_width=36`，竖向画幅拟合时不准（`projection_matrix` 本身是对的）。

10. **自定义属性读写闭环多处断裂**
    - 位置：`addon/ad_live_link/extractor.py:37-61`、`addon/ad_live_link/writer.py:1177-1188`、`python/adlivelink/client.py:771-857`、`python/adlivelink/types.py:193-210`
    - 灯光/世界不支持 `custom_properties` 返回（`collect_light_update`/`collect_world_update` 无此字段），签名也不含它，但 SDK 的 `write_light`/`write_world` 却接受 `custom_properties` —— 写进去永远读不回来。
    - `WRITE_BINARY_BLOB` 存为 bytes 类型 IDProperty 后，`_to_json_compatible` 不识别 `bytes` 返回 `None` 被静默丢弃；走 `<key>__b64` 回退时又把 base64 当普通字符串属性推送。`bool` 自定义属性经 IDProperty 读回变成 `int`（0/1）。所有以 `_` 开头的用户合法自定义键被一刀切过滤。

11. **Python `wait_for_snapshot()` 条件错误：重连/切场景后立即返回空场景，首次连接也可能提前返回半成品**
    - 位置：`python/adlivelink/client.py:1168-1179`、`2001`、`2058-2062`
    - 判定条件为 `self._connected and self._scene.revision > 0`：TCP 一 connect 就 `_connected=True`，而 `SCENE_UPDATE`/`VIEW_UPDATE` 任一到达都会把 `revision` 变成 1（服务端快照是先发 meta/view 后发 mesh）。断线/`SCENE_LOADED` 重置 `_scene` 时 `revision` 还递增（恒 ≥1），导致重连后瞬间“等到快照”，实际 `snapshot()` 全空。

12. **Python SDK 回调在唯一接收线程同步执行，存在自锁、自 join 杀线程、重启失效三重缺陷**
    - 位置：`python/adlivelink/client.py:227-244`、`1230-1233`、`2035-2067`
    - 回调里调 `read_image_pixels()`/`wait_for_ack()` 会等满超时（解 ACK 的代码就在被阻塞的这个线程上）。
    - 回调里调 `stop()`：`join(timeout=2.0)` 当前线程抛 `RuntimeError`（不在捕获列表里）→ 接收线程死亡，且 `_close_write_shm()` 未执行；主线程再调 `stop()` 因 `_running` 已为 False 直接返回，32 MiB 写共享内存泄漏。
    - 普通回调异常杀死接收线程后 `_running` 仍为 True，调用 `start()` 直接返回无法重启；若回调只是慢（主线程 join 超时 2s 后照常置 `_thread=None`），再 `start()` 会出现两个接收线程并发改状态。

13. **`read_rna_property()` 默认不带 `request_id`，服务端因此不发 ACK，永远读不到值**
    - 位置：`python/adlivelink/client.py:479-496`、`addon/ad_live_link/runtime.py:943-945`
    - docstring 宣称“the value comes back in WriteAck.result”，但默认 `request_id=None` 且不自动补，返回 `True` 后服务端直接 `return` 不发 `WRITE_ACK`。同类 `read_image_pixels` 会自动生成 UUID 并阻塞等待，接口体验与可用性割裂。

14. **Python 多会话切换不具粘滞性 + 无 `READY` 握手超时**
    - 位置：`python/adlivelink/client.py:1982-2066`
    - `switch_next()` 切到会话 B 后若发生非主动断线，`finally` 里把 `preferred_pid=0`，重连选择逻辑回退到 `sessions[0]`（即另一个 Blender 项目 A），客户端在用户不知情的情况下把项目 B 的数据换成项目 A。
    - TCP connect 成功即 `_connected=True`，若端口被残留会话文件指向的非 Blender 进程占用且不发 `READY`，会永远卡在 `connected=True` 的空场景状态，不触发故障转移。

15. **`set_subscriptions()` 公共 API 不补快照也不清退订状态**
    - 位置：`python/adlivelink/client.py:263-283`、`addon/ad_live_link/runtime.py:1206-1216`
    - READY 重放订阅时会接着发 `REQUEST_SNAPSHOT`，但运行中调 `set_subscriptions()` 不发。而服务端的 `newly_activated` 是按**所有在线客户端的全局并集**计算的（其他客户端已订阅或握手宽限期内默认 ALL_TOPICS 时集合为空），所以运行时新增订阅几何主题可能收不到存量网格，只能收到后续增量；退订的旧数据也继续留在 `_scene` 里。

16. **C++ 写接口把原始 JSON 字符串直接拼进 JSONL 不做换行处理**
    - 位置：`cpp/include/adlivelink/client.hpp:2042-2044`、`2274-2278`、`2341-2346`
    - `custom_properties_json` 等约 10 处写接口直接 `oss << raw_json`，用户若传多行格式化 JSON（如 `dump(indent=2)`），裸 `\n` 会把一条命令切成多段残缺 JSON，被 Blender `except json.JSONDecodeError: continue` 静默丢弃。C++ 函数返回 `true` 且无 ACK。讽刺的是 `send_app_message` 专门调了 `strip_json_newlines`，这 10 处全漏了。

17. **C++ 字符串解析缺陷与手写 JSON 解析器边界问题**
    - 位置：`cpp/include/adlivelink/client.hpp:1238-1244`、`683-691`、`1547-1593`、`3247-3248`
    - `parse_modifiers_array` 的 4 个字符串字段未调 `json_unescape`：服务端 `json.dumps` 默认 `ensure_ascii=True`，中文修改器名变成字面 `\u4fee...`、引号残留 `\"`。用户拿该名字调 `write_modifier` 移除/更新时二次转义导致 Blender 找不到修改器。
    - `json_unescape` 不支持 UTF-16 代理对：emoji/CJK 扩展 B 汉字被编码成 6 字节非法 CESU-8（影响 `filepath`/`blend_name` 等）；非法 `\uZZZZ` 注入 NUL 字节。
    - `parse_json_object` 返回 `void`，遇到非法格式直接半截 `return`；`process_message_batch` 只看 `msg.event` 非空就按残缺默认值更新场景（如 `WORLD_UPDATE`/`UI_CONTEXT_UPDATE` 会被默认值覆盖）。对未知嵌套对象无深度上限递归合并进同一个扁平 `msg`，既有栈溢出风险又会跨层污染同名字段；顶层 `offset/size` 与 `shared_memory.offset/size` 共用同一成员（负 `offset` 转 `size_t` 越界 `memcpy` 崩溃风险）。
    - 共享内存读取未按 `READY.shared_memory_size` 约束映射，非 mailbox 独立块分支不校验 `offset + size` 边界。

18. **C++ socket 发送无限期阻塞无超时、持有 `send_mutex_`**
    - 位置：`cpp/include/adlivelink/client.hpp:2624-2636`、`3440-3447`
    - 只设了 `SO_RCVTIMEO` 未设 `SO_SNDTIMEO` 或发送超时。Blender 卡死 TCP 窗口满时，任一 `write_*` 在 `send()` 内永久阻塞并持有 `send_mutex_`，进而卡死其他写线程、接收线程断线清理（`client.hpp:3484` 也要抢 `send_mutex_`），导致 `stop()` 永久挂起。另外 `socket()` 创建失败直接 `return` 退出接收线程且 `running_` 仍为 true，无法 `start()` 恢复。

19. **C++ `clear_scene()` 清理不完整、无意义的会话切换**
    - 位置：`cpp/include/adlivelink/client.hpp:467-492`、`3403-3459`
    - `clear_scene()` 未重置 `view`（相机矩阵/投影矩阵）与顶层 `frame`（出现 `scene.frame=150` 但 `scene_info.frame_current=1`），断线/切会话/订阅不含 viewport 时旧相机残留；`capabilities` 也未清空。
    - 仅 1 个会话时 `switch_next()` 或 `switch_to(999)` 越界仍会先断开 TCP、清空场景再重连同一会话（先断后判）。

20. **C++ 公共 `read_shared_memory_mailbox` 允许 `seq > expected_rev`**
    - 位置：`cpp/include/adlivelink/client.hpp:2391-2425`
    - 与主路径及 Python 端相反，不拒绝更新的 `seq`。两个线程并发对同一图片调 `READ_IMAGE_PIXELS`（服务端复用 `image:<uuid>` 同一邮箱块），第一次请求会把第二次的图像像素按第一次的宽高截出来返回，数据张冠李戴。

---

## 三、性能低下的实现

1. **`foreach_get`/`foreach_set` 因 `PROP_UNSIGNED` 类型不匹配退化为逐元素 Python 循环（已对照 Blender C 源码证实）**
   - 位置：`addon/ad_live_link/extractor.py:351-353`、`419-432`、`addon/ad_live_link/sync_geometry.py:164-168`、`addon/ad_live_link/writer.py:281-288`
   - 已核对 `bpy_rna.cc:6073-6103` `foreach_compat_buffer`：`PROP_RAW_INT` 在 `attr_signed=false`（`material_index`、`vertex_index`、`loop_start` 均为 `PROP_UNSIGNED`）时要求 buffer format 为 `'I'`（uint32），而代码传的是 `np.int32`/`array("i")`（格式 `'i'`）。于是 10 万三角形网格每次提取都走 Python 逐元素 `PyLong_FromLong` + `PySequence_SetItem` 回退，比 C 内存拷贝慢几个数量级。`BOOLEAN`/`INT8` 属性传 `int32` 同理（要 `'?'`/`'b'`）。

2. **网格邮箱映射缓存是 FIFO 冒充 LRU，>128 个网格时 100% 抖动（Python 与 C++ 同病）**
   - 位置：`python/adlivelink/client.py:1246-1265`、`cpp/include/adlivelink/client.hpp:2653-2662`
   - 命中缓存不更新插入位置，超出 128 个淘汰最老插入项。场景有 200 个网格按稳定顺序每帧更新时，第 129 个挤掉第 1 个、第 130 个挤掉第 2 个……下一帧第 1 个再次 miss，形成经典循环扫描 FIFO 抖动，导致**每帧每个网格都做一次 `OpenFileMapping`/`mmap` 系统调用**。
   - 另外 C++ 在 `MESH_DELETE`/`SCENE_LOADED` 不清理对应 mailbox 缓存，服务端 10 秒后销毁块了客户端还持有映射（最多 128 个退役块驻留内存）。

3. **每次网格下行双重全量内存拷贝 + 临时大对象分配**
   - 位置：`python/adlivelink/client.py:1307`、`1425-1506`、`cpp/include/adlivelink/client.hpp:2781-2795`
   - Python：先 `bytes(memoryview(...))` 整块复制几 MB~几十 MB，随后各段 `np.frombuffer(...).copy()` 再复制一次；同时存在两份完整网格内存。C++ `decode_mesh_update` 同样先 `raw` 整块拷贝再逐段拷进 `MeshData` 向量。seqlock 本身支持在稳定窗口内直接分段拷入目标数组，完全可省掉中间整块拷贝。C++ 上行 `write_mesh_data` 也先拼 `packed` vector 再 memcpy 进共享内存，多一次全量分配与拷贝。

4. **增量签名比较“省了网络但没省 CPU”：主线程反复全量 RNA 反射与 `json.dumps`**
   - 位置：`addon/ad_live_link/runtime.py:403-404`、`793-816`、`1364-1379`、`addon/ad_live_link/sync_instances.py:162-194`、`addon/ad_live_link/sync_geometry.py:104-122`
   - 任何 Object depsgraph 更新（含纯位移）都把 `dirty_modifiers` 标脏，导致对整个修改器列表做 `bl_rna.properties` 全属性反射收集后再 `json.dumps` 比对签名，绕过了 `modifier_quick_signature` 预筛选。
   - `_structure_dirty` 触发时（每 0.15s）对所有材质/灯光/骨架/修改器做**非定向全量遍历提取 + 签名**而非只处理 dirty 项；骨架签名对全部骨骼 16 浮点矩阵 `json.dumps`（材质明明用了 tuple 签名）。
   - `sync_scene_info` 每 0.1s 无条件全量提取场景元数据与自定义属性算签名，即便场景完全静止。
   - `check_unchanged=True` 分支仍完整跑一遍 `collect_mesh_update` 提取全部几何并 CRC32 再对比，未变化时只省网络不省主线程最贵的提取开销。
   - 同一网格 payload 先调 `mesh_update_byte_size` 再调 `_mesh_binary`，两套函数内部对 UV 层/颜色属性/通用属性/切线条件做**两套平行重复扫描**（长期维护改一处漏一处还会引发写共享内存长度不一致）。

5. **顶点权重纯 Python 双层循环 + 多次字节拼接拷贝**
   - 位置：`addon/ad_live_link/extractor.py:161-183`
   - `for v in mesh.vertices: for g in v.groups:` 每顶点创建 RNA 包装器并访问属性（10 万顶点数十万次 Python 属性访问），随后 3 份 `.tobytes()` 再拼接，最终拷入共享内存共 4 次内存复制。

6. **客户端请求快照在新客户端接入时连续做两次全量重提取，且向所有客户端广播快照**
   - 位置：`addon/ad_live_link/runtime.py:1213-1216`、`1283-1300`、`addon/ad_live_link/sync_geometry.py:373-380`
   - Python/C++ 客户端在 READY 后都连发 `SET_SUBSCRIPTIONS` 与 `REQUEST_SNAPSHOT`：若两条落在不同 timer tick（tick 间隔 4ms，TCP 分包很常见），会触发两次 `full_snapshot=True`（不查哈希强制重写所有邮箱并全量上传）。
   - 且 `publish_scene_snapshot` 通过 `control.publish` **广播**给所有订阅了这些主题的客户端，而非定向发给请求方——一个客户端重连/拉快照，全场其他客户端被迫重新处理一遍全场景几何。

7. **`timer_tick` 排空非写命令队列无时间预算，且文本输入期间全面停摆**
   - 位置：`addon/ad_live_link/runtime.py:1231-1260`
   - 与写命令的 16ms 预算不同，非写命令 `while command is not None` 无上限排空 512 条队列，其中 `APP_MESSAGE` 同步执行第三方插件回调，洪峰时单次 tick 可冻结 Blender UI 数秒。
   - 只要用户焦点停留在任意文本输入框（普通英文输入也算），`timer_tick` 直接 `return 0.05`，快照、回写、场景同步**全部无限期暂停且无最长等待时间**。

8. **C++ 接收 JSONL 切行 O(N²) 重扫且无单行大小上限**
   - 位置：`cpp/include/adlivelink/client.hpp:3466-3479`
   - 大消息（如 `read_image_pixels` 内联 base64、大 `APP_MESSAGE`）未收到 `\n` 前，每次 64 KiB `recv` 都从 `pending` 的 0 位置重新 `find('\n')`。32 MiB 单行会产生约 8 GiB 的无效扫描，且 `pending` 无最大字节上限（Python 与服务端都有 4 MiB 上限，C++ 接收端没有）。此外 Python `write_text_block`（`python/adlivelink/client.py:403-424`）明明服务端支持共享内存传输，却全量内联 JSON，超 4 MiB 直接触发服务端断连，且超限 ACK 不带 `request_id` 导致 `wait_for_ack` 只能等超时。

---

## 四、架构不合理（结构性根因）

1. **全局单例基线 + 跨职责混用，缺乏客户端维度的状态机**
   - 位置：`addon/ad_live_link/runtime.py:989-1088`（直接读写 syncer 私有字典如 `inst.known_materials`、`inst.object_matrices`）。
   - 增量广播的 diff 基线、回声抑制缓存、快照请求参数全部挂在 `LiveLinkRuntime` 全局字段（`_snapshot_pending`、`_pending_snapshot_topics`、`_undo_diff_pending`）上。只要有一个客户端请求部分快照或修改订阅，状态就被全局改写。合理做法：解耦“增量状态同步器”与“按客户端定向快照/订阅会话”，快照不应修改增量 diff 基线，回声抑制应按 `(client_id, resource)` 定向或基于 `request_id` 处理。

2. **邮箱所有权、写入、发送与回收分散在主线程与控制线程两侧，无统一顺序保证**
   - 位置：`addon/ad_live_link/transport.py:327-355`、`1225-1278`
   - `begin_write` 锁内只改 seq 为奇数，随后在锁外填数据并 `commit`；邮箱释放/清空却在控制线程 `_send_pending` 出队消息时触发（甚至新建块 `revision==0` 时立即 close，若主线程正在 `begin_write` 锁外填该新块，会撞上 `BufferError` 并丢失本批剩余全部已出队消息，见第一节第 1 条）。同时 mesh 数据 payload 路径存在“`collect_mesh_payload` 直写 mailbox”和“`_send_pending` 里 `payload` 非空时再次 `mailboxes.write`”两条写入路径并存。
   - 主 ring 也在主线程（`send_to_client` 定向直投 `APP_MESSAGE`）和控制线程（`_send_pending` 广播）两处并发复用；`APP_MESSAGE` 在 ring 上发生回卷覆盖时，客户端恢复策略竟然是 `request_snapshot()`（`python/adlivelink/client.py:1351-1366`），但瞬态消息无法靠场景快照补回，只会白白触发一次全场景同步。

3. **C++ SDK 单头文件上帝类与手写 JSON 解析器**
   - 位置：`cpp/include/adlivelink/client.hpp:1-3544`
   - 3544 行单头文件内聚了手写 JSON 解析器、TCP、会话发现、写环、邮箱池、12 段网格二进制解包、场景状态机等全部职责，`Client` 单类约 1650 行。手写 JSON 解析靠字符串 key 长链 if-else 与裸指针步进，是大量解析边界 Bug（半段解析、代理对、转义遗漏）的温床；应补全标准兼容的严格 JSON 解析测试或隔离解析模块。头文件还漏了 `#include <cstdio>`（用 `std::snprintf`）和 `<iterator>`（用 `istreambuf_iterator`），靠 MSVC 传递包含勉强通过。

4. **回写错误处理与事务语义缺失**
   - 位置：`addon/ad_live_link/writer.py`（多处写函数）
   - 大量 `apply_*` 直接修改 `bpy.data` 后再校验后续字段，失败时不回滚也不触发 `update_tag()`，返回 `ok=False` 但场景已处于半修改状态；与之相对 `apply_mesh_data_write` 用“不完整快照”做假回滚。缺乏统一的“先完整校验输入 → 再执行 → 失败恢复/标记脏”模板。

5. **协议、README 与能力宣告不一致**
   - 位置：`README.md:24-28`、`protocol/PROTOCOL.md:28-31`、`addon/ad_live_link/runtime.py:252-259`、`addon/ad_live_link/extractor.py:398-415`
   - README 称“6 个主题”但漏列 `ui_context`（实际是把 `all` 简写算成了主题）；称 `capabilities` 只有 `["app_message","subscriptions"]`，实际有 6 项。Python 客户端 `has_capability("mesh_attributes")` 返回 True 却不解析第 10–12 段（`prim_quads`/`tangents`/`generic_attributes`）。
   - `calc_tangents` 抛 `RuntimeError` 时 `has_tangents=False` 但 `tangents_bytes` 仍保留 `L*16` 并在二进制流中写入该段占位数据（C++ 因无条件 `off += tangents_bytes` 恰好不错位，但按 `PROTOCOL.md §4`“`has_tangents == true` 才有该段”实现的第三方客户端会把后续 `generic_attributes` 全部读错位）；异常分支还漏调 `mesh.free_tangents()`。
   - `vertex_weights` CSR 的 `N` 为奇数时，段尾偏移 ≡ 2 (mod 4)，导致紧随其后的 `prim_quads`/`generic_attributes` 起始地址违反规范承诺的 4 字节对齐。
   - `extractor.py` 在有 `CORNER` 通用属性时也输出 `triangle_loops`（规范只写了 UV 和 CORNER 颜色属性）。
   - 场景 `frame_count` 按 `frame_step` 步进计算，但 `duration_seconds` 用 `span_frames / fps` 忽略 `frame_step` 与预览区间，两者自相矛盾（`addon/ad_live_link/extractor.py:1007-1009`）。

---

## 五、其他较低严重度问题（简列）

- **ctypes 未声明 `restype`/`argtypes` 导致 64 位句柄/指针截断**：`addon/ad_live_link/session_registry.py:29-40`、`runtime.py:135-137`。`OpenProcess` 返回值被当作 32 位 `int`，符号扩展后传给 `GetExitCodeProcess` 可能失败从而**误删存活 Blender 实例的会话文件**；`ImmGetContext` 截断后的句柄传给 `ImmReleaseContext` 导致引用泄漏。
- **`start()` 中途异常留下半初始化状态**：`addon/ad_live_link/runtime.py:218-268`。`L241` 已设 `_registered=True` 并挂上 handlers，若后续 `publish_scene_snapshot()` 抛异常，`_timer_tick` 永远不会注册。
- **`READ_IMAGE_PIXELS` 并发同图读取互相顶掉 & 邮箱块常驻**：服务端按 `image:<uuid>` 复用同一邮箱，同图并发请求时先发 ACK 的读取会因 `seq > revision` 假失败；这些 `image:` 邮箱只在 `MESH_DELETE`（传 mesh_uuid）或 `SCENE_LOADED` 时释放，读过的每张图片常驻一块邮箱内存直到场景切换。
- **Python `snapshot()` 是浅拷贝但接收线程原地改共享对象**：`python/adlivelink/client.py:1181-1208`。已返回的旧 `snap.scene_info.frame_current`、`mesh.positions` 会被后续帧静默改掉（`snap.frame` 与 `snap.scene_info.frame_current` 自相矛盾），调用方原地改数组也会污染 SDK 内部状态。
- **跨线程关闭 mmap 漏捕 `BufferError`/`ValueError`**：`python/adlivelink/client.py:1220-1228`。`stop()` 或断线清理与 `read_image_pixels` 并发时，对端关闭 `view` 使 `struct.unpack_from` 抛 `ValueError` 或 `close()` 抛 `BufferError` 直接穿透到用户线程。
- **显式相同 `request_id` 串扰与断线残留 `_acks`**：`python/adlivelink/client.py:644-656`。重复传入同一 `request_id` 会立即关闭上一笔尚未消费的大写 blob，且 `_acks` 单值覆盖、断线不清空，重连后可能弹出上一会话的旧 ACK。
- **几何缓存字典清理不一致**：`addon/ad_live_link/sync_geometry.py:388-394`。`prune_stale_meshes` 与 `clear_caches` 不清 `mesh_mat_hashes` 和 `sculpt_payload_hashes`，长期删建网格会缓慢泄漏键值并跨场景残留。
- **离线加载与实时快照多处不一致（违背 README“完全一致”承诺）**：`python/adlivelink/loader.py` 不产出 `images`/`armatures`/材质 `textures`/`uv_layers`/`active_uv_layer`/`vertex_weights`；世界为 None 时因 `types.py` 的 `default_factory=WorldData` 返回一个假的默认世界；离线 `use_nodes` 用 `nt is not None` 忽略开关；法线离线用顶点法线而实时用逐角法线；`projection_matrix` 恒 None、FOV 未考虑 `sensor_fit`。
- **其他小项**：
  - `OBJECT_DELETE` 删了 `modifiers` 却没递增 `modifier_revision`；`FRAME_CHANGE` 改了 `frame_current` 却没递增 `scene_info_revision`（C++ 细粒度缓存失效漏更新）。
  - C++ `ostringstream` 默认 6 位有效数字损失 float32 矩阵精度（需 9 位），且数字解析/格式化受全局 locale 影响（德语小数点逗号导致 JSON 解析截断）；`read_json_mat4` 第 16 个元素非数字时 `idx` 先自增导致返回成功。
  - 面板把 ≥5 个主题显示为 `"all"`，实际基础主题有 6 个（`addon/ad_live_link/panel.py:212-215`）。
  - `WRITE_OBJECT_TRANSFORM` 的 `material_uuids` 直接改共享 `obj.data.materials` 槽位（Alt+D 共享网格时误改所有关联对象），且不校验列表长度（`addon/ad_live_link/writer.py:506-515`）。
  - 协议文档与实现还有漂移：§2 表内写 `offset, size, slot`（实现已改为 `name/total_size/mailbox/revision`）、`WORLD_CLEARED` 行说明填错列、`triangle_loops` 触发条件漏说 CORNER 通用属性、INT8 类型未列。

---

## 六、建议修复优先级

1. **第一梯队（阻断运行或静默毁坏场景数据）**
   - 修 `python/pyproject.toml` 的 `readme`（复制到 `python/` 内或改为动态说明文本）。
   - 给 `_timer_tick` 及 `_process_write_commands` 加逐命令 `try/except Exception` 兜底与错误 ACK，且永不向 timer 外抛出未捕获异常；`json.loads` 非 dict 直接丢弃；`_client_id` 强制覆盖防伪造。
   - 修复上行共享内存暂存契约：服务端收到写命令入队前（或 `_process_write_commands` 预算截断时）一律 `materialize_payload` 拷贝出来；客户端对 ring 未确认区间防回卷覆盖；C++ 按协议 ≥256 KiB 走 `stage_write_blob` 独立块并强制生成 `request_id`；修复 `_payload_buffer` 一次性块映射泄漏。
   - 修复 `MESH_UPDATE`/`MESH_VERTICES_UPDATE` 邮箱隔离（不同 layout epoch 或独立 key，仅在确认拓扑未变且旧全量消息已消费时走快路径），客户端对 `seq` 不匹配、`MESH_VERTICES_UPDATE` 顶点数与已有 `positions` 不符时主动请求定向快照恢复。
   - 修 `WRITE_MESH_VERTICES` 的 `tag_positions_changed` 缓存失效问题（改用 `foreach_set` 或正确的 attribute 写入方式）。
   - 修离线 `loader.py` 的 `uid` 写回/缓存与 `_SceneBinOwner` 释放逻辑（不依赖 `__del__` 链，例如不挂根 memmap 或显式管理生命周期 / 使用 `weakref` 在视图释放后清理）。

2. **第二梯队（多客户端一致性、死锁与状态准确性）**
   - 解耦增量基线与快照/`echo` 抑制（或短期先在文档明确 `echo=false` 的全局语义，并让 SDK 在 `echo=false` 写入成功后主动更新本地或拉快照）；隔离 `SCENE_LOADED` 清理与主题过滤（所有场景相关订阅都应收到清空通知）；修复 coalescing 同实体跨类型/删除乱序；删除 `SCENE_LOADED` 在 `_send_pending` 的二次 `mailboxes.clear()`。
   - C++ 回调加 `try/catch(...)` 隔离、禁止回调内 `stop()`/join 自身、`read_scene` 改为短锁或拷贝指针不在持锁时跑用户代码、上行发送加超时。
   - 修 `_find_in_collection` 跨类型 `_UUID_INDEX` 校验（缓存命中必须同时校验 `isinstance` 与当前 `UUID_PROPERTY`）和 C++ `parse_modifiers_array` 的 `json_unescape`、原始 JSON 参数换行剥离、`json_unescape` 代理对支持。
   - 修 Python `wait_for_snapshot`（引入快照批次完成标记而非 `revision>0`）、回调线程模型（异步派发或禁止阻塞调用并做防自 join 保护）、`read_rna_property` 默认生成 `request_id`。

3. **第三梯队（性能与细节）**
   - 把 `material_index` 等 `PROP_UNSIGNED` 的 buffer 改成 `np.uint32`/`array("I")`（单此一项即可消除大网格 `foreach_get` 的百倍 Python 循环开销）；把邮箱缓存改为真正的 LRU（`OrderedDict.move_to_end`）并在 `MESH_DELETE`/`SCENE_LOADED` 时清理；消除网格解包双重拷贝；用 tuple 签名替代 `json.dumps` 并对纯 transform 更新避免全量修改器 RNA 反射。

---

## 复核更正与当前仍成立的问题（2026-12-28）

对照当前工作区源码复核后，以下初次审查结论已经过时，应从缺陷清单中撤销：

- **Timer 顶层异常会导致永久停摆**：`runtime.py` 的 `_timer_tick()` 现已捕获 `runtime.timer_tick()` 抛出的异常并返回重试间隔，不能再断言 Blender timer 会因这些异常直接注销。命令循环内也有异常捕获并向写命令发送失败 ACK。逐命令容错和状态恢复仍可继续评估，但初次报告所述的“单条异常直接永久打停 timer”不成立。
- **Python 邮箱读取失败完全不触发恢复**：`client.py` 当前在邮箱映射失败、序号不匹配、payload 长度异常及重试耗尽等分支调用 `_request_slice_recovery()`。初次报告第 3 条中关于 Python 端恢复缺失的结论不成立。
- **`SCENE_LOADED` 只发给 `scene_meta` 订阅者**：`transport.py` 在发送批次过滤中对 `SCENE_LOADED` 使用 `topics & SCENE_TOPICS`，任意场景主题订阅者都可收到该事件。初次报告第 5 条的主题过滤结论不成立。
- **Python SDK 的 `pyproject.toml` README 路径越出包目录**：当前配置为 `readme = "README.md"`，初次报告第 11 条的路径错误结论已过时。
- **离线加载临时目录依赖有缺陷的 `__del__` 链**：当前 loader 使用 `weakref.finalize(scene_bin, _cleanup_temp_dir, tmp_dir)` 延迟清理，初次报告第 12 条关于每次加载必然永久泄漏临时文件的结论不成立。

以下问题经复核仍可从当前代码确认：

1. **邮箱序号超前时仍可能静默跳过全量网格消息**：`sync_geometry.py` 为网格更新和顶点快路径写入同一 mesh mailbox；两类事件分别排队时，较早事件读取时若 mailbox 已被后续写入推进，Python `_read_mailbox_slice()` 会把 `seq > revision` 作为“被更新消息覆盖”直接返回 `None`，此分支不触发恢复。后续 `MESH_VERTICES_UPDATE` 仅更新已有 mesh 的位置数据，新网格缺少初始拓扑时仍会被忽略。拓扑变化与全量消息尚未送达时的交错需要隔离 revision/layout 或触发定向恢复。
2. **离线 `uid()` 对无持久 UUID 的 datablock 仍只在进程内缓存随机 ID**：loader.py 的 headless 脚本读取 `block.get(UUID_PROP)`，缺失时只写入 `_uid_cache`，并未写回 datablock。该缓存保证同一 pointer 在单次提取中的重复调用稳定，但导出结果不具备跨次加载稳定性。因此旧报告所称“同一 datablock 在一次运行中每次调用都随机、引用全面断裂”表述过度，应该改为“UUID 不持久化，重复离线加载同一文件可能生成不同 UUID”。
3. **`wait_for_snapshot()` 的完成判定仍需验证**：当前实现检查 `_has_snapshot_data`，已不是旧报告中的 `revision > 0` 条件。需核对该标志在连接、订阅更新、场景切换与部分主题快照时的置位/清除是否代表完整快照批次，旧报告关于“revision 恒大于零”的具体触发机制已过时。
4. **场景时长与帧步进仍不一致**：`extractor.py` 用 `frame_step` 计算 `frame_count`，但 `duration_seconds` 按 `span_frames / effective_fps` 计算，没有考虑 `frame_step`。当 `frame_step > 1` 时，按输出帧数计算的播放时长与字段值不一致。
5. **Python 邮箱缓存的 FIFO 性能问题已修正**：Python `_mailbox_view()` 当前命中缓存时调用 `move_to_end()`，初次报告中“Python 与 C++ 都是 FIFO”的描述不准确。C++ 端仍需独立确认其命中缓存是否更新最近使用顺序。
6. **场景切换的 mailbox 生命周期仍需要端到端验证**：`on_load_post()` 清理 mailbox 后会立即发布新场景快照，控制线程也会处理排队中的 `MESH_DELETE` 并释放对应 mailbox。当前 `_send_pending()` 已没有初次报告所称的第二次 `SCENE_LOADED` 清理，但跨线程 mailbox 发布、写入及释放仍缺少统一的生命周期顺序，需要重点验证场景切换与旧删除事件交错。

复核范围为静态阅读当前工作区的关键路径和已有报告中的高影响断言。由于本机项目依赖不完整，本次未运行 Blender 插件集成测试或 SDK 端到端测试；本次也未修改项目代码。
