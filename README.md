# 基于 MVCC、WAL 与 2PC 的事务型存储原型

方向：方向三（事务型存储：MVCC 与 WAL 恢复）  
扩展：2PC 跨节点事务、组提交  
语言：Python 3.10+；**运行时只使用标准库**，不需要 Docker 或外部数据库。

> 成员信息：组员1 / 组员2 / 组员3 为分工代号（组员1 为组长），提交前在报告封面和本文末尾替换为真实姓名、学号。代码注释已标注负责人。

## 1. 一条命令完整复现

在项目根目录执行：

```powershell
python run.py --demo
```

该命令自动运行 11 个单元测试和 E01–E10，包含真实进程硬崩溃、CLR 再崩溃、两个 TCP 参与者的 2PC、协调者/参与者崩溃和组提交对照。全部通过时最后打印 `E00`–`E10` 均为 `PASS`，退出码为 0。

无需手工创建目录、安装数据库或配置端口。2PC 实验自动选择本机空闲端口。若系统没有 Pillow，截图自动降级为 SVG，不影响实验判定；当前仓库证据已生成 PNG。`screenshot.png` 是由本次真实 stdout 渲染的图，不是人工屏幕捕获，图中标注了来源。

## 2. 三人独立复现

| 负责人 | 模块 | 一条命令 | 独立证据 |
|---|---|---|---|
| 组员1（组长） | WAL、三阶段恢复、CLR、时间旅行、组提交、证据入口 | `python run.py --only E04,E05,E06,E07` | `evidence/E04`–`E07` |
| 组员2 | 多进程 2PC、协调者/参与者崩溃恢复 | `python run.py --only E08,E09,E10` | `evidence/E08`–`E10` |
| 组员3 | MVCC、RC/SI、写偏差与锁修复 | `python run.py --only E01,E02,E03` | `evidence/E01`–`E03` |
| 公共回归 | 11 个核心单元测试 | `python run.py --only E00` | `evidence/E00` |

各人负责的板块边界如下（与 `docs/分工表.md` 一致）：

| 组员 | 负责板块（目录 / 关键文件） | 具体内容 | 独立实验 |
|---|---|---|---|
| 组员1（组长） | `src/mvccdb/wal.py`、`src/mvccdb/recovery.py`、`experiments/e04*`–`e07*`、`experiments/crash_worker.py`、`experiments/recovery_worker.py` | WAL JSONL 格式与 CRC、LSN、组提交、分析/重做/撤销、CLR 幂等、检查点、AS OF、evidence 采集 | E04–E07 |
| 组员2 | `src/mvccdb/twopc.py`、`experiments/e08*`–`e10*` | 真实 TCP 多进程 2PC、协调者与参与者状态机、决定前后崩溃恢复、多节点原子性 | E08–E10 |
| 组员3 | `src/mvccdb/storage.py`、`experiments/e01*`–`e03*` | MVCC 版本链、put/delete 与墓碑、RC/SI、快照读、first-updater-wins、写偏差与显式约束锁 | E01–E03 |
| 公共 | `tests/test_core.py`、`run.py` | 跨模块接口回归与一键证据采集，不属于任何一人的独立协议模块 | E00 |

三人之间只有 `src/mvccdb/wal.py` 一处公共依赖，由组员1 维护；其余文件可在各自板块内独立修改。

也可直接运行某个脚本；`--result` 是结果 JSON 输出路径：

```powershell
python experiments/e04_crash_matrix.py --artifacts .work/E04 --result .work/E04-result.json
```

## 3. 架构与唯一公共依赖

```text
组员3：LocalDB / Transaction     组员2：Coordinator / ParticipantNode
          |                                  |
          +-------------+--------------------+
                        |
             组员1：wal.py 公共接口
       append / read_records / recover / time_travel
                        |
                 JSONL + CRC + fsync
```

- **唯一公共依赖**：`src/mvccdb/wal.py`，由组员1 维护。
- 组员3 不直接拼接或解析日志行，通过公共接口写入、恢复和时间旅行。
- 组员2 不导入组员3 的存储模块；参与者账户状态机只通过公共 WAL 接口持久化。
- 修改日志字段时由组员1 修改格式与 CRC 逻辑，组员2/组员3 不重写序列化；三人分别重跑自己的实验编号。
- `run.py` 是组员1 负责的证据采集入口，不是第二个存储/协议公共依赖。

## 4. 核心语义

### MVCC 与隔离级别

- 每次 `put/delete` 生成一个版本；删除是 `tombstone=True`，与 JSON 空值区分。
- RC 每次读最新已提交版本；SI 在 `begin` 固定 `snapshot_lsn`，重复读不受后续写影响。
- 写操作先追加 UPDATE，再修改内存版本链；COMMIT `fsync` 后才对客户端确认。
- SI 使用 first-updater-wins 防止同键丢失更新；写偏差由显式约束锁修复，不声称 SI 可串行化。

### WAL 与恢复

记录是每行一个 JSON 对象，通用字段为：

| 字段 | 含义 |
|---|---|
| `lsn` | 全局单调递增日志序号 |
| `prev_lsn` | 同一事务上一条日志 LSN |
| `txid` | 事务标识；检查点为 `SYSTEM` |
| `type` | BEGIN/UPDATE/COMMIT/ABORT/CLR/CHECKPOINT_*/PREPARE/GLOBAL_* |
| `ts` | 记录写入的 Unix 时间戳；COMMIT 时间用于 AS OF |
| `key/value/tombstone` | UPDATE 的键、后像和删除标志 |
| `data` | CLR、检查点或 2PC 的扩展数据 |
| `crc` | 去除 `crc` 后规范化 JSON 的 SHA-256 |

恢复顺序：分析最后完整检查点与 winner/loser → 从检查点重做 UPDATE/COMMIT/CLR → 对 loser 逆序撤销并逐步写 CLR → ABORT 收尾。重复恢复不会重复回滚。

### 2PC 与组提交

- 参与者 PREPARE durable 后才能投 YES；协调者 GLOBAL_COMMIT durable 后才能发 COMMIT。
- 协调者决定前崩溃可安全全局中止；决定后崩溃必须重发同一决定。
- 参与者 COMMIT durable 后才应用余额，重启通过日志补做。
- 组提交把多个等待中的同步提交合并为一次 fsync，任何客户端都不会在共享 fsync 前收到成功。

## 5. 目录

```text
run.py                         # B：一键入口、evidence、截图、行数统计
src/mvccdb/storage.py          # A：MVCC/RC/SI/事务
src/mvccdb/wal.py              # B：唯一公共 WAL 接口与组提交
src/mvccdb/recovery.py         # B：分析/重做/撤销、CLR、AS OF
src/mvccdb/twopc.py            # C：TCP 参与者、协调者、恢复
experiments/e01...e10*.py      # 按人划分的独立实验
experiments/*worker.py         # B：真实崩溃/恢复子进程
tests/test_core.py             # 公共核心回归
evidence/E00...E10/            # 命令、输出、结果、截图、时间戳、manifest（E01+ 含原始 WAL）
docs/分工表.md
docs/答辩追问与现场改写清单.md
docs/要求逐条自查表.md
docs/指导书逐条核查与整改清单.md
docs/代码量口径.md
docs/实验判据.md
docs/本人复核与改写任务.md
docs/GIT提交指南.md
docs/答辩演练记录表.md
AI_USAGE.md
# 最终报告不随仓库预置；提交前由 tools/build_report.py 生成：
# 分布式数据库大作业报告_方向三.pdf
# 分布式数据库大作业报告_方向三.docx
```

## 6. evidence 规则

每个 `evidence/EXX/` 至少包含：

- `command.txt`：独立复现命令；
- `output.log`：未改写的 stdout/stderr 与退出码；
- `result.json`：结构化观测项、判定条件与 `passed`；
- `screenshot.png`：本次真实 stdout 渲染的终端图（非屏幕捕获，图中标注来源）；
- `timestamp.txt`：本地/UTC 时间与耗时；
- `manifest.json`：命令、时间、结果、判据与文件 SHA-256（E00 也已生成）；
- `artifacts/`：原始 WAL、恢复轨迹、依赖图、节点日志等（E00 无原始产物，只有测试输出）。

`evidence/summary.json` 是总入口；报告中的实验数字均标注对应 E 编号和文件。

## 7. 已知失效边界

1. 崩溃模型是进程硬终止，不模拟整机断电、磁盘损坏、拜占庭行为。
2. 本地检查点要求没有活动事务；与 commit/begin 并发时会抛 `TransactionError`（fail-stop），调用方需在静默窗口重试，不能假设可以任意交叠。
3. 未实现日志压缩和版本垃圾回收，长时间运行会积累版本与日志。
4. 时间旅行使用单节点 wall clock；不对多节点时钟偏差作保证。
5. 2PC 是阻塞协议。参与者长期不可用时，已决定事务需要等待重试；提交阶段存在短暂部分可见窗口，E10 明确展示。
6. 2PC 节点使用实验动态端口；生产部署需稳定地址/服务发现、超时重试和幂等消息去重。
7. 显式约束锁是单节点应用级互斥，不等于通用可串行化调度器。
8. 组提交性能取决于磁盘与并发度；E07 重复 5 次，报告取中位数与范围，不外推所有环境。
9. WAL 只把“最后一行”当作可截断的撕裂尾；中间记录 CRC 不符会抛 `CorruptionError`，不静默丢弃后续已提交记录。
10. txid 重启后从既有 WAL 的最大序号继续，避免新旧事务同名；跨进程 2PC 的事务名由协调者生成。

## 8. 报告重建（非评审运行前提）

评审只需 Python 标准库即可运行项目。重新生成 DOCX/PDF 报告才需要 `python-docx`、`reportlab`、`Pillow`、`pypdf`：

```powershell
python -m pip install -r requirements-report.txt
python tools/build_report.py
```

外部库仅用于报告/截图生成；核心系统与实验没有第三方运行时依赖。版本锁定见 `requirements-report.txt`，运行依赖说明见 `requirements.txt`。理论来源见报告参考文献。

## 9. 当前提交状态与待人工完成项

- 最终 PDF/DOCX **尚未随仓库提交**；`evidence/report_validation.json` 中旧文件的 SHA-256 已标记为 stale，重建报告时会被覆盖。
- 报告封面、`docs/分工表.md`、`AI_USAGE.md`、代码 owner 仍是“组员1/2/3”代号，需填真实姓名/学号。
- AI 原创性条款要求的“本人重写核心函数 + 本人设计破坏实验 + 答辩演练”无法由脚本代替，任务清单见 `docs/本人复核与改写任务.md`。
- 提交前顺序：`python run.py --demo` → `python tools/build_report.py`；不要用 `--only` 收尾（`--only` 会合并旧 summary，但最终 evidence 仍应以全量为准）。
