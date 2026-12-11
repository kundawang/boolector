# UID45 验证证据汇总（均在本机 Ubuntu-24.04 / gcc 13 / cmake 4.5 实跑）

1. 主门禁：`bash verification/uid45_bounded_input/run.sh`
   - 结果：退出码 0，30 行 [PASS]，结尾 `ALL CHECKS PASSED`。
   - 原始输出：`gate-final-30checks-pass.log`。
   - 用平台同款调用链复跑：
     `wsl.exe -d Ubuntu-24.04 --cd /home/life666/feedback/uid45 --exec /bin/bash -lc "bash verification/uid45_bounded_input/run.sh"`
     返回 `INNER_RC=0`，约 0.5 秒。
2. 内存安全：把 `src/btorslice.c` 以 `-fsanitize=address,undefined -g -O1`
   编译并与既有静态库重新链接，再运行同一门禁（独立 GATE_WORKDIR）：
   退出码 0、30 行 PASS，日志中无 AddressSanitizer / UBSan / LeakSanitizer
   报告。原始输出：`gate-under-asan-ubsan-pass.log`。
3. 既有回归无破坏：另配 `TESTING=ON` 构建（复用本机已构建的 GoogleTest 与
   deps/install 的 Btor2Tools、CaDiCaL 静态库）。
   - 32 个 test* gtest 二进制逐个运行全部通过；其中 testmodelgen 的 27 个用例
     需要 PATH 上存在 `python`（测试通过 contrib 模型校验脚本调用 python3），
     用 `/tmp/uid45-bin/python -> /usr/bin/python3` 垫片后 27/27 通过。
   - `ctest -L testcases -j 8`：933/933 通过（见 `ctest-testcases-933-pass.txt`），
     覆盖 test/log 下既有 SMT-LIB2/BTOR/BTOR2 用例。
4. 构建：默认 `cmake -S . -B build -G Ninja -DCMAKE_POLICY_VERSION_MINIMUM=3.5
   -DCMAKE_BUILD_TYPE=Release -DTESTING=OFF -DPYTHON=OFF -DUSE_LINGELING=OFF
   -DUSE_CADICAL=ON`（Btor2Tools/CaDiCaL 用 deps/install 预建静态库），
   `boolector-bin` 目标在 `-Wall -Wextra` 下无警告无错误。
