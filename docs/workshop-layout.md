# 搜索档位与工坊边界

平面导出默认用 `--layout auto --effort normal --fallback adaptive`。布局策略决定如何摆放和布线，档位决定尝试多少方案，回退策略决定失败时可以改用哪些办法。三档共用同一套工坊、结构、DRC、LVS 和 v16 回读检查。

```powershell
py -3.14 -m verilog2tc examples/rv32i.v -t rv32i -o out/cpu --effort fast --layout-debug
py -3.14 -m verilog2tc examples/rv32i_hierarchical.v -t rv32i_alu -o out/alu --verify --debug
py -3.14 -m verilog2tc tests/test_bitops.v -t bitops_unit -o out/bits --effort thorough --debug
py -3.14 -m verilog2tc tests/test_bitops.v -t bitops_unit -l topology --fallback strict -o out/strict
```

## 自动选择

| 档位 | 小电路上限（TC-IR 节点） | 候选上限 / 局部细化轮数 | topology 展开 / 布线搜索预算 | 自动策略 |
|---|---:|---:|---:|---|
| fast 快速 | 64 | 16 / 1 | 6000 / 12000 | 小型普通逻辑优先 maze。含寄存器组、进位链、重复结构或 MUX 树以及较大电路优先 channels。首个合法解即停，通道跳过交换和绕线优化。 |
| normal 标准 | 96 | 32 / 3 | 12000 / 24000 | 刚性和柔性区域混合时优先在共享网格上组合局部策略。其余小电路优先 topology。大型扁平组合电路若存在多个高扇出网络、较高的实际引脚密度和共享网络压力，且搜索预算足够，则先尝试 maze；预算不足或重复刚性结构占比较高时优先 topology/channels。后端内继续优化，取得合法结果后停止跨后端搜索。 |
| thorough 精细 | 128 | 48 / 5 | 24000 / 48000 | 小电路最多比较 3 个成功后端，大电路最多 2 个。尝试更宽的列布局并以回读结果评分。 |

预算是各算法的搜索参数，耗时还取决于连线规模和拥塞程度。精细档可能选出与标准档相同的方案。可用 JSON 覆盖具体参数。层次导出默认 auto，显式支持 channels 和 topology。

自动通道布局先保留已选中的 Carry、Repeat 和 Register Bank，再为链、分支、汇聚、附属元件和自由逻辑分别试放置，详见[区域协作与验收](regional-layout.md)。对重复区域传播通道间距，检查抽象槽位和布线后的真实坐标。跨后端比较采用同一套面积、线长、交叉等布局代价及语义评分。精细档的并列备选失败不会使已验证的方案失效。

`layout_search.json` 的 `features` 记录本次 Auto 判断使用的网表特征：元件数、物理网络数、引脚密度、最大扇出、高扇出网络数、内部共享网络数、扇出压力、组合逻辑比例、刚性元件比例和布线搜索预算。决策由这些特征与档位共同产生，不按文件名或样例名选择后端。

阶段时间预算按一次布局搜索累计，后端切换不会重置。嵌套布线单独计时，细化中的试布线统一记入细化。超时检查发生在算法检查点，实际耗时可能略高于配置。搜索中已完成的候选仍须通过回读验证，若无合法候选则停止导出。调试记录的 `budget` 包含各阶段限额、累计耗时和耗尽的阶段。

## 回退范围

- `strict` 只用首选后端，并关闭拓扑局部恢复及构造式恢复。仍可尝试该算法固有的放置和布线变体。
- `local` 限于同一后端，允许配置启用的局部修复。topology 的 Maze 布线失败时，禁止通过 channels 重排整板。
- `adaptive` 允许切换整个后端。显式指定后端时优先用它，失败才换。自动精细档也可主动比较多个成功后端。

`fallback_scopes` 区分后端切换（`engine_switch`）、整板重排（`global_relayout`）、保留位置后取消种子重新布线（`global_reroute`）和局部替换（`local_replacement`）。前两种计入整板回退。topology 内部改用 channels 重排时，最终方案标为 `topology-channels-fallback`。

auto 和 topology 默认 adaptive，其他显式后端默认 local。层次导出不接受此开关。用 `--layout-debug` 查看 `layout_debug/layout_search.json` 中的策略、每次尝试、用时、拒绝原因和整板回退标记。最终尺寸、边界和偏移在 `layout_metrics.json` 的 `canvas` 字段。工坊元件也保留原 `workshop` 字段。候选坐标使用各自的搜索坐标系，最终组件坐标以回读文件为准。

## 物理反馈与候选恢复

平面 `auto` 的快速档跳过额外物理反馈。标准档最多尝试 2 次，精细档最多尝试 4 次。预算给第一个实际触发反馈的后端，跨后端比较时不会重新分配。显式 `topology` 的三档上限分别为 1、2、4 次。大电路、简单链和受专用引脚约束的电路可能少于上限。原版 SRAM 栈保留通道布局。

Macro、共享信号骨架和局部布线的生产候选使用相同的布局权重和语义代价。拥塞压力、热点和通道溢出参与评分。反馈候选必须通过最终目标回读，并且代价严格低于稳定方案才会替换它。试验工具单独运行时仍能复现原有的实验排序。

在 `layout_search.json` 中查看以下记录。

- `feedback_trials` 保存执行后端、基线布局、实际尝试次数、A* 扩展数和反馈结果。执行过评分时，`baseline_cost` 和 `selected_cost` 分别给出反馈前后的代价，越低越好。
- `rejections` 逐项记录 `engine`、`candidate`、`stage`、`code`、`action` 和原始错误。通道拥塞可以增加间距，缺少共享节距约束时尝试恢复等距组，电气错误和画布超限直接换方案。
- `fallback_scopes` 中的 `candidate_replacement` 表示同一后端换候选，`feedback_rollback` 表示反馈被拒后保留稳定布局。两者都不计入整板回退。
- `completion` 为 `failed` 时查看 `failure_kind` 和最后一条拒绝记录。精细档主动比较多个合法方案不计为整板回退。

反馈候选被接纳后，顶层 `trace.channels` 不再保留旧计划的通道表，基线计划改存于 `trace.base_plan`。`trace.physical_routing`、`trace.routing_skeleton` 和 `trace.actual_wire_tracks` 均从最终 v16 回读板重新提取；`adaptive_topology.final_geometry` 保存同一份真实网络、导线、交叉、热点及骨架数据。候选列表会加入名称与最终布局一致的反馈候选，并标记 `actual_routing: true`。

Semantic 的基础通道布线和可选精修是两个独立事务。精修失败只记录在 `stage=refinement`、`action=retain_candidate`，已经通过 LVS 的基础候选继续参与选择，不会触发错误间距恢复或重复基础布线。

## Maze 的共享网络布线

共享 Maze 路由器根据网表扇出自动启用共享树搜索。独立 `maze`、Topology、Constructive 和 Semantic 的 Maze 试布线均可使用这项能力。独立 `maze` 在前一次网格试放失败时也会启用。搜索时优先布置多负载网络，按到现有线树的距离接入各分支。首轮为实际引脚预留一步出口，重试前释放临时预留。加权 A* 在原有搜索预算内优先向目标推进，不保证路径最短。

重布时根据失败分支搜索到的阻塞位置逐步扩大拆线范围。锁定网络保持原状。只有失败网络和被拆下的网络全部接通后，才保留本次修改。否则恢复之前的线段、转折点和水平、垂直占用。所有导出仍需通过画布、DRC、LVS 和 v16 回读检查。

在项目根目录执行以下命令可复测共享信号较多的译码器，并强制只使用 Maze。

```powershell
py -3.14 -m verilog2tc tests/fixtures/decoder/Decoder.sv tests/fixtures/decoder/ImmGen.sv -o out/maze-decoder-check --layout maze --fallback strict --verify -n 256 --layout-debug
```

## 区域折叠与局部间距修复

`-l channels --reserve-tracks` 先按目标画布测量实体、真实引脚和外部端口。原布局超限时，按多个行宽折叠完整的功能阶段，重新安排控制元件和边界端口。对能放入画布的变体，优先采用网络包围盒半周长总和较小的方案，再分配轨道。最终导出仍按包含导线的完整范围校验。调试文件 `schematic_trace.json` 的 `canvas_trials` 列出试放尺寸及选中的规划。

搜索预算不足而改用预留种子几何时，`fallback_components` 和 `fallback_component_ids` 记录实际恢复的元件及编号；不再固定报告为零。该值只统计最终选中方案中确实使用 `reserved fallback geometry` 的元件。

Topology 在开启自适应间距时，对超过 `flat_leaf_component_limit` 的结构化布局执行有界局部修复。布线失败后，从失连负载和驱动端附近选择边界，逐个试增间距。引脚同步平移且路径仍合法的网络保留整棵线树，其余受影响网络单独重布。每个方案最多重布 `placement.candidate_limit` 条网络，尝试次数受 `optimization.local_refinement_iterations` 限制，所有局部尝试共用一次 `optimization.routing_search_budget` 扩展额度。失败时丢弃试放结果。结构约束、画布和电气校验通过后才接受新间距。

Semantic 的每个可放入画布的结构铺排先比较普通通道布线和紧凑通道间距。对于大电路，紧凑结构铺排还会把完整结构区域作为低层布局，尝试详细 Maze 布线，以减少跨区域绕行和空闲通道。该详细布线仍是 Semantic 候选，结构约束、语义评分和最终回读验证保持不变；它不会把最终方案标记成独立 Maze 后端。

## 工坊和架构板

每大格为 8×8 小格。假定原点位于画布中心，工坊为 128×128 大格，两轴均取闭区间 [-512, 511]。架构板为 255×255 大格，即 2040×2040 小格，两轴均取闭区间 [-1020, 1019]。宽高为极值差加一，检查旋转后的实体、所有引脚、端口、线端与转折点。先测量整个电路再平移。最多检查 64 种端口网格相位，避免两个端口占用同一大格。预留轨道时优先平移整数个大格，保留后续压缩所需的格内位置。固定元件重布线只检查边界，保留原锚点。

单个方案超限时继续尝试预算和回退策略允许的候选。无合法方案时停止导出并保留已有文件。尺寸问题报告实际小格宽高和两轴超出量。层次导出的工坊元件按实际自定义元件外形复查。架构顶层按按钮、常量、探针及真实子元件外形居中，并独立复查 2040 格边界。其引用的所有工坊子元件仍各自检查 1024 格边界。

## 本机实测

表中用时来自单次搜索日志，包含布局和回读，未计入综合、等价仿真和预览生成。测试并发运行，耗时仅供参考。

| 样例 | 档位 | 实际方案 | 小格宽×高 | 线长 | 交叉 | 秒 |
|---|---|---|---:|---:|---:|---:|
| bitops_unit | fast | maze | 77×37 | 603 | 36 | 0.09 |
| bitops_unit | normal | topology-adaptive | 38×52 | 446 | 25 | 5.05 |
| bitops_unit | thorough | topology-adaptive | 38×52 | 446 | 25 | 7.38 |
| rv32i | fast | regional-columns | 638×506 | 155942 | 22625 | 0.87 |
| rv32i | normal | regional-columns+refine | 648×505 | 151424 | 21237 | 2.66 |
| rv32i | thorough | regional-standard+refine | 648×505 | 151424 | 21237 | 5.79 |

全部通过几何、电气和严格回读检查。bitops_unit 三档均通过 200 周期仿真。完整 rv32i 的参考 RTL 在第 0 周期产生未知值，不能计为等价通过。精细档的完整 CPU 拒绝了寄存器节距错误的 topology 和超限的 semantic。详见[搜索记录](../out/workshop-check/final-thorough/layout_debug/layout_search.json)和[阶段 2 的独立验收](stage2-chain-attach.md)。



## Blackbox

```powershell
py -3.14 -m verilog2tc tests/fixtures/decoder/Decoder.sv tests/fixtures/decoder/ImmGen.sv -o out/blackbox -l blackbox --layout-debug --verify -n 64
```

`--layout blackbox` 用于扁平导出，支持 `foundry` 和 `architecture`。只有显式指定时才运行。即使使用 `--fallback adaptive` 也不会切换到其他后端，以免丢失外围接口保证。保留层次的封装和原生 SRAM 堆栈暂不支持此模式。

- 输入在左，输出在右。两组端口按声明分组和总线位序排列，同侧端口中心间距为 8 个布线格。每侧一列，端口过多时报告画布溢出。导线可以从上方或下方绕行，不能越过左右端口引脚。整板导出会将端口替换为控件和探针，保持接线点不变。
- 从零额外间隙开始。元件体、引脚和禁布区计入占地，进位链、寄存器组和重复单元按整体摆放。搜索多种列高，先比较能否放进画布，再比较占地面积，面积相同时优先缩短最长边。在同一列内用输入位置排序，不增加面积。
- 遇到封死的引脚，或固定位置的布线搜索和重试耗尽预算仍未接通时，才调整布局。标准档和精细档在大幅放宽间距前，还会按消费者位置重排，尽量让常量和计算元件靠近使用它们的元件。布通后停止重新排布和寻路，不为改善线长或交叉移动元件。
- 布通后按行和列压缩空隙。元件、刚性结构和相连的垂直或水平线段沿压缩轴一起平移，保留端口顺序和引脚连接。快速档先横后纵，标准档还尝试先纵后横，精细档增加两轮交替压缩。只接受实际面积缩小且验证通过的结果，否则保留原板。搜索有预算限制，不能保证得到全局最小面积。最终面积包括绕线，仍执行 DRC、LVS、画布检查和 v16 回读。
- 使用 `--layout-debug` 查看 `layout_debug/layout_search.json` 的 `packing`。每次试放记录横纵间距、布线前尺寸、出口封死的网络数和布线结果。最后一次试放的 `compaction` 记录各方向压缩前后的面积或拒绝原因，`compaction_order` 表示最终使用的压缩顺序，空值表示保留原板。最终尺寸、线长和交叉见 `layout_metrics.json`。


### 45° 走线

当前仅 `blackbox` 和 `blackbox-extreme` 主动生成斜线，无需额外开关。普通正交搜索未布通时，如果剩余网络均为点到点连接，布线器会在原坐标尝试一段 45° 线或一斜一直两段线。只有全部接通才保留这次修复。完成紧排后，还会在不移动元件的前提下，尝试缩短无分支的路径和局部直角。按实际面积和布线步数依次选择通过校验的结果。

一根 v16 导线可以包含多个方向段。内部折点只改变方向，电气连接仍通过起点和终点建立。分支和引脚处保留明确的电气端点。当前保守地禁止斜线穿过元件、无关引脚以及其他导线，包括两条反向斜线在格子中心相交。横竖线仍可在各自内部普通交叉。其他布局器继续生成正交线。

`layout_metrics.json` 中 `wire_length` 统计 v16 网格步数，每个横、竖、斜步都计 1。`diagonal_steps` 是其中的斜向步数。按小格边长折算的欧氏长度为 `wire_length + (sqrt(2) - 1) * diagonal_steps`。`wire_records` 表示导线记录数量，不能用来推断几何转角数。查看 `wire_bends` 可区分这两项。斜线会缩短部分绕线，也可能增加几何折点，不保证进一步缩小外框。


## Blackbox Extreme

```powershell
py -3.14 -m verilog2tc tests/test_alu.v -t full_alu -o out/alu-extreme --layout blackbox-extreme --verify -n 64 --debug
```

`blackbox-extreme` 仅用于显式选择的扁平设计，支持工坊和整板导出。不会被 `auto` 自动选中，也不会跨后端回退。不支持层次封装或原生 SRAM 堆栈。默认布局和普通 `blackbox` 仍检查实体碰撞。

- 试放时用真实引脚坐标排除冲突，允许内部元件实体重叠、引脚落在其他元件实体内、导线穿过普通实体。加法器进位输入和输出等辅助引脚即使未参与网表，也必须避开其他引脚、导线和其他辅助引脚。优先尝试小节距，再根据布线结果增加间距或改用按消费者组织的列。正交寻路、45° 切角和布线后压缩使用同一实体策略。
- 电气端点、独立引脚不可重合、导线不可误接、外侧输入输出、端口大格间距、刚性结构和画布范围仍须合法。按完整实体外框和导线计算面积。保留 v16 回读、LVS 和可选的有限周期仿真。
- 这是放宽实体规则的实验导出。游戏内能否加载、运行、单独选取和编辑重叠元件需要实测。建议使用独立输出目录。`layout_debug/validation.json` 的 `ignore_component_bodies` 表示已放宽实体规则，`body_contacts` 记录重叠的实体格数、落入实体的引脚数和经过实体的导线格数。检查成功仅针对该模式保留的规则。
- v16 文件不携带碰撞检查策略。独立校验这类板时，显式使用 `validate_layout(graph, board, ignore_bodies=True)` 或 `read_architecture(graph, board, ignore_bodies=True)`。这些函数默认执行普通实体检查。
