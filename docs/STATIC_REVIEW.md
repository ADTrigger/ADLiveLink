# ADLiveLink 静态 Review 结论

## 范围与方法

本次检查覆盖 Blender 插件、Python SDK、C++ header-only SDK、传输层和协议文档。检查重点包括事件生命周期、订阅门控、UUID、共享内存读写、TCP JSONL 分包、写回队列和异常处理。已对 `addon` 与 `python` 目录执行 Python `compileall`，语法编译通过。未启动 Blender，因此以下结论来自代码路径和跨模块协议对照，涉及实际 Blender RNA 行为的条目仍需集成运行验证。

## 发现摘要

| 编号 | 严重度 | 位置 | 结论 |
|---|---|---|---|
| F-01 | 高 | C++ SDK 共享内存读取 | C++ 客户端忽略 mesh mailbox 的 seqlock 和 revision，可能读到正在写入的数据 |
| F-02 | 高 | Blender 控制通道 | TCP 接收分块按块解码 UTF-8，跨块字符会被替换，命令内容可能被破坏 |
| F-03 | 高 | Python SDK 网格解码 | 对消息长度和数组形状校验不足，异常元数据可直接终止接收线程 |
| F-04 | 高 | Blender 控制通道 | 命令队列满时静默丢弃命令，调用方没有失败回执 |
| F-05 | 中 | Python SDK 接收循环 | JSON 或消息字段异常没有被隔离，单条坏消息会结束整个接收循环 |
| F-06 | 中 | Python 数据模型 | `WORLD_CLEARED` 将 `SceneSnapshot.world` 设为 `None`，与数据类声明及默认值不一致 |
| F-07 | 中 | Blender 定时器写回路径 | 单次 timer tick 无上限处理全部 deferred commands，批量写入会阻塞 Blender 主线程 |
| F-08 | 中 | C++/Python 共享内存恢复 | mailbox 读取失败时 Python 会请求快照，但 C++ 路径没有同等恢复逻辑 |
| F-09 | 低 | 传输线程生命周期 | `ControlChannel.stop()` 只等待 1 秒，超时后关闭 selector 和 socket，存在后台线程收尾竞态 |

## 详细问题

### F-01 C++ SDK 没有按协议读取 mesh mailbox

协议规定带 `mesh_uuid` 的几何消息使用带 seqlock 的 mailbox，并要求读者核对 sequence 和 revision。插件端确实在 mailbox 头部写 sequence、payload size 和 revision，Python SDK 也在读取前后校验 sequence。C++ 解析器只提取 `name`、`offset`、`size`、`total_size` 等字段，没有解析 `mailbox` 或 `revision`。`read_shm_payload()` 对所有外部共享内存直接 `memcpy`，没有读取 mailbox 头，也没有重试或一致性检查。

这会使 C++ 客户端在 Blender 正在覆盖 mailbox 时读取半旧半新的网格。大网格更新时可能出现几何撕裂、数组内容与控制消息不匹配，且问题具有低概率和难复现特征。

证据：[PROTOCOL.md](/D:/Codes/ADBL/ADLiveLink/protocol/PROTOCOL.md:118)、[client.hpp](/D:/Codes/ADBL/ADLiveLink/cpp/include/adlivelink/client.hpp:836)、[client.hpp](/D:/Codes/ADBL/ADLiveLink/cpp/include/adlivelink/client.hpp:1924)

建议在 C++ `ParsedMessage` 中加入 `mailbox`、`revision` 字段，并为 mailbox 增加和 Python SDK 等价的 seqlock 读取函数。对于 revision 已被新写入覆盖的消息，应丢弃该消息并触发限频快照恢复。

### F-02 TCP 接收分块会破坏跨块 UTF-8

Blender 控制通道在 `_read_client_commands()` 中先对每次 `recv()` 得到的 chunk 调用 `decode("utf-8", errors="replace")`，再拼接字符串和按换行切分。一个 UTF-8 字符的字节序列可能跨越两个 TCP chunk。此时第一个 chunk 会被替换字符结尾解码，第二个 chunk 也会被替换字符开头解码，原始命令无法恢复。

受影响的不只是 APP_MESSAGE。`WRITE_TEXT_BLOCK`、`EXEC_PYTHON`、材质名称和自定义属性都可能包含非 ASCII 字符。结果可能是名称损坏、脚本语法改变或 JSON 字符串失真。

证据：[transport.py](/D:/Codes/ADBL/ADLiveLink/addon/ad_live_link/transport.py:902)

建议在客户端缓冲区保留 `bytes`，先按 `b"\n"` 切分完整行，再对每一行单独执行严格 UTF-8 解码。解码失败应返回带 `request_id` 的错误回执，或至少记录并关闭该客户端。

### F-03 Python SDK 网格消息缺少边界校验

`_apply_mesh_update()` 根据控制消息中的 `vertex_count`、各段 byte 数和 `triangle_count` 直接对共享内存切片执行 `numpy.reshape()`。函数只检查共享内存读取是否返回 `None`，没有验证各段 byte 数之和不超过 payload 长度，也没有验证 `coordinates_bytes >= vertex_count * 12`、`indices_bytes >= triangle_count * 12` 等关系。`_apply_mesh_vertices_update()` 同样直接按 `vertex_count` reshape。

只要出现截断消息、版本不匹配或异常元数据，`ValueError` 就会从 `_apply_message()` 冒泡到接收循环。接收循环外层只捕获 `OSError`，因此客户端线程会退出，且调用方只能看到连接状态停止更新。

证据：[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1269)、[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1339)、[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1718)

建议在解码前统一执行长度、整数溢出和段布局校验。对坏消息捕获 `ValueError`、`KeyError`、`JSONDecodeError`，记录错误并继续处理后续消息，必要时限频请求快照。

### F-04 命令队列满时静默丢命令

控制通道的 `_commands` 队列容量为 512。收到命令后使用 `put_nowait()`，队列满时直接 `continue`，既不阻塞，也不向客户端返回错误。写回命令因此可能在高峰期无提示丢失。对调用方而言，`write_material()` 等方法只代表 TCP 发送成功，无法区分命令是否进入 Blender 主线程。

这会破坏批量材质、顶点和修改器写回的完整性，也使依赖 `request_id` 等待 ACK 的调用永久超时。

证据：[transport.py](/D:/Codes/ADBL/ADLiveLink/addon/ad_live_link/transport.py:921)

建议在队列满时给出明确的 `WRITE_ACK(ok=false,error=...)`，或者为控制命令设置有界背压和优先级。至少要让带 `request_id` 的命令得到失败回执。

### F-05 Python SDK 单条坏消息会结束接收线程

Python 接收循环对每一行执行 `json.loads()` 并调用 `_apply_message()`，外围只捕获 `OSError`。JSON 解码错误、字段类型错误、矩阵 reshape 错误、枚举值异常等都会跳出循环。线程结束后 `_connected` 在 finally 中被置为 `False`，客户端不会自动重启该线程。

这与网络断开不同。一个损坏或不兼容事件就足以使整个客户端停止接收，且没有向 `on_update` 或调用方报告具体原因。

证据：[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1715)、[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1726)

建议将 JSON 解析和单条事件应用放在逐消息的异常隔离块中。协议错误应被统计和限频记录，连接线程继续消费后续合法消息。

### F-06 `WORLD_CLEARED` 破坏 Python 数据模型不变量

`SceneSnapshot.world` 的类型标注和默认值都是 `WorldData`。收到 `WORLD_CLEARED` 后，客户端却将它赋值为 `None`。这使同一字段在运行期间出现两种类型，任何直接访问 `snapshot.world.world_uuid` 的代码都会在无 World 场景下触发 `AttributeError`。

证据：[types.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/types.py:181)、[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1570)

建议统一为 `WorldData | None` 并同步更新文档和调用示例，或保留 `WorldData()` 作为清空状态并增加显式 `has_world` 字段。

### F-07 deferred writes 在单次 timer tick 全量执行

`timer_tick()` 将所有收到的写回命令放入 `_deferred_commands`，随后 `_process_write_commands()` 取出整个 batch 并逐条执行。代码没有每 tick 的条数、耗时或字节预算。网格数据、修改器、RNA 反射和远程脚本都在 Blender 主线程执行。

当外部客户端连续发送大量命令时，单次 tick 会长时间占用主线程，拖慢视口、输入和 depsgraph 更新，并可能形成更大的待处理队列。

证据：[runtime.py](/D:/Codes/ADBL/ADLiveLink/addon/ad_live_link/runtime.py:917)、[runtime.py](/D:/Codes/ADBL/ADLiveLink/addon/ad_live_link/runtime.py:1196)

建议按命令数或墙钟时间分片处理，并让剩余命令留到下一 tick。对需要原子性的单个命令保留完整执行，但不要让无关客户端的批量命令阻塞整个 UI。

### F-08 C++ mailbox 读取没有 Python 同等的恢复路径

Python mailbox 读取在发现 revision 被覆盖或 seqlock 不稳定时会调用 `_request_slice_recovery()`，限频发送快照请求。C++ SDK 的 `read_shm_payload()` 只在 ring generation 校验失败时调用 `trigger_torn_recovery()`。由于它没有识别 mailbox，mailbox 撕裂既不会被检测，也不会触发恢复。

这会造成两套 SDK 在同一协议下表现不同。Python 可能丢弃并恢复，C++ 可能把不一致的网格提交到场景状态。该问题与 F-01 相关，但影响的是错误后的恢复语义。

证据：[client.py](/D:/Codes/ADBL/ADLiveLink/python/adlivelink/client.py:1195)、[client.hpp](/D:/Codes/ADBL/ADLiveLink/cpp/include/adlivelink/client.hpp:1916)

建议在 C++ 修复 mailbox seqlock 读取时复用同一套限频恢复策略，并在文档中明确“消息被新 revision supersede”时的处理。

### F-09 `ControlChannel.stop()` 存在收尾竞态

停止逻辑只对控制线程 `join(timeout=1.0)`。超时后仍继续清理客户端、关闭 wake socket、关闭 selector 和 server socket。控制线程如果此时仍在 selector 循环或处理客户端事件，可能访问已关闭对象，产生异常打印、资源重复关闭或未完全退出的后台线程。

证据：[transport.py](/D:/Codes/ADBL/ADLiveLink/addon/ad_live_link/transport.py:1020)

建议先让线程确认退出，再关闭其独占的 selector 和 socket。若必须保留超时，应把超时视为明确的停止失败并延迟资源销毁，避免后台线程继续使用已关闭对象。

## 建议修复顺序

1. 先修复 F-01 和 F-02。它们直接影响几何数据一致性和所有含非 ASCII 内容的写回命令。
2. 接着修复 F-03、F-04、F-05，保证异常消息和高负载不会静默终止或丢失客户端操作。
3. 再统一 F-06、F-08 的 SDK 数据模型与恢复语义。
4. 最后处理 F-07、F-09 的调度和线程收尾问题。

## 未在本次静态检查中确认的事项

- 未在 Blender 5.3 进程中执行 depsgraph、编辑模式、雕刻模式和 Undo/Redo 的实际事件序列。
- 未测量真实网格规模下的 `to_mesh()`、共享内存复制和 timer tick 耗时。
- 未验证 Windows `mmap`/命名共享内存在不同权限和多进程退出顺序下的具体系统行为。

