# 261201 缺陷分诊（podcast-insights）· 兼小仓合集 5 主分诊文件

主脑：Claude Code（小仓合集 5 分诊会话，12-01）。本文件同时承担合集主分诊文件：跨仓根因归并、双顾问裁决、合集滚动队列、范围外清单都记在这里；各仓自己的条目与批次见各仓 `docs/sessions/261201-issue-triage/triage.md`。

## 一、本仓范围与核实结论

范围：open 且标 `bug` / `类型:缺陷` 的 issue：#5、#4（12-01 拉取）。核实：只读卡 dlg-20261201-071344-197ef6，基线 `3e35b87`（= origin/master，基线后无提交），16 条子条目**全部仍成立**，均在临时副本复现或给出代码行证据。

| issue | 子条目 | 一句话 | 判定 | 根因组 |
|---|---|---|---|---|
| #4 | C1 (P1) | 步骤 3 `write_text` 原地覆盖转录稿，崩溃留 0 字节 | 仍成立 | X3a 非原子替换 |
| #4 | C3 (P1) | `view_urls.json` 只在有 pending 时重写，全 success 时丢了补不回 | 仍成立 | X6 完成判据 |
| #4 | C4 (P1) | 步骤 6 无条件覆盖汇总，输入变少 939→4 条，退出 0 | 仍成立 | X6 完成判据 |
| #4 | C6 (P1) | `--public` 读损坏 episodes.json 吞成 `[]` 后覆写，236→1 集 | 仍成立 | X4 读失败当空值 |
| #4 | C9 (P1) | 步骤 5 断点只验输出是合法 JSON，不看输入指纹，残缺抽取永久跳过 | 仍成立 | X6 完成判据 |
| #4 | C2 (P2) | 半截转录稿被当完整输入，无完整性字段、退出 0 | 仍成立 | X4 |
| #4 | C5 (P2) | 步骤 3 重跑冲掉步骤 4 归一化结果 | 仍成立 | X6 |
| #4 | C7 (P2) | POST 已受理、state 未落盘时崩溃，重跑重复提交 | 仍成立 | 外部副作用结果未知 |
| #4 | C8 (P2) | 队头提交失败 `return`，后续集一集不启动 | 仍成立 | 步骤 2 失败无终态 |
| #5 | F1 (P2) | `.env` 加载点分散，步骤 4/6/7/8 静默跑默认播客 | 仍成立 | X2b 多真源 |
| #5 | F2 (P2) | 校对 workflow 硬编码路径与集数 234（实际 236） | 仍成立 | X2b |
| #5 | F3 (P3) | 步骤 2 提交失败无上限重试、永不退出 | 仍成立 | 步骤 2 失败无终态 |
| #5 | F4 (P3) | dotenv 缺失时兜底解析器语义不同且无日志 | 仍成立 | X2b |
| #5 | F5 (P3) | 缺 transcripts/ 时 939 条全标未验证仍退出 0 | 仍成立 | X4 |
| #5 | F6 (P3) | 文档称有输出回归，实际不锁 `items` 键 | 仍成立 | 伪测试/契约无测试 |
| #5 | F7 (P3) | 部署 token 说明三真源不一致 | 仍成立 | X2b（文档） |

## 二、本仓分批（滚动队列，按文件不重叠）

| 卡 | 覆盖 | 文件 | 依赖 | 验收判据 |
|---|---|---|---|---|
| PCI-1 不毁已有数据（**已合并 PR #8 → `fb66bbdc0352`，issue #6 已关闭**；原生 Codex 终审 PASS、本地 76 passed） | #6（=#4 C1、C6） | `_common.py` 1/2/3 步脚本 | 无 | 损坏 episodes.json → 非零退出且文件逐字节不变；写中途失败原稿不变、无残留临时文件 |
| PCI-2 抽取断点绑定输入指纹 | #4 C9 | `pipeline/5_extract.workflow.js` | 无 | 换掉/截短转录稿后重跑必重算 |
| PCI-3 步骤 2 终态与投影 | #4 C3、C7、C8，#5 F3 | `pipeline/2_submit_transcribe.py` | PCI-1 合并（同文件） | 全 success 删投影重跑可重建；队头失败有上限且不堵后续；受理前落 submitting |
| PCI-4 步骤 6 发布完整快照 | #4 C4、C2，#5 F5、F6 | `pipeline/6_aggregate.py`、新测试 | PCI-1 合并（复用原子写 helper） | 按清单全集计算，缺输入即失败不覆盖；`items` 契约测试走真实 main |
| PCI-5 单一 `.env` 加载点 | #5 F1、F4、F7 | `_common.py`、README、`.env.example` | PCI-1、PCI-3 合并 | 步骤 4/6/7/8 读到 `.env` 的 PODCAST；dotenv 缺失直接失败 |
| PCI-6 校对 workflow 参数化 | #5 F2 | `pipeline/8_proofread.workflow.js` | 无 | 无 234/feihua 字面量，集数取 config |
| PCI-7 步骤 3 已存在即跳过 + 写失败记账 | #4 C5；PR #8 终审 P2（步骤 3 落盘失败中止整批，违批处理规则） | `pipeline/3_fetch_calibrated.py` | PCI-1 合并 | 重跑不冲掉归一化结果；单集落盘失败记 failed、后续集继续、最终非零退出 |

子 issue：#6（PCI-1）。其余卡拆卡时再按卡建子 issue。#4、#5 在全部条目落地后由主脑带证据关闭。本仓无 CI，「全绿」= 本地 `python3 -m pytest -q` + Codex 终审；手工部署。**合并闸要求 `gate / gate` 检查，本仓无 CI 永不出现，闸规定「CI 未就绪不接受授权放行」→ 本仓 PR 只能由用户在 GitHub 网页合并**（见第八节）。

---

# 合集部分

## 三、合集范围与收尾核对基线

10 仓：zlx-ops-sdk、HealthExporter、funasr_spk_server、mindHarness、one_translate_tts、podcast-insights、redbookDeepResearch、wecomGroupHelper、TaoSheng、imflow。每仓核实由一张只读卡完成（glm-pi / cursor-pi），均在最新主干上逐条核实。

### zlx-ops-sdk（结案，不建分诊文件）
- #5（企微发送非 2xx 判成功）登记错仓：SDK `origin/main b5b08ce` 只有 `zlx_ops_sdk/{__init__,_ping,cron,heartbeat,init}.py`，无企微代码；缺陷在表外仓 wecom-notifier `wecom_notifier/platforms/wecom/sender.py`，已在其 `d09f17a` 核实（post 后只看 errcode 不查 status_code），转登记 **zlxlabs/wecom-notifier#17**，#5 以 not planned 关闭，AI_Information_processor#189 已留言改阻塞对象。
- 遗留单 wecom-notifier#17：**不纳入**，理由：责任仓在本合集表外，只开 issue 转交。

### 已带证据关闭
- wecomGroupHelper#29：外部（ACR）自愈，run 42771248150 / 46151644321 success。
- funasr_spk_server#9：非本仓缺陷，`git grep _tree_pids|pm2_env|jlist` 零命中，源单 agent-config#139 已关。
- zlx-ops-sdk#5：见上。

### 不纳入本轮（理由）
| 仓 | issue | 理由 |
|---|---|---|
| zlx-ops-sdk | #4、#3 | 改进类（CI 保留期、pytest 回收声明） |
| funasr_spk_server | #53、#51、#16 | 改进类 / 搁置（缺材料）/ question |
| mindHarness | #45、#35 | 需真实宿主 e2e / 改进类；#53-D3 已被 #55（6053791）修复 |
| one_translate_tts | #50、#37 | 改进类（UI 证据、gate caller 迁移） |
| podcast-insights | #3、#1 | 改进类 / 非缺陷 |
| redbookDeepResearch | #52 | 改进类 |
| wecomGroupHelper | #28 | 测试覆盖改进（image-smoke 容器外可达性），非运行时缺陷 |
| TaoSheng | #16 | 需真机；#14 13 条中 10 条已反证、3 条低危改进，#14 已评论保留为改进跟踪 |
| imflow | #13、#11 | 改进类（gate caller） |

分诊期间补打 bug 标签纳入：imflow#16、redbook#74/#73、wecom#30/#26、TaoSheng#17。

## 四、跨仓根因归并（经双顾问挑战后的终版）

没有可一处改掉的共享层：10 仓栈不同（Python 服务/脚本、Next.js、Kotlin KMP、Android Java），核实卡均未发现 service-template / gate-hub 渲染 / 共享库来源；唯一共享 SDK zlx-ops-sdk 与这些缺陷无关。因此跨仓归并用于**统一「怎样证明修好」的判据与根治落点**，落点在各仓「最后一个仍能阻止错误结果生效的位置」。

| 组 | 机制 | 成员 | 根治落点 |
|---|---|---|---|
| X1 业务成功判据只看传输/形状 | 200/非空即成功 | OTT D3/D4/C1-S、wecom #30、imflow G4、mindHarness D4 | 各仓外部调用 client 层只返回已校验的领域值，计费/记 sent/写冷却在验证之后；坏上游样本契约测试 |
| X2a 不安全配置照常启动 | 占位符/空密钥被当活值 | HE #24-2/3、wecom 32-4 | 配置单点解析 + 启动即拒；测试用仓内真实 compose/模板字面量 |
| X2b 配置多真源 | 两处解析语义/优先级不同 | redbook D4、wecom 32-2、podcast F1/F4/F7/F2、HE #24-4 | 单一解析点，按真实消费入口验 |
| X2c 默认值过不了自己的校验 | 默认装配非法 | funasr 55-4..7 | 改默认值，不加闸 |
| X3a 非原子替换 | 截断式覆盖 | podcast C1、mindHarness CE2、redbook CE1 | 每仓唯一 mkstemp+fsync+replace helper，删复制品 |
| X3b 先查后写的发布 | exists → 覆盖 | mindHarness D1/D2/CE3 | 独占创建（O_EXCL/link），只清理本次创建的临时文件 |
| X3c 读改写丢更新 | 快照整行回写 | mindHarness CE1、TaoSheng #17 | 锁覆盖整个读改写，或定向条件更新 |
| X4 读失败/部分失败吞成空值继续 | `except: []`、单项失败无记账 | podcast C6/C2/F5、redbook CE4/#74、imflow #16/G3、HE D05、#24-1 | 删吞错；批处理统一规则：**单项失败记 failed、批次继续、最终非零退出** |
| X6 完成判据/身份没绑定输入 | 只看输出存在/形状；身份键缺维度 | podcast C9/C4/C5/C3、redbook #73/CE2/D4/D2/D5/D1、imflow D1-D3、TaoSheng #18、HE D02 | 完成 = 输入指纹与输出都匹配；身份键含全部区分维度 |
| 独立 | 意图被硬编码抹掉 | HE D03 | notify 由生产者传入，先于 D02 修 |
| 独立 | 资源生命周期 | funasr #54 | 回收失败后请求明确失败、槽位可被后续获取；改掉锁死错误行为的旧断言 |
| 伪测试 | 把缺陷锁成期望 | funasr #46 回归测试、55-8、HE lifespan、imflow S4、mindHarness S3 | **与对应修复同卡** |

## 五、双顾问咨询与裁决

载荷：合集核实摘要 + 初版归并（X1-X5）+ 三波计划 + Q1-Q5。顾问：Codex astra（`consult.sh --advisor codex-astra`）、CC fable5（`--advisor claude-fable --via claude --allow-lead-pool`）。

| 意见 | 来源 | 裁决 | 理由 |
|---|---|---|---|
| X3 是杂物袋，拆成原子替换 / 独占发布 / 读改写 | 两家 | 采纳 | 三者修法与验收完全不同，原子写修不了先查后写 |
| 新增 X6「完成判据/身份没绑定输入」 | fable（codex 以「发布完整新结果」表述同义） | 采纳 | 解释了 podcast C9/C4/C3、redbook #73、imflow D1-D3 为何原子写也救不了 |
| funasr 55-4..6 从「启动闸」移出，修默认值 | 两家 | 采纳 | 方向相反：默认值过不了自己的校验 |
| imflow #16/G3、HE D05 从 X1 移到 X4 | 两家 | 采纳 | 是多步操作部分失败/本地盲计，不是传输层判据 |
| 批处理统一规则「单项记 failed、批次继续、终态非零」 | fable | 采纳 | 否则与 fail-fast 约束冲突，执行器无所适从 |
| X1-X4 用各仓 CI 机械闸（ruff BLE001/S110、banned-api）根治 | fable | **部分采纳** | 方向对，但改 lint 配置触及验证根且跨 10 仓，今晚冲线不做；记为改进建议，修复卡内回归测试先行 |
| podcast C4 用「拒绝缩小阈值」 | 我初版 | **驳回自己**，采纳两家 | 阈值是启发式，会误拦合法删除、放过等量替换；改为按清单全集计算 |
| 伪测试与修复同卡；纯覆盖缺口单列靠后 | 两家 | 采纳 | 撤掉修复测试能变红才算回归测试 |
| 大卡拆小；固定三波改滚动补位 | 两家 | 采纳 | 小卡可独立验收/上线，审批长杆的卡先开工 |
| 首批：HE 凭据、imflow D1-D3、TaoSheng #17、podcast C6(+C1) | codex 原案；fable 首批含 wecom 32-4 | 采纳 codex，wecom 32-4 第一补位 | 两家交集 + 已证实后果排序；wecom 空 secret 无鉴权仍是推论，卡第一步写红测试证实 |
| podcast C1 与 C6 分卡 | codex | 驳回（合一卡） | 同一机制「落盘不毁已有数据」，同一 helper，小卡开销大于收益 |
| Q1 HE D02/D03 不属写操作；先 D03 后 D02 | 两家 | 采纳 | D03 是意图被抹掉；否则级联重算的日子会被补发 |
| Q2 funasr 55-3 只统一 token 位置 + 对端开 issue，不兼容缺帧 | 两家 | 采纳 | 兼容缺帧即认证失效 |
| Q3 wecom 限流持久化今晚不做，先修 CE3 | 两家 | 采纳 | 额度承诺/拓扑未知；先堵公网枚举点 |
| Q5 wecom 32-4 合并前确认线上已配 secret | 两家 | 采纳，并扩展到 HE 凭据卡 | 启动闸合并即可能停服；HE 虽 personal 自动部署也改为合并前问用户 |
| 「已合并未部署」单独跟踪 | fable | 采纳 | 手工部署仓合并≠线上生效，写进各仓「待用户批准/部署」节 |
| wecom #30 可能经由表外 wecom-notifier | fable 疑问 | 驳回 | 已核：`scripts/egress_watch.py:402` 自写 `_post_json`（urllib），根因在本仓 |

冲突裁决：首批组成两家不同，按「已证实的后果」排序（跨用户错写、隐私撤销、公开占位符拿 admin、数据截断都已复现；wecom 公网无鉴权仍是推论）取 codex 方案。

## 六、合集滚动队列（在途实现卡上限：冲线期 4，12-02 07:30 后 2）

首批：HE-1（PR #28 已验收，排队原生 codex 终审）、IMF-1（PR #21 已验收，排队原生 codex 终审）、TS-1（在途）、PCI-1（PR #8 已验收、codex 终审 PASS）。补位在途：WGH-1、MH-1、RDR-1。

补位顺序（空一个补一个；同风险先手工部署仓）：
1. WGH-1 relay 缺 secret 启动即拒（#32 子单）
2. MH-1 pin 读改写加锁 + 原子写（#52 CE1/CE2）
3. RDR-1 asr/vu 原子写复用 + 空转写不入缓存（#75 CE1/CE2）
4. FSP-1 进程池回收失败释放槽位（#54）
5. HE-2 落表 notify 意图（#25 D03）
6. IMF-2 非幂等写读超时不重发 + 空回执失败（#17 D4、G4）
7. RDR-2 subject init 不覆盖（#76 D2）
8. PCI-2 抽取断点输入指纹（#4 C9）
9. MH-2 代理 key 独占创建 + 截断可见（#52 CE3、#53 D4）
10. TS-2 Ask 先落库占位（#18）
11. RDR-3 decrypt 跳过前核对清单（#73）
12. IMF-3 停机收尾 + Telegram 去重 + 相册部分失败（#17 D5、G1，#16）
13. OTT-1 TTS/翻译成功契约（#52 D3、D4）
14. 其余按各仓文件中的队列。

## 七、打回明细（供 agent-config#8606）

| 卡号 | PR | 第几轮 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|

## 八、待用户批准

（攒齐后用提问工具一次问；PR 保持 ready 全绿不合。）

| 仓 | PR | head SHA | 事项 | 风险一句话 |
|---|---|---|---|---|
| podcast-insights | #8 | 6729b96d1b4d9007b7ef5e4e20896f2df18524c0 | **已于 2026-12-02 网页合并（merge `fb66bbdc0352`），issue #6 已关闭** | 无 |

## 九、流程摩擦记录

（收尾时补全；以下为过程中即时记录。）

- **主脑验红口径漏洞**：mindHarness PR #59 主脑把生产文件换回基线跑新测试得「2 条全红」即判有效，未看红在哪——实际红在新增函数 `AttributeError`，未走到原缺陷；由 codex 终审识破。此后验红须核对失败点是原缺陷断言，而非导入/属性错误。
- **卡面前提未证即派**：wecom 32-4 卡把「空 secret 鉴权失效」推论写成修法前提，未先核基线启动分支（空 secret 本不启 webhook），致 PR #36 方向错误被关闭。
- **安全类卡面措辞**：以攻击者视角描述 HMAC 空密钥的卡面触发 codex-pi-sol `cyber_policy` 拒答；改防御性措辞后通过。
- **放宽的上限没在本机生效**：盯守两次通知 Codex 池上限提到 50，但本机 routing-profile 仍按 30 拒发（实测 31/30、30/30、54/30），显式 `--executor codex-pi-sol` 只拒不排队；实现卡改走 `--class big`，终审改排队循环。
- **同机制连败闸**：wecom 32-4 同一机制标识连出第 3 张卡被 `mechanism_streak_redesign_required` 拦截；第 3 张实为独立设计点（HMAC 密钥字节），以 Mechanism-Distinct-Ack 说明后重派。
- **gate AI 主审误报**：imflow #22 原生 codex 两轮 PASS 后，gate 主审仍报 must_respond（跨 bot 字典遍历），经 disposition 反证申诉解除，多耗约 20 分钟。
- **resume 禁用期**：agent-config#8627 archive 锁 P0 期间 resume 被盯守停掉 2 次，返修改为「接续新卡 + 新 PR 取代原 PR」。
- **封账失败**：TaoSheng 卡 `seal_failed` / `seal_version_conflict`，collect 重跑仍失败，验收以 git 为准。

- **终审误降级（已纠正）**：12-01 podcast PR #8 终审时 codex / codex-pi / codex-pi-sol 均预检 `gated_7d`，主脑把终审降到 cursor-pi 只读（dispatch 见 notes）。盯守纠偏：简报允许降级的只有「安全过滤拒审」或「原生 codex 不支持只读档」两种情形，池满不算；池满系 agent-config#8627（封账锁排队占名额），修复 #8718 合并中。处置：终审改为排队等原生 `--executor codex`（default 执行档 + 卡面「禁止改仓」）；cursor-pi 已出的结论只作参考，**合并前补原生 codex 终审**，以 codex 结论为准。实现卡池满走 `--class big` 不变。

