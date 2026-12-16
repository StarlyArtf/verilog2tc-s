# 仿真性能对比

在相同 RTL 和目标板上比较四种综合网表。对比命令只生成平面电路，不安装或执行优化器。默认布局为 PCL。

```powershell
py -m verilog2tc sim-compare tests/fixtures/decoder/Decoder.sv tests/fixtures/decoder/ImmGen.sv -t Decoder -o out/decoder-ab --optimizer 优化器 --verify -n 64
py -m verilog2tc sim-report out/decoder-ab
```

`--optimizer` 可省略。提供目录时记录 `compile.dll`、`opt.ini` 的 SHA-256 及 core、opt 设置，供核对实际运行环境。它无法证明游戏装载的 DLL 版本。`--pins old/circuit.data` 会锁定工坊元件的接口。也可以指定 `--target architecture` 生成架构板。

## 操作步骤

1. 在新目录生成 O2、O2-field、Ofast、Ofast-field 四个子目录。后缀 field 表示使用 `--field-decode`。各子目录中的 `circuit.data` 是备选版本。查看 `variants.json` 的 `same_pins`，引脚不一致时请先指定同一套固定引脚重新生成。完全相同的存档只在测量模板中出现一次。
2. 保持同一块完整电路、输入程序、复位方式和优化器设置，逐个替换被测元件。每轮热身后测固定时长，交替测试各版本。建议每个版本至少 3 次。保存每次编译的 `hook.log`。在 `measurements.json` 中填入实际 MHz 数组，按需附上代表性编译日志及编号。日志路径相对对比目录，也可以是绝对路径。以下是虚构的格式示例。

   ```json
   {
     "O2": {"mhz": [50, 52, 51], "log": "a.log", "run": 7},
     "Ofast-field": {"mhz": [55, 54, 56], "log": "b.log", "run": 12}
   }
   ```

3. 运行 `sim-report`。程序检查存档哈希，按测量中位数报告已测版本中的最快项。少于两个有样本的版本时不排名。日志必须与样本手工对应，运行编号重复的会话请拆开。只有 `cand` 中带星号的字段会列入 `fdp`，其他候选与 LCM、GSA 等信息保留在 `passes`。没有记录不代表未命中。

## 判读依据

- `player.work` 估算 LLVM O2 优化后的单拍工作量。`player.sinkable` 是从 LLVM select 回溯得到的加权分数。两者均未运行游戏。
- `player.lcm` 在 LLVM 优化前从多位 MUX 两臂分别追踪独占计算。同一分支内重复引用的节点只算一次，另有输出或跨分支使用的部分不计。默认从第 0 层回溯到第 8 层。普通二元运算计 1，乘法计 2，除余计 8。遇到嵌套 MUX 时只计该节点的 2 分，内部另行分析。寄存器、RAM、开关、索引器等作为边界。
- `lcm.work` 汇总达到 5 分的分支成本，`branches` 统计达标分支数，`candidates` 和 `below_threshold` 分别统计达标与未达标分支中的候选节点数。门槛固定为参考配置的 5 分，`--optimizer` 只记录版本与配置。未模拟游戏生成的完整 HIR、已有多条语句的分支豁免、条件合并或运行频率，不能直接对照日志的 sunk 或 skipped_cheap。
- 例如 `({16{en}} & (a*b + c*d + e)) | ({16{~en}} & x)` 可恢复为一个 MUX。若数据只在该分支使用，两次乘法和两次加法合计 6 分。
- 针对 SHA-256 为 `550cbd68ff1c62da68f0d09fdab0a39a4fa8eeb7265435cf4c059073e6367481` 的版本，以镜像基址 `0x238a30000` 做 Ghidra 静态分析。RVA `0xB6A80` 的编译函数引用 `default<O2>`、`mode_run`、`fdp` 和 `ir_dump`。RVA `0xFEA20` 的优化流程引用 `lcm_expand_rounds`、`condfull`、`lcm2`、`lcm_post`。这些地址仅对应这一份 DLL。
- 对照提供的 field_dispatch.cc 和配套头文件，RVA `0xB1760` 的分派逻辑依次尝试 field、clustered、single。RVA `0xA52D0` 中字段候选至少需要 3 个控制比较，候选优先级为 `(controls + 1) * cases`，复制上限为 `min(128, floor(98304 / (区域指令数 + 2)))`。实际匹配还受热循环、可复制性和控制流影响。
- 日志中的 `*43-43-41065` 表示 43 个分支键、43 个控制比较、41065 条复制指令。第三项反映代码复制量，不能用来推算每拍耗时。优化目标以实测吞吐量为准。参见上游 [tc-toolkit 字段分派实验](https://github.com/Furan867/tc-toolkit/blob/6d51daf536e28614496072e29d8d59491331233a/docs/notes/2026-12-12-fast-tick.md)。

## 条件运算样例

```powershell
py -m verilog2tc sim-compare tests/fixtures/lcm/ConditionalALU.v -t ConditionalALU -o out/alu-ab --verify -n 512
```

`-Ofast` 的 `branch` 从当前最优网表继续搜索，最多三轮，每轮单独评分。中间步骤可以持平或变差，最终只保留严格改善整体评分的网表。调试报告的 `search.trials` 记录候选，以下计数包含未采用的尝试。

- `lcm_specialize` 将外层 MUX 的已知条件传入分支独占的运算链。比如 `v = sel ? q : c` 后接 `sel ? v+1 : -v` 可化成 `sel ? q+1 : -c`。若 v 还有其他消费者，原值仍可供它们使用。
- `lcm_shared_arm` 合并嵌套选择或按位或中同一数据的多路使能。只有满足相应恒等式的分支才会合并。
- `lcm_bypass_*` 将运算输入端的选择移到结果端。至少一侧必须能化成常量或已有信号。乘加链可分多轮移动。仅供除法和取余使用的共享除数也可处理，例如 `a / (en ? b : 1)` 可化为 `en ? a / b : a`。沿用 TC 无符号除零得全 1、模零得原被除数的语义，不能把 `0 / b` 无条件改为 0。

规则作用于已映射的 TC 基元。分块保护范围、显式开关及存储操作限制了可改写位置。实际下沉需用相同 DLL 与程序运行后核对日志和 MHz。

## 字段译码与条件下沉联合搜索

```powershell
py -m verilog2tc tests/fixtures/lcm/DispatchALU.v -t DispatchALU -Ofast --field-decode --verify --debug -o out/dispatch
```

`-Ofast --field-decode` 按模块比较候选。先保留通用分支搜索的结果，再从通用分支改写前的网表单独试做字段分派，随后继续尝试分支优化。只有能从同一来源的常量比较证明使能条件互斥，才把多路以零为默认值的按位或改写为 MUX 链。每次合并最多包含 8 路，保留有其他用途的门控结果。

- `cost.player.fdp` 给出当前网表中最强字段的估计。按同一 TC 信号上的不同全宽常量判等去重，沿用字段规划器的位宽、密度和数量限制。至少 3 个比较，2～6 位按完整值域计算分支，7～16 位按实际常量计数，上限为 128。`source` 是本次网表的节点编号。
- `score` 为 `(controls + 1) × cases`。`linked_work` 统计由该字段约束的 MUX 真分支上达到 LCM 门槛的工作量，是 `lcm.work` 的子集，不与后者相加。只估算同一网表中可见的控制关系。
- 搜索拒绝最强字段分数低于本次字段模式 O2 基线的候选，记录 `rejected=field_regression`。其余方案先比较整体静态工作量，再比较字段分数、LCM 工作量和关联工作量，之后沿用原有评分。布线阶段仍优先满足引脚约束，可回退到基线。`search.dispatch_merge` 记录尝试合并的 OR 节点数。
- 这些指标来自 TC 网表。游戏的 LLVM O2 可能合并或消除比较，整机热循环的可复制区域和预算也会改变 FDP 结果。请用编译日志确认命中，用同一工作负载的实际 MHz 比较速度。
