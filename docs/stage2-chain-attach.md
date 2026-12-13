# 阶段 2 · Chain、Attach 与约束作用域

本次使用已有的 topology 流程和阶段 1 观测器。未新增布局模式，未启用递归 Macro、反馈实验或额外生产搜索预算。

## 哪些关系可以改变

| 作用域 | 判定和处理 |
|---|---|
| 电气、位映射、物理合法性 | 保留所有 TC 元件、端口索引、位宽、设置和电线。物理验证从电线提取网表，逐节点比较。导出后严格解析 v16 再验证。端口边界、外部总线分组和顺序继续独立检查。 |
| 逻辑拓扑 | 数据引脚和网表决定前后关系。Chain 的依赖、Join 的输入映射、Fork 的公共驱动不规定全局坐标。 |
| 选中的刚性结构 | Carry 的逻辑顺序沿一个有向局部轴严格递进，重复位片、已验证 Repeat 的对应偏移一致。异构编译分块只验证块顺序。Register Bank 按识别到的逻辑成员顺序共享一个非零节距向量。 |
| 具体几何变体 | 直链和折叠链分别用真实旋转后的输出和对应输入生成。变体承诺的每段方向要求正投影。自由引脚生长不承诺某个轴。候选失败后仍可以尝试其他变体或保留已有合法放置。 |
| 可读性 | 普通链的直线性、MUX 朝右、引脚对齐、相邻、辅助元件距离和全局左到右均为偏好。通用局部移动按驱动引脚方向计算折返代价。引脚出口、转折、线长、交叉和面积一起影响选择。 |

现有 Structure.constraints 兼容原有语法提示。mandatory_constraints 区分必要关系，候选和调试记录另列偏好与结构检查。先检查抽象槽位，物化时复制模板、修复顺序和共享节距。试放置、局部重排、间距收缩及亲和组移动在布线前检查必要几何，最终再检查。独立后处理的每次提交都须重新验证。

## 角色与识别边界

角色来自 TC-IR 类型、真实线宽和连接关系。输入输出为 io，常量为 constant，寄存器和计数器为 storage，选择器、开关和译码器为 select，计算运算为 compute。当前后端通过 static_indexer 表示切片和分线，通过 concatenator_2 树组装总线。逻辑译码输出为 interconnect，不额外序列化元件。

只有一个变量来源的扩宽及位截取为 width_adapter。独占计算结果且有单一去向时优先附属到生产者，否则按单一消费者适配或共享分发处理。多源拼接为 interconnect，可形成 Join。多消费者切片保留 Fork。参与者没有被从电气路径中跳过。直接相连的无分支计算或选择级才延伸普通 Chain。识别候选可以重叠，参与几何检查的结构由实际选中树决定。

## 复现

从项目根目录运行以下命令。完整实验的所有样例见阶段 1 索引，单例可用以下命令重跑。

```powershell
py -3.14 -m unittest discover -s tests
py -3.14 tools/layout_quality_observatory.py --case rv32i_alu --verify -n 200 --layout-seed 20261210 --task-timeout 240 -o out/stage2-recheck
```

基线和修复版使用相同的默认 topology 有效配置，目标 readable，搜索 normal，自适应间距。观测器子进程超时从 120 秒放宽到 240 秒，以容纳独立后处理。两轮都没有用超时结果替代测量。此上限不会改变布局器搜索参数。

## rv32i_alu 的实际验收

原始导出目录为 `out/rv32i-alu-default-no-fusion-topology/layout_debug`。重新映射其中的 Yosys JSON，逐节点核对复现网表、当前 RTL 映射与保存的 graph.json，56 个节点完全一致。网表 JSON 的 SHA-256 为 `e2455cabd3dadfdb7d8e6db4651bf854141d4f2c65e983785a1b6ac50c6dec86`。对比原始 effective_config.json 中的 config，所有字段相同。

修改前先在冻结代码中复现异常，从异常帧取出完整坐标、旋转、识别树和布线并保存到 [rejected.json](../out/stage2-roles/rejected.json)。原 Chain 包括 28→30、34→35、9→10。唯一拒绝项为 `chain-0db62de05ec7b50fa81c:forward_sequence`。节点 34 位于 (118, 12)，旋转 3，节点 35 位于 (115, 11)，旋转 1。首次采集在写出快照后因诊断脚本缺少导入中止，独立 diagnose.py 从该快照恢复原始电线并检查。原始 DRC、LVS 及 [隔离 v16 板](../out/stage2-roles/isolated.data) 的严格回读、DRC、LVS 和 200 周期仿真都通过。可以确认此次原始拒绝由几何判定触发。隔离产物没有参与正式候选选择。

修复后有 23 个 compute、10 个 select、3 个 width_adapter、2 个 interconnect、10 个 constant、8 个 io，无 storage。两个比较器 28、34 的独占结果分别经过 30、35 与共享的 31 位零常量拼接，送入选择器 31、36。两组都识别为输出 Attach，保留共享常量。17 是多消费者切片。53、54 拼接独立结果，保留 Join。9→10 仍是功能链候选，10 的结构所有权由更高置信度的 MUX 树取得。

实际输出为 topology-adaptive，放置 adaptive-structural，布线 maze。采用局部结构物化、SpacingPlan、真实引脚试放置和 fork-reverse-sink-order 局部重排。亲和组替代方案有两条网未布通，保留已通过的局部候选。观测器记录 independent_local_structure，存在结构局部回退，无整电路回退。没有计划骨架，不计为骨架保留成功。主板两组坐标分别是 (97, 9)→(102, 10) 与 (125, 8)→(122, 11)，后者仍向左。两组曼哈顿距离均为 6，后处理也保持。选中结构中没有刚性几何项，11 项偏好中 MUX 方向满足，10 个 Attach 均超过原有 3 格偏好。刚性规则另由 Carry、Repeat、Bank 和定向变体正反例覆盖。

以下使用阶段 1 回读面积，包含引脚、端口和实际电线的外接矩形。线长按每网去重单位边计算。功能局部性由项目的 measure_functional_locality 对各板使用同一份修复后的识别结果重算，以免更换分区影响比较。各板使用同一套三分区统计。

| 板 | 元件面积 | 全板面积 | 线长 | 非连接交叉 | 相关引脚距离中位数 / P90 | 区内 / 跨区线长 |
|---|---:|---:|---:|---:|---:|---:|
| 旧拒绝板，隔离 | 7567 | 8855 | 2804 | 150 | 31 / 126 | 483 / 2321 |
| 旧 topology 请求的 semantic 回退 | 8745 | 8910 | 2488 | 128 | 29 / 108 | 435 / 2053 |
| 修复后 semantic | 8745 | 8910 | 2488 | 128 | 29 / 108 | 435 / 2053 |
| 修复后 topology 主板 | 7426 | 8690 | 2670 | 120 | 34.5 / 122 | 376 / 2294 |
| 独立局部优化 | 7426 | 8690 | 2556 | 110 | 37.5 / 120 | 377 / 2179 |
| 独立二维压缩 | 7426 | 8690 | 2511 | 109 | 38 / 120 | 377 / 2134 |

修复后四个变体全部通过 DRC、LVS、严格 v16 回读及 Icarus 200 周期仿真。有限周期检查不构成形式等价证明。主板相较旧回退面积下降 2.47%，交叉下降 6.25%，线长增加 7.32%。后处理独立输出，未冒充默认导出。相关引脚距离、跨区线长仍高于旧回退。

## 其他阶段 1 电路

下表每格按全板面积、物理线长、交叉排列。全部有板产物均通过 DRC、LVS、回读，无新增整电路回退或仿真失败。

| 电路 | 旧 topology 请求 | 修复后请求 | 结果 |
|---|---|---|---|
| chain | 174 / 19 / 0 | 174 / 19 / 0 | 主板不变，原有引脚出口阻塞仍使独立后处理不可用 |
| full_adder | 960 / 166 / 3 | 960 / 166 / 3 | 同样保留原有后处理限制 |
| register_bank | 3294 / 236 / 8 | 3294 / 236 / 8 | 共享节距通过 |
| ripple4 | 3640 / 1040 / 56 | 3640 / 1040 / 56 | 位序与重复偏移通过 |
| mux8 | 2890 / 342 / 14 | 2890 / 342 / 14 | 不变 |
| shared_consumers | 1334 / 166 / 2 | 1334 / 166 / 2 | 不变 |
| fanout | 897 / 66 / 0 | 897 / 66 / 0 | 不变 |
| bitops | 1976 / 446 / 25 | 1976 / 446 / 25 | 不变 |
| counter | 1952 / 472 / 21 | 2013 / 455 / 14 | 面积增加，线长和交叉下降，后处理恢复 |
| wide | 4895 / 1518 / 108 | 5472 / 1251 / 92 | 面积增加，线长和交叉下降 |
| alu | 55125 / 12050 / 767 | 55125 / 12050 / 767 | 仍回退 semantic-wide+packed |
| rv32i | 2212644 / 520501 / 33169 | 2269036 / 487821 / 30478 | 仍回退，semantic-tall 变为 semantic-tall+refine |

内建网表无 RTL 对照，不计为通过 Icarus。bitops、counter、wide、alu 的可用板通过 200 周期。完整 rv32i 的 semantic 和 topology 请求在两轮都因第 0 周期参考输出 imem_addr 为 X/Z 而仿真失败。未更改复位、测试向量或验证规则。

## 证据

- [原始基线](../out/stage2-roles/before/index.html) 和 [最终阶段 1 索引](../out/stage2-roles/verified/index.html)
- [最终 rv32i_alu 报告](../out/stage2-roles/verified/rv32i_alu/index.html) 和 [候选搜索轨迹](../out/stage2-roles/verified/rv32i_alu/tasks/topology/result.json)
- [网表、结构、坐标与局部性复核](../out/stage2-roles/audit.json) 和 [全部变体的前后对比](../out/stage2-roles/comparison.json)
- [300 项单元与集成测试记录](../out/stage2-roles/verified-tests.err)，其中新增 [12 项阶段 2 回归](../tests/test_stage2_roles.py)

在项目根目录运行 `py -3.14 out/stage2-roles/audit.py` 和 `py -3.14 out/stage2-roles/compare.py` 可复核已有板。正式结果以 before 和 verified 为准。其他中间目录用于诊断。
