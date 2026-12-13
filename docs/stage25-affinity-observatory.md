# Stage 2.5 Observatory 使用说明

运行内部 A–E 对照，默认包含九个验收电路。

```powershell
py -3.14 tools/layout_quality_observatory.py --affinity-matrix --verify -o out/layout-quality/stage25-final
py -3.14 -m unittest discover -s tests
```

可重复传入 `--case` 缩小实验。每个电路在同一个映射后的物理网表和解析后的配置上运行五级构造。A 使用冻结的 Stage 2 放置与布线路径。B 使用有方向的辅助贴附，C 再使用强连接组，D 再加入互相有证据的功能候选，E 要求候选通过共同接入检查。当前 CLI 的 `--layout topology` 固定使用 Stage 4.5；Stage 2.5 E 保留为 Observatory 和内部验证基线。

每个 `variants/<stage>` 都保存下列文件。

- `circuit.data` 为实际写出并读取的 v16 电路。
- `preview.svg` 和 `affinity-groups.svg` 源于读回电路。分组图覆盖真实占位。便于横向比较的分组图和局部距离统计统一使用由该网表得到的 E 参考分组。
- `affinity.json` 含真实运动所有者、组边界、接入需求、候选移动、硬约束、拒绝理由和实际选中状态。Stage 2 候选记录也在同一文件内。
- `report.json` 位于电路目录，含物理指标、读回验证、后处理检查和适用 RTL 的有限仿真。

距离是已连接引脚间的曼哈顿距离。局部线长和转弯来自读回网络上的驱动到接收路径。绕行率是实际长度除以引脚距离，直连率以无转弯且等于引脚距离的辅助路径计算。组内外线长各自按物理网络去重，边界离散度使用真实引脚对距离。逃逸计数包括已连接引脚的首轨遮挡与同向异网竞争。它与旧版后处理的第一个 `Blocked pin escape` 错误分别记录。初始候选面积使用旋转后的元件 footprint，压实增益使用同一面积定义计算 topology 内部压实前后差值。

候选在初始结构几何和最终验收布线之间构造。若原 Stage 2 放置已有合法路由，将其保留并复用现有最终试布线机会。失败使用原快照。硬结构的成员继续由原算子控制。Register Bank 的相关贴附使用统一模板并归入原间距作用域。大型布局仍受原扁平候选上限约束。旧有的多输出 decoder 专用布局路径沿用既有调度。
