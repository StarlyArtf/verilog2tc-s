# Verilog转TC (`verilog2tc`)

将 **Verilog RTL** 直接编译为 **Turing Complete (图灵完备) v16 自定义元件或独立架构板 (`circuit.data`)** 的编译器工具链。

> **衍生项目说明：** 本项目基于末影苦力怕的 `verilog2tc` 修改而成，添加了更好的布局器，修复了原版的一些问题。

## 核心特点

1. **字级综合（Word-level Synthesis）**。Yosys 保留加法、移位和寄存器等字级单元，由转换器映射到 TC 原生元件。
2. **原生元件映射与自动模式融合**
   - **存储与控制**：`register_word` / `register_bit`（寄存器）、`counter`（计数器，自动识别 `q <= q + 1` 与带载入/复位的计数器）、原生 v16 RAM（多端口 SRAM、可配置流水线的 DRAM）、`constant`（常量）、`mux_word`（多位选择器）、`switch_word` / `switch_bit`（开关）。单比特常量使用原生 `on` / `off`。单比特选择器先做常量传播和代数化简，其余情况展开为 NOT、AND 和 OR 门，以兼容游戏加载。
   - **算术与比较**：`add`（加法器）、`mul`（乘法器）、`div`（整除器，支持无符号及有符号）、`mod`（模余器，支持无符号及有符号）、`less_s` / `less_u`（有符号/无符号小于，自动派生 `>`, `<=`, `>=`）、`equal`（判等器）、`inc`（递增器，自动融合 `a + 1`）、`neg`（取反器，自动融合 `-a` 与 `a - b`）
   - **译码**：默认使用离散比较和选择逻辑。`--field-decode` 将拼接字段与常量的比较拆为各连续字段的独立比较，同一字段共享静态索引器。例如 `io_inst[14:12]` 可以直接驱动 8 个三位比较器。规划器按 FDP 的 `(controls + 1) * cases` 估算合并字段的收益。它会重组被拆散的共享字段，并在直接比较中尝试复用 9～16 位的组合键（如 `{funct3, opcode}`）。当估分相同或组合键预计超过保守的克隆预算时，优先保留独立选择字段。对于至少 8 个常量判等组成的单比特或树，综合器还会按共同字段分组，消去已覆盖全部取值的字段，用排除法表示稠密取值集合。这样可以缩短连续的或归约链，实际 FDP 命中情况仍以仿真器在 LLVM O2 后输出的 `fdp mode=` 日志为准。该选项作用于整个设计，支持 `flat`、`preserve` 和 `auto`。
   - **位计数与移位**：`clz`（前导零计数器）、`ctz`（尾随零计数器）、`asr`（算术右移器）、`lsr`（逻辑右移器）、`lsl`（逻辑左移器）
   - **按位逻辑**：`and_word` / `or_word` / `not_word` / `nand_word` / `nor_word` / `xnor_word` / `xor_word` 及对应 1-bit 门（自动融合 `~(a & b)` → `nand`、`~(a | b)` → `nor`、`~(a ^ b)` → `xnor`）
3. **架构感知自动布局布线**。平面和分层导出默认使用 `pcl`。混合电路可以在同一网格上组合多种[区域布局和布线策略](docs/regional-layout.md)。按元件、引脚和布线的整体范围居中，超出目标画布（工坊 128×128 大格，架构板 255×255 大格）时尝试其他合法候选。详见[搜索档位与工坊边界](docs/workshop-layout.md)。
4. **导出验证**。生成文件前做 DRC（几何合法性）和回读 LVS（元件参数及逐引脚连接）。使用 `--verify` 还可对同一组边界值和随机输入，比较 Icarus Verilog、TC-IR 和回读电路的逐拍行为。

## 快速使用

编译需要 Python 3.10+ 和 Yosys。使用 `--verify` 或运行端到端测试时，还需要 Icarus Verilog 的 `iverilog` 和 `vvp`。在 Windows 上，转换器先查找 PATH，再查找 WSL 的 `Ubuntu` 发行版。

```bash
# 编译单个 Verilog 模块并验证 200 拍
python -m verilog2tc tests/test_alu.v -o out/full_alu -v

# 运行内置全套端到端测试
python tests/run_tests.py
```

内置端到端测试会重新编译 `full_alu`（算术逻辑单元）、`bitops_unit`（位运算）和 `counter_fsm`（计数器与寄存器），并分别验证 200 拍。

### 原生 RAM

默认生成小端序 SRAM，读延迟为 0。可在每个数组声明前单独指定类型、流水线深度和端序。下面的 [64 位 DRAM 示例](examples/native_dram.v) 使用大端序，读延迟为 3 拍。

```verilog
(* tc_ram_type = "DRAM", tc_pipeline_depth = 3, tc_little_endian = 0 *)
reg [63:0] mem [0:31];
reg [63:0] first = 0, second = 0, q = 0;
always @(posedge clk) begin
    if (we) mem[wa] <= data;
    first <= mem[ra];
    second <= first;
    q <= second;
end
```

| Verilog 属性 | 默认值 | 可选值 |
|---|---|---|
| `tc_ram_type` | `"SRAM"` | `"SRAM"` 或 `"DRAM"` |
| `tc_pipeline_depth` | `0` | SRAM 仅允许 0，DRAM 允许 0 到 31 |
| `tc_little_endian` | `1` | 1 为小端，0 为大端 |

**同步读模式**　同步读数组由用户按内存显式选择。未指定或写成 `sram` 时，`q <= mem[addr]` 综合成异步原生 SRAM 加输出寄存器 `register_word`，读出的数据在下一个上升沿可用；带多级输出寄存器的设计会保留整条寄存器链。需要用 DRAM 时传入可重复的 `--sync-read-memory MEMORY=dram`，例如 `--sync-read-memory main=dram --sync-read-memory scratch=sram`。综合器不会按容量、端口数或成本猜测内存类型，只为用户指定的数组自动识别合法结构并完成转换。

`MEMORY` 是 Verilog/Yosys 数组名；嵌套模块展平后使用 Yosys 中的限定名，保留层次时也可以写成 `MODULE.MEMORY`。指定为 DRAM 后会生成原生 DRAM 类型。若读数据后存在连续、独占、无复位、无读使能的纯寄存器链，转换器把这些寄存器合并进 DRAM 读流水线，自动采用各读口都能吸收的公共深度（最多 31 级），因此一级同步读生成深度 1 的 DRAM，两级流水 `q <= first <= mem[addr]` 生成深度 2 的 DRAM。若没有可吸收的数据寄存器链，例如较新 firtool/CIRCT 把 `SyncReadMem` 降成“读地址和读使能先寄存，再组合读取数组”，或者 Yosys 已将常量地址寄存器折叠，则生成深度 0 的原生 DRAM，并保留外围地址、使能寄存器及输出选择逻辑，逐拍行为不变。存在中间可见抽头等情况时同样只吸收可证明独占的级数。数组自己的底层 `tc_ram_type` / `tc_pipeline_depth` 属性优先于命令行选择。命令行选项同时适用于 `flat`、`preserve` 和 `auto` 层次导出。未指定为 DRAM 的数组继续使用原生 SRAM，包括 Chisel `Mem` 的组合读和未标记的 `SyncReadMem`。

```powershell
py -m verilog2tc design.v -t top -o out/registered
py -m verilog2tc design.v -t top -o out/pipelined --sync-read-memory main=dram
```

**流水线与验证**　Verilog 仿真器忽略这些属性。要保持逐拍等价，请在每个读口后写出与深度相同数量的上升沿寄存器。转换器把连续、独占、无复位和无使能的寄存器合并到 DRAM 内。上例的总读延迟是 3 拍。未匹配到寄存器时，转换器会警告并按属性增加读延迟，此时 `--verify` 仍比较原始 RTL，可能报时序不一致。仅匹配到部分级数时会报错。

**容量和端口**　容量由数组深度乘以每字字节数决定，单个数组不能超过编译主机的物理内存。这个上限不保证游戏运行时有足够的空闲内存。数组从 0 开始，深度为 2 的幂。16、32、64 位数组的下标分别乘以 2、4、8，转换为字节地址。每个 RAM 使用 32 位字节地址，超过 4 GiB 的数组按 4 GiB 分块，高位地址选择对应的 RAM。DRAM 的读块选择信号也延迟相同拍数。

[双读双写示例](examples/multiport_ram.v) 生成一个 `ram`、两个 `load_port` 和两个 `store_port`。

```powershell
py -3.14 -m verilog2tc examples/native_ram.v -t native_ram --target architecture -o out/native-ram-architecture --verify -n 200
py -3.14 -m verilog2tc examples/multiport_ram.v -t multiport_ram --target architecture -o out/multiport-ram-architecture --verify -n 500
py -3.14 -m verilog2tc examples/native_dram.v -t native_dram --target architecture -o out/native-dram --verify -n 500
```

- 每个数组至少有一个无条件读口。写口共用同一个上升沿时钟，地址、数据和使能信号相互独立。
- Verilog 数组推断使用统一的 8、16、32 或 64 位字宽。回读已有电路时可以解析同一 RAM 上的不同位宽端口。
- 全字写继续使用一个原始宽度的 Store Port。8 位粒度的动态写掩码会按连续写使能区间拆成多个原生 8/16/32/64 位 Store Port，并连接到同一个 RAM；未选中字节保持原值。非字节对齐的逐位写掩码会明确报错，不会被扩大或截断。非零初始化和持久化初始化仍不支持。详见 [原生 RAM 写掩码](docs/masked-ram.md)。
- 读口位于写口上方，同拍访问同一地址时采样写入前的旧值，经过指定延迟后输出。
- 同一拍写不同地址时，各次写入都生效。同一个 `always` 块内对同一地址进行多次非阻塞写入时，最后一次使能的写入生效。不同 `always` 块同时写同一地址时，Verilog 未定义先后顺序，转换器按 Yosys 的 `PORTID` 从小到大执行。请在 RTL 中避免这种冲突。

## TC-Optimizer

在映射 TC 元件时选择动态索引和切片的实现，再对组合逻辑做等价改写。优化发生在布局前，适用于所有布局算法。

```powershell
py -m verilog2tc examples/rv32i.v -t rv32i -O2 -l pcl --effort fast --debug -o out/rv32i-opt
py -m verilog2tc examples/rv32i.v -t rv32i -O0 -l pcl --effort fast --debug -o out/rv32i-base
```

- `-O0` 关闭 TC-Optimizer，保留 Yosys 优化、原有映射器的常量折叠和去重。
- `-O1` 优化单字动态选择，做一轮局部化简，包括吸收律、重复异或消除、嵌套切片和重复选择化简。
- `-O2`（默认）进一步优化跨字窗口，合并常量、提取分支中的公共运算。局部化简最多迭代六轮，稳定后提前停止，接着执行全局逻辑树重构和布尔化简。
- `-O3` 从 `-O2` 开始做局部等价搜索，综合权衡元件、组合深度、扇出、估算运算量和布线。
- `-Os` 优先减少元件数，数量相同时优先选择布线后占地较小的方案。
- `-Ofast` 启用下述玩家编译器成本模型，未安装可选依赖时使用结构估分。这个目标与 `--effort fast` 布局档位相互独立。

### 第六阶段成本模型与等价搜索

```powershell
py -m verilog2tc examples/rv32i.v -t rv32i -O3 -l pcl --effort fast --debug -o out/rv32i-O3
py -m verilog2tc Decoder.sv ImmGen.sv -t Decoder -Os -l pcl-ex --debug -o out/decoder-Os
py -m verilog2tc Decoder.sv ImmGen.sv -t Decoder --field-decode -l pcl --effort fast --verify -o out/decoder-fields
```

启用 `--field-decode` 后，直接判等和或归约复用同一组比较结果。对于 2～8 位控制输出和按字对齐的动态查表索引，综合器仅在能证明指令无效时原值必为零的情况下，才接入公共有效信号。查表前会检查依赖，避免引入组合环路。

组合使用 `-Ofast --field-decode` 可开启 [FDP 和 LCM 联合搜索](docs/simulation-comparison.md#字段译码与条件下沉联合搜索)。综合器会检查候选网表保留的字段比较，尝试将同一字段控制的互斥输出合并为 MUX 链。单独使用 `-Ofast` 仍按原仿真策略选择。

FDP 在 LLVM O2 之后运行。仿真日志中 `fdp mode=field cand=*` 后的三个数字依次为分支数、控制比较数和复制指令数。实际速度需用相同 CPU、程序和插件设置测量。

每个局部 E-Graph 以共享信号、已识别的结构组、时序元件和特殊开关为边界。搜索最多向上展开 4 层、12 个运算节点，每个局部图最多 96 个表达式节点、3 轮扩展。使用结合律、分配律及其逆变换、德摩根律、共同选择器和复合门等规则产生等价实现。每轮提取后裁剪无用元件，再对整张网表重新计分，共享结果只计一次。每种提取策略最多尝试 3 轮整图改写，未改善时停止。有限搜索不保证全局最优。

扁平导出有改善时会对搜索结果及原 `-O2` 网表分别执行布局布线和物理检查，选择目标分数更优的合法结果。若只有一个能布通，就使用该结果。层次化导出按模块做网表优化，父子模块联合布局未做双方案比较。启用 `--debug` 后，`layout_debug/optimizer.json` 中的 `cost` 为最终网表统计，`search` 记录搜索过程，`layouts` 记录实际尝试的布局，`selected` 标明最终选择。

`work` 是相对运算量的启发式估计。输入输出及常量计 0，普通操作默认计 1，复合门、三输入门、字选择器、拼接、切片及寄存器计 2，乘法和每个 RAM 读写口计 3，除法与取模计 12。当前没有按游戏或玩家插件的运行时间标定，不能据此推算 MHz。所有新等级继承 `-O2` 的寄存器堆游戏模式和原生 ROL/ROR 禁用规则。

### 第七阶段 · 玩家版 LLVM 成本模型

```powershell
py -m pip install "llvmlite>=0.46,<0.51"
py -m verilog2tc examples/rv32i.v -t rv32i -Ofast -l pcl --effort fast --debug -o out/rv32i-fast
```

也可用 `pip install ".[player]"` 安装。只使用标准库时，`-Ofast` 仍可用，日志与报告会标明 `structural`。本模型不会加载游戏 DLL 或运行生成的机器码。

- 模型参考 20261213 压缩包中的 `compile.dll`（SHA-256 `bd424ddb8e243391908ad62e54d3aad59754a0a56f6794d49029497af6c60206`）。静态检查可见 `default<O2>`、`condfold`、`condmerge`、`lcm_sink_min_ops` 等标记。随附 `opt.ini` 开启 FDP、DCE、GSA、LCM，关闭单步刷新和 LCM post。
- 将单拍逻辑转成 SSA，先读旧状态再写入下一拍。输出和状态写入是观察点，RAM 用有副作用的外部调用近似。使用本机 LLVM O2 实际优化这段 IR，消除死代码、常量和冗余运算。没有复现游戏的 Simplex 前端、插件私有优化、跨周期循环或真实 RAM 访存。
- `-Ofast` 分别使用仿真、均衡、尺寸三种局部提取策略，用整图 LLVM 结果和原始 `-O2` 比较。优先降低 `cost.player.work`。静态成本相同时，依次比较优化前的 `lcm.work` 和 LLVM 优化后的 `sinkable`，优先选择下沉机会较多的方案，再比较深度、元件数、引脚负载、线长和交叉。

- `-Ofast` 额外尝试将多位全零或全一掩码与数据的按位与恢复成 MUX，并将互补的两路合并为一个 MUX。保留显式开关和三态输出。`search.mask_to_mux` 统计候选改写次数，包含中间步骤，最终采用的方案看 `selected` 和 `cost`。
- `-Ofast` 的 `branch` 搜索会沿分支独占的算术路径消除重复选择，合并同一结果的多路使能，并尝试把带常量旁路的输入 MUX 移到运算结果端。只有整图评分改善的候选才会替换原图。详见[条件运算样例](docs/simulation-comparison.md#条件运算样例)。
- `cost.player.lcm` 在 LLVM 优化前用 TC 网表近似 SimpleX HIR。默认门槛 5 分，定义回溯深度 8。乘法计 2，除法和取余计 8。没有 llvmlite 时仍提供该估算。

使用 [sim-compare 和 sim-report](docs/simulation-comparison.md) 对比 O2、Ofast 及其字段译码版本，关联插件日志和实测 MHz。
- 扁平导出加 `--debug` 可在各档的 `layout_debug/optimizer.json` 查看 `cost.player`。其中 `before/after` 为 LLVM 优化前后 IR 指令数，`opcodes` 为优化后分类。估算 `work` 时不计截断、零扩展、位转换、地址偏移和返回，乘法及调用计 3，无符号除法和取模计 12，其他指令计 1。`sinkable` 参考配置中的 5 轮与最少 5 项阈值，从 select 分支向上统计独占且可安全下沉的运算，不推测分支概率，不从总成本中直接扣除。
- 评分会受 LLVM 版本和目标平台影响。报告记录这两项以便复现。权重没有用游戏计时校准，无法换算为实际频率。


### 已知位和控制逻辑

`-O2` 的已知位分析（KnownBits）跟踪各信号中可以证明恒为 0 或 1 的位置，用于消除冗余掩码、固定切片和不可能成立的相等比较。全局重构以共享节点为边界，按输入集合复用已有的 AND、OR、XOR 子表达式。相同掩码的选择项可以合并，例如 `(a ? C : 0) | (b ? C : 0)` 等价于 `(a | b) ? C : 0`。重建逻辑树时优先合并较浅的输入，单比特 AND 和 OR 可使用三输入门。

`-O2` 还会对控制逻辑做以下优化。

- **有效位分析（Demanded Bits）** 从输出和时序元件反向追踪各位的用途，合并所有消费者的需求。切片只取低位时，可去掉不影响结果的掩码、选择器或加法项。对于输入低位可直接复用的加法、乘法和位运算，可缩小运算宽度。涉及进位时保留所有需要的低位。
- **MUX 网络重构** 交换反相选择器的分支，消除已覆盖全部编码的优先选择链中的无效默认值。选择器宽度最多 6 位且比较器仅供该链使用时，可直接按索引位构建平衡树。重复条件保留原有优先级。
- **比较器集合** 将多个标志位拼接后与全零或全一比较的逻辑改写为归约门。对同一输入的常量比较，只有在变化位的所有组合都出现时才按固定位合并。利用互斥条件消除重复保护逻辑。

### 第五阶段布尔化简

`-O2` 在逻辑树平衡后对最多 6 个独立输入的单比特逻辑计算完整真值表。优化器查找等价的常量、输入、已有子表达式以及一到两个门的候选实现。搜索范围有限，不保证全局最小。多路控制字由补零标志和常量选择项按位或组成时，优化器会估算按位归约再拼接的成本，只在估算省元件时改写。

- `truth_table` 和 `fuse_invert` 记录真值表化简和反相门融合，支持 NAND、NOR、XNOR。
- `compare_complement` 记录小位宽密集比较集合的补集改写，优先复用现有比较器。
- `mux_path`、`mux_shared_arm` 和 `mux_partition` 分别记录路径条件传播、公共分支合并和利用已有索引位拆分选择链。拆分时保留原默认值，跳过重复编码或不能减少独占比较器的情况。
- `encode_flags` 记录按输出位重建控制字的次数，支持多个条件同时成立。

### 游戏模式寄存器堆推断

`-O2` 自动把匹配的离散寄存器堆转换为原生 SRAM。支持 8、16、32、64 位字，深度为至少 4 的二次幂，共享一个按地址译码的写口和一棵或多棵完整的异步读取 MUX 树。读口按字节寻址，读写同一地址时先读旧值。若地址 0 原先接常量零，推断后禁止写入该位置。带额外寄存器输出、部分读取树或独立写入数据等无法完整匹配的结构会保留。

**复位行为**　推断得到的 SRAM 依赖游戏启动时的零初始化。若原设计对整个寄存器堆同步清零，编译器会提示语义变化。运行中拉高复位会禁止写入并保留原有内容，其他控制寄存器仍按 RTL 复位。`--verify` 始终对照原始 Verilog，运行时再次复位并读取旧值时可能报告差异。可在 `layout_debug/optimizer.json` 的 `register_files` 查看容量、端口和 `reset_clear_removed` 标记。

例如 `examples/rv32i.v` 会生成一块 128 字节的 32 位 SRAM，具有两个读取端口和一个写入端口，保留 `x0` 恒零。

### 带主存的 RV32I 独立架构板

```powershell
py -m verilog2tc examples/rv32i.v examples/rv32i_system.v -t rv32i_system -Ofast -l pcl --target architecture --hierarchy flat --debug -o out/rv32i-system-Ofast
```

将生成的 `circuit.data` 放入 `schematics/architecture/rv32i-system-Ofast/`。运行时前 8 拍由启动电路写入 [示例程序](examples/rv32i_system.v)，随后 CPU 从地址 0 取指。程序在 `0x100` 累加一个 32 位计数值，并把结果复制到 `0x104`。观察 `count` 探针，每 6 拍增加 1。另有 `pc`、`instruction`、`booting`、`trap`、`trap_cause` 探针。按住 `rst` 至少一拍再松开可重新装载程序。

主存为 64 KiB 小端 SRAM，取指、数据和计数探针共用三个读口，四个字节写口支持 SB、SH 和 SW。地址只使用低 16 位，高地址回绕。重启会覆盖前 32 字节及程序写入的数据，没有全内存清零。修改 `boot_word` 后重新综合可替换八条启动指令。RTL 仿真开始时需给一个复位脉冲，见 [测试](tests/test_rv32i_system.v)。


所有等级都禁用游戏原生 ROL/ROR。显式 `tc_rol` 和 `tc_ror` 通过逻辑移位和按位或实现，移位量按数据宽度取模。已有存档仍可回读。

使用 `--debug` 后查看 `layout_debug/optimizer.json`。`rewrites` 按规则统计改写次数，其中 `and_3_bit`、`or_3_bit` 记录净新增的三输入门数。`after_lowering` 是动态选择映射完成后的元件数，`final` 是后续化简后的元件数。同一阶段的 `depth_before` 和 `depth_final` 记录最长组合路径的元件级数，输入、常量和寄存器输出从 0 级起算，不计输出端口。比较总收益需单独运行 `-O0`。元件数和线长不能直接换算成游戏仿真速度。

## 布局与布线 CLI

CLI 有两类入口：

1. **从 RTL 编译**：用 `-l` / `--layout` 选择整套布局布线策略。
2. **后处理已有电路**：用 `reroute` 保持元件位置和旋转并重布线，或用 `compact` 收紧合法的空通道。

`compact-topology` 从 RTL 开始执行拓扑压缩。原有的 `pipeline` 子命令、`semantic` 和 `constructive` 布局已移除。布局选项 `-l auto` 已移除。旧脚本可省略 `-l` 或改用 `-l pcl`。若还需要独立重布线或压缩，请使用下方分步命令。旧布局配置需删除 `placement.frontier_limit`、`placement.constructive_beam_width`、`placement.constructive_candidate_limit` 和 `optimization.constructive_expansion_budget`。

| 写法 | 实际策略 |
| --- | --- |
| 省略 `--layout` | 平面和层次导出都使用 `pcl`。 |
| 显式 `--layout topology` | 固定使用 Stage 4.5 布线反馈。 |

层次导出可以显式使用 `--hierarchy preserve -l pcl`。每个模块变体先独立完成布局和局部联合优化，再生成 Foundry 子元件，并由顶层 Architecture 或 Foundry 板实例化。`hierarchy.json` 中每个定义的 `layout.local_portfolio` 会保留该模块的联合候选与局部回退记录。

父模块的 custom 实例会按真实芯片引脚形状参与接口规划。导出器生成顶部带、底部带、最近边分布和左右分栏等候选，根据代理网络位置为每个实例选择独立二维坐标，并把输入输出放在靠近原连接方向的边界。候选完成联合桥接后，按面积、空白、线长和交叉共同评分；接口通道间距由端口数量动态计算，安全时再执行空行/空列压实。上述算法不依赖具体模块名称。

编译器不融合译码器，因此普通 RTL 不会因为成组常量判等切换到专用译码器布局。用 `--layout-debug` 查看 `layout_debug/layout.json` 的 `selected`，可以确认实际采用的布局。

`pcl` 的正常档和精细档在选出一个或多个合法骨架后，会运行局部组合协调器。每个局部问题同时接收拓扑模式给出的结构坐标、亲和/引脚放置给出的细化，以及区域平移给出的空间修正；这些结果先合成同一个局部候选，再联合重布受影响网络并评分，最后整组提交或整组回退。单个局部问题失败不会触发整板后端回退。快速档不增加这轮搜索。`stats["local_portfolio"]` 记录问题、贡献算法、受影响网络、联合试布结果和局部回退次数。

| 布局模式 | 用途 |
| --- | --- |
| `topology` | Stage 4.5。基于真实引脚、共享信号骨架和局部亲和性生成候选，再用布线反馈修正，必要时保留合法回退。 |
| `pcl` | 生产消费布局（Producer-Consumer Layout，PCL）。先规划输入和中间产物的共享主干线，再按上下游引脚顺序放置元件。适合多端口 RAM 和共享信号密集的扁平电路。 |
| `pcl-ex` | 实验性面积优先布局。使用 PCL 产物规划和多高度试放，允许内部元件实体重叠、导线穿过元件，保留引脚和电气检查。仅显式启用。[约束与诊断](docs/workshop-layout.md#pcl-ex) |
| `maze` | 紧凑网格放置，再用直线、L/Z 形和 A* 绕障布线。 |

原 `channels` 的分列布局、共享通道和预留轨道已纳入 PCL。旧命令 `-l channels` 兼容映射到 `-l pcl`。使用 `-l pcl --reserve-tracks` 生成可供压缩工具使用的预留轨道。分层导出不支持该参数。选中 PCL 时，`stats["search"]["pcl_strategy"]` 记录实际使用的策略，分别为共享产物主干 `products`、分列布局 `columns` 和预留轨道 `reserved`。诊断文件中的通道占用数据和历史基准名称仍保留。

### 工坊引脚的无遮挡规则

默认不生成导线注释，元件和引脚本身的名称保留。使用 `--wire-comments`（别名 `--pin-comments`）给每段导线写入 TC 注释，平面导出、分层顶层和各子元件均生效。同一网络的主干和分支共用信号名与位宽，例如 `count[3:0] (4 bit)`。子元件输出使用 `实例名.端口名`，没有可用信号名时使用元件类型和本次网表中的编号。仅交叉、没有电气连接的导线分别标注。

每个外壳引脚必须至少有一个方向能沿直线通到元件外部。工具按外壳格位检查左、右、上、下四条射线，整行或整列中远处的元件也算遮挡。其他外壳引脚按所在格位计入，内部元件按本体和端子的实际占用范围投影到外壳网格。导线可以经过这些方向，也允许绕到输入输出外侧。

自动布局会淘汰违反规则的候选。使用引脚定义时，所有扁平工坊布局都在布线前确定端口位置并检查可用方向。导出阶段只允许整板平移，并回读检查最终格位和无遮挡方向。固定引脚无解时拒绝导出。加 `--debug` 后，可在 `layout_debug/layout_metrics.json` 的 `canvas.pin_access` 中查看每个引脚的可用方向。

### 工坊外壳引脚默认水平弹性

使用 `--pins` 并沿用默认水平弹性时，已定义引脚的 Y 坐标固定。每个布局引擎先尝试保留全部原格位，允许内部电路平移。原位方案失败且搜索预算允许时，才尝试水平扩张。弹性输入统一向左、弹性输出统一向右移动，同侧弹性引脚保持相对位置。比较合法候选时，依次优先减少移动的旧引脚数、单个引脚最大移动格数和总移动格数，再比较原有布局指标。搜索受布局算法和预算限制。未指定 `--pins` 时仍由布局算法决定位置。

| JSON 端口设置 | X 坐标 | Y 坐标 |
| --- | --- | --- |
| 省略 `mode` 或设置 `"mode": "horizontal"` | 输入可向左，输出可向右 | 固定 |
| `"mode": "fixed"` | 固定 | 固定 |

旧 JSON 和直接读取的 `circuit.data` 均默认水平弹性。**移动后可能需要重接上层电路**。若接口必须与旧版本完全一致，使用 `--pin-mode fixed` 或在 JSON 中为每个端口设置 `"mode": "fixed"`。也可以只固定一侧，例如下方接口允许 `q` 单独向右扩张。

```json
{
  "d": {"direction": "input", "bits": 8, "slot": [-3, 0], "mode": "fixed"},
  "q": {"direction": "output", "bits": 8, "slot": [3, 0]}
}
```

扩张时，命令行会显示两侧移动格数。`--debug` 生成的 `layout_metrics.json` 中，`canvas.pin_planning` 为 `before_routing`，发生扩张时 `canvas.pin_expansion` 记录左右移动量。`--export-pins` 保存最终实际格位和显式指定的模式，不改写原定义文件。

### 四边引脚、分组与移动范围

`direction` 表示信号方向。物理位置由 `side` 指定，取值为 `left`、`right`、`top`、`bottom`。输入可以放在右侧，输出也可以放在顶部。**指定侧必须沿该方向无遮挡**，即使另一侧能引出也不能替代。未指定侧的固定引脚和二维弹性引脚必须至少有一条出路。规划和导出回读均检查该规则。

| `mode` | 位置约束 |
| --- | --- |
| `fixed` | 保持原格位，可指定侧 |
| `horizontal` | 仅向左或向右扩张，默认输入向左、输出向右 |
| `vertical` | X 固定，必须指定 `top` 或 `bottom`，只允许向外扩张 |
| `edge` | 必须指定侧，允许沿边滑动及向外扩张 |
| `flexible` | 可沿 X、Y 移动，优先保留原位，可指定侧 |
| `auto` | 自动选位，可省略 `slot`，默认输入在左、输出在右。重新导入仍会自动选位 |

- 相同 `group` 的引脚整体平移，保持相对位置，要求模式和物理侧一致。未分组的水平或垂直弹性引脚按模式和侧别一起移动。`edge`、`flexible` 默认独立移动。
- `max_move` 是相对原格位的最大曼哈顿距离，即 `abs(dx) + abs(dy)`。设为 0 可禁止移动。组内取最严格的限制。`auto` 不接受分组或距离上限。
- `--export-pins` 保存实际格位及显式设置的约束。四边规划的 `canvas.pin_deltas` 按端口记录位移，`canvas.auto_pins` 记录自动安排的端口。搜索有预算限制，找不到合规方案时拒绝导出。

[四边 RAM 示例](examples/multiport_ram.four-sides.json) 将两个写使能放在顶部并编为一组，地址和数据从左侧接入，两个读结果分别从底部和右侧引出。

```powershell
py -m verilog2tc examples/multiport_ram.v -l pcl --pins examples/multiport_ram.four-sides.json --debug --verify -o out/ram-four
```

### 复用旧接口与新增端口

已有接好线的旧元件时，可以锁定存档里所有引脚，让综合器自动安排新版新增的端口，并导出完整定义。

```powershell
py -m verilog2tc examples/multiport_ram.v --pins old/circuit.data --pin-mode fixed --pin-policy partial --export-pins ram.pins.json -o out/new
```

- `--pin-mode` 可用上表中的模式统一覆盖文件中已定义端口的模式，支持 JSON 和 `circuit.data`。省略时沿用各端口原有设置。
- `--pin-policy strict` 为默认策略，要求端口完整匹配。`--pin-policy partial` 允许缺少端口，仍拒绝未知名称、方向或位宽不符、重复格位。空 JSON 对象按自动布局处理。
- 新端口优先使用对应侧靠近中心的空行，列位置由内部电路范围和已有引脚决定。导出的 JSON 保存新端口的实际格位，默认水平弹性。下次若要锁定整套接口，使用新 JSON 和 `--pin-mode fixed`。
- 在 `--debug` 的 `layout_metrics.json` 中，`canvas.pin_movement` 记录旧引脚移动数量 `count`、最大距离 `maximum` 和总距离 `total`，距离以外壳格为单位。有新增引脚时，`canvas.auto_pins` 记录其定义。

首次生成时可省略 `--pins old/circuit.data`，按本次布局导出。之后把 JSON 和 RTL 一起纳入版本控制，每次编译都传 `--pins`。例如使用仓库内的 [多端口 RAM 引脚定义](examples/multiport_ram.pins.json)。

```powershell
py -m verilog2tc examples/multiport_ram.v -l pcl --pins examples/multiport_ram.pins.json -o out/ram --verify
```

每个端口按名称匹配，例如 `"qa": {"direction": "output", "bits": 32, "slot": [5, -1]}`。坐标是相对外壳原点的格位，向右为正 X，向下为正 Y。一个格位对应工坊内 8×8 小格。隐式全局时钟不写入。改端口名、删除端口或改位宽时需要同步修改文件。新增端口可使用 `--pin-policy partial`。重复格位、接口不符、无法布通时停止导出，保留原电路。`--export-pins` 只新建 JSON。

分层导出也支持引脚定义，详见下节。使用引脚定义时跳过可能移动端口的末轮拓扑反馈。若所选布局的引脚位置不同，工具会在指定格位内选锚点并重新寻路，必要时平移内部逻辑，面积和线长可能增加。该文件只约束外壳引脚，不保存外观绘制或内部布局。

### 分层引脚

`--hierarchy preserve` 和 `--hierarchy auto` 都可以保存整套接口。下面先导出 RV32I，再用同一套格位重新生成顶层和三个子元件。

```powershell
py -m verilog2tc examples/rv32i_hierarchical.v -t rv32i_hierarchical --hierarchy preserve -l pcl --effort fast -o out/cpu-v1 --export-pins out/cpu-v1/pins.json
py -m verilog2tc examples/rv32i_hierarchical.v -t rv32i_hierarchical --hierarchy preserve -l pcl --effort fast -o out/cpu-v2 --pins out/cpu-v1/pins.json --pin-mode fixed
```

- 分层 JSON 的 `top` 是顶层引脚表，`modules` 按 `hierarchy.json` 中的子元件定义名保存引脚表。同一定义的所有实例共用一份接口。架构板没有工坊顶层引脚，仅支持 `modules`。
- 只约束顶层时，`--pins` 可直接读取原有单元件 JSON 或 `circuit.data`。只约束某个子元件时，用 `--module-pins rv32i_alu=old/alu/circuit.data`，也可指定单元件 JSON。可重复使用该选项，定义名不能重复。
- 未指定的模块继续自动布局。已指定的模块默认要求端口齐全，`--pin-policy partial` 允许自动补齐新端口。`--pin-mode fixed` 锁定所有已提供的格位。省略时沿用文件中的模式，自动规划的引脚仍可移动。
- 自动折叠时，未指定接口的子元件按父级布局中各连接点相对中心的方向选择出线边，共享定义按实例投票。若推断的布局不可行，会尝试默认布局。可在 `hierarchy.json` 的布局记录中查看 `pin_source` 和回退原因 `pin_fallback`。显式约束无解时停止导出。

### 生产消费布局（Producer-Consumer Layout，PCL）

默认使用 `pcl`，支持平面和分层导出的工坊元件及架构板。

PCL 先把 RAM 本体和端口视为一个整体，把每个信号的生产者、消费者引脚和时序反馈关系记录下来。每个产物都会比较 Direct、Local Trunk、Global Trunk、Hierarchical Tree 和 Feedback Loop 五种传输结构及预计布线成本，不再只按扇出数量决定主干。V0 拓扑虚拟布线在元件布置前规划结构；候选会生成规范化虚拟正交线段，同一产物对的重复交点使用平方根边际惩罚，并通过只接受严格降低全局预测成本的离散坐标下降减少逐产物局部最优冲突。初步布置后，V1 物理虚拟布线使用真实引脚、主干坐标和元件本体做受限顺序优化，再进入 Detailed Routing。布局从消费者的引脚顺序反推上游位置，再向下游调整分支线。互不接触的信号区间可共用轨道。带 RAM 的电路保持端口朝上、数据流向右。没有 RAM 且允许旋转时，标准档还尝试横向主干线。

寄存器组按整体调度，同级成员对齐。PCL 根据各级之间同时通过的信号数调整元件间距和局部通道宽度，未布通时尝试放宽间距，已有可用方案时尝试压缩。扇出至少为 6 的信号把反馈端也计入消费者位置统计，在消费者级次的中位数附近预留主干，优先连接近端并复用已布好的分支。`--debug` 生成的 `layout_debug/pcl.json` 中可查看 `spacing` 和 `routed_trunks`。

```powershell
py -m verilog2tc examples/rv32i.v -t rv32i -l pcl --target architecture --hierarchy flat -o out/rv32i-pcl --debug
```

名称和核心概念固定如下：

| 项目 | 名称 |
| --- | --- |
| 中文名称 | 生产消费布局 |
| 英文名称 | Producer-Consumer Layout |
| 简写 | PCL |
| CLI 参数 | `--layout pcl` |
| Python 模块 | `tc_pcl.py` |

- 生产者（Producer）：产生信号的元件。
- 消费者（Consumer）：使用信号的元件。
- 产物（Product）：生产者输出的信号。
- 主干线（Trunk）：供多个消费者共享的信号线。
- 分支线（Branch）：主干线到消费者引脚的连接。

普通逻辑元件同时是上一级的消费者和下一级的生产者。PCL 的核心原则是先规划信号网络，再根据生产消费关系决定元件的位置和朝向。

标准档保留 4 个原有主干候选，再增加 2 个五结构成本选择候选；快速档只运行原有基线，精细档运行 4 个原有候选和 4 个成本选择候选。最终仍以实际回读后的布局评分选优。结构定义和成本规则见 [PCL 产物传输结构](docs/pcl-transport.md)。

在相同目标和验证周期下比较两种布局：

```powershell
foreach ($mode in @('pcl', 'topology')) {
    py -3.14 -m verilog2tc tests/test_bitops.v -t bitops_unit -l $mode --target architecture --verify -n 500 --debug -o "out/pcl-compare/$mode"
}
```

每个输出目录的 `layout_debug/layout_metrics.json` 记录回读后的面积、线长、交叉和转弯。PCL 额外输出 `layout_debug/pcl.json`，其中 `shared_products` 列出共享信号，`routed_trunks` 列出实际按预留主干布通的信号，`transport_counts` 记录五类传输结构的选择数量，每个产物还记录候选成本、消费簇数量和实际采用的结构。预留轨道无法接入时，布线器可以改用分支树。

`pcl.json` 的 `transport_prediction.routing_diagnostics` 还记录 A* 扩展总数、单网络最大扩展数、Reroute 次数、主干接入失败数、引脚逃逸失败数和扩展最多的 10 个网络，用于区分交叉总数与关键拥塞。

### 稳定用法

在项目根目录运行。已安装包时，可将 `py -3.14 -m verilog2tc` 换成 `verilog2tc`。`-t` 可省略并自动识别顶层；`-o` 可以指定 `.data` 文件或输出目录。

```powershell
# 普通编译：使用默认 PCL 并验证 200 周期
py -3.14 -m verilog2tc tests/test_bitops.v -t bitops_unit -o out/bitops/circuit.data --verify --debug

# 为独立后处理生成带预留轨道的 PCL 版图和 layout_debug 元数据
py -3.14 -m verilog2tc tests/test_alu.v -t full_alu -o out/alu-base -l pcl --reserve-tracks --debug

# 固定元件位置和旋转重布线，并对照 RTL 验证 200 周期
py -3.14 -m verilog2tc reroute out/alu-base/circuit.data out/alu-routed -r tests/test_alu.v -t full_alu -n 200 --final-only

# 收紧合法空通道；单独调用时验证周期固定为默认 200
py -3.14 -m verilog2tc compact out/alu-routed/circuit.data out/alu-compact -r tests/test_alu.v -t full_alu -x 6 -y 4
```

- 普通编译使用 `-v` / `--verify` 启用 Icarus 有限周期对照，默认 200 周期，可用 `-n` / `--cycles` 修改。
- `reroute` 保持元件位置和旋转，只重新分配导线。默认保留各阶段，`-f` / `--final-only` 只输出最终阶段。提供 `-r` / `--rtl` 启用对照仿真，可用 `-n` 设置周期数；时序电路可按需用 `--clock` 指定时钟。
- `compact` 平移完整区域并收紧合法空通道。默认读取输入电路旁的 `layout_debug/`，可用 `-m` / `--metadata` 指定其他元数据目录。`-x` / `--keep-x` 和 `-y` / `--keep-y` 设置横向与纵向通道留白，默认分别为 6 格和 4 格。提供 `-r` 时执行 200 周期对照仿真。

### 配置与诊断参数

| 参数 | 用途 |
| --- | --- |
| `--objective readable\|balanced\|compact` | 选择质量目标，覆盖旧 `--layout-style` 表达的目标。 |
| `--organization adaptive\|flat\|hierarchical` | 选择空间组织方式。 |
| `--signal-organization adaptive\|component_driven\|backbone_driven` | 控制 topology 的信号组织策略。 |
| `--effort fast\|normal\|thorough` | 快速、标准（默认）、精细。 |
| `--fallback strict\|local\|adaptive` | 限制平面布局的恢复范围。详见[搜索与边界说明](docs/workshop-layout.md)。 |
| `-s` / `--layout-style readable\|compact\|hierarchical` | 兼容旧命令的布局风格选项。 |
| `-c` / `--layout-config FILE` | 读取 JSON 配置。元件、层、模块间距，线距，A* 搜索预算、拆线重布次数及评分权重都在这里。 |
| `--layout-seed INT` | 指定可复现布局和组件 ID 使用的种子。 |
| `--layout-debug`、`--routing-debug` | 分别导出布局候选、结构约束，以及通道、轨道和网络诊断。 |
| `--export-svg` / `--preview` | 导出 SVG 预览。 |
| `--debug`、`--debug-dir DIR` | `--debug` 同时开启布局、布线和 SVG 输出，目录默认是电路旁的 `layout_debug/`。`--debug-dir` 可改目录。 |

配置优先级从低到高是 **模式默认值 → `--effort` 预设 → JSON → 显式 CLI 参数**。用 `--layout-debug` 查看 `layout_debug/effective_config.json`，它会记录生效值及其来源。完整字段与示例见 [自适应布局配置](docs/adaptive-layout-configuration.md)。

### 拓扑布局

未指定 `--pins` 时，`--layout topology` 默认启用 Stage 4.5 布线反馈，合法标准拓扑布局仍作为质量基线参与保护。反馈也会作用于 topology 失败后合法回退到的分列布局板。normal/thorough 对超出扁平拓扑阈值的大电路执行有界局部反馈，fast 会跳过这组额外搜索。指定 `--pins` 时，topology 会跳过可能移动端口的整板反馈。`--debug` 会生成 `congestion_heatmap.json` 和 `congestion_heatmap.svg`。

```powershell
py -3.14 -m verilog2tc tests/test_bitops.v -t bitops_unit -o out/bitops-feedback -l topology --verify --debug
```

`compact-topology` 从 RTL 构造电路后运行拓扑压缩。支持 `-n` 与布局配置参数。可用 `--residual` 导出选择器输入精修前后，或用 `--local-geometry` 导出四个局部布局阶段，两者互斥。

```powershell
py -3.14 -m verilog2tc compact-topology tests/wide_vector_alu.v -t ALU -o out/topology_compaction/alu
```

Stage 2.5 至 4.5 的消融矩阵由 `tools/layout_quality_observatory.py` 的内部验收入口运行，详见 [布局质量观测器](docs/layout-quality-observatory.md)；这里的 `Stage` 编号属于较早的布局质量实验，与产品路线“阶段 3/4”不是同一套编号。Stage 4.5 用法见 [布线需求反馈](docs/stage45-routing-feedback.md)，产品阶段 4 的拥塞热图与大电路反馈扩展见 [阶段 4 扩展验收](docs/roadmap-phase4-congestion-feedback-validation.md)。

```bash
py -3.14 -m verilog2tc --help
py -3.14 -m verilog2tc reroute --help
py -3.14 -m verilog2tc compact --help
py -3.14 -m verilog2tc compact-topology --help
```

## 宽向量支持

### 宽向量合法化与动态索引

映射器现在区分逻辑宽度和物理宽度。逻辑值可以超过 64 bit，并在编译阶段保存为有序位段；只有被真实消费者需要的片段才会实体化为不超过 64 bit 的 TC 信号。宽 `concat` 不再立即构造完整物理拼接树。

当前支持：

- `$concat`、`$slice`、宽 `$mux` / `$pmux`、`$bmux`。
- `$shift` / `$shiftx` 的字对齐动态索引，包括 1、8、16、24、32、64 bit 元素和非二次幂数量。
- 非对齐动态窗口、有符号偏移、部分越界及零填充分支。
- 宽按位 AND / OR / XOR / NOT、归约、相等和大小比较。
- 需求驱动的静态切片：跨越 64 bit 分块的 8、16、32、64 bit 结果只生成必要的合法切片和拼接。

对于非负偏移，`a[i]` 和 `a[i +: W]` 可共享一次逻辑右移，再分别提取低位。超过 64 位的数据可由高位索引选择相邻的两个字，再用低位偏移移位拼接。超出数据的部分按项目约定补零。可能为负的偏移或超过 64 位的结果沿用原有映射路径。

对齐的多位元素选择继续使用二选一 MUX 树。例如 16 路 32 bit 选择生成 15 个 `mux_word`、四级逻辑深度，并保留原 Yosys Cell ID、选择位、层数和输入元素索引作为 provenance。实际综合已消除的分支不会为了凑固定数量而重新生成。

项目采用明确的二值转换策略：`$shiftx` 的越界部分和输入中的 X/Z 位按 0 处理；`$pmux` 多个选择位同时有效时沿用现有有序优先级。因此对已定义位保证等价，四值仿真中的 X/Z 不声明为完全等价。超过 64 位的乘法（`*`）按物理字拆分并累加部分积。除法（`/`）和取余（`%`）先用原生器件处理被除数的高 64 位，再对剩余位执行跨块恢复余数除法。有符号除法向零截断，非零余数与被除数同号。实际只有 64 位的有符号操作数可以复用原生除法器，加宽输出时会保留 `(-2**63) / -1` 的正商。尚未支持的宽操作仍会报告操作类型、逻辑宽度、物理限制、源位置和所需 lowering，不会静默截断。

旧版横向产物在 Yosys 中额外执行了 `opt_merge`。当前标准流程在 TC-IR 建图时折叠常量并复用相同的组合表达式。

### 布局配置示例

以下是仍受支持的旧版布局配置。新配置可使用 [schema_version 2](docs/adaptive-layout-configuration.md)。

```json
{
  "layout": {
    "style": "readable",
    "component_spacing": 4,
    "layer_spacing": 3,
    "module_spacing": 8,
    "pin_clearance": 1,
    "preserve_hierarchy": true,
    "align_repeated_components": true,
    "crossing_sweeps": 6,
    "placement_iterations": 3,
    "layout_feedback_iterations": 3,
    "seed": 20261210
  },
  "routing": {
    "wire_spacing": 1,
    "ripup_iterations": 4,
    "search_budget": 24000,
    "weights": {
      "length": 1,
      "bend": 12,
      "crossing": 30,
      "congestion": 8,
      "reverse_direction": 10,
      "channel_deviation": 6,
      "low_clearance": 4,
      "zigzag": 15
    }
  }
}
```

```bash
python -m verilog2tc tests/test_alu.v -t full_alu -o out/alu-readable --layout-style readable --layout-debug --routing-debug --export-svg
python -m verilog2tc tests/test_alu.v -o out/channels/full_alu -l pcl --reserve-tracks --debug
python -m verilog2tc tests/test_counter_fsm.v -o out/topology/counter_fsm -l topology --debug
python -m unittest discover -s tests -p test_layout.py
```

调试文件默认放在产物旁的 `layout_debug/`，也可用 `--debug-dir` 指定目录。

| 文件 | 内容 |
| --- | --- |
| `structure_graph.json` | 带引脚角色、网名、位宽、RTL 来源、实例路径和结构候选的语义超图 |
| `structure_tree.json` | 冲突消解后的递归布局结构树，每个真实元件只属于一个叶节点 |
| `placement_constraints.json` | 结构约束、边界端口、相对坐标、等距约束、动态间距和布线通道预留 |
| `semantic_layout.svg` | 带功能区域、重复结构、数据/控制/反馈通路和总线主干标记的架构预览 |
| `stage_structure.svg` | 结构识别与最终结构树区域预览 |
| `stage_floorplan.svg` | 未压实的连接驱动 Macro 布局 |
| `stage_compact.svg` | 结构保持压实后的布局 |
| `stage_routed.svg` | 完整布线结果 |
| `layout.json` | 元件坐标、实例路径、候选布局及评分 |
| `routing.json` | 轨道、主干、引脚、网名和实际走线 |
| `preview.svg` | 从最终二进制回读的元件、引脚和走线预览 |
| `schematic_layout.svg` | 预留轨道回读预览，叠加端口边界、功能区域、预留通道和实际主干 |
| `layout_metrics.json` | 线长、转弯、交叉、面积及其它可读性指标 |
| `area_report.json` | 元件占位、布线单元、包围盒空白和区域空白估计；区域估计不可相加 |
| `schematic_trace.json` | 预留轨道、区域边界、画布试放和布线修复记录 |
| `topology_trace.json` | 网络分组、骨架创建/延伸/移线、局部策略、骨架驱动元件数和独立完成状态 |
| `skeletons.json` | 最终真实布线对应的骨架主干、分支、接入点、结点和占用信息 |
| `stage_netlist.svg` | 网表与结构识别阶段 |
| `stage_key_nets.svg` | 被选为空间组织对象的共享网络 |
| `stage_initial_skeletons.svg` | 消费者落位前创建的初始骨架 |
| `stage_skeleton_candidates.svg` | 由骨架接入点生成的元件候选 |
| `stage_functional_fill.svg` | 按连接关系逐步填充的局部功能单元 |
| `stage_skeleton_adjustments.svg` | 因实际接入需求发生的延伸或移线 |
| `validation.json` | 验证结果和被淘汰候选的错误 |
| `wide_vector_report.json` | 最大逻辑/物理宽度、动态选择、MUX 数、树深和未支持操作 |
| `yosys.json` | 本次实际使用的 Yosys word-level JSON，用于复现宽向量 Cell 语义 |

历史设计、实测结果和验收方式见 [语义布局实现](docs/semantic-layout.md)；阶段计划见 [语义布局计划](docs/superpowers/plans/2026-12-10-semantic-layout.md)。旧布局基准和实测边界见 [布局布线重构报告](docs/layout-routing.md)。


### 拓扑保持型紧凑化

`compact-topology` 从同一个 PCL 预留轨道网表和布线结果生成五个阶段的 v16 电路。它会试放选择索引器，压缩可证明安全的通道条带，求解物理坐标约束，再对交叉热点做边界内重布线。每个阶段都导出回读预览和空间利用率报告，并执行 DRC、LVS 及 Icarus 对照。

```powershell
python -m verilog2tc compact-topology tests/wide_vector_alu.v -t ALU -o out/topology_compaction/alu
```

使用新的输出目录运行。对照指标位于 `comparison.json`，候选接受与回滚原因位于 `compaction_trace.json`。

### 布局质量验收

阶段 1 的 [布局质量观测器](docs/layout-quality-observatory.md) 从最终回读
`circuit.data` 生成 channels、topology、topology + 局部几何、topology +
二维压实四种结果，以及同尺度对照 SVG、局部问题图、SpacingPlan 空间图、
骨架最终保留记录和回退状态。

```powershell
py -3.14 tools/layout_quality_observatory.py --case chain --spacing-comparison
py -3.14 tools/layout_quality_observatory.py --case alu --case counter --verify
```

拓扑模式会从已识别结构生成初始候选：Chain 使用真实引脚生长，Fork 生成
单侧/双侧/网格分支，Join/MUX 按识别层级生成树，Repeat/Carry/Register 使用
结构共享几何变量；同一 `scope_id` 的间距扩张/回收会同步作用于整组结构，
不会分别破坏重复节距。选择结果、被拒绝候选及几何变量作用域会写入
`topology_trace.json`。阶段 2 实测与取舍见
[拓扑模式验收](docs/topology-pattern-stage2-validation.md)。

## 选择导出目标与模块层次

`--target` 决定游戏中的顶层类型，`--hierarchy` 决定如何分组电路。省略两者时继续生成单个平面工坊元件。

| 目标 | 层次 | 输出 |
|---|---|---|
| `foundry` | `flat` | 一个带外部引脚的工坊元件，内部展开全部逻辑 |
| `architecture` | `flat` | 一张独立架构板，直接摆放全部原生元件，不依赖子元件 |
| `foundry` | `preserve` | 一个顶层工坊元件和所需的子元件定义 |
| `architecture` | `preserve` | 一张独立架构板和它引用的工坊子元件定义 |
| `foundry` | `auto` | 一个顶层工坊元件和从综合网表自动折叠出的子元件 |
| `architecture` | `auto` | 一张独立架构板和从综合网表自动折叠出的子元件 |

```powershell
py -3.14 -m verilog2tc examples/rv32i.v -t rv32i --target architecture --hierarchy flat -o out/cpu-board --debug
py -3.14 -m verilog2tc examples/rv32i_hierarchical.v -t rv32i_alu --target foundry --hierarchy flat -o out/alu-component --verify
py -3.14 -m verilog2tc design.v -t top --target architecture --hierarchy preserve -o out/board-package
py -3.14 -m verilog2tc design.v -t top --target foundry --hierarchy preserve -o out/component-package
py -3.14 -m verilog2tc design.v -t top --target architecture --hierarchy auto -l pcl --verify -o out/auto-package
```

层次包名由顶层模块名自动生成，字母、数字、下划线和连字符以外的连续字符会替换为下划线。`--organization` 只影响布局空间组织。

Architecture 使用单比特按钮、多比特常量和输出探针。平面导出按真实器件引脚位置对齐已有接线。多比特输入常量初始为 0，测试时需要手动设置。隐式全局时钟仍由游戏驱动。`--verify` 从 v16 回读接线，将输入测试器件作为可施加激励的逻辑端口，与 RTL 比较。该检查不模拟手动操作。

平面导出接受文件名或目录，默认使用 `pcl`。两种层次包都要求指定新目录，支持 `pcl`（默认）、`topology` 和 `pcl-ex`。`pcl-ex` 的穿体规则适用于模块内的原生器件，并保留子元件外形、工坊外部端口和引脚的接线间距。子模块以工坊元件符号布局，相同定义复用元件 ID。包内的 `hierarchy.json` 记录顶层和各子元件文件路径、实例、引脚、布局与实际画布。

`--hierarchy auto` 先展平 RTL，再按数据依赖和跨区引脚数，从已技术映射的 TC 网表选取组合逻辑块。单个 Verilog 模块中的逻辑也可以折叠。寄存器、时钟和原生 RAM 保留在顶层，具有相同器件和接线的区块可以复用同一个子元件定义。没有合适区块时，包内只有顶层。折叠减少的是顶层的原生器件数量，各子元件和顶层仍各自接受画布和布线检查。

产品阶段 5 进一步把综合后保留的 `instance_paths` 转为递归模块作用域。normal/thorough
的 PCL 分列布局会加入 `hierarchical-regions` 候选，并把模块作为整体参与
Macro 反馈；fast 档跳过。`--debug` 写出 `hierarchy_scopes.json`。该候选仍需通过
结构、DRC、LVS、回读和画布检查，不会绕过质量比较。详见
[递归 Macro 与层次化布局](docs/roadmap-phase5-hierarchical-macros.md)。

产品阶段 6 为层次搜索增加单次运行内的模块模板缓存：balanced 与 connectivity
共享已验证模块内部布局，normal 大型电路只搜索 balanced，thorough 才同时搜索两种
父级策略；重复 slots 会保留尝试记录但跳过重复路由。失败报告区分预算耗尽、质量
保护和普通无合法候选。详见
[搜索性能与自适应预算](docs/roadmap-phase6-adaptive-budget.md)。

## 导入 Turing Complete

平面导出只需将生成的 `circuit.data` 放入相应存档目录。以下为 Windows 路径示例。

| 类型 | 存档内路径 |
|---|---|
| 工坊元件 | `%APPDATA%/Turing Complete/schematics/foundry/verilog2tc/<元件名>/circuit.data` |
| 独立架构板 | `%APPDATA%/Turing Complete/schematics/architecture/verilog2tc/<板名>/circuit.data` |

两种层次包都需要将整个 `schematics/` 合并到存档的同名目录，保留所有引用的工坊定义。子元件 ID 会随端口名称、方向、位宽、外部槽位和依赖 ID 变化。切换布局或升级导出器后，请一起更新父级与全部子元件。顶层工坊元件仍沿用原来的 ID。安装同名顶层的多个版本时，请使用不同的顶层模块名以区分包名和元件 ID。

转换器输出游戏原生 v16 格式，包括 64 位元件成本字段和 16 位导线段编码。仅工坊自定义元件带外观区块。如果手上的文件由旧版转换器生成，请重新编译后再导入。

## 在 Verilog 中显式调用图灵完备专属原语（可选）

除了标准 Verilog 语法外，还可以直接例化以下内置黑盒模块（编译器和 `--verify` 仿真器均已内置）：
- `tc_clz #(.W(32)) u (.a(x), .y(lz));`
- `tc_ctz #(.W(32)) u (.a(x), .y(tz));`
- `tc_rol #(.W(32), .SW(8)) u (.a(x), .sh(s), .y(r));`
- `tc_ror #(.W(32), .SW(8)) u (.a(x), .sh(s), .y(r));`
- `tc_counter #(.W(16)) u (.clk(clk), .load_en(ld), .load_val(v), .q(q));`
- `tc_switch #(.W(32)) u (.en(en), .a(x), .y(y));`
