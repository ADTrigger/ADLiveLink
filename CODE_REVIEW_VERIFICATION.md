# ADLiveLink 审查报告真实性核查报告

> **更新提示（2026-12-29 稍后）**：本报告中的“当前 HEAD”均特指提交 `7448275`。在核查完成后，用户已授权对本工作区进一步修复现存问题——下方第四节所列的大部分当前仍成立问题（以及集成测试新发现的 `_active_topics` 握手宽限期未重算问题）已在当前工作区代码中修复或改善，尚未提交为 git commit。修复明细、测试结果及有意保留的限制请参阅 [docs/REVIEW_FIX_REPORT.md](docs/REVIEW_FIX_REPORT.md)。`CODE_REVIEW.md` 本身的未提交增补仍保持原样未动。

- 核查日期：2026-12-29
- 被核查对象：`ADLiveLink/CODE_REVIEW.md`（当前工作区版本，共 354 行）
- 核查原则：**区分时点**。原报告正文（第 1–332 行）审查的是 **2026-12-25 的代码基线（提交 `28acf2a`，其父提交 `531151a`）**；而当前工作区 HEAD 是 **2026-12-28 的提交 `7448275`**。两者代码差异巨大（`28acf2a..7448275` 只有一个提交 `7448275`，改动 20 个文件、约 +3055/-605 行）。
- 工作区状态说明：核查开始前，`CODE_REVIEW.md` 就带有未提交修改，即第 335–354 行“复核更正与当前仍成立的问题（2026-12-28）”增补。本次核查**未改动 `CODE_REVIEW.md` 及任何项目源码**，本文件为独立新增的核查文档。

---

## 一、总体结论（先说结论）

1. **原报告正文（1–332 行）是真实的、基于实际代码与 Blender C 源码的高质量审查，不是凭空捏造。**
   - 大量行号与 `28acf2a` **逐行精确吻合**：例如 `client.hpp` 当时恰为 **3544 行**、`Client` 类 **1648 行**（报告写“约 1650 行”）、原始 JSON 未剥离换行拼接恰为 **11 处**（报告写“约 10 处”）、全文 `try/catch` 为 **0**；`writer.py:177` 的 `float(command["metallic"])`、`writer.py:48` 矩阵转换、`writer.py:1082-1086` 负 `offset`、`client.py:479-496` 的 `read_rna_property` 等均与报告引用行号一致。
   - 报告引用的外部 Blender C 源码确实存在：`C:\MyDisk\Codes\Projects\ADBL\Reference\BIKINI\source\blender`（Blender 5.4.0-alpha，commit `8eed4f5`），且引用位置准确：`bpy_rna.cc:6073` 正是 `foreach_compat_buffer`、`camera.cc:470` 正是 `ortho_scale = rv3d->dist * sensor_size / v3d->lens`、`rna_mesh_api.cc:198-222` 正是只标脏法线缓存的 `rna_Mesh_update`。
     - 小注：报告第 5 行写的相对路径 `Reference/BIKINI/source/blender` 是相对于工作区根 `ADBL/` 的路径；ADLiveLink 本身是独立 git 仓库，相对于仓库根应为 `../Reference/BIKINI/source/blender`。
   - 本机可独立实测的断言也成功复现：如 setuptools 84.2.1 对 `readme = "../README.md"` 抛出的 `DistutilsOptionError` 与报告引用文本逐字一致；Windows `mmap.mmap(-1, size, tagname=不存在的名字)` 确实静默创建全零节。
   - **高危 12 条中，第 1–11 条的核心机制在 28acf2a 均成立（个别子句有前提遗漏或小夸大）；第 12 条半成立（`uid` 引用断裂在 28acf2a 成立，但 `_SceneBinOwner` “必抛 `BufferError`、每次必永久泄漏 `scene.bin`”的机理和必然性在本机多个 numpy 版本下均未复现）。**
   - **中危 20 条在 28acf2a 全部有真实代码依据，未发现凭空编造**（其中 C++ #20 明确区分了公共静态函数和内部主路径两个不同函数，说明作者确实细读过代码）。性能、架构和小项也绝大部分属实，少数地方存在局部过度概括（下文逐条标注）。

2. **原报告结论大量已不适用于当前 HEAD（`7448275`）。**
   - `7448275` 虽然提交说明写的是“能力发现协议与材质/灯光/世界同步扩展”，但其 diff 中有大量**直接对应本审查报告具体条目的修复 hunk**（timer 逐命令异常兜底、`_client_id` 强制覆盖、`mesh_uuid:verts` 独立邮箱、token 化 coalescing、`SCENE_LOADED` 去二次清理并放宽主题、上行环 inflight 区间保护、`open_existing_readonly_shm` 防零值节、`foreach_set("co")` 替代 `memmove`、双端邮箱 LRU、C++ `strip_json_newlines`/`SO_SNDTIMEO`/`scan_pos`、`pyproject` README 等）。
   - 因此，**直接拿当前文件第 1–332 行（含开头“四个系统性根因”和第 1 节）当作“当前代码健康状况”会严重误判**，其中相当一批高危问题已经在 HEAD 修掉或大幅缓解。
   - 但仍有一批真实问题在 HEAD **没有修或只修了一部分**（见第四节清单），例如 `:eval` 回写污染基网格、非原子写回与孤儿网格、`:WRITE_RNA_PROPERTY` 改 UUID、`len()` 漏删一增一、MESH 改名不推送、Python `_has_snapshot_data` 提前放行、Python 会话切换不粘滞与无 READY 超时、Python 回调内同步等待自锁、C++ `read_scene` 跨线程 `stop` 死锁与残缺 JSON 扁平合并等。

3. **末尾未提交的“2026-12-28 复核增补”（335–354 行）方向大体对，但自身存在多处事实错误和时点混淆，不能整体照单全收。**
   - 5 条撤回中，Timer、SCENE_LOADED、pyproject 三条撤回准确；Python 邮箱恢复撤回的核心方向对但标题/措辞曲解原报告并与“仍成立 #1”冲突；loader 临时目录撤回对当前正常释放路径成立，但没有指出原报告的确定性 `BufferError` 机理本身就未复现。
   - “仍成立” 6 条中：
     - **第 1 条（第 347 行）在当前代码下基本错误**：它声称 `sync_geometry.py` 仍把全量网格和顶点快路径写入同一 mesh 邮箱、新网格仍会被忽略——但当前 `sync_geometry.py:104` 已使用独立的 `f"{mesh_uuid}:verts"` 键，且双端遇到未知 mesh/顶点数不符都会主动请求快照恢复。
     - **第 2、5 条存在时点误述**：它们把原报告当时的正确描述说成“表述过度/不准确”。事实上 `28acf2a` 的 `uid()` **没有 `_uid_cache`**（37–41 行每次 `uuid4()`），当时确实每次随机导致跨表引用断裂；`28acf2a` 的 Python 和 C++ 邮箱缓存**确实都是 FIFO**。这些描述是相对当前 HEAD 已过时，而不是原报告当初写错。
     - **第 3 条**谨慎地写了“仍需验证”，本次核查可直接给出结论：当前 `_has_snapshot_data` **不代表完整快照批次**（收到 READY 后第一条 `VIEW_UPDATE` 等场景消息即置 True，且 `request_snapshot()` / `set_subscriptions()` 不清零）。

4. **报告第 6 行的 ZIP 声明：在原审查时点成立，对当前 HEAD 已过期。**
   - `addon/ad_live_link.zip` 恰有 18 个文件，与 `28acf2a` 的 git blob **18/18 原始字节完全相同**（全为 LF）；与当时的 CRLF 工作区磁盘（本机 `core.autocrlf=true`）比确实只有换行差异。
   - 该 zip 自 `531151a` 后未更新，相对当前 HEAD：**18 个文件中 12 个有实质内容差异**（另外 6 个未改文件与磁盘比有 CRLF 差异）。

5. **报告作为一份“当前文档”的最大问题是内部自相矛盾且未同步修订**：正文第 14 行仍把“主线程 timer 无异常兜底”列为第一系统性根因，第 23–35 行仍详述其高危后果，只在文末增补里撤回；同时又新增了本身有误的“仍成立 #1”。读者只读前半部分会被严重误导。

---

## 二、本次核查方法与实测记录

### 2.1 核查范围与环境
- 代码对照：`git show 28acf2a:<path>`（原报告提交树，代码与 `531151a` 相同）、当前工作区 HEAD `7448275`、以及 `git diff 28acf2a..HEAD`。
- Blender C 源码：`C:\MyDisk\Codes\Projects\ADBL\Reference\BIKINI\source\blender`（只读核对）。
- 本机实测环境：Windows x64、CPython `3.12.16`（uv 提供，与报告“Python 3.12”一致）、setuptools `84.2.1`、numpy `1.26.4 / 2.2.6 / 2.3.5 / 2.4.2 / 2.6.0`。
- 隔离原则：所有 Python 构建/解析/`load_blend`/mmap 测试均在系统临时目录（`%TEMP%`）或临时复制的包目录中运行，桩掉外部 `blender.exe` 子进程产物（合成 `manifest.json` 与 `scene.bin`）；部分客户端测试用本地假 TCP 服务端做真实 socket/线程验证。测试后清理了产生的临时文件，未在项目目录生成构建产物或 `__pycache__`。
- 限制：
  - 本机未找到 `blender.exe`（PATH 与 `C:\Program Files\Blender Foundation` 均无），**未做 Blender 进程内集成测试**，涉及 Blender 运行时行为的结论来自 Python/Blender C 源码交叉核对与接口契约推理。
  - 本机无 `cl`/`g++`/`clang++`，C++ 结论为静态代码核对，未编译运行。
  - 性能条目核对的是代码执行路径与拷贝/反射机制，**未做性能基准计时**（原报告中“慢几个数量级”“冻结数秒”等量级描述同样未经基准实测）。

### 2.2 本机独立实测汇总（可复核）

| 实测项 | 结果 | 对报告的影响 |
|---|---|---|
| Blender `bpy_app_timers.cc:42-56` `py_timer_execute` | Python 回调抛异常时 `PyErr_PrintEx(0)` 并返回 `-1`，即注销 timer | 证实原报告“异常导致 Blender 注销 timer”的机制前提**真实存在**；28acf2a 无捕获故 H1 成立，HEAD 已捕获故不再成立 |
| `setuptools.config.expand.read_files` 读取 `../README.md`（父目录存在 README） | 抛出 `distutils.errors.DistutilsOptionError: Cannot access '...python\\../README.md' (or anything outside '...python')`，与报告 112 行一致；当前 `"README.md"` 正常读出 | 原 #11 **原时点成立**、当前已修复 |
| 28acf2a 原 `load_blend()`（模拟子进程产物，非空 mesh） | 释放快照后临时目录正常删除；实例 `material_uuids` 与 `snap.materials` 键因 `uid` 每次随机而不相交（桩数据验证路径） | `uid` 断裂**当时成立**；`__del__` 必泄漏**当时也未复现** |
| `_SceneBinOwner` 在 numpy 1.26.4 / 2.2.6 / 2.3.5 / 2.4.2 / 2.6.0 下析构 | 视图 `.base` 链为 `ndarray -> slice memmap -> root scene_bin memmap`，任一视图存活则根存活；最后视图释放后 `mmap.close()` **成功**（未抛 `BufferError`），目录被删除。正常释放后**无残留** | 原报告 120 行“CPython 先析构 `__dict__`…`mmap.close()` **必抛** `BufferError`…每次必漏”的**机理与必然性不成立** |
| 进程正常退出时全局变量仍持有 `snap`（子进程测试） | **原实现与当前 `weakref.finalize` 实现都会残留临时目录**；当前实现 `extract.py`/`manifest.json` 被删，但 `scene.bin` 因仍映射、`rmtree(ignore_errors=True)` 吞掉 `WinError 32` 而残留 | 两边共同的残余边界；当前 finalizer 并非绝对不漏 |
| Windows `mmap.mmap(-1, 4096, tagname=随机新名)` | 成功打开，内容为全零；写入数据关闭后再次按同名打开又变成全零新节 | 证实原 #6 “10s 超时释放后按不存在 tagname 打开得到全零节”的 OS 机制**成立**（当前服务端已改 `OpenFileMappingW` 先探测存在性，已阻断该路径） |
| 自定义属性 `data_block[key] = 2**40` 的 Blender C 路径 | `idprop_py_api.cc:590`（新建）与 `:556`（覆盖）走 `PyC_Long_AsI32` → `PyLong_AsInt`，32 位 int 溢出抛 `OverflowError`（`py_capi_utils.hh:479-482`） | 原报告“`2**40` 抛 `OverflowError` 且只捕 `TypeError/ValueError`”**成立**（是 32 位 int 溢出，不是 float 溢出；当前 writer.py:40 已补捕 `OverflowError`） |
| 假 TCP 服务端驱动 Python 客户端 | 实测复现：`switch_next()` 切到 B 后非主动断线回退连 A；对端不发 READY 时客户端长期保持 `connected=True`；回调内 `read_image_pixels` 等满超时；`_has_snapshot_data` 仅一条 `VIEW_UPDATE` 即放行 `wait_for_snapshot` | 证实二 #11（新形式）、#12（回调自锁）、#14 在相应版本成立 |

---

## 三、逐条核查结果（区分“原时点 28acf2a”与“当前 HEAD 7448275”）

下表中：
- **成立**：报告核心机制与主要后果在对应代码树有充分依据；
- **部分成立**：核心方向对，但部分子句夸大、遗漏关键前提，或只有部分子项成立；
- **不成立**：该描述与该时点代码事实相反，或原具体触发机制已被消除；
- **未复现/机理有误**：代码行确实存在，但报告声称的确定性触发机理在本机实测中不发生。

### 3.1 第一节：高严重度问题（1–12）

| # | 原时点 28acf2a | 当前 HEAD 7448275 | 核查要点与关键证据（当前行号若无特别说明均指 HEAD） |
|---|---|---|---|
| 1. Timer 被单条畸形命令打停 | **成立** | **不成立**（timer 打停链已断） | 原时点：`_timer_tick`（原 `runtime.py:1427-1428`）、非写循环（原 1231-1248，1233 `command.get`）、写循环（原 987-1166）均无 try；非 dict JSON（如 `[1]`）在 `transport.py:1145` 照样入队；`setdefault` 不覆盖伪造 `_client_id:"abc"` → 原 `runtime.py:1192` `int()` 抛错；`metallic`/矩阵 `float` 在局部 try 外（至今仍无局部 try，但外层已捕获）；`2**40` IDProperty `OverflowError` 漏捕（当时 writer.py:38-41）；负 `offset`、漏捕 `BufferError` 均属实。当前：`_timer_tick` 顶层 `try/except Exception` 返回 `0.05`（`runtime.py:1681-1688`），写循环逐条捕获并发失败 ACK（`1185-1198`），非写循环有 `isinstance`+try（`1477-1498`），`transport.py:1219-1222` 丢弃非 dict 并强制覆盖 `_client_id`，`writer.py:40` 补 `OverflowError`、`writer.py:1128` 查 `offset<0`。限定：失败 ACK 仍需 `request_id` 或 `ack=True`（`runtime.py:1142`）；只捕 `Exception` 非 `BaseException`。 |
| 2. 两类网格事件共用邮箱导致丢拓扑/错位 | **成立**（有触发前提） | **不成立** | 原时点：全量与 `vertices_only` 都 `begin_write(mesh_uuid, ...)`（原 `sync_geometry.py:133`），客户端 `seq > revision` 直接返回 None 不恢复（原 Py `client.py:1303`、C++ `client.hpp:2702`），且顶点更新不校验 `mesh is None`/顶点数（原 Py `1558-1565`、C++ `3341-3349`）。前提：客户端读旧 rev 前主线程已写入新 rev（积压/滞后）；“C++ 越界读”指下游按旧 `indices` 索引新 `positions` 的后果，非 SDK 内部直接越界。当前：`sync_geometry.py:104` 用独立键 `f"{mesh_uuid}:verts"`；Python `client.py:1668-1678` 和 C++ `client.hpp:3847-3852,3874` 遇到未知 mesh 或顶点数不符主动请求快照恢复。 |
| 3. seqlock 契约其他失效与 Python 恢复缺失 | **大部分成立**（子项有夸大） | **大部分已修复/不成立**（仅剩队列丢弃残余） | ① 雕刻先 commit 后按 `sculpt_payload_hashes` 丢弃：原时点成立（原 `sync_geometry.py:133-155` 先写、`307-311` 再丢），当前已改 stage 缓冲先比对再 `begin_write`（`sync_geometry.py:112-139`）。② `abort` 写 seq=0：机制存在，但**原时点仅 Python 不恢复**（原 `client.py:1303-1304`），C++ 当时 `client.hpp:2697-2700` 已对 `seq==0` 调 `trigger_torn_recovery()`，报告“客户端静默丢弃”对 C++ 概括过头；当前 Python `1397-1399`、C++ `3097-3100` 均已恢复。③ 队列满（4096）丢非关键 `MESH_UPDATE`：**原时点与当前均成立**（`transport.py:68,70-84,578-613,662-705`；需 4096 积压且非 CRITICAL 被淘汰/丢弃，邮箱已先提交）。补充段：原报告明确排除了“打不开映射”（该分支当时有恢复），准确列出了 Python 当时重试耗尽、`seq<revision`、`payload_size` 越界不恢复（`28acf2a:client.py:1289-1312`），当前这些都已补恢复（`client.py:1382-1413`），唯独 `seq > revision`（`1400-1401`）仍不恢复。`read_image_pixels` 下游 `reshape` 因此抛异常的推断**夸大/不可达**：失败返回 `None` 后 `client.py:585-587` 走 error 分支，不做 reshape。 |
| 4. Coalescing 原地替换 + 非合并删除乱序 | **成立** | **不成立**（顺序问题已修，残留释放窗口受限） | 原时点：`transport.py:584-587` 只覆盖值不移动槽位，`MESH_DELETE` 非合并且出队即 `mailboxes.release`（1255-1256），先 M3 后 M2、先新网格后旧删除两类乱序均成立。当前：改为每次 append `(key, seq)` 新 token、出队跳过过期 token（`transport.py:659-688,1327-1333`），顺序变为 `INSTANCE_UPDATE(M2)` → `OBJECT_TRANSFORM(M3)`、`MESH_DELETE` → 新 `MESH_UPDATE`，不再产生报告所述终态错误。残留：`_send_pending` 对 `MESH_DELETE` 仍在主题过滤前 `release`（1338-1341），但已 commit 块保留 10s（`330-334`），打开失败客户端会触发快照恢复；`revision==0` 未提交块仍有被并发立即回收的小窗口。 |
| 5. `SCENE_LOADED` 二次清空 + 绑 `scene_meta` | **成立**（部分后果措辞偏重） | **不成立**（均已修复） | 原时点：`on_load_post` 清一次（原 `runtime.py:1481`），`_send_pending` 出队再 `mailboxes.clear()`（原 `transport.py:1257-1258`）；发布与过滤均绑 `TOPIC_SCENE_META`（原 `runtime.py:1482`、`transport.py:86`、Py `client.py:1587-1590`、C++ 同样按单 topic 过滤），只订阅几何/实例的客户端确实收不到清空。小限定：“10 秒后即销毁”并非准点定时销毁，而是 `_retired` 惰性 `_trim` 门槛，且 `revision>0` 块 10s 内仍可读取；真正危险的是并发清掉 `revision==0` 未提交块及打断 `_send_pending` 丢整批。当前：二次 clear 已删除，`on_load_post`（`runtime.py:1741-1744`）与服务端过滤（`transport.py:1343-1344,1383,1397`）及双端客户端本地过滤（Py `client.py:1700-1713`、C++ `client.hpp:2979-2984`）均改为 `SCENE_TOPICS` 并集。**新发现的小漂移**：服务端 `SCENE_TOPICS` 含 opt-in `native_shader_trees`（`transport.py:119`），而 Python `SCENE_TOPICS`（`client.py:73-81`）和 C++ `has_scene_topic` 未含它——只订阅 `native_shader_trees` 的客户端仍会忽略 `SCENE_LOADED`。 |
| 6. 上行 32MiB 环回卷 / 未立即 materialize / 10s 零值节 | **成立**（细节已核实） | **大部分已修复**（仅极窄边界残余） | 原时点：Python 环无保护回卷（原 `client.py:664-677`）；C++ 连 ≥256KiB 也走环、扩容 `ensure_open` 销毁旧映射且默认不带 `request_id`（原 `client.hpp:761-809` 等），违反 `PROTOCOL.md:76`。服务端超预算分支不 materialize（原 `runtime.py:1163-1165`，注意其他三种主动 defer 分支当时已 materialize，报告引用行号准确指向超预算分支）。Windows `tagname` 新建全零节已实测为真（当时服务端裸调 `mmap.mmap`，原 `transport.py:155`）。当前：Python `_stage_payload`（`client.py:707-751`）有 inflight 区间重叠检测、≥256KiB 走独立块；C++ `stage_write_payload`（`client.hpp:2911-2937`）自动补 `request_id`、≥256KiB 走 `stage_write_blob`、小写 `write_guarded`；超预算处已调 `_materialize_deferred_payloads()`（`runtime.py:1201`）；服务端统一走 `open_existing_readonly_shm`（`transport.py:33-53`，先 `OpenFileMappingW`，不存在则抛 `FileNotFoundError`），彻底杜绝零值节。残余：inflight 保护 10s 未 ACK 过期后，若 Blender 卡 >10s 仍可回卷覆盖旧未执行写命令。 |
| 7. `echo=false` 全局抑制 + 写后本地快照不更新 | **成立** | **部分成立** | 原时点：只改全局 `known_materials`/`object_matrices`/`last_world_signature` 或指针级 `suppress_echo` 0.25s，其他客户端收不到事件且基线已更新不再补发（原 `runtime.py:989-1078`），违反 `PROTOCOL.md` self-echo 语义；Python SDK 写后不更新 `_scene` 也不拉快照。当前：多客户端时 `multi_client=True` 会 `publish(..., exclude_client=client)` 广播给其他人（`runtime.py:1211-1352`），且 mesh 的 `suppress_echo` 只在单客户端执行（1228-1229,1242-1243），故“其他所有客户端都收不到”普遍不再成立。**仍成立**：① Python SDK 写 ACK 不更新本地 `_scene`，`snapshot()` 也不主动拉取（`client.py:1255-1282,1718-1743`），默认 `echo=false` 下写完立即 `snapshot()` 仍是旧值；② 窄路径：`WRITE_OBJECT_TRANSFORM` 同时传 `material_uuids`/`name` 且 `echo=false` 时，先改了全局基线（`runtime.py:1257-1258`），但广播 payload 只有矩阵（1260-1265），其他客户端漏材质槽/名字变更。 |
| 8. `_UUID_INDEX` 跨类型与去重缓存错误 | **成立** | **基本修复**（仅规则字面差异无原危害） | 原时点：`_find_in_collection` 命中只测 `as_pointer()`（原 `writer.py:55-59`），跨类型会拿错对象报错（连带打停当时无保护的 timer）；Shift+D 副本去重前被索引后原 UUID 指向副本且不同步更新索引；`rebuild_uuid_index` 后到覆盖与 `ensure_unique_uuid` 先到保留规则相反。当前：`writer.py:55-66` 命中校验 `indexed.get(UUID_PROPERTY) == target_uuid` 且 `collection.get(name) == indexed`，两个高危后果均已消除。字面残留：`rebuild_uuid_index` 仍后到覆盖（`writer.py:80-90`），与去重规则字面不同，但缓存命中校验阻断了错写后果。 |
| 9. `memmove` 绕过位置脏标记 | **成立**（C 源码精确证实） | **不成立**（已改回 `foreach_set`） | 原时点：`writer.py:241-253` 优先 `ctypes.memmove` 到 `position` 属性缓冲。C 源码证实：`rna_MeshVertex_co_set` 调 `mesh->tag_positions_changed()`（`rna_mesh.cc:468-472`），而 `rna_Mesh_update`（`rna_mesh_api.cc:198-222`）只标脏法线缓存，不清 bounds/corner_tris/BVH（那些在 `mesh_runtime.cc:421-427` 的 `tag_positions_changed_no_normals` 中）。当前：`writer.py:246-252` 已统一用 `mesh.vertices.foreach_set("co", coords)`，`writer.py` 中已无写网格 `memmove`。**附带文档漂移**：`PROTOCOL.md:72` 至今仍写 `as_pointer() + memmove, with foreach_set fallback`，文档落后于代码。 |
| 10. C++ `read_scene` 持锁回调与 terminate | **成立**（全文 0 处 try/catch） | **部分成立**（大部分已修，仍有特定死锁/terminate 路径） | 原时点：`client.hpp` 3544 行内 `try`/`catch` 均为 0；`read_scene` 持普通 `std::mutex` 调 `fn`（原 2485-2488）重入死锁；`stop()`（2459-2464）先置 `running_=false` 再 `join()`，回调内自 join 抛 `system_error`，用户 catch 后析构再调 `stop` 因 `running_==false` 提前返回，`thread_` 仍 joinable 析构 → `terminate`。当前：`mutex_` 已改为 `std::recursive_mutex`（`4059`），同线程重入不死锁；回调均包 `try/catch(...)`（`2824,2835,2846`）及 `receive_loop` 外层兜底；`stop()`（`2778-2789`）检测自线程直接 return，不再自 join。**当前仍成立**：① 外部线程 T1 在 `read_scene(fn)` 回调内调 `stop()`：T1 持 `mutex_`（2811）并 `thread_.join()`，接收线程退出清理处需抢 `mutex_`（4033），双方死等；② 在接收线程回调内销毁 `Client` 对象：`~Client` 调自线程 `stop()` 提前返回，`thread_` 仍 joinable → 析构 `std::terminate`（并伴随 UAF）；自线程 `stop()` 后直接 `start()` 给 joinable `thread_` 赋新线程也会 `terminate`（2771-2775）。 |
| 11. Python `pyproject.toml` README 越界安装失败 | **成立**（本机实测复现） | **不成立**（已修复） | 原 `python/pyproject.toml:9` 为 `readme = "../README.md"`，当时 `python/README.md` 不存在。本机 setuptools 84.2.1 实测抛 `DistutilsOptionError`（文本与报告逐字一致；另用 `prepare_metadata_for_build_wheel` 亦复现）。当前 `readme = "README.md"`（`python/pyproject.toml:9`）且新增 `python/README.md`，实测可正常生成 wheel 元数据。 |
| 12. 离线 `load_blend()` 两个 Bug | **半成立**（uid 成立，必泄漏未复现） | **单次 uid 引用已修复；临时目录正常释放无泄漏** | ① `uid`：原 `loader.py:37-41` 无缓存、不写回，缺失 `_live_link_uuid` 时每次 `uuid4()` → 材质表键与 `material_uuids` 跨表引用确实断裂（普通未启用插件保存的 `.blend`）。限定：已有持久 `_live_link_uuid` 的 `.blend` 不受影响；实例内部 `source_uuid`/`mesh_uuid` 复用局部变量（原 239-240）彼此一致，断的是跨表引用（材质键、修改器引用、`active_camera_uuid` 等）。当前 `loader.py:38-48` 已加 `_uid_cache`（按 `as_pointer()` 缓存，单次加载一致），仅剩跨进程/跨次加载 UUID 不持久随机。② `_SceneBinOwner`：原代码确为 `close` 失败仍 `rmtree(ignore_errors=True)`、`__del__` 只跑一次（原 405-424），但本机在 numpy 1.26–2.6 多版本、真实 `load_blend` 正常释放路径下**均未抛 `BufferError`、均成功删除目录**（视图 `.base` 链保证视图先死根后死，numpy 视图不增加底层 mmap 的 Py_buffer 导出计数）。“每次非空加载必永久残留”这一强断言缺乏可复现支撑。两边版本共同的边界残留：进程退出时仍全局持有快照（当前 finalizer 在 atexit 删映射中的 `scene.bin` 失败被 `ignore_errors=True` 吞掉，留下 `scene.bin`），或进程崩溃/强杀。 |

### 3.2 第二节：中严重度问题（1–20）

| # | 原时点 28acf2a | 当前 HEAD 7448275 | 关键证据与修正/前提 |
|---|---|---|---|
| 1. 部分快照污染全局增量基线 | **成立** | **原具体跨主题污染机制已修** | 原时点：`inst.object_matrices` 等基线重写不在 `include_instances` 门控内（原 `runtime.py:708-711`），且 `_undo_diff_pending`、`_pending_source_updates` 被无条件清（原 1291 等）。当前：基线更新包在 `if include_instances:`（`runtime.py:826-833`）内，`_pending_source_updates.clear()` 只在双主题齐备（`874-875`），`_undo_diff_pending=False` 只在覆盖全部活跃场景主题（`1542-1543`）。全局 `_snapshot_pending`/`_pending_snapshot_topics` 字段与快照广播架构仍在（属四 #1）。 |
| 2. 一次性大共享内存块服务端长缓存 | **成立** | **不成立（已修）** | 原 `_payload_buffer`（原 `writer.py:1072-1088`）一律 `shm_cache.get_mapping` 缓存到断连（原 `transport.py:139-175`），绕过了 `materialize_payload` 的 `is_one_off` 临时关闭，导致 `-b-<uuid4>` 块句柄线性增长。当前 `writer.py:1130-1141` 对 `is_one_off`（`offset==0 and total_size==size`）临时打开拷贝为 bytes 后立即 close；仅客户端 32MiB ring 按 name 缓存一份。 |
| 3. `MESH_VERTICES_UPDATE` 只发位置/UV 编辑丢失 | **成立**（UVMap 前提仅限 EDIT） | **核心仍在，严重度已大幅缓解** | 当前 `collect_mesh_vertices_update` 仍只打包位置（`extractor.py:758-768`），双端只更新 `positions`（Py `client.py:1673-1675`、C++ `client.hpp:3358-3372`），法线/UV 不更新。`_has_user_mesh_attributes` 仍排除 `"UVMap"`（`sync_geometry.py:196-205`）。限定：① 调用 `_has_user_mesh_attributes` 排除 UVMap 的逻辑**只在 `mode_category == "EDIT"` 生效**（`sync_geometry.py:258-267`），SCULPT/POSE 下其他 UV 层也照样走快路径；② 快路径还需拓扑/材质绑定/顶点组等条件满足；③ 当前已拆 `:verts` 独立邮箱并在顶点数不符时恢复，只剩“快路径持续期间法线/UV 滞后、UVMap UV 编辑直到下次全量才同步”的问题。 |
| 4. `:eval` 网格回写映射错误 | **成立** | **成立（未修）** | `mesh_asset_uuid` 对非纯 MESH（有修改器/Shape Keys 或 CURVE/FONT 等）一律给 `<obj_uuid>:eval`（`extractor.py:696-707`）；`_find_mesh_by_uuid` 遇 `:eval` 要求 `obj.type=="MESH"` 并返回 `obj.data` 基网格（`writer.py:113-121`）。结果：CURVE 等报 `Mesh not found`（`writer.py:216-217`）；带 Shape Keys 或不变顶点数修改器的对象把求值顶点写进基网格 rest mesh（`241-252`）；增加顶点数的 Subdivision 因数量不符被拒绝（`221-230`）。 |
| 5. 增量删除只靠 `len()` 漏发 `*_DELETE` | **成立** | **成立（有前提）** | `detect_collection_size_changes` 仍只比集合长度（`sync_instances.py:550-560`），定向分支只遍历现存对象、不清 stale UUID（如 `sync_materials` `250-276`）。前提：同一 flush 窗口“删一增一”且后续只走定向路径。小修正：不必等 `full_snapshot=True`，非定向结构同步（如 `_structure_dirty` 触发 `publish_scene_structure_changes`，`runtime.py:932`）也会按 `known_materials - current` 补发 `MATERIAL_DELETE` 自愈。 |
| 6. MESH 对象重命名不增量推送 | **成立** | **成立（对渲染跟踪实例）** | 发送 `INSTANCE_UPDATE` 条件仍不含 `name` 变化（`runtime.py:727-739,804-815`）；已被渲染实例跟踪的 MESH 又被 `sync_non_mesh_objects` 跳过（`sync_instances.py:399-403`）。前提：对已被实例跟踪的渲染 MESH 成立；未被实例跟踪的 MESH 仍可通过 `SCENE_OBJECT_UPDATE` 推送名字。 |
| 7. 写回非原子/错误返回值/参数忽略 | **成立** | **全部成立（6 个子点均未修）** | ① `apply_material_write` 先改 name/use_nodes/颜色等，custom_props 失败返 False 且跳过 `update_tag()`（`writer.py:155-203`）；② `apply_modifier_write` ADD 失败不移除新建 modifier（`1455-1471,1503`）；③ `WRITE_MESH_DATA` 校验前先建 Mesh 并登记 UUID，失败留孤儿 Mesh（`328-362`），回滚快照不含自定义法线/平滑/权重/颜色（`261-313`），与 `PROTOCOL.md:77` 承诺不符（注：只产生孤儿 Mesh，不产生孤儿 Object，Object 在几何成功后 463 行才建）；④ SCENE custom props 忽略 `uuid`（`803-807`）；⑤ `world.use_nodes=False` 静默忽略 strength/env 仍返 `ok=True`（`644-650,664,669,693-694`）；⑥ 无视口时先移相机再返 False（`view_state.py:187-225`）。 |
| 8. `WRITE_RNA_PROPERTY` 改 UUID 等 | **成立** | **成立（未修）** | `data_path='["_live_link_uuid"]'` 直接 `container[key]=value` 无保留键检查（`writer.py:1041-1059`）；`_all_data_blocks()` 仍漏 `bpy.data.texts` 和 `bpy.data.collections`（`uuid_registry.py:38-53`）；`apply_text_block_write` 按 UUID 找不到时回退按 `name` 覆盖已有文本（`writer.py:1176-1202`）。小修正：`data_block_kind` 对 `COLLECTION` 是显式支持，对 Text 只是类型名大写巧合得到 `"TEXT"`；但 `_TARGET_COLLECTIONS` 确实显式支持两者，不影响“`_all_data_blocks` 漏分配 UUID”的结论。 |
| 9. 正交 `ortho_scale` 公式错误 | **成立**（括号系数笔误） | **成立（自由视图路径未修）** | 自由视图提取 `ortho_scale = view_distance`（`view_state.py:309`），回写 Path B 令 `view_distance = ortho_scale * 0.5`（`242-246`），而 Blender C 源码 `camera.cc:470` 为 `ortho_scale = rv3d->dist * sensor_size / v3d->lens`（默认 36/50 = **0.72**），`view_distance` 直接绑定 `dist`（`rna_space.cc:6560`）。报告括号写 `ortho_scale ≈ 1.389 * view_distance` 把比例写反了（1.389 是倒数关系），但最终数值结论正确：写 10 → 写 `view_distance=5` → 读回 5；真实 `ortho_scale` 为 `5*0.72=3.6`，恰为请求值的 **0.36 倍**。限定：相机路径 Path A（`view_state.py:188-204`）和相机提取直接读写 `camera.ortho_scale` 是正确的；自由 FOV 硬编码 `sensor_width=36`（`331,337,339`）成立。 |
| 10. 自定义属性闭环断裂 | **部分成立**（bool 子项一般情况错） | **部分成立（bool 子项同样需特定前提）** | 成立子项（当前亦成立）：灯光/世界提取与签名不含 `custom_properties` 而 SDK 允许写（`extractor.py:1329-1349,1457-1468`；`writer.py:613,689`），写后读不回；`bytes` 存为字节 IDProperty 后 `_to_json_compatible` 无 `bytes` 分支返回 None 被丢弃（`extractor.py:37-61,89-91`，`idprop_py_api.cc:639-660` 证实存读为 bytes）；`<key>__b64` 回退按普通字符串推送；`_` 前缀键被一刀切过滤（`writer.py:32`、`extractor.py:86`）。**不成立/夸大子项**：新建 bool 属性在 Blender 中走 `create_bool` 建 `IDP_BOOLEAN`（`idprop_py_api.cc:509-544`），读回仍是 Python `bool`（`91-93`），不会变成 `0/1`；只有**覆盖已存在的 `IDP_INT` 键**时才经 `IDP_int_set` 转成 int（`522-526`）。 |
| 11. `wait_for_snapshot()` 条件错误 | **成立** | **原机制已修，但当前标志仍非完整快照** | 原 `client.py:1168-1179` 检查 `_connected and _scene.revision > 0`，断线/`SCENE_LOADED` 又令 `revision` 递增（原 1593, 2058-2062），重连/切场景秒回空场景、首次连接被先发 meta/view 提前触发均属实。当前改为 `_connected and _ready_event.is_set() and _has_snapshot_data`（`client.py:1248,1253`），断线与 `SCENE_LOADED` 清 False（`1706,2201`），原“revision 恒≥1”机制已修。但 `_has_snapshot_data` 唯一置 True 点在接收循环 `2181-2185`：**任何非 `SCENE_LOADED` 且使 revision 增加的消息（含单条 `VIEW_UPDATE`/`FRAME_CHANGE`）都会置 True**，而服务端快照先 viewport/meta 后 geometry（`runtime.py:866-888`）；且 `request_snapshot()`（`328-330`）和 `set_subscriptions()`（`276-322`，清空本地数据后）均**不清 False**。实测只发 READY+一条 `VIEW_UPDATE`，`wait_for_snapshot(0.5)` 即返回 True 且 `meshes` 为空。 |
| 12. Python 回调单线程三重/四重缺陷 | **成立**（4 项当时均成立） | **仅回调内同步等待自锁仍在** | 回调仍在唯一接收线程同步执行（`_notify` `client.py:1306-1313` 等），回调内调 `read_image_pixels()`/`wait_for_ack()` 仍自锁等满超时（`570-574` 等 ACK 代码在 `1718-1734` 同一接收线程执行）。其余三项在当前已修：自线程 `stop()` 有特判并退出时关写环（`240-258,2211`）；普通回调异常已 `try/except Exception`（`1307-1313` 等）不再杀线程；`start()` 检查 `_thread.is_alive()`、`stop()` 仅在旧线程不活时置 None（`234-251`），不再产生双接收线程（小边界：慢回调未退出时调 `start()` 被静默吞掉且不恢复 `_running=True`，需旧线程退出后再调一次 `start()`）。补充原时点限定：当时普通异常杀线程后若先调一次 `stop()`（此时 `_running=True` 会置 False）再 `start()` 也能重启，非绝对不可恢复。 |
| 13. `read_rna_property()` 默认无 ACK | **成立** | **核心已修，剩易用性缺口** | 原默认 `request_id=None` 不带 id（原 `client.py:486-495`），服务端无 id 且 `ack` 非真时不发 ACK（原 `runtime.py:943-945`），docstring 承诺却拿不到 ACK，成立。当前 `client.py:536` 自动生成 UUID 作 `rid` 放入命令，服务端会发 ACK。残留缺口：方法仍只返回 `bool`（`546`）而不返回 `rid`、也不像 `read_image_pixels` 自己等待——用户若不显式传 `request_id` 且不挂 `on_write_ack` 回调，就无法用 `wait_for_ack(rid)` 取出结果。 |
| 14. 会话切换不粘滞 + 无 READY 超时 | **成立** | **成立（本机假服务实测复现）** | `switch_next()` 后非主动断线在 `finally` 将 `preferred_pid=0`（`client.py:2208-2209`），`_select_target` 找不到目标 pid 时回退 `idx=0` 即 `sessions[0]`（`2104,2115-2117`）；实测 A、B 两个假 Blender 会话下客户端切到 B 后 B 断连，客户端重连回 A（前提：未固定 `_pinned_port`、B 不是 `sessions[0]`）。TCP connect 成功即 `_connected=True`（`2140`），内层循环无 READY 截止期限（`2145-2156`），假服务不发 READY 超过 1.2s 仍 `connected=True` 且不故障转移（`wait_for_ready(timeout)` 只能让用户线程自己超时，不会让后台断线切换）。 |
| 15. `set_subscriptions()` 不补快照不清退订 | **成立**（宽限期括号措辞小误） | **客户端侧已修，服务端全局并集仍在** | 原客户端只发命令不清本地也不请求快照（原 `client.py:263-283`），服务端 `newly_activated` 按全局主题并集差集算（原 `runtime.py:1206-1216`），当时成立。当前 `client.py:288-322` 已在新增场景主题时主动 `request_snapshot()`、并清理退订主题在 `_scene` 的对应字典，主问题已解决。残余：服务端全局 `newly_activated` 逻辑未变（`runtime.py:1450-1460`），裸协议客户端（不主动补发 REQUEST_SNAPSHOT）仍受影响；`auto_request_snapshot=False` 且离线改订阅等窄边界仍可能漏初始快照。措辞修正：握手宽限期内的客户端在 `_recompute_active_topics_locked` 中是被 `continue` **跳过**（不计入并集），并非“作为 ALL_TOPICS 计入并集”（原 `transport.py:926-932`、当前 `1003-1009`）。 |
| 16. C++ 原始 JSON 拼接收裸换行 | **成立**（精确 11 处） | **不成立（11 处全改 `strip_json_newlines`）** | 原 `client.hpp` 恰有 11 处直接 `oss <<` 原始 JSON（原 2043,2131,2159,2182,2183,2209,2231,2251,2278,2346,2437），而 `send_app_message` 专门调了 `strip_json_newlines`（原 1992），多行 `dump(indent=2)` 会把一条 JSONL 命令拆成多段被服务端 JSONDecodeError 静默丢弃。当前 11 处全部改用 `strip_json_newlines`（当前 2344,2438,2470,2493,2494,2520,2542,2562,2589,2662,2753），函数实现（`722-760`）对字符串外换行删除、字符串内换行转 `\n` 转义，逻辑正确。 |
| 17. C++ 字符串/手写 JSON/共享内存边界 | **成立** | **部分成立（部分已修，主干解析与边界问题仍在）** | ① `parse_modifiers_array` 4 字段未 `json_unescape`：当时成立（原 1241-1244），当前已修（`1478-1481`）。② `json_unescape`：当时合法代理对变 CESU-8、`\uZZZZ` 经 `strtoul` 注入 NUL（原 683-690）成立；当前已正确合并合法代理对并用 `parse_hex4` 严格校验（`776-818`），只剩未配对孤立代理项仍输出 3 字节非法 UTF-8 的窄残留。③ `parse_json_object` 半截 return 与扁平递归合并/无深度上限：**当前与原时点均成立**（仍为 `void`，`1784` 起多处错误直接 return、无闭合 `}` 到 EOF 也返回；`3752-3753` 只看 `msg.event` 非空就按默认值更新 `WORLD_UPDATE`/`UI_CONTEXT_UPDATE` 等；未知嵌套对象在 `1819-1831` 扁平递归进同一 `msg` 且无深度限制，可覆盖外层同名字段/爆栈。前提：需对端发来语法残缺或恶意的单行 JSON，正常 TCP 分包因按 `\n` 切行不会触发）。④ 顶层 `offset/size` 与 `shared_memory.offset/size` 共用成员（当前 `1365-1367` 与 `2032-2033`）、负 offset 转 `size_t`：均成立。⑤ 未按 `READY.shared_memory_size` 约束映射、非 mailbox 块不校验 `offset+size`：成立（`client.hpp` 全文无 `shared_memory_size`，`MapViewOfFile` 映射整节，`3141-3148` 直接 `memcpy`；附带发现主环 `read_ring_slice` `1061-1082` 同样无映射长度边界检查）。 |
| 18. C++ socket 无限期阻塞/无法重启 | **成立** | **不成立（已修）** | 原时点仅设 `SO_RCVTIMEO`（原 3442-3443）无 `SO_SNDTIMEO`，`send()` 持 `send_mutex_` 可永久阻塞并卡住断线清理（原 3484）与 `stop()`；`socket()` 失败 `return` 而 `running_` 留 true 导致 `start()` 早退无法重启。当前已设 `SO_SNDTIMEO = 2000` ms（`3966-3967`），`socket()` 失败先 `running_.store(false)` 再 return（`3947-3949`），`start()` 可正常重启。残余小项：`connect()` 本身无连接超时（OS TCP connect 超时数十秒级而非永久）。 |
| 19. C++ `clear_scene()` 不全/越界切换重连 | **成立** | **成立（未修）** | `clear_scene()`（当前 `557-584`，原 `467-492`）均不重置 `view`、顶层 `frame`、`capabilities`（也不重置 `protocol_version`），却递增 `view_revision`/`scene_info_revision`，断线或 `SCENE_LOADED` 后残留旧相机/帧号/capabilities。切换方面：只要 `pinned_port_==0` 且已连接，`switch_next()`（仅 1 个会话）或 `switch_to(999)`/当前下标都会在 `3980-3985` 先置 switching 断开并 `clear_scene`（`4022-4039`），再在外层 `3923-3931` 计算回同一会话重连。 |
| 20. C++ 公共 `read_shared_memory_mailbox` 允许 `seq > expected_rev` | **成立**（两函数区分准确） | **成立（原样未修）** | 原公共 static 函数（原 `2391-2425`）只查 `seq < expected_rev` 不查 `>`，而同文件内部主路径 `read_mailbox_payload`（原 2702）明确拒绝 `>`——报告准确区分了两者，未混淆。当前公共函数原封不动在 `2707-2741`（`2731` 仍只查 `<`），且 `2732` 只查 `required_bytes > payload_size` 漏加 `offset`，`memcpy`（`2733`）无 `offset+required_bytes <= payload_size` 检查。`read_image_pixels`（`2690-2704`）默认 `request_id = {}` 时不带 id（服务端不发 ACK，这是报告未提的额外坑）；若用户传了 `request_id` 并并发读同图（服务端 `writer.py:1350` 复用 `image:<image_uuid>` 邮箱且 key 不含 mode），当先完成请求的尺寸较小且后一次图像内容/格式已变时，确会按旧宽高截出新图像字节（若同图内容未变且 mode 相同，数据本身相同，不算错数据）。 |

### 3.3 第三节：性能问题（1–8）

| # | 原时点 28acf2a | 当前 HEAD 7448275 | 核查结论与精度修正 |
|---|---|---|---|
| 1. `foreach_get/set` 因 `PROP_UNSIGNED` 回退 | **成立**（C 源码逐行吻合） | **主提取热路径已修，回写与无 NumPy 分支残留** | C 源码证实：`material_index`/`loop_start`/`vertex_index` 均为 `PROP_INT`+`PROP_UNSIGNED`（`rna_mesh.cc:2297,2404,2318` 等），`bpy_rna.cc:5946` 决定 `attr_signed=false`，`foreach_compat_buffer`（6073-6103）要求格式 `'I'`（BOOLEAN 要 `'?'`、INT8 要 `'b'`），传 `np.int32`/`array('i')` 落入 `6182` 起/`6259` 起的回退。精度修正：回退**不是逐元素调 RNA getter/setter**，而是先用 C 批量拷入/拷出 C 数组，再在 **C 循环**中做 `PyLong_FromLong`+`PySequence_SetItem`（get 6271-6316）或反向转换；“慢几个数量级”未经基准实测（方向正确，量级估计偏高）。当前已修 `extractor.py` 主提取（`np.uint32`/`array('I')`、BOOLEAN `np.bool_`、INT8 `np.int8`）、`sync_geometry.py:189`、`writer.py:271-278` 备份；**仍回退**：`WRITE_MESH_DATA` 回写 `foreach_set` 传 `np.int32` 的 `loop_starts`/`loop_totals`（`writer.py:413-416`）与 `material_indices`（`427-428`，及非 NumPy `array("i")`），以及 `np is None` 时 generic 属性统一 `typecode="i"`（`extractor.py:539-541`）导致 BOOLEAN/INT8 回退。 |
| 2. 邮箱缓存 FIFO 冒充 LRU（双端）+ C++ 不清理 | **成立**（当时双端确为 FIFO） | **不成立（双端均已改真 LRU 并清理）** | 原 Python（`client.py:1246-1262`）命中不动位置、淘汰最早插入；C++（`client.hpp:2653-2671`）同样命中不移动、超 128 删 `begin()`，且 `MESH_DELETE`/`SCENE_LOADED` 不清缓存。200 网格稳定循环访问必抖动的数学分析成立。当前 Python `client.py:1326-1342` 用 `move_to_end`/`popitem(last=False)`；C++ `client.hpp:3024-3047` 用 `std::list::splice` 到 `end()` 实现 O(1) LRU；且双端都在 `MESH_DELETE` 与 `SCENE_LOADED` 释放对应缓存（Py `1349-1359,1859,1704`；C++ `3052-3070,3377,3460`）。 |
| 3. 网格下行双重拷贝/临时大对象 | **成立** | **部分改善** | 原 Python 先 `bytes(memoryview)` 整块拷贝再各段 `.copy()`（原 `client.py:1307,1425-1506`）；C++ 先 `raw` vector 整块读入再分段拷入 `MeshData`。当前 C++ `decode_mesh_update`（`client.hpp:3181-3212` 等）和上行 `write_mesh_data` 先拼 `packed` 再写共享内存（`2415-2421`）仍原样存在；Python 去掉了部分显式 `.copy()`，但仍存在整块 bytes 读入和分段切片/缓冲转换，未做到纯 `memoryview` 零拷贝分段视图。 |
| 4. 签名比较省网络不省 CPU | **大部分成立**（dirty_pointers 范围被说宽） | **部分仍成立** | 原报告说 depsgraph 更新把 `dirty_modifiers` 标脏导致“对整个修改器列表反射”——当时 `flush_rest` 实际传了 `dirty_pointers` 并定向遍历命中对象（原 `sync_instances.py:257-270,570-575`），并非全场景所有修改器，但对命中对象仍做整栈 `bl_rna.properties` 反射 + `json.dumps` 签名；`poll_modifiers` 轮询路径本来就用 quick delta 预筛（“绕过预筛选”只适用 depsgraph 直推路径）。当前：纯位移已不再进 `dirty_modifiers`（`runtime.py:424-429`），签名改 `fast_value_signature` 不再 `json.dumps`（`sync_instances.py:217-218`），骨架签名也改 `fast_value_signature`（`172-178`）。**当前仍成立**：`_structure_dirty` 非定向全量结构遍历（`runtime.py:1627-1635` → `913-955`，对全部材质/灯光/骨架提取 payload 算签名，但几何只在 `mesh_unknown` 时重提，不是重提全部网格）；`sync_scene_info` 每 0.1s 无条件提取（`1616-1619`、`sync_scene.py:107-117`）；`check_unchanged=True` 仍完整提取进 scratch 并算 CRC32（`sync_geometry.py:109-139`）；`mesh_update_byte_size`（`extractor.py:616-653`）与 `_mesh_binary` 前段（`264-323`）平行重复扫描 UV/颜色/通用属性/切线条件（各算一次 `calc_loop_triangles()`）仍在。 |
| 5. 顶点权重 Python 双层循环与拷贝 | **成立（拷贝次数低估）** | **成立（代码未改）** | `extractor.py:161-183` 双层 Python 循环逐顶点访问 RNA `v.groups`/`g.group`/`g.weight` 未改。报告说“共 4 次内存复制”偏少：除 3 次 `.tobytes()` 外，`a + b + c` 左结合还有两次新 buffer 拼接拷贝，随后写入 `_mesh_binary` 缓冲再拷一次，若走 stage 暂存还要再拷进 mailbox 一次。 |
| 6. 接入时两次全量快照 + 快照广播所有客户端 | **部分成立**（“都连发两条/两次全量”有较多条件） | **部分成立（广播未变，触发条件同上）** | 广播成立且当前未变：`publish_scene_snapshot`（`runtime.py:838-911`）无目标客户端参数，统一走 `control.publish` 发给所有订阅者，且 `full_snapshot=True` 不查 hash 强制重提并重写邮箱。需要收窄之处：① Python/C++ **默认客户端**（未显式设置 `_subscriptions`/`has_custom_subs`）在 READY 后**只发 `REQUEST_SNAPSHOT`**，不会连发两条（原 Py `client.py:1579-1584`、当前 `1692-1697`；C++ 原 3265-3270、当前 3767-3775）；② 即便发了两条，若落在同一 timer tick 内，`while command` 循环会把它们合并，只执行一次 `full_snapshot=True`；③ 跨 tick 出现两次全量还需 `SET_SUBSCRIPTIONS` 激活了全局并集原本没有的新主题（`newly_activated` 非空）等条件。 |
| 7. 非写队列无预算 + 文本输入无限暂停 | **成立**（检测原理可补充） | **成立（代码路径仍在，局部已改善）** | 非写 `while command is not None` 无 `perf_counter` 预算（当前 `runtime.py:1475-1499`，队列容量 512 且边排空边入队，单 tick 可超 512 条）；`APP_MESSAGE` 在 `app_bus.dispatch` 主线程同步执行第三方回调（`app_bus.py:149-183`），慢回调无超时打断。文本输入时 `_is_text_input_active()` 命中 `return 0.05` 无最长等待上限（`1508-1511`）。原理精确表述：Win32 探针（`runtime.py:103-157`）只检查 `ImmGetContext(hwnd)` 返回的 HIMC 句柄**非 NULL**，并未检查是否正在 IME 组字；Windows 文本框获焦通常带 HIMC，所以经验现象合理，但纯代码事实是“存在输入上下文即暂停”。暂停期间非写命令和 `APP_MESSAGE` 仍执行（检查在它们之后），且当前已先调 `_materialize_deferred_payloads()`（`1510`）把上行数据拷出，暂停的主要是写回执行、快照下发与场景同步。 |
| 8. C++ 切行 O(N²) 无上限 + Python 大文本内联 | **成立** | **C++ 已修，Python 内联问题仍成立** | 原 C++ 每次 64KiB `recv` 后从 0 重新 `find('\n')` 且无 `pending` 上限（原 `client.hpp:3466-3479`），当时成立；当前已用持久 `scan_pos` 增量续扫（`3976,3997,4007,4013-4018`）并加 16 MiB 单行上限（`3974,3999-4002,4018`，超限断连）。Python `write_text_block` **当前与原时点均仍成立**：全文放 JSON `"text"` 内联发送（当前 `client.py:449-470`），不走共享内存（服务端其实支持 `command["shared_memory"]`，`writer.py:1193-1196`）；超过服务端 `MAX_INCOMING_LINE_BYTES = 4 MiB`（按 JSONL 序列化字节算，UTF-8/转义会更早触发）时，服务端先发一条**不带 `request_id`** 的失败 `WRITE_ACK` 再断开连接（`transport.py:1165-1183`），客户端因 `if ack.request_id:` 为假（`client.py:1728`）不写入 `_acks`、不 `notify_all`，`wait_for_ack` 只能等满超时。 |

### 3.4 第四节：架构问题（1–5）

| # | 原时点 28acf2a | 当前 HEAD 7448275 | 核查结论 |
|---|---|---|---|
| 1. 全局单例基线跨职责混用 | **成立** | **成立（结构性问题在，具体危害已收窄）** | `_snapshot_pending`、`_pending_snapshot_topics`、`_undo_diff_pending` 与全局 diff 基线字典仍在 runtime 单例上，`_execute_single_write_command` 仍直接改 syncer 私有基线字段（`runtime.py:1210-1355`），无 `(client_id, resource)` 维度状态机。小修正：mesh 的 echo 抑制其实存放在独立字典 `suppressed_mesh_echoes`（`sync_geometry.py:27,50-65`），并非与 diff 基线同一组字典；材质/transform/灯光/世界才是覆写 diff 签名基线。多客户端 `exclude_client` 广播与按主题门控基线更新已大幅缓解跨客户端漏事件。 |
| 2. 邮箱写入/发送/回收跨线程割裂与 ring 并发复用 | **成立** | **部分成立** | `begin_write` 锁内改奇数 seq、锁外填数据再 commit 的模式仍在（`transport.py:371-385,260-275`），回收由控制线程 `_send_pending` 处理 `MESH_DELETE`（`1338-1341`）触发，跨线程无统一顺序。当时 `_release_memory` 只捕 `OSError`，遇导出 `memoryview`（`handle.view`）`close()` 抛 `BufferError` 会打断 `_send_pending`（`1255-1258`），导致本批已出队最多 256 条消息未 flush 全部丢失（控制线程外层 `_run` 有 `except Exception` 不会死，原 `transport.py:693-694`），且 `revision==0` 新块立即 `_release_memory` 的路径确实存在——当时该机制链完整成立。当前：`_release_memory` 已捕 `BufferError/ValueError/OSError`（`320-324`）不再抛出，但后续仍执行 `unlink`（`325-328`）摘除块名，`revision==0` 被并发回收仍会使本次交付块失效并触发客户端恢复。另两点修正：`_send_pending` 中 `payload` 非空写 `mailboxes` 的代码分支（`1350-1358`）虽在，但当前所有网格发布点都只传 metadata，**该 mesh 二次写邮箱分支实际不可达**；主 ring 的 `write` 内部有 `self._lock` 与 seqlock 保护单次写安全，真正的缺陷是回卷无未读保护及 `APP_MESSAGE` 被覆盖后用 `request_snapshot()` 恢复（补不回瞬态消息且广播全场景快照，当前 Py `client.py:1452-1468`、C++ `3152-3154` 仍如此）。 |
| 3. C++ 单头文件上帝类与手写解析 | **成立**（行数精确） | **部分成立（行数与 include 已变，结构未拆）** | 原 3544 行、`Client` 约 1648 行（报告写约 1650 准确），漏 `<cstdio>` 和 `<iterator>` 属实。当前文件 **4086 行**、`Client` 约 **1889 行**（`2196-4084`），已补 `<cstdio>`（20 行）与 `<iterator>`（25 行）；单头文件聚合职责与手写裸指针 JSON 解析器仍未拆。 |
| 4. 回写错误处理与事务语义缺失 | **成立** | **成立** | 与二 #7 同源，`writer.py` 多个 `apply_*`（材质、transform、灯光、世界、相机、修改器）先改后验、失败不回滚也不 `update_tag()`，mesh 回滚快照字段不全且遗留新建空 Mesh。当前均仍在。 |
| 5. 协议、README 与能力宣告不一致 | **大部分成立** | **大部分成立（部分细节变化）** | ① README 主题列表：原与当前 `README.md:28` 都写“6 个主题”但把 `all` 算进去、漏 `ui_context`（`ALL_TOPICS` 当时与现在均为 6 个非 all 核心主题）；当前还有 opt-in `native_shader_trees` 未列。② README capabilities：`README.md:24` 写 `["app_message","subscriptions"]`，原 `runtime.py:252-259` 实际已 6 项（该报告“实际有 6 项”当时准确），当前 `runtime.py:267-278` 已增至 **10 项**；小限定：README 24 行处于 `APP_MESSAGE` 特性小节，更像强调该特性相关 capability，说成“宣称只有 2 项”略偏强。③ `has_capability("mesh_attributes")`：Python 端原与当前均**成立**（`types.py:56-72` `MeshData` 无 `prim_quads`/`tangents`/`generic_attributes` 字段，`client.py:1494-1644` 只解前 9 段）；对 C++ 不适用（C++ 解析全部 12 段）。④ `calc_tangents` 失败：`has_tangents=False` 但仍保留 `tangents_bytes=L*16` 并写入占位段（NumPy 分支现在填固定回退值 `(1,0,0,1)`，`extractor.py:410-417`），按 `PROTOCOL.md:124` 条件省略该段的第三方客户端会读错后续段——成立；`free_tangents` 漏调在原时点两分支均成立，当前 NumPy 分支已补（`411-412`），**非 NumPy 分支仍漏**（`531-536`）。C++ 因无条件 `off += tangents_bytes` 不错位。⑤ `vertex_weights` CSR 奇数 N 导致段尾 `4*(V+1)+6*N ≡ 2 (mod 4)`、后续 `prim_quads`/`generic_attributes` 不对齐：算术核实成立（`extractor.py:161-183,305,374-378`），与 `PROTOCOL.md:125` “4-byte-aligned buffers”承诺不符（当前 x86 `memcpy`/`frombuffer` 读取不崩溃，属契约/跨平台对齐问题）。⑥ `triangle_loops` 含 CORNER generic 属性（`extractor.py:290-291`）而 `PROTOCOL.md:116` 只写 UV 和 CORNER 颜色：属实（代码设计合理，文档漏写）。⑦ `duration_seconds` 未除 `frame_step`（`extractor.py:1552-1559`，`frame_count` 按步进算）：算术事实成立，C++（`client.hpp:3686-3692`）和 Python（`client.py:2039-2041`）fallback 也照抄同公式。补充限定：`duration_seconds` 按 `span_frames/effective_fps` 若解释为“时间轴原始跨度时长”本身可解释，但与 `frame_count` 并列时语义不一致，且 `span_frames` 未用预览区间（预览区间是否影响时长取决于产品定义）。⑧ 文档小项：`PROTOCOL.md` 仍写 `shared_memory (offset, size, slot)`（实际 mesh 邮箱 commit 返回 `name/offset/size/total_size/mailbox/revision`）、`WORLD_CLEARED` 行说明填在 payload 列（`PROTOCOL.md:46`）、漏 INT8 源属性支持（注意 `extractor.py:259,425-426` 会把 INT8 读成 int32 并对外标 `"INT"`，客户端看到的 data_type 是 `"INT"`）、表格仍写 `6-section`（现 12 段）、`§4` 仍写每网格单一邮箱块（未记录 `:verts` 双键）、`PROTOCOL.md:72` 仍写 `memmove`（代码已改）。 |

### 3.5 第五节：其他较低严重度问题

| 子项 | 原时点 28acf2a | 当前 HEAD 7448275 | 核查说明 |
|---|---|---|---|
| ctypes 未声明 `restype`/`argtypes` 句柄截断 | **成立** | **不成立（已补全）** | 原 `session_registry.py:29-40` `OpenProcess` 默认 restype `c_int`（32 位）截断 64 位句柄并可能符号扩展传给 `GetExitCodeProcess` 误判进程退出删会话文件；原 `runtime.py:118-137` `ImmGetContext`/`ImmReleaseContext` 未声明签名。当前 `session_registry.py:26-35` 与 `runtime.py:123-134` 均已声明 `wintypes.HANDLE` 与完整 `argtypes/restype`。 |
| `start()` 中途异常半初始化 | **成立** | **成立（有恢复途径，报告措辞略绝对）** | 当前 `runtime.py:248-256` 先挂 handlers 并设 `_registered=True`，之后 `publish_scene_snapshot()`（281 行）等若抛异常，timer 注册（282 行）不执行，再调 `start()` 因 `_registered` 为真早退。限定：并非绝对“永远无法注册”——`stop()` 可清理后重启，`on_load_post` 也有补偿补注册（`runtime.py:1736-1738` `if runtime._registered and not bpy.app.timers.is_registered(_timer_tick)`）。 |
| `READ_IMAGE_PIXELS` 同图并发顶掉 & 邮箱常驻 | **成立** | **成立（常驻释放条件比报告字面更窄）** | 服务端按 `image:<uuid>` 复用同一邮箱（`writer.py:1350`），key 不含 `mode`、客户端或 `request_id`。同图并发时后写覆盖先写：Python 因 `seq > revision` 返回 None 而假失败（`client.py:1400-1401,585-587`）；C++ 走公共 `read_shared_memory_mailbox`（允许 `seq > expected_rev`）可能截错字节。邮箱常驻：当前 `_send_pending` 只在 `MESH_DELETE` release mesh 键（`transport.py:1338-1341`），**连 `IMAGE_DELETE` 也不释放 `image:` 邮箱**（比报告说的释放途径更少）；`mailboxes.clear()` 只在加载 `.blend`（`on_load_post`）或插件停止时执行，单纯在 Blender 内切换活动 Scene datablock（`runtime.py:1525-1533`）并不清邮箱——所以每读一张图，其邮箱块一直常驻到下次打开 `.blend` 文件或停止插件。 |
| Python `snapshot()` 浅拷贝但共享对象被改 | **成立** | **成立** | `snapshot()` 只浅拷 dict/list，`scene_info`/`MeshData`/numpy 数组仍共享（`client.py:1255-1282`，docstring 也明示 shallow 约定只读）。实测 `FRAME_CHANGE` 原地改 `scene_info.frame_current`（`2079`）导致旧 `snap.frame` 与 `snap.scene_info.frame_current` 不一致。小修正：`MESH_VERTICES_UPDATE` 对 `mesh.positions` 是属性重绑新数组（`1673`）而非原地改旧 ndarray 内容，但因 `MeshData` 实例共享，旧浅快照的 `mesh.positions` 仍会跟着变。 |
| 跨线程关闭 mmap 漏捕 `BufferError`/`ValueError` | **成立** | **部分成立（`_close_shm` 主环路径仍漏）** | 当前 `_close_shm`（`client.py:1294-1300`）仍只捕 `OSError`，有导出 memoryview 时 `close()` 抛 `BufferError` 可穿透 `stop()` 或打断接收线程 `finally` 后续清理；`_read_shm_slice` 主环路径对已关闭 `_shm` 的 `ValueError`（及并发置 None 的 `TypeError`）无就地捕获，`read_image_pixels`（`585-588`）也不捕。改善部分：`_close_mailboxes`（`1361-1367`）和邮箱单释放（`1356-1359`）已补捕 `(OSError, BufferError, ValueError)`，`_read_mailbox_slice` 开头 unpack 也捕了 `ValueError`（但 `1405` `len(view)` 等处并发关闭仍可能抛未就地捕获的 `ValueError`）。 |
| 相同 `request_id` 串扰与断线残留 `_acks` | **成立** | **全部成立（未修）** | `_stage_one_off_blob` 对相同 `request_id` 先 `pop` 并 `_close_blob` 关闭上一笔未确认大写块（`client.py:696-699`），ring inflight 也按键覆盖；`_acks[request_id] = ack` 单值覆盖（`1731`）；`stop()` 与断线 `finally`（`2192-2207`）均不清 `_acks`（全文无 `_acks.clear()`，只有超 1024 淘汰）。重连后 `wait_for_ack` 可弹出上一会话的旧 ACK。 |
| 几何缓存 `mesh_mat_hashes`/`sculpt_payload_hashes` 清理不一致 | **部分成立**（`clear_caches` 子句小误） | **不成立（已全清）** | 原 `28acf2a:sync_geometry.py:388-394` `prune_stale_meshes` 确实两个都不 pop；但当时 `clear_caches`（30-35 行）**第 34 行本就清了 `sculpt_payload_hashes`**（只漏 `mesh_mat_hashes`），`reset`（41-47）两个都清了且 `on_load_post` 走 `reset`——所以原报告说 `clear_caches` 不清 `sculpt_payload_hashes` 及 `sculpt_payload_hashes` 跨场景残留不准确。当前 `clear_caches`/`reset`/`prune_stale_meshes`（`sync_geometry.py:30-48,414-422`）已全部清理两个字典。 |
| 离线加载与实时快照多处不一致（违背 README“完全一致”） | **成立（11 项核对均属实）** | **成立（11 项基本仍未改）** | README（`:35`、`:241`）承诺一致。用假 manifest 驱动真实 `load_blend` 验证：无 `images`、无 `armatures`（骨架对象仅可能作为 `scene_objects` 无骨骼表）、材质无 `textures`、不填 `uv_layers`/`active_uv_layer` 名称（注：激活 UV 的坐标数组 `uvs` 本身有导出，缺的是层名与多层 UV）、无 `vertex_weights`、无 world 时因 `types.py` `default_factory=WorldData` 给假默认世界而非 `None`（实时收到 `WORLD_CLEARED` 会置 None）、`use_nodes` 用 `nt is not None` 忽略开关（连带 `use_nodes=False` 时也按节点树覆盖基础色/环境参数，偏差比单纯标志更大）、离线用顶点法线而实时用逐角法线（离线自身 `per_corner_normals=False` 自洽）、`projection_matrix` 恒 None、FOV 固定 `sensor_width` 未考虑 `sensor_fit`。当前对应 `loader.py` 逻辑基本未变。 |
| `OBJECT_DELETE` 漏 `modifier_revision` / `FRAME_CHANGE` 漏 `scene_info_revision` | **成立** | **成立（未修）** | 仅 C++ 有这两个细粒度 revision（Python 只有全局 `revision`，报告括号限定准确）：当前 C++ `OBJECT_DELETE`（`client.hpp:3439-3446`）删 `modifiers` 只递增 `structure_revision`/`revision`；`FRAME_CHANGE`（`3721-3728`）改了 `scene_info.frame_current` 只递增全局 `revision`。依赖这两个特定 revision 的缓存漏失效。 |
| C++ `ostringstream` 6 位精度/locale、`read_json_mat4` 第 16 项误判 | **成立** | **全部成立（未修）** | `write_json_mat4`（`client.hpp:827-834`）及其他多个 float 输出直接 `oss <<` 无 `setprecision`（float32 精确往返需 9 位），全局 locale 非 C 时（宿主主动 `std::locale::global` 或 `setlocale`）会输出逗号小数或让 `strtod` 遇 `.` 提前截断。`read_json_mat4`（`637-653`）`out[idx++] = strtod(...)` 先自增后判 `next==p`：前 15 项为数字、第 16 项非数字时 `idx` 变 16 后 break，`out[15]` 被写 0.0 且返回 true（第 1–15 项非数字则正确返回 false）。 |
| 面板 `>=5` 主题显示 `"all"` | **成立** | **成立（未修）** | `panel.py:331-334`（原 `212-215`）`len(topics) >= 5` 就显示 `"all"`，而基础 `ALL_TOPICS` 是 6 个主题，少 1 个主题也显示 `"all"`（仅显示误导，不影响实际过滤）。 |
| `WRITE_OBJECT_TRANSFORM` 改共享材质槽不校验长度 | **成立** | **成立（未修）** | `writer.py:496-505`（原 `506-515`）直接 `obj.data.materials.clear()` 后 append，改的是 `DATA` 级共享网格材质槽（Alt+D 关联对象全部受影响），且不校验 `mat_list` 长度与原槽位一致。 |

---

## 四、当前 HEAD（7448275）仍成立的重点问题清单

如果用户关心的是“**现在这份代码还有哪些真问题值得修**”，原报告 1–332 行和末尾增补都不是最佳索引。以下是本次核查后确认的、在当前 HEAD 仍可静态确认的问题，按影响排序（行号均为当前 HEAD）：

### 第一优先级：仍可能造成数据污染、漏同步或核心 API 误判
1. **离线/离线跨次一致性与退出残留边界**（原 #12 残余）：
   - 无持久 `_live_link_uuid` 的对象在离线 `loader.py:38-48` 仅靠进程内 `_uid_cache` 随机生成，**跨两次 `load_blend` UUID 不稳定**（若下游做跨次 diff/引用匹配需注意）。
   - 进程退出时仍全局持有快照，当前 `weakref.finalize` 在 Windows 下会因 `scene.bin` 仍映射而删文件失败并留下残留（`loader.py:398-400,458`）。
2. **`:eval` 回写把求值顶点写进基网格**（二 #4，未修）：`extractor.py:696-707` + `writer.py:113-121,221-252`。带 Shape Keys 或不变顶点数修改器的网格会被静默写入变形后的 rest mesh；CURVE/FONT 直接报找不到网格。
3. **写回非原子与事务假回滚**（二 #7 / 四 #4，未修）：
   - `WRITE_MESH_DATA` 校验失败遗留绑定 UUID 的空 Mesh 与 `uuid_owners` 残留，回滚丢法线/权重/颜色等（`writer.py:261-386`）。
   - 材质/transform/灯光等先改字段后处理 `custom_properties`，失败返回 False 但场景已半改且不 `update_tag()`（如 `writer.py:155-203`）；`apply_modifier_write` ADD 失败留新 modifier（`1455-1504`）。
   - `WRITE_RNA_PROPERTY` 可通过 `["_live_link_uuid"]` 篡改 UUID（`writer.py:1041-1059`）。
   - `apply_custom_properties_write` 对 SCENE 忽略 uuid（`803-807`）；`world.use_nodes=False` 时 strength/env 被静默忽略仍回 `ok=True`（`644-694`）；无视口时先改相机矩阵再返回失败（`view_state.py:187-225`）。
4. **增量漏同步**（二 #5、#6、#3、邮箱队列残余，未修或残余）：
   - 材质/灯光/图像/骨架同窗口“删一增一”使 `len()` 不变时漏发 `*_DELETE`（`sync_instances.py:550-560` 及各定向分支）。
   - 已被渲染实例跟踪的 MESH 重命名不发 `INSTANCE_UPDATE`（`runtime.py:727-739,804-815` + `sync_instances.py:399-403`）。
   - 快路径 `MESH_VERTICES_UPDATE` 不同步法线/UV（`extractor.py:758-768`），EDIT 下名为 `"UVMap"` 的 UV 层移动不触发全量（`sync_geometry.py:196-205,258-267`）——虽已不再丢拓扑（`:verts` 邮箱 + 顶点数恢复），但 UV/法线会滞后到下次全量更新。
   - 发布队列 4096 积压满时，已提交邮箱的非关键 `MESH_UPDATE` 仍可能被丢弃/淘汰（`transport.py:578-613,662-705`），而客户端 `seq > revision` 分支不恢复（`client.py:1400-1401`）——这是当前“邮箱 seq 超前静默跳过”真实成立的窄残余场景（**注意不是增补 #1 说的共用邮箱原因**）。
5. **Python `wait_for_snapshot()` 仍会在快照未收齐时提前返回 True**（二 #11 当前形态）：
   - `_has_snapshot_data` 在收到任意一条场景事件（含 `VIEW_UPDATE`）后即 True（`client.py:2181-2185`），且 `request_snapshot()` / `set_subscriptions()` 不清除（`328-330,276-322`）。手动拉快照或切订阅后立即调用它，会拿到未完成的新批次。
6. **多客户端 `echo=false` 残余与本地快照滞后**（一 #7 残余）：
   - Python SDK 写完收到 ACK 后本地 `_scene` 不更新，默认 `echo=false` 下紧接着 `snapshot()` 仍是旧数据（`client.py:1255-1282,1718-1743`）。
   - `WRITE_OBJECT_TRANSFORM` 带 `material_uuids`/`name` 且 `echo=false` 的多客户端场景：全局基线已改但广播只含矩阵，其他客户端漏材质槽/名字变更（`runtime.py:1257-1266`）。
7. **`SCENE_LOADED` 与 `image:` 邮箱生命周期残余**：
   - 只订阅 opt-in `native_shader_trees` 的客户端会漏 `SCENE_LOADED`（服务端 `transport.py:112-120` 含该主题，Python `client.py:73-81` 与 C++ `has_scene_topic` 不含）。
   - 场景切换时控制线程可能消费旧 `MESH_DELETE` 并释放同 UUID 的新邮箱（`transport.py:1338-1341` 在主题过滤前执行 release），加上 `begin_write` 锁外填充窗口内 `revision==0` 块被 `release/clear` 立即回收/unlink（`320-334,371-399`），有跨线程生命周期缺口（多数常规情况有 10s 退休保留与客户端快照恢复兜底，需端到端验证实际表现——增补 #6 这一判断方向合理）。
   - `image:<uuid>` 邮箱并发读取仍会互相顶序号（Python 假失败；C++ 公共读函数允许 `seq > expected_rev` 时可能错截），且 `IMAGE_DELETE` 不释放 `image:` 邮箱，只在打开 `.blend` 或停插件时清理（`writer.py:1350`、`transport.py:1338-1341`、`client.hpp:2707-2741`）。

### 第二优先级：SDK 线程、会话、协议解析与 C++ 健壮性
8. **Python SDK 回调、会话切换与请求匹配**：
   - 回调仍在接收线程同步执行，回调内调 `read_image_pixels()`/`wait_for_ack()` 自锁等满超时（`client.py:1306-1313,570-574,417-424`）。
   - `switch_next()` 切到非首会话后非主动断线回退 `sessions[0]`；TCP 连接后无 READY 握手超时与故障转移（`2086-2118,2140-2156,2208-2209`）。
   - `read_rna_property()` 现在自动补了 `request_id`，但仍只返回 `bool` 不返回 `rid`，无回调时调用方拿不到该 id 去 `wait_for_ack`（`525-546`）。
   - `write_text_block` 大文本内联 JSON 超 4 MiB 触发断连且无 `request_id` 的超限 ACK，导致 `wait_for_ack` 只能超时（`449-470`、`transport.py:1165-1183`、`client.py:1728`）。
   - 浅 `snapshot()` 对象共享（`1255-1282`）；跨线程 `_close_shm` 只捕 `OSError` 及主环并发关闭 `ValueError` 外泄（`1294-1300,1436-1456`）；重复 `request_id` 关闭前一笔未确认 blob、`_acks` 单值覆盖且断线不清（`696-699,1731,2192-2207`）。
9. **C++ `Client` 线程与解析边界**：
   - `read_scene` 仍持 `mutex_` 调用户回调（`2810-2813`）：外部线程在回调内调 `stop()` 会与接收线程断线清理（`4033`）跨线程死锁；在接收回调内销毁 `Client` 或自线程 `stop()` 后立刻 `start()` 仍会因 joinable `thread_` 触发 `std::terminate`（`2771-2789`）。
   - 手写 JSON：`parse_json_object` 半截返回仍被当成有效事件按默认值覆盖场景字段、未知嵌套扁平递归无深度上限且覆盖同名字段、`offset/size` 成员冲突、共享内存 `offset+size` 边界检查缺失（甚至主环读取也缺范围检查）（`client.hpp:1365-1367,1784-1831,2032-2033,3141-3148,3752-3753`）。这些主要在对端发畸形/恶意 JSON 时触发。
   - `clear_scene()` 不清 `view`/`frame`/`capabilities`；未固定端口时 `switch_next()`（单会话）/`switch_to(越界)` 仍先断连清场景再重连同一会话（`557-584,3923-3931,3980-3985`）。
   - 公共 `read_shared_memory_mailbox` 仍允许 `seq > expected_rev` 且 `offset` 边界校验不全（`2707-2741`）；C++ `read_image_pixels` 默认 `request_id={}` 不发 ACK 问题仍在（`2690-2704`）。
10. **视图状态、协议契约与文档漂移**：
    - 自由正交视图 `ortho_scale` 提取/回写不成比例（真实约 0.36 倍）与自由 FOV 硬编码 `sensor_width=36`（`view_state.py:242-246,309,331-339`）。
    - `duration_seconds` 与 `frame_step`/`frame_count` 不一致（`extractor.py:1552-1559`）。
    - Python `has_capability("mesh_attributes")` 为真却不解析第 10–12 段（`types.py:56-72`、`client.py:1494-1644`）。
    - `calc_tangents` 失败仍写 `tangents_bytes=L*16` 占位段与 `has_tangents=False`（第三方按条件跳段会错位），非 NumPy 分支漏 `free_tangents()`（`extractor.py:410-417,531-536`）；CSR 奇数 N 后续段非 4 字节对齐。
    - README 主题/capabilities 过时（现 capabilities 10 项、核心主题 6 + opt-in 1 + `all`）；`PROTOCOL.md` 多处漂移（`slot` 字段、`6-section`、单邮箱块描述、`memmove` 描述、`WORLD_CLEARED` 表格列错位、`triangle_loops`/INT8 说明等）。
    - C++ 小项：6 位 `ostringstream` 精度/locale 敏感、`read_json_mat4` 第 16 项非数字返回 true、`OBJECT_DELETE`/`FRAME_CHANGE` 漏递增细粒度 revision。
11. **性能路径残余**（未做基准测试，仅代码机制）：
    - 非写队列无时间预算排空 + `APP_MESSAGE` 主线程同步回调（`runtime.py:1475-1499`）；文本输入 HIMC 非空即暂停且无最长等待（`1508-1511`）。
    - `_structure_dirty` 非定向全量结构提取（`runtime.py:1627-1635,913-955`）；`check_unchanged` 全量提取后再比 CRC（`sync_geometry.py:109-139`）；`mesh_update_byte_size` 与 `_mesh_binary` 双份平行扫描；`vertex_weights` Python 双层循环（`extractor.py:161-183`）。
    - 快照请求通过 `control.publish` **广播给所有客户端**而非定向发给请求方（`runtime.py:838-911`）。
    - C++ 网格解码/上行打包双重拷贝仍在；Python 部分整块读入与切片拷贝仍在。
    - `WRITE_MESH_DATA` 的 `loop_starts`/`loop_totals`/`material_indices` `foreach_set` 仍传 `int32`（`writer.py:413-428`）与非 NumPy generic 属性 `typecode="i"`（`extractor.py:539-541`）仍触发 `foreach` Python 回退。

---

## 五、对“2026-12-28 复核增补”（第 335–354 行，未提交）的逐条裁决

这段增补存在于工作区但**尚未提交**（`git diff CODE_REVIEW.md` 确认只新增了这 23 行，原 1–332 行未改）。对它的总体评价是：**意识到了原报告大量结论对当前代码已过时，这个方向是对的；但增补作者本身也混用了新旧时点、漏看了部分新修复，并写入了新的错误描述。**

### 5.1 “已过时/应撤销”5 条

| 增补条目（行号） | 裁决 | 理由与建议表述 |
|---|---|---|
| ① Timer 顶层异常永久停摆已撤销（339 行） | **撤销结论正确**（有 2 点小限定） | 当前 `_timer_tick`（`runtime.py:1681-1688`）与两个命令循环都有 `except Exception`，畸形命令不会打停 timer。限定：失败 ACK 仍需 `request_id`/`ack=True`；只捕 `Exception` 非 `BaseException`；场景同步段持续抛错会被顶层捕获后下 tick 重试，不会注销 timer 但可能持续跳过该 tick 后续同步。 |
| ② “Python 邮箱读取失败完全不触发恢复”已撤销（340 行） | **撤销核心结论正确，但标题与“序号不匹配”措辞有误** | 原报告第 56 行明确写了“**除‘打不开映射’外**”，从未说“完全不触发恢复”，增补标题树了稻草人。原报告点名的三项（重试耗尽、`seq<revision`、`payload_size` 越界）在 HEAD **确实已全部补恢复**（`client.py:1402-1413`），还新增了 `seq==0`、unpack 异常、长度不足恢复。但增补正文笼统写“序号不匹配调用恢复”**过度概括**：`seq > revision`（`client.py:1400-1401`）仍直接返回 `None` 不恢复，这又与增补自己“仍成立 #1”里的说法冲突。建议改为：“`seq < revision`（非零 revision）、`seq==0`、重试耗尽、解析/长度错误等分支均已恢复；唯独 `seq > revision` 视为同 key 被取代而不恢复。” |
| ③ `SCENE_LOADED` 只发 `scene_meta` 已撤销（341 行） | **撤销正确（描述不全但无错）** | `transport.py` 批次过滤改为 `topics & SCENE_TOPICS` 属实；此外 `on_load_post` 发布条件、`_send_pending` 二次 clear 删除、Python 和 C++ 客户端本地过滤也都已同步修复（增补只提了服务端一处，可补全）。注意 opt-in `native_shader_trees` 在双端 `SCENE_TOPICS` 定义不一致的小遗漏。 |
| ④ `pyproject.toml` README 路径错误已撤销（342 行） | **撤销正确** | 当前 `readme = "README.md"` 且 `python/README.md` 存在，本机 setuptools 实测构建元数据成功。 |
| ⑤ loader 临时目录依赖 `__del__` 链已撤销（343 行） | **对当前正常路径成立，但对旧版定性与“绝对不漏”表述不足** | 当前改用 `weakref.finalize`（`loader.py:458`），正常释放快照后可靠清理，不再依赖 `__del__` 链。但要补充两点事实：① 原 `28acf2a` 的“`mmap.close()` 必抛 `BufferError` 导致每次必漏”机理在本机多 numpy 版本下**当时也未复现**（正常释放时旧版也成功清理），所以它不只是“被 finalizer 修好了”，而是原报告的确定性泄漏断言本身就缺乏复现支持；② 当前 finalizer 在“进程退出时仍持有快照”下仍会因 Windows 映射未释放留下 `scene.bin`（`ignore_errors=True` 吞掉错误）。 |

### 5.2 “经复核仍可从当前代码确认”6 条

| 增补条目（行号） | 裁决 | 理由与修正建议 |
|---|---|---|
| 1. 邮箱序号超前静默跳过全量网格（347 行） | **大部分错误（作为当前代码复核结论不成立）** | 该条核心前提是“`sync_geometry.py` 为网格更新和顶点快路径写入同一 mesh mailbox”——**与当前 `sync_geometry.py:104` 直接相反**（当前已用 `mesh_uuid` 与 `f"{mesh_uuid}:verts"` 两个独立 key）。它还说“新网格缺少初始拓扑仍会被忽略”——也与当前 Python `client.py:1668-1678`、C++ `client.hpp:3847-3852,3874` 主动请求快照恢复相反。唯一属实的孤立事实只是 `seq > revision` 分支返回 None 不恢复（`client.py:1400-1401`），但同 key 下这通常是正常“被后继消息取代”语义；真正残余风险是**队列满丢弃非关键 `MESH_UPDATE`** 导致后继消息不来。建议整条重写为队列丢弃残余风险，或移入“已修复”。 |
| 2. 离线 `uid()` 进程内缓存随机 ID（348 行） | **对当前代码描述准确，但对旧报告的批评错误** | 当前 `loader.py:38-48` 确实只写 `_uid_cache` 不写回 block、跨次加载 UUID 不稳定，这部分准确。但增补说“旧报告所称‘同一 datablock 在一次运行中每次调用都随机、引用全面断裂’**表述过度**”是**混淆了时点**：`28acf2a` 的 `uid`（37-41 行）没有 `_uid_cache`，确实每次生成新 UUID，原报告当时完全没说错（仅有实例内部局部变量复用等小幅限定）。建议改为：“旧报告对 28acf2a 的描述当时成立；HEAD 已通过 `_uid_cache` 保证单次加载一致，当前仅剩跨次不持久化。” |
| 3. `wait_for_snapshot()` 完成判定仍需验证（349 行） | **态度合理，本次核查可直接下定论** | 当前确实检查 `_has_snapshot_data` 而非 `revision > 0`，重连/切场景立即拿空场景的旧机制已修。但增补说“需核对是否代表完整快照”——代码已能明确证明它**不代表完整快照批次**：收到 READY 后第一条 `VIEW_UPDATE` 等即置 True，且 `request_snapshot()`/`set_subscriptions()` 不清 False（见第二节 #11）。 |
| 4. 场景时长与 `frame_step` 不一致（350 行） | **成立（公式事实无误）** | `frame_count` 按 `frame_step` 步进计算而 `duration_seconds` 按 `span_frames/effective_fps`（`extractor.py:1552-1559`），当 `frame_step>1` 时按输出帧数回放理解确实不一致（Python/C++ fallback 公式同样未除步进）。语义上若把 `duration_seconds` 定义为原始时间轴跨度可解释，建议文档明确公式定义。 |
| 5. Python 邮箱 FIFO 已修正、C++ 待确认（351 行） | **Python 部分对，但措辞误伤旧报告；C++ 本次已确认也已改 LRU** | ① 增补说“初次报告中‘Python 与 C++ 都是 FIFO’的描述不准确”——**时点又错了**：`28acf2a` 时 Python（无 `move_to_end`）和 C++（vector 只 push 新项、命中不移动）**确实都是 FIFO**，原报告当时完全准确，是 HEAD 才修好的。② 增补留作“待独立确认”的 C++ 端，本次已确认当前也改成了真 LRU（`client.hpp:3024-3047` `splice` 到链表尾、`pop front` 淘汰）且补了 `MESH_DELETE`/`SCENE_LOADED` 缓存清理。因此这一条不应放在“当前仍成立的问题”下（它本来就在“仍成立”列表里，但标题写的是“已修正”，分类位置本身就混乱），应整体归入“已修复”。 |
| 6. 场景切换 mailbox 生命周期需端到端验证（352 行） | **成立（克制且方向正确）** | 对“`_send_pending` 已无第二次 `SCENE_LOADED` 清理”的描述属实；对跨线程生命周期缺少统一顺序的担忧有真实代码依据（`on_load_post` `runtime.py:1741-1744` 清理并立即写新快照，而控制线程 `_send_pending` `transport.py:1338-1341` 仍在主题过滤前消费历史 `MESH_DELETE` 并 release 同 key 邮箱，`begin_write` 锁外填充期间 `revision==0` 块可被并发回收 unlink）。同时应看到 10s 退休保留（`330-334`）和客户端打开失败/`seq==0` 快照恢复（`client.py:1382-1399`）能兜住多数常规交错，不必夸大为必然永久丢场景。 |

> **附带分类问题**：增补“仍成立的问题”列表里混进了第 5 条这种“问题已修正”的条目（甚至放在编号 5 写“Python 已修正”），列表组织本身较混乱。另外原报告第 6 行的 ZIP 排除声明在当前 HEAD 已过期（12/18 文件内容不同），如果 12-28 增补作者以“当前工作区”做复核，也应更新这条说明。

---

## 六、对如何阅读和使用这份审查报告的建议

1. **若要判断 `CODE_REVIEW.md` 作者当初是否认真、可信**：
   - **可信度高**。它不是 LLM 式的泛泛而谈或凭空编行号：3544 行 `client.hpp`、11 处 raw JSON 拼接、1 处 `pyproject` 报错文本、Blender `bpy_rna.cc`/`camera.cc`/`rna_mesh_api.cc` 精确行号与机制、`seq > revision` 公共函数与内部函数的细致区分，都指向真实深入的源码审查。
   - 明显弱点有两处：一是原报告 #12b 声称“已在本机 Windows Python 实测”的 `_SceneBinOwner` `BufferError` 必漏机理，在本机跨 5 个 numpy 版本、Python 3.12.16 下**无法复现**，其 CPython 析构顺序解释也与实际 `.base` 引用链不符（推测作者当时测试脚本额外持有 `memoryview(mmap)` 导出缓冲，或把显式 `close`/`rmtree` 与 GC 析构混淆）；二是少数条目把“特定前提下的风险”写成了普遍现象（如 #3 abort 对 C++ 也静默丢弃、`bool` 自定义属性读回变 int、`READY` 后都连发两条命令并触发两次全量、`ortho_scale` 括号里的 1.389 系数写反、几何缓存 `clear_caches` 清理子句等）。
2. **若要用它指导当前代码修复**：请使用本文件第四节的“当前 HEAD 仍成立清单”，不要直接用 `CODE_REVIEW.md` 前 330 行的优先级列表——前 1–11 号高危里大部分在当前已经修过，照旧清单返工会产生大量无效改动或误报。
3. **若要让 `CODE_REVIEW.md` 本身成为可靠的长期文档**：建议（由项目所有者决定，本核查不代改）：
   - 在文件顶部明确标注“**第 1–332 行仅针对提交 `28acf2a`（2026-12-25）有效，大量条目已在 `7448275` 修复，当前状态见核查更新**”；
   - 修正或重写未提交增补中有问题的条目（尤其是“仍成立” #1、#2 与 #5 的时态表述、撤销 #2 的措辞、撤销 #5 的机理说明）；
   - 更新 ZIP 过期说明（当前 zip 内 18 个文件有 12 个与 HEAD 源码实质不同，不应再作为“与源码一致”的排除依据）。
