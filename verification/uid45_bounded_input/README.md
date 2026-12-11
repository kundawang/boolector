# UID45 验收门禁：有界输入、固定切片点取消与跨进程恢复

本目录是任务“高密度断言输入的有界切片处理”的可执行验收。平台的运行脚本只需
执行下面这一条命令（与 `B-run.cmd` 中调用的 Linux 命令逐字一致）：

```bash
bash verification/uid45_bounded_input/run.sh
```

成功时最后一行打印 `ALL CHECKS PASSED: uid45 bounded-input slice/cancel-resume gate`，
进程退出码为 0；失败时打印 `GATE FAILED: ...` 并以非零码退出。热构建树下整轮
通常在 1 秒内完成（不含 `run.sh` 里的增量构建检查），远低于录制脚本的时间预算。

`run.sh` 会先对仓库根目录的 `build/` 做一次增量 `boolector-bin` 构建（已是最新时
为空操作），然后用 `python3 -I` 运行仅依赖标准库的 `gate.py`。可用环境变量覆盖：

- `BOOLECTOR_BIN`：被测 `boolector` 二进制（默认 `<repo>/build/bin/boolector`）。
- `GATE_WORKDIR`：会话与产物目录（默认 `/tmp/uid45-slice-gate`，每次运行先清空重建）。
- `GATE_BUILD_DIR`、`GATE_CMAKE`、`GATE_BUILD_JOBS`：构建目录、cmake 与并行度。
- `GATE_SKIP_SCALE=1`：跳过约 207 KiB / 3000 条断言的缓冲区规模探针。

## 交付的产品能力

改动落在求解器主程序，而不是只在测试脚本里模拟：

- `src/btorslice.h`、`src/btorslice.c`：新增的有界切片会话前端，编译进
  `boolector` 可执行文件（`src/CMakeLists.txt` 的 `boolector_src_files`）。
- `src/btormain.c`：`boolector_main` 入口在 `argv[1] == "--slice-session"` 时
  转交 `btorslice_main`；不带该标记的原有 `boolector [options] FILE` 路径
  一行行为都没有改变。

新协议是同一入口下的可选子命令，全部状态落在会话目录，恢复不依赖任何上一次
进程内存：

```text
boolector --slice-session init     --input F --dir D [--buffer 4096]
boolector --slice-session scan     --input F [--buffer N]
                                   [--points A,B,...] [--manifest P]
boolector --slice-session advance  --dir D (--stop-assert A | --stop-ordinal O)
                                   [--cancel] [--buffer N]
boolector --slice-session finalize --dir D
```

关键实现事实：

1. 输入通过固定容量的读窗口（默认 4096 字节，`--buffer` 可在 256..1 MiB 调整）
   分块读取，进程不会把整份文件读入内存；窗口高水位以
   `uncommitted_buffer_max` 字段如实上报。扫描器只额外缓存“当前正在扫描的那一个
   顶层命令”的原文（`fragment_max`），内存占用与文件断言总数无关。
2. 顶层边界扫描识别括号深度，并正确跳过 SMT-LIB2 的 `"..."` 字符串（含 `""`
   转义）、`|quoted symbol|` 和 `;` 行注释；每条命令给出绝对字节区间
   `[start_offset,end_offset)` 与起始行，切片点因此可以被重复定位。
3. `advance` 每提交一条完整命令就把该命令原文逐字追加到
   `D/committed.smt2`（提交日志），并把 `checkpoint.state`（`tmp+rename`
   原子替换）更新到该命令的结束偏移；`checkpoint.json` 与 `events.jsonl`
   是人读快照与事件流。`--cancel` 在到达固定点、边界落盘后以专用退出码 75
   （`BTOR_SLICE_CANCELED_EXIT`）结束，JSON 中 `canceled:true`。
4. 恢复时新进程从 `checkpoint.state` 读边界，`fseek` 到该偏移后只读取新片段；
   各片段的 `start_offset` 严格等于上一段的 `end_offset`，区间连续且互不重叠，
   不会从原输入重读已确认断言。已确认命令通过磁盘上的提交日志重建到新求解进程，
   这是检查点的事件溯源重建，不是重放输入缓冲。
5. `finalize` 把 `committed.smt2` 与检查点之后的输入尾部拼接成 `final.smt2`，
   交给**生产环境的** `btor_parse_smt2` SMT2 解析器和 Boolector 求解器求解，
   并按与 `boolector -m` 完全相同的方式打印 `sat`/`unsat` 与 SMT2 模型。
   因而切片运行与整段运行求解的是同一条命令序列、同一个公式。
6. 语法失败（截断的未闭合命令）时，扫描器不推进检查点，而是在 JSON 错误信封里
   给出 `unconfirmed_fragment:{start_offset,end_offset,start_line,bytes}`，
   即未确认片段在原文件中的精确边界；`checkpoint.state` 保留在最后一个干净边界。

## 固定验收负载与切片点

`gate.py` 用确定性生成器在 `$GATE_WORKDIR/gate-high-density.smt2` 生成固定输入：

- 1 行 `(set-logic QF_BV)`，随后 150 个重复的位向量断言块，每块一条
  `(declare-fun bv{k:04d} () (_ BitVec 32))` 和一条
  `(assert (= bv{k:04d} #x{k:08x}))`，最后 `(check-sat)`；
- 文件恰好 **10380 字节**（约 1 万字节的高密度重复 BV 断言）；
- 每个变量被钉死到等于其编号的常量，SAT 模型完全确定，可独立语义核对。

固定切片点为断言序号 **#30、#60、#90、#120**（对应全局命令序号 61/121/181/241，
字节边界由 C 扫描器与 Python 逐行记账双向核对）。错误场景把文件在第 72 条断言
之后截断，并追加半条第 73 条断言，制造固定位置的未闭合片段。

## 两项核心门禁的核对方式

门禁一：功能正确与兼容（`gate.py` 中对应 G1/G3/G4/G5/G6）

- 普通入口 `boolector -m gate-high-density.smt2` 的 `sat` 与 150 个变量模型
  作为基线；模型按 `(define-fun ... (_ BitVec 32) #b...)` 解析并逐个核对
  `bv{k:04d}=k`。
- 链式流程：`init` 后用四个**互相独立的新进程**依次 `advance --stop-assert K
  --cancel`（退出码 75），再由新进程 `finalize`；其标准输出与基线**逐字节相同**
  （SAT 行加完整模型块），模型语义同样全部正确。
- 对每个固定点还单独跑一轮“init → 该点取消 → 新进程 finalize”，四轮结果都与
  基线逐字节一致，证明任意固定点都是合法恢复边界。
- 两次 `scan --points ...` 的点坐标完全一致；C 扫描器给出的偏移/行号与 Python
  独立记账一致，保证取消位置可重复定位。
- 截断语法错误用例断言错误信封中的未确认片段区间
  `[4986,5014)`、第 146 行、28 字节，且检查点仍停在 assert #72 的干净边界、
  日志逐字保留、输入文件 SHA-256 不变。
- 错误之后：普通单命令入口运行合法小文件 `small-legal.smt2` 得到
  `sat` 与 `a=#b1010`；另起全新切片会话处理完好的高密度文件，结果仍与基线
  一致，证明下一问题从干净边界开始、无跨问题状态串用。
- 兼容性：`boolector --version` 正常；不带 `-m` 的普通入口对 SAT 文件保持历史
  退出码 10；仓库自带回归语料 `test/log` 中 5 个真实用例
  （`smttrue`、`smtrepeat`、`smtaxiombvxor64`、`smtaxiombvule1`、
  `smt2perr078`）的结论/错误信息与历史行为一致。

门禁二：有界运行质量（对应 G2 与链上每一步）

- 固定高密度输入上，`scan` 与四次取消 `advance` 上报的
  `uncommitted_buffer_max` 均不超过 **4096**；最大单命令片段 `fragment_max`
  仅 37 字节（生成器模板的实际长度），同样不超过 4096。
- 约 207 KiB / 3000 条断言的规模探针下窗口高水位仍是 4096，命令计数
  6002/断言 3000 正确，说明未提交缓冲不随文件线性增长。
- 链上每段 `start_offset == 上一段 end_offset`，`segment_bytes` 与区间长度
  一致；提交日志 241 行（set-logic + 前 120 块的 declare/assert）与原文件
  对应行逐字相同，证明没有靠丢弃断言压低内存，也没有重放已确认的输入片段。

每次运行的机器可读结果写在 `$GATE_WORKDIR/gate-result.json`（含 14 项记录检查
与各点边界坐标），会话目录保留 `checkpoint.state`、`checkpoint.json`、
`committed.smt2`、`events.jsonl`、`final.smt2`、`final.json` 供人工复查。

## 开发期回归（本次改动的额外验证）

在同一基线源码上另配 `TESTING=ON` 构建（复用本机已构建的 GoogleTest 与
`deps/install` 中的 Btor2Tools/CaDiCaL 静态库）：

- 32 个 `test*` gtest 二进制全部通过（`testmodelgen` 需要 PATH 上有 `python`
  别名指向 `python3`，这是该测试本身调用模型校验脚本的环境要求，与本改动无关）。
- `ctest -L testcases -j 8`：**933/933 全部通过**（约 9 秒），覆盖仓库既有的
  SMT-LIB2/BTOR/BTOR2 回归用例，默认入口行为无回归。

## 文件清单

```text
verification/uid45_bounded_input/
├── README.md      # 本说明
├── run.sh         # 平台唯一调用的一键入口（增量构建 + 运行 gate.py）
└── gate.py        # 确定性负载生成、切片编排、双门禁断言与 JSON 结果
src/btorslice.h    # 切片协议接口与 4096 字节边界常量
src/btorslice.c    # 有界窗口/边界扫描/会话检查点/日志/finalize 实现
src/btormain.c     # 入口分发（仅新增 --slice-session 分支与 include）
src/CMakeLists.txt # 把 btorslice.c 加入 boolector 可执行目标
```
