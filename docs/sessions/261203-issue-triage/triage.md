# zlxlabs/podcast-insights 2026-12-03 缺陷分诊报告

- **仓库**：`zlxlabs/podcast-insights`（`internal`，人工部署；无 CI workflow，组织规则要求 `gate / gate`）
- **基线**：`origin/master`（`fb66bbd`）

## Open 缺陷核查与分诊结论

| Issue | 标题 | 核查与分诊结论 |
| --- | --- | --- |
| #11 | `[子单 #5 · PCI-6] 校对 workflow 参数化，移除硬编码路径与集数 234` | 已完成修复与 Codex 终审（PR #12），因缺 `gate / gate` workflow 无法自主合并，列为待用户批准 |
| #9 | `[子单 #4 · PCI-2] 步骤 5 抽取断点绑定输入转录稿指纹` | 已完成修复与 Codex `review-pci-2-r8` 终审（PR #10，0 P1/P2，1 条不阻断 P3），列为待用户批准 |
| #5 | `[P2] 轴4/轴5审计：.env PODCAST 对步骤 4/6/7/8 不生效、8_proofread 硬编码路径与集数上界 234 等 7 项` | 上述子项已拆卡由 PR #10/#12 修复，其余子项保留跟踪 |
| #4 | `[P1] 形式化验证：pipeline 8 阶段非原子写截断、--public 静默缩小节目单等 (PCI1)` | 核心高危项，待后续分批处理 |
| #3 | `补 pytest tmp_path 回收声明并接入真实共享检查` | 测试基础设施对齐项，保留跟踪 |
| #1 | `很好的项目，肥话连篇听友前来支持！` | 非缺陷反馈（社区留言），保留 |

## 遗留 PR
- **#7**（`draft=true`, `docs(triage): 261201 缺陷分诊与分批计划`）：旧批次草稿分诊 PR。

## 待用户批准
- **PR #10**（`PCI-2` / `#9`，head `9d5f3c8da969daf000e1a60c08169a7515dfdc5d`）：Codex `review-pci-2-r8` PASS（0 P1, 0 P2, 1 P3）；低风险：步骤 5 抽取断点绑定转录稿指纹防脏缓存复用（本仓无 CI workflow，组织规则要求 `gate / gate` 须人工特批合并）。
- **PR #12**（`PCI-6` / `#11`，head `915a18730611587e28c8e6a4d338415afa1f545b`）：Codex PASS；低风险：校对 workflow 参数化，移除硬编码路径与集数上限（同上，无 CI workflow）。
