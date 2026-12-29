# ADLiveLink 审查残余问题修复报告（2026-12-29）

- 用户授权：在已完成 `CODE_REVIEW.md` 真实性核查（见 [../CODE_REVIEW_VERIFICATION.md](../CODE_REVIEW_VERIFICATION.md)）之后，用户明确要求“请尝试修复依然存在问题的部分”，覆盖工作区 `AGENTS.md` 早先“仅改文档”的约定。
- 基线：原审查提交 `28acf2a`，核查/修复基线 HEAD `7448275`。所有代码修改目前保留在工作区，**未执行 `git commit`**。
- 完整保留：`CODE_REVIEW.md` 中原有的未提交增补（第 335–354 行）**完全未改动**，其 `git diff` 与修复前一致。
- 同步产物：`addon/ad_live_link.zip` 已通过 `python -B addon/package.py` 重新打包（18 个文件与当前磁盘源码逐字节一致），避免直接安装 zip 的用户拿到未修复的旧插件。

---

## 一、本次修复的模块与问题明细

### 1. 插件写回与视图（`addon/ad_live_link/writer.py`、`uuid_registry.py`、`view_state.py`）

| 对应问题 | 修复内容与当前行为 |
|---|---|
| `:eval` 回写污染基网格（二 #4） | `<obj_uuid>:eval` 目标若存在 Shape Keys 或修改器，默认拒绝写入并返回明确错误（防止求值顶点静默覆盖 rest mesh）；仅当命令显式传 `allow_base_mesh_write: true` 时放行。非 MESH `:eval` 仍干净返回 `Mesh not found`。 |
| `WRITE_MESH_DATA` 孤儿网格与假回滚（二 #7） | 所有参数、字节数与索引越界校验（含共享内存读取）前移到 `bpy.data.meshes.new` 之前；新建网格在后续写入/custom props/建 Object 失败时通过 `created_here` 清理：删除新网格与 `uuid_owners`/`_UUID_INDEX` 映射及未成功 link 的新 Object，绝不删已有 mesh。回滚快照在原有几何/UV 上扩展了自定义法线（`normals_split_custom_set`）与 `color_attributes` 的尽力恢复（异常安全 `try/except`）。 |
| 写回非原子（二 #7 / 四 #4） | `apply_material_write`：先解析校验 `base_color`/`metallic`/`roughness`（非法值直接返回 False 不抛异常也不改字段），快照材质字段、Principled BSDF socket 值与 IDProperty，失败/异常整体回滚并 `update_tag()`，新建材质失败亦清理。`apply_modifier_write`：ADD 失败移除新建 modifier；UPDATE 失败恢复属性与节点输入快照。`apply_object_transform_write`：先解析 matrix 与材质引用，失败恢复 `name`/`matrix_world`/槽位 `(link, material)`/IDProperty 并 `update_tag()`。 |
| 参数忽略与误导性返回值 | `apply_custom_properties_write`：SCENE 带非空 `uuid` 时在 `bpy.data.scenes` 按 UUID 查找，找不到返回 False，只有空 `uuid` 写当前场景。`apply_world_write`：`use_nodes` 最终仍为 False 而要求写 `strength`/`environment_texture` 时返回 False（命令里同时传 `use_nodes=True` 会先开节点再正常写入）。`apply_view_state_write`：无视口但成功写入场景相机时返回 True，避免移完相机又报“No 3D viewport”失败。 |
| `WRITE_RNA_PROPERTY` 篡改 UUID（二 #8） | 最终写入 token 属于 `_RESERVED_PROP_KEYS`（含 `_live_link_uuid`、`_RNA_UI`）时直接拒绝，覆盖 `attr` 与单/双引号 `['...']` 写法。 |
| UUID 遗漏 Text/Collection 与同名覆盖 | `_all_data_blocks()` 补入 `bpy.data.texts`、`bpy.data.collections`，`data_block_kind` 补 `Text -> "TEXT"`。`apply_text_block_write` 只在未传 `text_uuid` 时按名字回退；指定非空 `text_uuid` 未找到时新建 Text 并绑定该 UUID，不再覆盖同名但不同 UUID 的文本。 |
| 共享网格材质槽被连带修改 | `WRITE_OBJECT_TRANSFORM` 不再 `obj.data.materials.clear()`，而是对前 `min(len(mat_list), len(obj.material_slots))` 个槽设置 `slot.link = 'OBJECT'` 并赋 `slot.material`：Alt+D 共享同一网格的其他对象不受影响，不扩槽不缩槽。 |
| 自由视图 `ortho_scale` 与 FOV（二 #9） | 提取 `ortho_scale = view_distance * sensor_size / lens`、回写 `view_distance = ortho_scale * lens / sensor_size`（默认 lens=50, sensor=36 即 Blender 的 0.72 比例，往返严格互逆）。FOV 改用 `sensor_width` 并在能从 `window_matrix` 推导画幅时尊重 `sensor_fit`；相机 Path A 不受影响。 |
| 图片邮箱按 mode 隔离（契约 S3） | `apply_read_image_pixels` 写邮箱 key 改为 `f"image:{image_uuid}:{mode}"`，返回的描述符结构不变。 |

### 2. 插件运行时、传输与同步（`runtime.py`、`transport.py`、`sync_instances.py`、`sync_geometry.py`、`extractor.py`、`panel.py`）

| 对应问题 | 修复内容与当前行为 |
|---|---|
| 快照完成屏障（二 #11 配套契约 S1） | `publish_scene_snapshot` 正常批次末尾发布 `SCENE_SNAPSHOT_COMPLETE`（`topics` 为本批主题，非合并、FIFO 排在该批消息后、无 `EVENT_TOPIC` 映射因此广播给所有在线客户端）；请求主题均未激活时也发 `topics: []` 完成事件；仅 `_history_transition` 或无场景延迟时不发。 |
| 场景切换陈旧删除与未提交块回收（增补 #6 / 一 #4/#5 残余） | 新增 `ControlChannel.purge_events(events)`，`on_load_post` 在 `mailboxes.clear()` 前清除排队的旧 `MESH_DELETE`（并同步清理 coalesce 表），避免旧删除到达客户端删掉新网格。邮箱 `_retire` 对 `revision==0` 未提交块也统一保留 10s 而非立即 close/unlink，锁外填充与 commit 不再被并发 unlink 打断。 |
| 队列满丢弃网格消息后无自愈（一 #3-3） | 非关键消息因队列满被淘汰或丢弃时置 `_publish_overflowed`；`timer_tick` 用 `consume_publish_overflow()` 消费并按 0.25s 节流触发活跃场景主题恢复快照。 |
| 图片邮箱回收与并发（五 小项 / 二 #20 关联） | `SharedMemoryMailboxStore.release_prefix` 按前缀退休邮箱。`IMAGE_DELETE` 和切换活动 Scene datablock 时释放对应 `image:` 邮箱。**集成测试进一步改进**：`MESH_DELETE` 与 `IMAGE_DELETE` 的服务端邮箱回收统一移到主线程 `publish()` 入队时执行，并从控制线程 `_send_pending` 移除——既保证零客户端连接时也立即回收，又消除“旧 `MESH_DELETE` 在队列里迟到释放新场景同 key 新邮箱”的竞态。 |
| `echo=false` 广播漏字段（一 #7 残余） | 多客户端 `echo=false` 的 `WRITE_OBJECT_TRANSFORM` 若包含 `material_uuids` 或 `name`，改用 `collect_object_instance_binding` 构造完整 `INSTANCE_UPDATE` 广播给除写入者外客户端（并同步本地基线），纯矩阵写仍走轻量 `OBJECT_TRANSFORM`。 |
| 同批“删一增一”漏发 `*_DELETE`（二 #5） | materials/images/lights/armatures 维护成员 pointer 集合缓存（`last_*_pointers`），`detect_collection_size_changes` 在长度**或集合**变化时置 `dirty_*_full`，复用非定向分支的差集 `*_DELETE` 自愈逻辑。 |
| 渲染 MESH 重命名不推送（二 #6） | 新增 `instance_names` 基线（key 与 `instance_materials` 一致，`reset`/快照重建/实例清理同步维护），实例/单实例快路径的 `name_changed` 在 `OBJECT_TRANSFORM` 之前触发完整 `INSTANCE_UPDATE`。 |
| EDIT UV 编辑丢失与快路径法线（二 #3） | 新增 `_active_uv_hash`（`foreach_get` 活动 UV 层 + `crc32`）与 `mesh_uv_hashes`（纳入 `clear_caches`/`reset`/`prune_stale_meshes`）：仅在 EDIT 快路径候选时计算，UV 改变则走全量 `MESH_UPDATE`，不变才走 `vertices_only`。纯位置快路径更新后客户端会清空旧 `normals`。 |
| 小项 | `panel.py` 仅在 `ALL_TOPICS.issubset(topics)` 时显示 `"all"`；`extractor.py` 非 NumPy 切线失败分支补安全的 `mesh.free_tangents()`（保持 `tangents_bytes` 字节布局不变）；`runtime.py` `start()` 中途异常用 `stop()`/兜底回滚已挂 handlers 并复位 `_registered=False`（`stop()` 对半初始化状态健壮幂等），随后重新抛错使再次 `start()` 可成功。 |
| **真实 E2E 抓出的新增 bug：宽限期 `active_topics` 过期未刷新** | `_send_pending` 原先直接读缓存 `self._active_topics`，宽限期过期重算只发生在别的线程调 `get_active_topics()` 时。当 Python 客户端设 `auto_request_snapshot=False` 或未主动发命令结束握手宽限期时，过期后 `active_topics` 可能一直是空集，导致 `VIEW_UPDATE`/`MESH_UPDATE` 被服务端静默过滤而 `topic=None` 事件照发。已在 `_send_pending` 持锁块内补 `if self._client_handshake_deadline: self._recompute_active_topics_locked()`。 |

### 3. Python SDK 与离线加载（`python/adlivelink/client.py`、`loader.py`、`types.py`）

| 对应问题 | 修复内容与当前行为 |
|---|---|
| `wait_for_snapshot()` 完成语义（二 #11） | 移除任意 `rev > latest_rev` 消息置 True；只认 `SCENE_SNAPSHOT_COMPLETE` 置 True（不改 `revision`、不触发用户回调）；公共 `request_snapshot()` 及 `set_subscriptions()` 增删场景主题清 False；断线、`SCENE_LOADED`、初始化保持清 False。 |
| 回调自锁/异常（二 #12 最后残余） | 引入单一专用串行回调线程（`_callback_queue` + 每次 `start()` 新建队列/线程）。用户回调（update/ACK/APP_MESSAGE）串行 FIFO 派发，`try/except Exception` 隔离异常；回调内可调 `read_image_pixels()`/`wait_for_ack()` 正常完成而不自锁，也可调 `stop()` 不 join 自身。`stop()` 唤醒 `_ack_cond` 与回调线程并做幂等共享内存清理；`wait_for_ack` 在 `_running=False` 时立即返回 None。明确行为：停止时丢弃尚未执行的队列回调以保证快速关停。 |
| 会话粘滞 + READY 超时（二 #14） | 非主动切换断线及 connect 失败保留 `preferred_pid`（不再清零退回 `sessions[0]`）；新增关键字参数 `ready_timeout: float = 5.0`（<=0 禁用），超时未收到 `READY` 主动断开并优先故障转移到其他会话。 |
| `read_rna_property` 返回值 | 自动补 `request_id`（原有）后改为返回 `request_id` 字符串（失败 `""`），可直接传给 `wait_for_ack`。 |
| `write_text_block` 超 4MiB（三 #8） | UTF-8 ≥ 256 KiB 时走 `_stage_payload` 共享内存描述符（自动生成 `request_id`），不再内联 `"text"`；小文本保持内联，返回 `bool` 兼容。 |
| `_acks` / `request_id` / mmap 并发（五 小项） | `stop()` 与断线清理在 `_ack_cond` 下清空 `_acks`；未 ACK 在途的 `_write_blobs` 或 ring inflight 若复用同一 `request_id` 直接抛 `ValueError`（先检查后分配，不泄漏新资源），ACK 后可复用。`_close_shm` 先置 None 再 close 并捕 `(OSError, BufferError, ValueError)`；`_read_shm_slice`/`_read_mailbox_slice` 对并发关闭异常返回 None。 |
| 图片并发读假失败 | `_read_mailbox_slice` / `_read_shm_slice` 新增内部 `allow_newer=False` 参数；`read_image_pixels` 只用 ACK 里的 `shared_memory` 描述符并传 `allow_newer=True`，遇到 `seq > revision` 时读取当前稳定一致的最新偶数 `seq` 像素（不触发场景快照恢复）。返回前校验字节数并捕获 `reshape` 异常返回 `(None, {"error": ...})`。网格读取仍 `allow_newer=False` 保持原 seqlock 语义。 |
| 快路径法线失效 | Python `_apply_mesh_vertices_update` 更新 positions 后置 `mesh.normals = np.empty((0, 3), dtype=np.float32)`，与 C++ 一致。 |
| 浅快照与并发关闭（五 小项） | `snapshot(*, deep: bool = False)` 默认对 `scene_info`/`world`/`view`/`ui_context`/各 `MeshData` 等 dataclass 做 `copy.copy`（numpy 数组仍零拷贝共享但字段重绑不再污染旧快照）；`deep=True` 深拷全部 numpy 数组。 |
| 离线 UUID 稳定与退出残留（#12 / 五 不一致） | `_HEADLESS_EXTRACT_SCRIPT` 预播种确定性 `uuid5` 到**内存中的** `block[UUID_PROP]`（绝不保存 `.blend`），按 `bpy_type + name + 同名序号` 保证跨进程/跨次加载同一文件 UUID 稳定、同名不同块不同 UUID，已有持久 UUID 不变；`uid` 兜底同样用确定性 uuid5。临时目录清理由幂等 `weakref.finalize` 加进程级 `atexit` 回调共同负责（`np.memmap` 不可哈希故用 `id -> (weakref.ref, tmp_dir)` 弱引用表跟踪）：进程退出时先关底层 mmap 再删目录，全局变量仍持有快照也不会残留 `scene.bin`。离线 `world=None` 现在返回 `snap.world = None`（不再给假 `WorldData`），材质/世界的 `use_nodes` 按真实开关读取且关闭时不从节点树覆盖参数。 |

### 4. C++ SDK（`cpp/include/adlivelink/client.hpp`，MSVC C++20 编译验证）

- **`read_scene` / `stop()` 线程安全**：`stop()` 立即置 `running_=false`/`connected_=false`，自线程只发信号 return，外部线程 join 后清 blobs；接收循环清理仅在 `running_==true` 的自然断线时获取场景锁做 `clear_scene`，主动 `stop()` 时不抢 `mutex_`，配合 `acquire_receive_scene_lock()` 消除了外部线程在 `read_scene` 回调内 `stop()` 与接收线程互等的死锁。`start()` 检测 `thread_` 属于当前自线程时拒绝赋值新 `std::thread`（防 terminate）；退出与包装层兜底清理 write blobs。
- **JSON 严格解析**：`parse_json_object` 改返回 `bool`（内部带 `depth` 参数，上限 `MAX_JSON_DEPTH = 64`），严格校验字符串转义/`\uXXXX` hex/控制字符/未闭合、严格数字与布尔语法、拒绝尾随逗号/缺逗号/行尾垃圾；`process_message_batch` 对解析失败行直接丢弃不更新场景。新增 `skip_json_value`（同样限深 64，失败保证指针前进）跳过**未知**嵌套对象/数组，不再扁平合并覆盖外层字段；仅协议明确需要的 `mesh`/`camera`/`dof` 等白名单嵌套对象递归解析。
- **共享内存字段与边界**：`ParsedMessage` 拆出独立 `shm_offset`/`shm_size`/`shared_memory_size`，`shared_memory` 描述符不再与顶层业务 `offset`/`size` 串扰；负数 `offset`/`size` 直接拒绝。`SharedMemoryView` 用 `VirtualQuery` 记录 `mapped_size`，用 `detail::range_fits` 做无溢出 `offset+count<=limit` 检查（覆盖主环两分支、非 mailbox 独立块、mailbox 路径），越界时触发 torn recovery 且不 `memcpy`。
- **`clear_scene` 与切换**：补重置 `view`、`frame` 等场景字段；`clear_scene(bool reset_connection_info = false)` 默认**保留**连接级 `protocol_version`/`capabilities`（因为 `SCENE_LOADED` 在同一 TCP 连接上不会重发 `READY`，ADEV 适配核查时专门发现此点并修正），仅在断线清理处传 `true` 清除连接信息（重连 `READY` 会恢复）。抽出 `resolve_switch_target_index`：内层循环在断开前先算目标，若固定端口或目标与当前会话相同（同 pid 或同 port），直接消费切换请求保持连接与场景，不再为单会话 `switch_next()` 或 `switch_to(999)` 先断线清场景再重连；外层选择也复用 helper（越界显式下标不再意外跳回下标 0）。
- **公共邮箱与 `read_image_pixels`**：公共 `read_shared_memory_mailbox` 增加默认参数 `allow_newer = false`，默认拒绝 `seq < expected_rev` 和 `seq > expected_rev`（不再有错图截数据），传 `true` 可读取稳定的更新 revision（带二次 seqlock 校验）；`offset`/`payload_size`/`mapped_size` 均用 `range_fits` 检查后才 `memcpy`。`read_image_pixels` 在 `request_id` 为空时自动生成非空 ID，保证服务端一定发 ACK。
- **小项与契约**：`MESH_VERTICES_UPDATE` 清空 `normals` 并置 `per_corner_normals=false`（补顶点数乘法溢出检查）；孤立 surrogate 输出 U+FFFD 替换符（合法代理对仍正确合成 4 字节 UTF-8）；`read_json_mat4`（及 vec3/vec4）严格先解析数值成功再写入（第 16 项 `null` 不再返回 true）；新增 `make_json_ostream()`/`format_json_float`（`std::locale::classic()` + `max_digits10` = 9 位精度）替换所有 JSON 输出流，float 往返逐值相等且不受宿主全局 locale 影响；`OBJECT_DELETE` 递增 `modifier_revision`、`FRAME_CHANGE` 递增 `scene_info_revision`；`SCENE_LOADED` 对只订阅 `native_shader_trees` 的客户端也生效（通过 `has_native_shader_trees_topic` 单独判断，不改变自动快照副作用）；显式忽略 `SCENE_SNAPSHOT_COMPLETE`（不递增 `scene_.revision`）。

---

## 二、测试与验证结果（全部由 lead 独立复跑确认）

### 1. Python 单元与跨模块集成测试
运行环境：本机 uv 提供的 CPython `3.12.16` + numpy（隔离临时环境，全部命令带 `-B` 或 `PYTHONDONTWRITEBYTECODE=1`，仓库内无 `__pycache__` 残留）。全部基于 mock `bpy` 或本地真实 TCP/Windows 命名共享内存，无需 Blender：

| 测试目录 | 覆盖范围 | 实测结果 |
|---|---|---|
| `tests/python_sdk/` | 快照屏障与 `request_snapshot`/`set_subscriptions` 重置、真实假 TCP 服务上的回调内 `read_image_pixels`/`stop`/异常隔离与重启、会话粘滞与 READY 超时切换、大文本共享内存、`request_id` 冲突抛错与 ACK 后复用、`_acks` 断线清空、mmap 并发关闭、`snapshot(deep=True)`、图片 `allow_newer`、快路径清空法线、loader UUID5 跨 pointer 稳定与 `use_nodes`/无 world 字段、GC 正常释放与子进程退出时快照存活仍清理临时目录 | **25/25 OK**（连跑 5 轮以上无偶发失败；其中修复过一次测试自身假设两条同分片 `VIEW_UPDATE` 必然触发两次 `on_update` 的时序错误） |
| `tests/addon_writer/` | `:eval` 拒写与显式放行、孤儿网格清理各失败路径与已有网格回滚（含 UV/颜色/自定义法线）、材质/修改器/transform 原子回滚、共享 `obj.data` 双对象材质槽隔离、SCENE UUID 寻址、World `use_nodes=False` 报错、视口/相机三分支、RNA 保留键拦截、Text 按 UUID 新建不覆盖同名文本、`ortho_scale` 往返公式与 FOV、三种图片 mode 邮箱 key | **32/32 OK** |
| `tests/addon_runtime/` | 快照完成事件广播/不过滤、邮箱 token 合并与 `purge_events`、未提交块 `release` 后 10s 保留与超时释放、`release_prefix`、队列满溢出标志与 runtime 节流恢复快照、`IMAGE_DELETE` 回收、`len` 不变的删一增一删除检测、MESH 重命名增量推送、EDIT UV 哈希触发全量回退、面板标签、`start()` 异常回滚后重启 | **26/26 OK** |
| `tests/integration/`（本次新增） | **直接加载真实插件 `transport.py`（真实 `ControlChannel` TCP 监听 + 真实 Windows 命名共享内存邮箱）与真实 `adlivelink.LiveLinkClient` 跨模块对接**：验证 `VIEW_UPDATE` 不提前放行而 `SCENE_SNAPSHOT_COMPLETE` 放行并正确解出共享内存网格、手动 `request_snapshot` 重置屏障、独立 `:verts` 邮箱更新位置且清法线不破坏索引；验证真实共享内存下旧 revision 图片读取 `allow_newer=True` 拿到新数据、`allow_newer=False` 安全返回 None，以及 `IMAGE_DELETE` 经真实网络 `_send_pending` 前缀回收图片邮箱 | **2/2 OK** |

这组无 mock 的真实 IPC 集成测试在开发过程中先后抓出并推动修复了 3 个单测/mock 未暴露的问题：邮箱回收在无客户端时被早退跳过、迟到 `MESH_DELETE` 可能释放新块的跨线程顺序问题（一并把回收前移到主线程 `publish`），以及上面提到的握手宽限期过期后 `_active_topics` 不重算导致丢主题事件的问题。

### 2. C++ MSVC 编译与测试
- 编译命令（在系统临时目录构建，测完删除，仓库内 0 个 `.obj`/`.exe`/`.pdb`）：
  `cl /nologo /std:c++20 /EHsc /O2 /W4 /utf-8 /I cpp\include tests\cpp\test_client.cpp /Fo:<temp>\test_client.obj /Fe:<temp>\test_client.exe /link ws2_32.lib`
- MSVC 14.52 实测：**编译退出码 0，无任何 warning 输出**。
- 测试程序 `tests/cpp/test_client.cpp`（10 组场景，含真实 loopback TCP 服务端、真实 `CreateFileMapping` 共享内存与临时 session 文件）：由 lead 在全新临时目录从头编译并连跑 3 次，每次均为 `SUMMARY: checks=311 failures=0`（`clear_scene` 回归修正后最新值；修正前为 304），退出码 0。覆盖严格 JSON/深度上限/未知嵌套隔离、locale 与 9 位精度 float 往返、代理对、共享内存边界与 `allow_newer`、残缺消息不更新场景、`clear_scene` 与切换无操作分支、法线清空、外部线程 `read_scene` 内 `stop()`（3s 超时保护不死锁）、回调内 `stop()`+`start()`、抛异常回调隔离等。

### 3. 语法与打包核验
- 用 Python `compile()` 对 `addon/`、`python/`、`tests/` 全部 38 个 `.py` 文件做无落盘语法检查通过。
- 重跑 `python -B addon/package.py` 生成 `addon/ad_live_link.zip`，校验 zip 内 18 个文件与 `addon/ad_live_link/` 下对应源文件**18/18 原始字节完全一致**，且无 `__pycache__`。

---

## 三、有意未改或仍保留的限制（诚实清单）

以下项目属于设计权衡、需要破坏性格式/架构变更，或依赖未在本次环境具备的 Blender 进程才能安全实施，因此**没有强行改动代码**，已在 README/协议中如实说明：

1. **性能类（非正确性问题）大部保留**：
   - 快照仍按主题队列**广播给所有匹配订阅者**而非定向单播给请求客户端（改单播需要重构跨 sync 模块的发布路由；多客户端一致性已由队列合并与基线门控保证）。
   - C++ 网格下行先整块读入 `raw` vector 再分段拷贝、上行先拼 `packed` 再写共享内存的双重拷贝仍在；Python 未完全改为纯 `memoryview` 分段视图。
   - `_structure_dirty` 非定向结构遍历、`check_unchanged=True` 先完整提取到暂存再比 CRC、`mesh_update_byte_size` 与 `_mesh_binary` 平行扫描、`vertex_weights` Python 双层循环仍在。
   - `WRITE_MESH_DATA` 回写中 `loop_starts`/`loop_totals`/`material_indices` 的 `foreach_set` 仍传 `int32`（性能 P1 的回写子项残留，纯速度退化、结果数值正确），无 NumPy 分支 generic 属性 `typecode="i"` 亦如此。
   - 文本输入期间按 HIMC 非空暂停写回/快照且无最长等待上限：**有意保留**防输入干扰设计（期间非写命令、`APP_MESSAGE` 与暂存拷贝仍执行，且 `_active_topics` 传输不再受卡死影响）。
   - `vertex_weights` CSR 在奇数 `N` 时导致后续段偏移 `≡2 (mod 4)`：改动补齐字节会改变线上二进制布局兼容性，因此保留布局并在 `PROTOCOL.md` 明确要求使用 `memcpy`/`np.frombuffer` 等非对齐敏感读取。
   - `calc_tangents` 失败仍写 `L*16` 回退占位段（`has_tangents=false`）：同样为保持布局长度稳定，已在协议中明确“游标必须始终按 `tangents_bytes` 前进，`has_tangents` 只判有效性”，C++ 已按此实现。
2. **SDK 能力边界**：
   - Python `MeshData` 无 `prim_quads`/`tangents`/`generic_attributes` 字段，不解析第 10–12 段（虽然服务端宣告 `mesh_attributes`）；已写入协议和文档说明，C++ 正常解析全部 12 段。
   - Python SDK 尚无 `MATERIAL_TREE_UPDATE` 解码器，因此 `_normalize_topics` 对 `native_shader_trees` 明确抛 `ValueError`（诚实拒绝而非订阅后静默丢数据）；C++ 已支持该主题。
3. **架构与交互取舍**：
   - 全局单例 diff 基线与 `_snapshot_pending` 状态机仍是全局共享结构（四 #1），多客户端 `echo=false` 与按主题门控已大幅缓解跨客户端漏事件，但未重构成按客户端独立状态机。
   - Python 写 ACK 仍不直接改本地 `_scene`（默认 `echo=false` 下写完立即 `snapshot()` 仍是上次同步值），已在协议与 README 明确刷新方式。
   - C++ `read_scene` 仍持 `mutex_` 执行用户回调（保证回调内 `scene_` 引用一致与递归重入安全；与 `stop()` 的死锁已消除，但回调自身无限阻塞仍会阻塞其他等待 `mutex_` 的读者）。`~Client` 若在接收线程自身回调内销毁仍受 C++ 对象生命周期物理限制约束，正确用法是在外部线程销毁。
   - 回调工作线程在 `stop()` 时丢弃队列里尚未执行的旧回调以保证快速停止。
4. **离线 loader 字段差异**：离线模式仍不产出 `images`、骨架骨骼表、材质 `textures`、非激活 UV 字典与活动 UV 名称、顶点权重、逐角法线、`projection_matrix` 等扩展字段；README 已去掉“完全一致”的不实承诺并列出差异。
5. **未执行真实 Blender 进程测试**：本机未安装 `blender.exe`，涉及 Blender 视口/网格 RNA（尤其 `normals_split_custom_set` 恢复、ED 模式 UV 层接口差异）的逻辑均已按 Blender 源码与防御性 `try/except` 编写并通过 mock 测试，但建议后续在装有 Blender 5.3+ 的机器上安装新打包的 `addon/ad_live_link.zip` 做一轮实际场景联调。C++ 双会话正向切换已做单测 helper 覆盖，未在本机起两个真实 Blender 进程测试跨进程切换。
