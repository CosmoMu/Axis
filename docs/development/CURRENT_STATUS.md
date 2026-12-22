# AXIS Current Development Status

**更新日期** 2026-12-21

**Current stage:** MOOMOO MARKET DATA PRODUCTION / CORE PRODUCTION STABILIZATION

**数据库版本** 20261212_0035

## 唯一前台入场策略与盘后提醒

- 12 月 21 日盘后，生产环境固定为多周期突破。前台策略仅在 Owner 决定后更换。
  停用多周期功能不自动回退至 W1。开盘首破、区间动量、11 个退出对照、单仓和双仓组合继续后台测试。
- 新的 SPY 尾盘 LOTTO 只在后台读取报价、确认、跟踪和记录结果。保留旧卡回执。
  真实账户提醒、市场脉搏和个股雷达保持原用途。SPXW 对照保留在 SPY 多周期正式卡。
- 本机 16:30 ET 盘后检查。当日尚无全范围运行的完整交易日。
  [比较口径与提醒规则](../current/15_PRIVATE_INTRADAY_SIMULATION.md#前台策略与-owner-提醒)。

## 全部监控个股采用多周期突破

- 12 月 21 日盘后，SPY、QQQ、10 只固定个股和每日最多 15 只热门股共用 5 分钟方向、
  1 分钟放量预警和下一次 3 分钟收盘确认。个股预警在「个股雷达」，ETF 预警在「市场脉搏」。
  通过报价和风险检查后，统一在私密「交易信号」跟踪。仅行情提醒，无券商下单。
- 原开盘首破和区间突破动量改为后台对照。普通个股与 ETF 的扣费结果分别保存，
  保留历史已发提醒及其退出计划。17:07 ET 完成部署，启动日志确认三个私密频道就绪及
  `event=flow_equity_multi_ready fixed=10 hot_max=15 mode=quotes_only`。首次自然触发的
  个股预警、确认、退出及整日复盘仍待交易时段验收。
- [历史回放](EQUITY_MTF_REPLAY.md)中，32 笔可计价个股期权有 8 笔扣费后盈利，
  合计 −438.68 美元。最近 5 个交易日只有 2 笔能靠连续盘口完整核算。尚无策略优于旧版的证据。

## 市场脉搏 · SPY 未来 5 分钟方向

- 12 月 21 日部署到原来的 SPY 收盘估计卡。09:45 ET 起在正文末尾增加一行
  超短方向和对应的 5 分钟时段。保留原版 1200 × 760 图。中性代表方向不明。
  行情不足时将当天上一张有效图标为历史快照，保留原始时间。标的行情过期时移除方向。
- 实验展示沿用当前分钟线和五分钟刷新节奏，不改变收盘选模、LOTTO 或正式提醒。
  [60 个交易日独立回放](SPY_CLOSE_EVALUATION.md)中明确方向 640 次，命中 327 次，
  接近随机水平。全量 1,501 项测试通过。
- 15:50 和 15:55 ET 遇到期权覆盖不足，早期版本已替换原图。当天原消息已恢复
  15:45 收盘估计和净 GEX 摘要，保留 15:55 方向及收盘核对。无原图或逐档存档，
  当天仅展示可核实的文字。原图保留和连续暂停已通过本地测试，待下一交易时段自然刷新。

## 市场脉搏 · SPY 和 QQQ 交易计划

- 仅在私密「市场脉搏」发布。周六 10:00 ET 根据完整周线展望下一周，每个交易日
  收盘 15 分钟后根据日线展望下一交易日，当日 09:15 ET 再用盘前数据更新。
  只取 SPY、QQQ，不发全员提醒。盘中 SPY 五分钟收盘估计保持原状。
- 12 月 19 日用 Moomoo 最近 20 根完整周线，在真实频道发布并回读 12/21–12/24
  的下周展望。回执已保存，算本周末的一张。用 12/18 真实数据分别回放盘前和日线卡片。
- 全量 1,491 项测试通过。下一交易日核对 09:15 与收盘后两张定时卡的
  `flow_premarket_delivered` 及各自回执。见[发送时段与点位规则](../current/15_PRIVATE_INTRADAY_SIMULATION.md#市场脉搏--spy-和-qqq-交易计划)。

## 市场脉搏 · SPY 收盘估计与 0DTE GEX

- 12 月 18 日已上线。沿用 Moomoo 实时分钟线和当日到期期权，盘中每 5 分钟更新。
  顶部显示美东更新时间。新消息出现时卡片自动回到频道底部，保留原行情时间。
- 已在私密频道回读首卡和 13:30 的自动更新，确认图片与估计同步更新且仅有一张当天卡片。
  用真实 Discord 嵌入图在本地验证了置底重传，未在频道添加测试消息。
- 12 月 18 日盘中升级为 10 套并行估计。首期前台为缺口结构版，按最近 20 个交易日的
  全天和尾盘综合误差选出。价格模型回放 253 个交易日、19,409 个时点。
  233 天逐日向前检验尚未超过现价基准。同期缺失的 GEX 不回填。
- 收盘后 5 分钟开始读取 SPY 正常时段不复权日线，自动记录各模型误差并在原卡核对前台预测。
  已用 12 月 17 日真实收盘价和当日 77 个时点做隔离核对。合格实盘样本达到 5 个交易日后，
  下一交易日起按近期可比成绩自动选模。未使用未经核验的收盘竞价失衡数据。
- 13:45 ET 实际刷新后回读 Discord 与数据库，确认频道仅一张当天卡片，
  前台缺口结构估计与后台同一轮记录一致。10 套中心估计、21 档期权成交量已保存。
  第一轮没有可比的相邻快照，磁吸位变化和期权增量留空。
- 完整回归 1,456 项通过。区间尚未校准，不计入交易评分和战绩。
  详见[行情、估计与置底机制](../current/15_PRIVATE_INTRADAY_SIMULATION.md)和[回放报告](SPY_CLOSE_EVALUATION.md)。

## 真实账户记录 · 自动持仓提醒

- 复用绑定账户每 30 秒一次的持仓快照。新仓自动建卡，加减仓原地更新，清仓或到期后停止该笔跟踪。
  空仓时不拉行情，重新入场或跨交易日重新计算关键位。真实账户记录仅允许 Owner 和 AXIS BOT 访问。
  任何其他角色或用户有查看权限时，停止发送成交、持仓提醒和收盘汇总。Administrator 可绕过频道限制，需单独核验。
- 美股常规交易时段按 5 分钟收盘确认标的突破、跌破与收回。买入的单腿期权另按有效买一
  监控回到均价、约 −30% 两种情况。组合按标的观察，不单独跟踪各腿。
- 12 月 18 日起，真实账户的 SPXW 自动提醒使用 SPY 实际报价与 5 分钟收盘确认关键位。
  原合约的买一、成本和浮动盈亏继续使用 SPXW 实际数据。旧卡原地更新，切换时重新建立
  SPY 比较基准。SPX 原生行情、研究、策略信号均保持原逻辑。详见[维护说明](../current/14_MOOMOO_ACTIVITY_MIRROR_SPEC.md)。
- 已在私密频道回读原消息，确认 SPY 五分钟收盘、上下关键位和 SPXW 买一同时显示。
  104 项持仓及账户相关测试、1,399 项完整回归通过。未启用券商写入。

## 会员专区日内期权信号 · 管理员内测

[策略、实时报价和历史回测说明](../current/15_PRIVATE_INTRADAY_SIMULATION.md)

- 12 月 17 日盘中扩容。固定新增 MU、META、GOOGL、SNDK、SPCX，每天从 Moomoo 美股
  综合热度榜另选 15 只合格个股。当日重启沿用已选名单，未满时每 5 分钟补查。
  10 只固定个股和热门股共用原有入场、观察及退出条件。热度不计入信号评分。
- 12 月 17 日停止 GLD 自动监控。市场看板、开盘提醒和后台采样移除黄金，保留此前的真实记录。
  扩容前按 7 个标的、扩容后按当时名单校验完整性，开盘 ETF 仍为 2 只。真实账户记录不受影响。
- 12 月 17 日部署的个股分档入场已在 12 月 21 日盘后转为后台对照。85 分起直接筛选合约，75–84 分等缩量回踩确认，
  65–74 分另等二次突破。用原卡更新观察，确认后在「交易信号」发新卡。重启检查
  `event=flow_retests_ready`。原有持仓和 SPY、QQQ 的独立策略不变。
  当天 AAPL 10:24 的历史分钟线回放为 65 分，原边界 327.775，10:27 取消观察，
  当时两套前台策略均未选约。原信号和离场回执保留。
- 私密「交易信号」已增加 SPXW 合约对照。SPY 多周期新入场自动匹配，支持文字查询
  `spxw 699c`、`spxw 12/17 699c`。已通过 OpenD 实测同到期、同方向的 Delta 和买卖报价。
  行权价仅作参考，不改变 SPY 计划或战绩。真实 Discord 首条查询与自动对照仍待自然触发核验。
- SPY LOTTO 在收盘前 15 分钟开始后台观察。最迟收盘前 6 分钟确认，收盘前 2 分钟结束。
  单张报价参考，不加仓、不下单。尚未接入 MOC 竞价失衡。新模式待交易时段自然触发验收。
- QQQ、SPY 新入场改用多周期突破。15 分钟提供背景，5 分钟确认方向，1 分钟放量突破
  此前三个完整 3 分钟区间时在「市场脉搏」预警。下一次 3 分钟收盘确认且报价、风控通过后，
  在「交易信号」正式跟踪。开盘首破和区间突破动量对这两个标的仅做黑盒对照。
  收盘在 `flow_sessions.payload.etf_watch.review` 分组保存报价变化、计划扣费净额与已结算回撤。
  这些是报价口径，未提交券商订单。首笔真实信号及整日收盘对照仍待自然触发核验。
- 「市场脉搏」的 SPY、QQQ 早盘结构卡说明偏向、延续、反转、震荡及失效条件。
  已回读 12 月 15 日 10:00 的管理员测试卡。盘中结构确认独立发卡至收盘前，震荡不会阻挡后续方向提醒。
  12 月 15 日回放验证了三次方向确认和一次震荡。开盘结构只作标注，后台每日用真实期权报价做八组对照。历史标的代理回放
  无法验证实际期权收益。首个完整交易日的定时投递与盘后报告仍待实测。
- 四组独立 $1,000 黑盒比较单持仓、普通双持仓、第二笔至少 80 分和相关性过滤。
  单笔权利金最多 $300，合计最多 $500，整张向下取整，不加仓。只读取行情，正式提醒沿用下文的独立计划。
  每日收盘后在运行目录 `var/flow/single/daily/最新持仓对照.html` 更新扣费净额、已平仓回撤、
  有完整盘口时的分钟回撤。另存固定权重与逐日优化的对照，不自动替换正式参数。
  历史 20 个交易日严格取价每组有 5 笔未定价。允许离场最多延后 5 分钟的情景下，普通双持仓
  比单持仓多 $362.96，回放中仅有 6 次持仓重叠，不能据此判定稳定性。完整交易日自动生成仍待实测。
- W1 开盘区间首破和区间突破动量只读 Moomoo OpenD。沿用 `FEATURE_FLOW_SIMULATION_ENABLED`
  主开关和 `FEATURE_FLOW_TREND_ENABLED`，当前启动模式为 `mode=quotes_only`。
  计划张数仅供参考。机器人不推断持仓、不下单、不操作资金。频道复盘只统计报价变化。
- 12 月 17 日起的新正式期权信号使用 `dynamic_v1`。第 15 分钟起每分钟检查期权买一是否
  高于计划参考均价、标的收盘是否守住突破位，通过则继续跟踪并启用移动 SL。TP1 后取消时间复核，
  连续两根分钟线收回突破位内也退出。原标的失效位和收盘前两分钟退出保留。旧信号与 LOTTO 不变。
- 沿用原时段和 65 分门槛。
  新入场要求突破分钟成交量至少达到此前 20 根完整分钟线均量的 1.25 倍。
  「交易信号」统一发布 SPY、QQQ 和当日监控个股的期权入场、调整、止盈和离场提醒。
  只选有实际双边报价的平值及轻度价外合约，个股距平值最多 4%，ETF 最多 1.5%。
  比较未来 1–7 个自然日的挂牌到期日，到期日列表不可用时仅尝试下一个周五。
  入场卖一至少 $0.50，价差不超过中间价 4%。有 Delta 时要求方向匹配，绝对值 0.30–0.60。
  逐合约比较两阶段取整偏差、盘口数量、价差、Delta、时间损耗、成交量和未平仓量。
  已知买卖盘张数必须覆盖首笔。Delta 和非正 Theta 都可用时，估计目标变动至少覆盖
  价差、时间损耗及估计往返佣金之和的三倍。加仓另查卖盘。入场卡详情显示选约信息。
  首次无合格报价就跳过，不重试、不发 ETF 或期货方向替代。离场只在触发分钟内重试。
- 每个信号使用手动配置的参考权益 `FLOW_REFERENCE_EQUITY_USD`。首笔权利金目标为参考权益的 10%，
  最低 300 美元。顺势加仓后累计目标为参考权益的 20%，最低 500 美元，包含首笔且不含手续费。
  加仓最多一次，按累计目标与首笔计划金额的差额、加仓时卖一计算新增整张数，可以一次加多张。
  首笔和加仓都向上取整到整张。首笔超过累计目标时跳过该合约，合计权利金不得超过已配置的参考权益。
  未配置或设为 `0` 时，仅按首笔 300 美元、加仓后累计 500 美元发条件提醒。
  不读取账户余额或持仓。每个信号独立计算，未合并多个信号的风险敞口。
- 约每 8 秒检查活动合约。
  新信号用 `risk30`。初始 SL −30%，追加权利金最多等于首笔，加仓后 SL 不低于新参考均价的 90%。
  浮盈达 10% 时按最高买一回撤 15% 启动移动保护，只上移。TP1 达 +20% 时减半向下取整，
  SL 至少为参考均价。TP2 达 +40% 时至少保留一张并保留 +20% 底线。
  TP1 后标的目标只作参考，标的失效仍退出。报价不保证成交。
- 十一组退出对照随新正式入场启动，保存在每笔信号的 `comparisons` 中。原限时 15 分钟、−20%、
  −20% 加两根反向收盘确认、原版、25%、30%、趋势失效、
  提前移动、趋势与移动组合、不加仓、−30% 重评都不发卡。重评只影响 `score30`，
  且须同时通过 65 分、突破仍成立、时间、盘口和金额限制。用 `scripts/flow_option_comparison.py`
  分别读取配对结果和 −30% 专项触发数据。离线回放使用 `scripts/flow_entry_replay.py`。
  区间突破新方案 53 笔可定价、19 笔缺价。换用宽松的缺价处理后排名反转，仍需前向核对。
- 同合约、同时刻、同报价且参考价、目标、失效位和时限一致时共用入场提醒。
  「交易信号」按策略计数并在收盘分两张卡复盘。每个有效信号显示最终买一相对首次卖一的百分比变化。
  加仓均价和分批减仓不改变收盘复盘基准。
  上涨比例仅统计入场已投递且报价配对完整的信号，持平计入分母。无有效样本显示「—」。
- 私密「个股雷达」09:36 起观察固定和入选热门个股的突破，按时段最多 5 / 3 / 4 张，每张跟踪 5 分钟。
  第 4、5 根一分钟收盘价用于确认突破。观察不计入期权复盘。管理员可在本频道使用 `/research`。
- 新规则启用前的信号沿用原计划。此前已验证七个私密频道、重启后八个标的连续更新，
  并原地简化旧版的 6 张卡片。新规则下首次真实共用提醒、后续调整和两张收盘卡仍待触发验收。

### 频道与历史记录

蓝图 v9 将七个策略频道合并为三个，保留三个原频道 ID，仅服务器所有者、Manager 和机器人可见。
原四个频道移至独立私密分类「策略归档」，保留历史消息和原链接。
频道不可用时不改发私信或会员频道。原短线、波段、长期频道退役，
旧跟单与旧定时汇总不在新频道运行。8 条演练和一次性回测消息已清除。
此前全服检查发现 5 项旧频道 Manager 权限偏差。Manager 具备服务器 Administrator 权限，
可见系统警报、卡片测试和交易控制频道，并可在战绩审核、入群审核中发言。

2026-12-14 旧版 W1 记录 389 / 389 个盘中扫描分钟及收盘回执。旧版测试结果见
[TEST_STATUS](TEST_STATUS.md)。历史模拟记录保留，可用
`.venv/bin/python -B scripts/flow_shadow_report.py` 只读查询。原 W1 从 120 组中选出，
230 日标的回放净 −$88.40，最近 60 日 +$55.35，双倍滑点 −$30.55。
期权仅 21 笔可配对，单边 1% 和 2% 滑点下分别为 +$35.65 与 −$335.70。
这些数据仅描述历史实验，不能作为当前实时报价的验证结果。

**AXIS LAB:** DEFERRED

**Production market data:** MOOMOO PRIMARY / MASSIVE DORMANT ROLLBACK ADAPTER

状态定义：

- COMPLETE — 规格范围内的实现和自动化测试完成；Production status 仍会单独说明外部验收。
- PARTIAL — 已有可用实现，但仍缺真实端到端、运营准备或重要稳定性验收。
- NOT STARTED — 尚未实现。
- DEFERRED — 明确不在当前开发范围。

## Executive summary

2026-09-13 已完成 Massive → Moomoo 同日 Production market-data cutover。Stock Analyst、GEX
option surface、GEX 5 分钟 K 线、Short-Term/Swing tracking 与 post-close option quote 均通过现有
provider-independent boundary 使用 Moomoo。真实 OpenD Gate 已验证股票 OHLCV、期权链、
bid/ask/last/volume/OI/IV/delta/gamma/update timestamp 与 OPRA best bid/ask；不需要新增行情包。
Massive provider code保留为显式回滚 adapter，不自动 fallback，四项 provider 为 Moomoo 时允许
`MASSIVE_API_KEY` 为空。SPX option chain/snapshot 可读但指数现货 snapshot 不受支持，因此单独
fail closed 为 `SPX_PROVIDER_UNSUPPORTED`，绝不映射 SPY。空 Massive Key 的真实 Bot 启动、
SPY/NVDA Stock + GEX Discord 卡片上传、374 项完整回归与部署后 runtime hash 均已通过。
Personal Moomoo LIVE writes 仍禁用。

2026-10-07 新增独立 `💰・真实账户记录` Moomoo Activity Mirror。真实 OpenD capability test 已通过：
3 个 FUTUCA REAL 美股账户均可读取 positions、orders 和 fills；生产范围进一步按 Owner 要求
锁定唯一 REAL MARGIN（8070）账户，明确排除 CASH、TFSA 与 SIMULATE。账户资金查询通过显式 USD
currency 修正后可用。模块只保存 one-way masked account reference，首次 reconcile 静默建立基线，
随后以 30 秒周期同步新增委托/取消/拒绝/成交，并在 `16:15 ET` 幂等生成收盘汇总。该模块没有
broker write、unlock、cancel 或 place-order 接口，和 Owner Personal Execution / KLY 风控完全隔离。
私密频道与 AXIS BOT 的 View/Send/History 权限已完成真实验收；2026-10-07 收盘汇总已成功发布，
包含 62 笔成交、1 项持仓以及遮罩后的账户资金状态。当前状态：LIVE。

AXIS Multi-Agent Research 已按 TradingAgents v0.4.0 的公开架构概念完成 AXIS-native 实现，并在
`🛋️・会员交流` 上线 `/research`。技术面与 GEX 继续复用现有引擎；基本面、新闻和分析师共识已由
旧 Massive Research 路径迁移至真实 Moomoo F10、News Search 与 Analyst Consensus。MSTR 三项
辅助数据真实验收均为 AVAILABLE，旧 Massive 路径的 403/429 与重复新闻请求不再影响生产研究。
最终结果为一条所有人可见的共享卡片，默认显示总结；发起人及 Manager/管理员可在原消息切换
分项，其他人不能操作按钮。独立 `/stock`、`/gex` 及 `gex TICKER` 入口已下架，但两个引擎仍作为
Research 内部依赖保留。Signal、Trade、Results、Membership、Stripe 与 broker execution 均无副作用。

Discord 的 4 个 Category 与 26 个 AXIS Channel 已按 Blueprint v6 完成中文显示名同步；正式
模块品牌 `AXIS LAB` 保持英文。`📣・人工喊单` 已在 `🟢・会员专区` 上线，仅 Member、Manager、
Owner 与 Bot 可见，其中 Member 与 Manager 可直接发言；不挂载指令、自动解析或数据库功能。
新增 SPXW 频道后的最终 Bootstrap dry-run 为 `REUSE=34 / CREATE=0 / UPDATE=0 / BLOCK=0`。

Core Gate A 和 Analysis Gate B 已通过。Pre-Soft-Open backup、测试数据清理、公开编号复位与
Discord 消息清理已完成；`2026-08-31` 起真实输入是永久 Production Data。Daily Results Review
已部署并通过自动化及 runtime 验证。Stripe Test Mode 已完成历史 Day Pass / Monthly 付款验收；
Test / Live 配置与数据库 namespace、不可变价格版本、严格 `livemode` 验证、reconciliation 和
kill switch 已完成并迁移。Stripe 账户 activation/KYC/payout、Live Product/Prices、稳定 HTTPS
webhook、D1 relay、Customer Portal、顾客展示资料与政策页面已完成；当前
`STRIPE_MODE=live`、`STRIPE_ENABLED=true`、`PAYMENTS_ENABLED=true`，readiness 为 PASS / 0
blockers。第一笔真实 Live 付款及完整 lifecycle 尚未验收。
Newcomer Approval / Free Trial Security Gate 已完成代码、迁移、权限矩阵和自动化回归；生产环境
已执行 existing-user baseline 与 Discord structure 安全部署，但真实新账户的完整时钟 E2E 仍待验收。
Swing V2 已实现为独立 Simple Tracked Swing；生产 migration 已把四笔 Active 既有订单明确标记为
Legacy Swing，未删除或改写历史。新 Simple Swing 代码、迁移与自动化通过，真实 Discord / Massive
端到端尚未验收。Short-Term 已有 Production Moomoo tracking，但 TP/Expiry 触发和正式
交易日 Discord 完整证据链仍未验收。

Next execution boundary: 不新增产品功能。先完成 Simple Tracked Swing 真实 Entry → TP → Close →
Results 与 Legacy isolation 验收，再完成 Newcomer 和 Short-Term 真实交易日 E2E；Stripe 由 Owner
从 Discord 完成第一笔真实付款并验收 webhook → Entitlement → Member Role，再继续 renewal、
failure、payment-method update、cancel 与重复/乱序事件。AXIS LAB 继续 Deferred，Signal /
Analysis / Tracking 业务逻辑保持冻结。

Owner-only Personal Moomoo Execution 已吸收最终规格并复用现有 publication / Trade / Discord /
database / system-alert architecture。代码、forward-only migration、Owner-only channel/control card、
配置 fail-closed 和 synthetic DRY_RUN 测试已完成；当前没有启用 LIVE broker writes。OpenD 行情连接
已验证，但个人执行的真实账户 fill-list 只读检查仍返回 `MOOMOO_FILL_LIST_FAILED`；真实账户对账与
SIMULATE E2E 仍是该独立模块的发布阻塞项，不阻塞市场数据迁移。

## AXIS Multi-Agent Research — MEMBER LOUNGE LIVE

Implemented:

- `/research ticker:TICKER` 的 exact Guild + `🛋️・会员交流` + Member/Manager/Owner gate；Owner
  仍可在 `🧪・卡片测试` 维护验证，Newcomer 与 `@everyone` fail-closed。
- Technical、GEX、Fundamentals、News/Macro、Analyst Consensus 收集后冻结为带 fingerprint 的
  `ResearchPack`；Bull / Bear 共用同一数据包，随后由 Research Manager、三种 Risk perspective
  和 Final Synthesis 生成结构化研究视图。
- `/stock` 与 `/gex` 服务和结构化结果直接复用；Research 内没有第二套技术或 GEX 引擎。
- 覆盖门、确定性 Confidence、数字来源保护、prompt-injection 防御、120 秒总 timeout、
  300 秒 cache、single-flight、会员 30 秒用户 cooldown、同 ticker 60 秒 cooldown、Guild provider
  limit 和部分失败降级；Manager/管理员/Owner 免除两项会员冷却。
- `research_runs`、`research_agent_outputs`、`research_outcomes`、`research_reflections` 持久化；
  1/3/5 交易日 underlying/benchmark/alpha/MFE/MAE 评估和 point-in-time-safe memory。
- 单一可编辑 progress message、默认总结页与一条 public shared card；按钮原地切换技术面、GEX、
  基本面、新闻、Bull/Bear 和风险页，仅发起人及 Manager/管理员/Owner 可操作。
- Moomoo F10/News/Analyst Consensus 是生产辅助源；Massive provider code dormant，供显式回滚。

Production status: **MEMBER LOUNGE LIVE.** MSTR 真实 OpenD 辅助源验证为 3/3 AVAILABLE；所有
Research 自然语言字段必须使用简体中文，英文 prose 会 fail-closed；来源文本中的合法数字已纳入
provenance guard，未验证数字会省略整项数值论述，不再产生 `[未提供数值]`。374 项完整回归、
Ruff 与 compileall 通过。若任何分项真实不可用，仍按原界面显示数据覆盖不足，绝不伪造数据或
降低 coverage gate。

GEX Explorer 已升级为 V7 Professional Ladder；独立 Member Lounge 指令现已下架，底层引擎由
`/research` 继续复用。Moomoo option surface / spot / 真实 5 分钟
K 线现为正式源。主图和底部连续 Strike × Expiration Ladder
共用一套可配置 Intraday Importance Score、Gamma Node、主要/次要支撑压力、单一 Gamma Magnet、
Gamma Flip 和负 Net GEX 加速区分类。网站支持 3 / 5 / 8 / ALL 到期日、Tooltip 和点击行联动；
Discord 使用 1800×1600 纵向移动端导出。严格格式、角色、频道、缓存与限流已覆盖
`gex SPY`；当前 runtime 为 `MEMBER_LOUNGE`，进入真实会员请求与移动端体验监测阶段。

AXIS Stock Analyst 已从本地 Cosmos Market Stock Analyst v0.1 精确移植为共享、确定性 Daily
analysis engine；独立 `/stock` 指令现已下架，底层引擎由 `/research` 继续复用。Moomoo 为正式只读数据源，卡片与真实
OHLCV 图共用同一个结构化结果；无 LLM、无 Moomoo、无 Signal/Trade/Result/Membership 副作用。
Cosmos parity fixtures、8 个真实 ticker、cache/single-flight/limits、权限、图卡一致与回归已通过。
普通会员每人 30 秒、同一 ticker 全频道 60 秒冷却；Manager / Owner 免除这两项冷却。

## AXIS Stock Analyst — INTERNAL RESEARCH ENGINE / COMMAND RETIRED

Implemented:

- `/stock ticker:TICKER`；支持大小写和 `$` 前缀，Member / Manager / Owner + exact Guild +
  `🛋️・会员交流`；Owner 保留 `🧪・卡片测试` 维护入口，没有普通消息触发器。
- Cosmos Stock Analyst v0.1 原始策略：Daily OHLCV、HLX 25/90、confirmed ZCZL 3/6/13、
  MACD 12/26/9、RSI14、20/50/60 日结构、20 日 OHLCV flow proxy、80 日/24-bin/70%
  POC/Value Area、原始 level clustering、bias 与三情景权重。
- Analysis Fusion 与 `/stock` 共用 `AxisStockAnalystService`；卡片和 1900×1160 确定性图共用
  一个 `StockAnalysis`，真实 82 根日 K，不生成未来 K 线。
- Moomoo current/latest、market/source timestamp、adjusted Daily OHLCV 与 freshness；SPX 原生
  处理且不映射 SPY。开盘 stale 与收盘后 latest-available 标签分开。
- 60 秒 cache、同 key single-flight、普通会员 30 秒 user cooldown、同 ticker 60 秒 Guild cooldown、
  Manager / Owner cooldown bypass、20 fresh requests/minute guild provider limit、
  策略/Provider/timeframe-aware key、Audit 与 deduplicated System Alert/Recovery。
- Phase 1 不调用 LLM，也不写入 Signal、Trade、Result、Mentor、public Analysis、Tracking、
  Membership 或 Moomoo/broker。

Live read-only evidence:

- SPY、QQQ、NVDA、TSLA、AAPL、META、PLTR、AMD 各取得 380 根 Massive Daily sessions；
  OHLCV、price、levels、POC/VA、bias、scenario、PNG 与 provider timestamp 均生成成功。
- 冷请求约 290–920ms；SPY cache hit 约 4ms。测试发生于闭市状态，卡片按 latest-available
  标记，不冒充实时数据。
- Cosmos deterministic parity 对 NVDA / TSLA / SPY fixtures 的 trend、support/resistance、
  POC/VA、indicators、bias、triggers、targets、invalidation 与 scenarios 精确一致。
- AXIS BOT runtime 已部署并处于 running；Discord runtime verifier PASS，Guild command
  列表已确认包含 `/stock`。真实 SPY 1900×1160 PNG 已视觉复核，symbol、Daily K、比例、结构位与
  同源预测路径可读；不存在的 Massive symbol 已确认归类为 `AXIS_STOCK_SYMBOL_NOT_FOUND`。

Production status: **STANDALONE COMMAND RETIRED.** 历史 `/stock` 功能仍保留为 `/research` 的内部
技术面引擎，不再向会员暴露独立入口。原有普通文字
触发、自动扫描、自动信号与 broker execution 均未启用。普通非管理员可见的 AXIS Slash Commands
当前会员入口严格为 `/research`；Owner-only `test-*` 命令继续由 Discord 默认权限及 runtime 双重保护。

Member Lounge launch evidence (2026-09-05): deployed runtime reports
`STOCK_ANALYST_ENABLED=true / STOCK_ANALYST_MODE=MEMBER_LOUNGE`；30/60 秒 policy 已加载；
AXIS BOT running；Discord runtime and command-visibility verifier PASS。

## GEX Explorer — INTERNAL RESEARCH ENGINE / COMMAND RETIRED

Implemented:

- Member Lounge 支持严格 `gex TICKER` 文本命令及 `/gex ticker:TICKER`；普通 Ticker 和其他聊天
  不触发。输入兼容大小写与 `$` 前缀。
- Member / Manager / Owner + exact Guild / `🛋️・会员交流` runtime gate；Newcomer 与
  `@everyone` 不可用。Owner 保留 `🧪・卡片测试` Slash Command 维护入口。
- Moomoo 只读期权表面、现价和真实 5 分钟 K 线为唯一正式数据源；任一正式边界失败即
  fail-closed，不合成假 K 线。SPX 独立处理，绝不 fallback 到 SPY。
- 最新 10 个完整有效 expiry、0DTE 或 nearest-valid Near-Term、minimum coverage fail-closed。
- 当日 Option Volume × Gamma 主表面与独立 OI × Gamma、0DTE / nearest / aggregate、
  五级 Regime、Gamma Node、单一高置信度 Magnet、Gamma Flip、正 Net GEX 主要/次要
  支撑压力和负 Net GEX 加速区；缺失值显示 `—`，无成交不以 OI 填补，无 LLM 点位。
- 可配置 Importance Score：35% 0DTE、20% nearest expiry、15% aggregate、10% Volume ×
  Gamma、10% OI × Gamma、10% proximity；使用 log / 90th percentile clipping。
- 确定性 1800×1600 中文纵向图：顶部即时结构、中部保留 AXIS 真实 5 分钟 K 线及粗虚线/
  点线/紫色加速区、底部连续真实行权价 × 五到期日 Ladder、Role、0DTE 和 TOTAL。
- Gross `Call Wall` / `Put Wall` 只作原始单边参考，不自动等同支撑压力；主图与 Ladder
  必须复用同一分类。Gamma 不单独输出 BUY CALL / BUY PUT / LONG / SHORT。
- ticker+policy+provider cache、single-flight、per-user cooldown、guild fresh-request limit。
- GEX_REQUESTED / CACHE_HIT / CACHE_MISS / GENERATED / FAILED / RATE_LIMITED AuditLog；现有
  System Alert dedup / Recovery。
- GEX read-only：不创建或修改 Signal、Trade、Result、Mentor、Analysis、Membership、Tracking 或
  Moomoo order。

Live evidence:

- V7 HOOD / SPY Massive closed-market read-only PASS：HOOD 484、SPY 2134 张有效期权合约，
  各 10 valid expirations、78 根真实 5 分钟 K 线；Net/Wall/分类/真实 strike/PNG 全部对账。
  HOOD 单一 Magnet 123、主要压力 123/125、次级压力 124/126、Flip 124.62；Gross Call
  Wall 125 / Put Wall 120 保持原始参考。Moomoo shadow 78/78 timestamps overlap，不参与输出。
- V7 1800×1600 纵向 Discord PNG 已视觉复核；连续 19 行真实 strike、5 个 expiration、
  TOTAL、SPOT 行、绿色正 GEX、紫色负 GEX和缺失 `—` 均可读。

- RDDT Massive-primary / Moomoo-shadow 只读验收 PASS：Massive 240 根当日 1 分钟 K 线、
  10 个有效 expiry、338 张期权合约；K 线实际范围 $154.12–$155.93，优化后不再被
  $150 / $160 远端结构位压缩，
  同时完整显示 $160 压力轨、$150 支撑轨、Gamma 分界轨和远端负 GEX 加速带；1800x1125
  复合 PNG 已完成视觉复核。
- Massive closed-market read-only checks PASS：SPY、QQQ、NVDA、TSLA、AAPL 均取得 10 个有效
  expiry；Net、Call Wall、Put Wall 与 normalized raw surface 重算一致；PNG valid。
- AVGO V4 旧四层级别验收记录保留作历史证据；其中将 Gross Wall 直接命名为压力/支撑的
  展示语义已由 V7 shared classifier 取代，不再用于当前输出。
- AVGO V6 Net Magnet / Acceleration 历史验收 PASS：78 根 Massive 5 分钟 K 线、10 个有效
  expiry、654 张期权合约；上方磁吸 370 / 357.5、下方磁吸 355 / 332.5、0 Gamma 359.79；
  Gross Call Wall 360 / Put Wall 355 仅作参考。正 Net GEX 磁吸与负 Net GEX 加速执行价
  互斥，验证器确认无重叠；该多磁吸显示规则已由 V7 单一 Magnet + shared classifier 取代。
- Invalid ticker PASS。
- SPX 未映射为 SPY；当前 Massive entitlement 无法提供可用 SPX spot/options surface，明确返回
  `GEX_SPX_UNSUPPORTED`。这是 Provider blocker，不使用代理标的伪造。

Production status: **STANDALONE COMMAND RETIRED / INTERNAL ENGINE LIVE.** 历史独立入口普通会员每人 30 秒、同一
ticker 全频道 60 秒冷却；Manager / Owner 免除这两项冷却。8 fresh requests/minute guild
provider 保护、60 秒 cache 与 single-flight 继续启用。Owner 于 2026-09-05 明确发送
`APPROVE GEX LOUNGE LAUNCH`；runtime 已切换为 `MEMBER_LOUNGE`，Owner 仍可在
`🧪・卡片测试` 维护验证。

Current V7 runtime evidence: AXIS BOT 已部署并处于 running；Discord runtime PASS；HOOD V7
真实 Massive 测试卡已发送至 `🧪・卡片测试`（Message `1545703467908206655`）。网站精确
构建已保存为 Sites Version 6；现有公开网站尚未在本轮被替换，等待单独发布指令。

Member Lounge launch evidence (2026-09-05): deployed runtime reports
`GEX_EXPLORER_ENABLED=true / GEX_EXPLORER_MODE=MEMBER_LOUNGE`；AXIS BOT LaunchAgent is
running；Discord runtime verifier PASS。真实会员并发、交易时段 freshness 与 Desktop/Mobile
可读性继续作为 post-launch monitoring，不阻止当前只读查询入口。

## Owner-only Personal Moomoo Execution — CODE COMPLETE / DRY_RUN E2E BLOCKED

Implemented:

- `💹・交易控制` Owner + Bot only；Manager、Member、Newcomer 与 `@everyone` 显式不可见。
- 复用 TradeDraft / TradePublication / Trade；在 member card 发送前执行个人 entry 决策，LIVE 时要求
  broker ACK 优先，但个人执行失败不阻止公共信号。
- Owner-only source + publisher eligibility、production boundary、Short-Term / Swing ENTRY、Swing Close、
  AUTO / FOLLOW / SKIP per-signal override、duplicate-contract block 与完整 idempotency。
- Equity 10% 且 clamp `$200–$500`、buying-power cap、1.05 max chase、LIMIT-only、quote age / spread /
  optional volume / OI、Short-Term 5m 与 Swing 30m TTL。
- Broker source of truth；orders / fills / positions / account snapshots 对账；manual option import、manual
  add / partial / full close、risk epoch 与 lifetime high；非期权持仓安全忽略。
- `<+30% => -30%`、`+30% => breakeven`、`>=+50% => 30% high-watermark trailing`；多合约
  TP50 / TP100 / runner allocation；trailing priority；09:30–09:35 ET 禁止自动退出和 risk-high 更新。
- 持久 control card、kill switches、positions / orders / history、事件通知、System Alert + Recovery 与
  私人 Daily Summary。
- migration `20260903_0030`；所有 broker/account 标识只保存 one-way masked reference。
- `DRY_RUN` 不调用 place/cancel，不生成 production fill 或虚假 broker position；AXIS 不调用
  `unlock_trade`。

Remaining / blockers:

- 本机 `127.0.0.1:11111` 尚无 OpenD 监听，因此账户、持仓、订单、成交的真实只读验证未完成。
- Owner 仍需启动并登录 OpenD，明确选择唯一 US securities account / security firm，完成
  SIMULATE Entry → Fill → TP / trailing → manual add/close → restart 与 Discord Desktop/Mobile 验收。
- DRY_RUN 验收前 `PERSONAL_DRY_RUN_VALIDATED`、LIVE mode、REAL broker environment 和 broker write
  toggle 必须保持关闭。LIVE 切换需要单独 Owner 决策。

Production status: **LIVE broker writes DISABLED.** 当前代码和迁移可部署，但 feature 默认关闭；
OpenD 外部 E2E 完成前不得标记 LIVE READY。

## Soft Open Boundary — COMPLETE

Implemented: Reset 前 PostgreSQL 与配置归档、SHA-256 和可读性验证；事务化测试数据清理；
Discord 原资源原 ID 消息清理；ST/SW/LP 与 Signal/Analysis counter 复位；永久 Reset marker；
正式 Persistent Message 幂等重建；Bot restart 与 runtime verifier。

Production status: `DEPLOYMENT_STAGE=SOFT_OPEN`。生产数据起点为
`2026-08-31 00:00 America/New_York`；该日期后禁止第二次全量 Reset、重新编号或删除正式历史。
完整证据见 `SOFT_OPEN_RESET_2026-08-30.md`。

## Discord Core — COMPLETE

Implemented: Guild 锁定、幂等 Bootstrap、Role / Category / Channel / Permission reconciliation、
AXIS Category / Channel 顺序 reconciliation、持久化 View、控制面板 Message ID 恢复、
Owner-only 测试与告警频道。`👋・欢迎` 是第一个公共 AXIS Category 的第一个频道；未取得
Member Role 的用户看不到会员区。

Remaining: 生产故障演练与长期运行观测。

Tests: Blueprint、权限矩阵、unknown-resource safety、重启恢复和只读 runtime verifier。

Production status: Bot 正在目标 Guild 运行。`member-wins` 按 Owner 最新规则向所有人开放发言
和截图上传；服务器现状已符合 Blueprint，不需要 Discord 写入。

## Signal Pipeline — COMPLETE

Implemented: 信号输入频道的文字、图片、多图和转发输入；Structured Output；S-00001 编号；
Category / Mentor / Trade 下拉；编辑、预览、发布、删除；Public DTO 与幂等 Publication；新建
ENTRY 在已验证期权合约上读取一次 Moomoo 当前期权报价；输入价与当前价同时存在时取较低者，
完全缺价时使用当前价。报价新鲜、市场开放、偏差不超过 25% 且字段完整时，Short-Term / Simple
Swing 直接进入幂等发布队列；行情失败、过期、闭市或偏差过大时保留手工审核。到期日完成解析后
使用确定性分类：0DTE、自动最近到期或七个日历日内为 Short-Term；一个日历月及以上为 LEAPS；
两者之间为 Swing。Legacy Swing / LEAPS 编辑使用分区向导：
订单类型、Call / Put、仓位等固定值使用下拉菜单，每个输入框只填写一个数据，发布阻塞项使用
中文逐项显示。LEAPS 的操作后持仓下拉已改为 optional；新入场留空默认 1/8，更新已有订单留空
保留当前持仓，关闭类操作仍自动归零。

Remaining: 持续真实使用观察，不需要架构重做。

Tests: 解析、附件安全、幂等、并发、审核、发布重试、Public leakage 与 persistent Active View。

Production status: 已投入使用；Soft Open Reset 后正式 Trade 为 0，2026-08-31 起第一笔真实
发布将分配新的正式编号并永久保存。

## Simple Tracked Swing — CODE COMPLETE / DB MIGRATED / LIVE E2E PENDING

Implemented: 新 Swing 默认 `SIMPLE_TRACKED_SWING`，不需要 Mentor、Position、ADD、SL、Runner、
Prediction Chart、Fib 或交易计划；使用精简 Review、独立 `SW-XXXX`、紧凑公开 Entry。Swing
Tracker 独立于 Short-Term 命名域，但直接读取 Short-Term 当前固定 TP policy，因此没有第二份 TP
hardcode；每笔订单冻结 policy version 与 price source。支持跨日 High / Low Watermark、幂等 TP、
Active View 强制刷新与 stale fallback、EOD Active Summary、Expiry、restart recovery。

Swing Daily Summary 已支持 `PAGE n / total` 分页且不再截断活动订单；每笔活动订单统一显示
历史最高 TP 的具体收益率、Moomoo 当日 option session 收盘前最后一笔有效成交价/收益与成本，
不显示仓位。只接受目标交易日且不晚于 16:15 ET 的报价，不使用盘后成交或跨日旧报价。

Manager 可在 `信号输入` 使用 `close SW-XXXX` 或完整合约并可选 `@price`，经过 Review 后停止
追踪。报价失败不阻止已审核 Close；公开 Close 依次显示 Entry 成本、lifetime verified highest
return 与明确标注的平仓收益，Results 仍只使用从 Entry 到 Close/Expiry 的 lifetime verified
highest return。Active View 把 Simple 与 Legacy Swing 合并在同一张「当前 Swing 订单」卡，统一
显示成本、最高 TP、当前价格/收益和必要 stale 状态，不再使用 Legacy 独立标题或旧格式。Active
Simple Swing 不进入 Results，终止当日才进入 Swing candidate；最终仍与 Short-Term / LEAPS
合并为一条 AXIS DAILY RESULTS。

Migration: `20260903_0029` 新增 `tracking_mode` 与独立 Swing tracking/event/snapshot 表。迁移前
五笔 Swing（其中四笔 Active）全部回填为 `LEGACY_SWING`，继续旧 Mentor / Position / event
流程直至关闭；会员 Active View 与 Simple Swing 使用统一展示；无删除、无重编号、无历史重写。

Remaining: 完成真实 Discord Desktop / Mobile Entry、真实 Moomoo quote/TP、Close matching、
EOD、Results 与重启 E2E。

Tests: Simple Entry、共享 TP 来源、无 protection/momentum、跨日 watermark、TP 幂等、Close ID/
contract parser、Close publication、quote-failure safe stop、最高收益冻结、Active View、snapshot、
Legacy isolation 与端到端 publication/tracking 均有自动化覆盖。

Production status: schema 与 Bot runtime 已部署，重启后 Database / Discord verifier 均 PASS；
尚无新 Simple Swing，真实行情和业务链路仍待验收，不能标记 Live Complete。

## Legacy Swing — COMPATIBILITY MODE / LIVE

Implemented: 所有迁移前 Swing 由持久化 `LEGACY_SWING` 明确识别，并保留原 Mentor、Position、
ADD、TP、SL、Runner、Close、结构图和 Daily Summary；Active View 则与 Simple Swing 合并为同一
卡片、同一字段格式。新订单不会进入该模式。

Production status: 四笔 Active Legacy Swing 继续旧引擎直到自然关闭。

## LEAPS Pipeline — COMPLETE

LEAPS 每日汇总支持 `PAGE n / total` 分页且不再截断；活动订单不展示仓位比例，也不显示
“最高 TP”，改为显示入场以来的“最高收益”、正式收盘收益/收盘价与最近事件成本。该收益
最高优先使用 Massive 真实 Aggregate High；入场日和成本变化日使用分钟 K 排除入场前价格，
其他日期使用 Daily High，并保留历史收盘快照与审核事件作为降级依据。底层仓位数据和订单
逻辑不变。

Implemented: 独立 LP 编号、与 Swing 一致的审核、事件、Active View 和公开发布边界；
ENTRY 使用同一套真实日 K 结构图和中文计划卡；Review 持仓选择为 optional，并在审核批准和
Publication 层使用一致的默认/保留规则。

Remaining: 完成真实 LEAPS Desktop / Mobile ENTRY UX；后续统一 ADD / TP / RUNNER / CLOSE。

Tests: 与 Signal / Trade 公共状态机和 Public DTO 测试共同覆盖。

Production status: 可用；Soft Open Reset 后正式 LEAPS 数据为 0，下一笔为 LP-0001。

## Short-Term Automated Tracking — CODE COMPLETE / LIVE E2E PENDING

Implemented:

- SHORT_TERM simplified review，使用独立于 Swing / LEAPS Mentor Trade Flow 的精简审核。
- no Mentor required，不选择 Mentor、不关联 Mentor Trade。
- 独立 ST-XXXX 公开编号。
- Moomoo MarketTrackingService 与可替换的 market-data provider 边界。
- 单合约 `MASSIVE_QUOTE_STALE`、`MASSIVE_PRICE_UNAVAILABLE`、`LAST_TRADE_OUTLIER` 和
  `OPTION_CONTRACT_NOT_FOUND` 作为可恢复数据质量状态写入订单，不再误报 Massive 服务整体
  ERROR；下一次有效报价自动清零。认证、限流、网络/响应故障仍触发系统警报，并显示精确
  provider error code。
- 新发布订单使用 ST_TRACKING_V4 固定 TP1–TP41：10% / 20%，然后从 50% 起每 25 个百分点
  提示一次，直至 1000%；每一级只触发一次。
- 已在追踪的旧订单继续使用冻结的 ST_TRACKING_V2 或 ST_TRACKING_V3，不会在同一订单中
  混用策略。
- Short-Term Runner 已删除；Fast Momentum Reversal 只发送不推进固定编号的 Momentum TP。
- High / Low Watermark。
- Expiry-only Tracking：Short-Term 不发送 SL、保本、trailing protection 或任何价格触发的
  tracking-stop 卡；V2 / V3 / V4 在途订单均持续追踪至合约到期。旧 SL 事件保留为内部审计
  历史，未发布事件会在出队前自动抑制。
- Review 验证的完整期权代码持久化到 Trade 并直接用于 Moomoo tracking；SPX 合约保留真实
  `SPXW` OCC root。批量报价中的单合约失败独立计数，不再被其他成功合约掩盖。
- 启动轮询会幂等恢复仍未到期、但曾被旧 Protection 规则停止的订单；已发布历史事件保留，
  未发布的旧停止通知取消。
- Overnight Tracking；到期后在后台幂等结束追踪并进入 Results / Audit，不向 Short-Term
  频道发送到期卡。
- LOTTO display flag，适用于 SHORT_TERM / SWING / LEAPS 且不改变业务逻辑。
- Short-Term 独立 ER display flag：Review 使用 `ER · YES/NO`，可与 LOTTO 同时开启；明确
  `ER` 输入会预选。Entry、TP / Momentum 与 Daily Results 统一显示 `(ER)` 或
  `(ER · LOTTO)`，不改变 Massive、TP、到期和收益计算。
- Short-Term Active View 与 Daily Summary 已删除；Swing / LEAPS 使用「查看当前持仓订单」，
  每日 Active Summary 使用 Moomoo 当日期权 session 收盘前最后一笔有效成交价计算收益。
- Results：当天到期与收盘时仍在追踪的 Short-Term 先进入候选集；盘中 Massive 报价继续按
  交易日写入独立 High / Low Snapshot，但公开收益统一使用从入场到到期/停止追踪期间的
  全生命周期最高期权价相对入场价计算。只有该值严格超过同订单此前已发布 Results 的最佳值
  才进入新一轮 Review，相同或更低不重复发送；新订单首次正常显示。公开行只保留
  类似 `✅ ST-0001 · MU 08/31 970C +52.94%` 的状态、
  订单号、Ticker、到期日、合约代码与收益率；盈利用 `✅`、亏损用 `❌`、持平或不可用用
  `➖`，并按订单号数字升序排列。

Remaining: 完成真实 Moomoo quote、TP、reversal/expiry、Discord 事件、重启恢复和
Daily Results E2E。

Tests: simplified review、ER + LOTTO、MarketTrackingService、TP idempotency、watermark、momentum
reversal、expiry-only、overnight、expiry stop、restart recovery、无 Short-Term Daily
Summary、Swing/LEAPS Summary 和极简 Results 均有自动化覆盖。

Production status: **真实 Massive E2E 尚未验收。** 当前已有 Production tracking、event 与报价
记录，但仍缺 TP / Expiry / Discord / restart 的完整逐项验收，因此不能标记 Live Complete。

## Mentor Management — COMPLETE

Implemented: create、rename、alias、activate/deactivate、Trade reassign、安全删除与持久化
控制面板。顶层只保留选择和新增；详情页提供编辑、停用/恢复、修改订单 Mentor 和删除。
物理删除需要二次确认，且任何关联 Draft、Trade 或 Analysis 都会阻止删除并保留历史。

Remaining: 仅长期运营观察。

Tests: Registry、审计、面板恢复、重分配、未使用 Mentor 删除与历史关联阻止。

Production status: 已部署。

## Member Management — COMPLETE

Implemented: Discord 原生 searchable User Select；选择服务器成员后查看 Discord 加入时间、
会员开始时间、状态、来源、Entitlements、Member Role、到期日和 cancel-at-period-end；详情页
提供查看信息、赠送会员和移除会员。底层 extend、cancel-at-expiry、revoke、Stripe lifecycle、
Role reconciliation 和审计继续保留。

Remaining: Live Stripe 场景下继续观察多 Entitlement 合并。

Tests: searchable control / detail UI、会员时间字段、Role sync、到期任务、撤权与多 Entitlement
决策。

Production status: 已部署。

## Newcomer Approval / Free Trial Security Gate — CODE COMPLETE / LIVE E2E PENDING

Implemented: 永久 Approval 与当前 Entitlement 分离；首次加入使用 `Newcomer` Role，仅允许只读
welcome/results/member-wins；其他频道显式 DENY，不能通过继承 `@everyone` 绕过。Welcome 唯一
CTA 为 `申请加入 AXIS`；Welcome 卡片为纯中文并重点说明看到欢迎页不等于已加入，必须点击按钮
提交申请。来源与兴趣选择、推荐人弹窗、风险确认、社区安全协议、提交结果以及入群审核
卡片和操作按钮均已中文化；数据库状态码与审核幂等逻辑保持不变。

Application 保存 source、optional referrer、multi-select interests、两项 agreement、PENDING /
FLAGGED / APPROVED / REJECTED、reviewer/time/note。`🛂・入群审核` 提供幂等 APPROVE / REJECT /
FLAG。APPROVE 自动创建 3 U.S. Trading Day $0 Trial、移除 Newcomer、添加 Member；无用户 Claim、
无卡、无 Stripe、无续费。

Member Role 同步成功后，AXIS BOT 会分别在 `💬・公共交流` 与 `🛋️・会员交流` 真实 @mention
并欢迎新会员。两个频道各自持久化消息 ID；重启 reconciliation 只补发缺失的一边。生产环境已
完成首位获批用户的双频道发送与 Discord mention 验证。Member Lounge 使用独立的 premium
文案；Day Pass、Monthly、Gift 与手动开通导致 Member Role 首次激活时也会发送，续费和重复
同步不会重复发送。Approval 的 Bot-managed Role 事件已与 manual-role import 隔离；上线核验中
发现的一条误建永久 MANUAL Entitlement 已审计撤销，原 3 个交易日 Free Trial 与 Member Role
保持有效。

Trial 终身一次继续由 `membership_trial_lifetime_once(discord_user_id, trial_type)` 保护，并新增
application/reviewer 溯源。到期保留 Trial 与 Approval 历史，只按 aggregate entitlement 移除
Member，永不重新添加 Newcomer；Approved rejoin 直接恢复 entitlement 投影，Never-approved /
Rejected rejoin 保持 Newcomer。

NewcomerRiskScanner 已实现 VERY_NEW_ACCOUNT、NEW_ACCOUNT、PREVIOUS_REJECTION、PREVIOUS_FLAG、
TRIAL_ALREADY_USED、REJOIN_WITHOUT_APPROVAL、POSSIBLE_IMPERSONATION，使用配置化 protected names、
持久去重 flag、系统警报 fingerprint 去重和 NEWCOMER SECURITY aggregate health。Scanner
只辅助 Review，不自动 Ban / Kick / Reject。

Production safety: migrations `20260831_0026` / `20260902_0028` / `20260903_0029` 与 pre-gate user baseline/cutover
工具已完成；必须先 dry-run 再应用。Existing Production users 只 baseline 为 Approved，不获得
Trial。

Remaining: 真实新 Discord 账户完成 Join → Apply → Approve → Trial → Expiry 的 Live 时钟验收。

## Day Pass — LIVE ENABLED / REAL PAYMENT E2E PENDING

Implemented: XNYS 一个交易日、动态 Checkout、payment event dedup 和 Role 同步；
Free Trial 与 Day Pass 均使用 `TradingCalendarService` 的 XNYS 交易日边界，但分别固化 3 个和
1 个交易日；Monthly 仍按 Stripe 账期。

Remaining: Owner 完成真实付款、交易日到期与 Discord Role reconciliation 验收。

Tests: 自动化及 Stripe Test Mode checkout.session.completed E2E。

Production status: Live Checkout 已启用；尚无真实 Live payment event。

## Monthly — LIVE ENABLED / REAL LIFECYCLE E2E PENDING

Implemented: 自动续费订阅、invoice lifecycle、cancel-at-period-end、PAST_DUE 和 Portal。

Remaining: 真实 signup、renewal、payment failure/recovery、payment-method update、cancel 和重复/
乱序 webhook 验收。

Tests: 自动化及 Test Mode signup / invoice replay。

Production status: Live Checkout 与 Portal 已启用；尚无真实 Live subscription。

## Stripe Payment — LIVE ENABLED / FIRST REAL PAYMENT E2E PENDING

Implemented: 动态 Checkout / Portal；Test / Live 独立 Secret、URL、Product、Price 与 database
namespace；`STRIPE_MODE`；`PAYMENTS_ENABLED` kill switch；签名 Webhook；严格 `event.livemode` +
metadata environment 验证；environment-scoped dedup；最小 payment event；不可变价格版本与
signup snapshot；grandfathering；15 分钟对账、受控修复和 Owner-only mismatch alert；受保护的
Live resource setup/readiness verifier；完整 Payment 运维手册；`axisdesk.fyi` Sites Worker 原始
body 签名验证；最小化 D1 事件队列；Bot 私密 relay poll / ACK / retry；支付 success、cancel 和
Portal return 页面；新的首次付款与 Monthly 续费成功会在 Manager-only `👤・会员管理` 提醒，
并自动保持唯一 `AXIS Member Control` 控制卡位于频道最下方。

Remaining: Owner 自行完成真实首笔付款；验收 Day Pass 到期、Monthly renewal/failure/recovery、
payment-method update、cancel、重复/乱序 delivery 与真实 Price Grandfathering。Test key 在
2026-08-31 只读 Dashboard 审计时出现在受限工具输出中，下一次 Test 外部调用前必须轮换。

Tests: 单元/集成、Test 历史外部 verifier、dual-mode fallback rejection、kill switch、livemode
mismatch-before-reservation、environment dedup、价格版本/grandfathering 和 reconciliation repair。

Production status: `STRIPE_ENABLED=true`、`STRIPE_MODE=live`、`PAYMENTS_ENABLED=true`；Live
Day Pass V1 USD 9.99 与 Monthly V2 USD 149.99 catalog 均已绑定；已有 Monthly V1 订阅保持
USD 99.99 grandfathered 价格。Customer Portal 和公开 webhook 已启用，
最终 verifier 为 PASS / 0 blockers。Live billing 接口已上线，但没有执行或伪造真实付款，完整
Live E2E 仍以 Owner 第一笔真实付款为准。

## Price Grandfathering — CODE COMPLETE / LIVE E2E PENDING

Implemented: entitlement 保存不可变 Price snapshot；catalog 按 Test / Live 和版本隔离；管理工具
支持 create、switch current 与 rollback；既有订阅不因 catalog 更新被覆盖。

Remaining: Live 创建 V2 Price 后完成真实 grandfathering 演练。

Tests: 自动化覆盖。

Production status: 机制已部署，外部价格变更验收待办。

## Manager Extend Access — PARTIAL

Implemented: MANUAL_EXTENSION 独立 entitlement，不覆盖付款来源。

Remaining: 真实 Manager 流程和到期组合验收。

Tests: 自动化覆盖 extend / expiry / Role merge。

Production status: 已部署，运营验收仍需记录。

## GENERAL UI — COMPLETE

Implemented: Welcome、Membership、Results、Member Wins、Lobby Topic 与数据库 Message ID 幂等同步。

Remaining: 仅文案和移动端体验的持续观察。

Tests: Public identity、Guide 数量、权限和 runtime verifier。

Production status: 已部署。

## Analysis Pipeline — COMPLETE

Implemented: 观点输入、A-00001 编号、Mentor 下拉、关键点位逐项下拉编辑/新增/删除、
简短中文编辑与重写、归档、发布、删除、Raw / Normalized / Public Snapshot 与模型 Trace。

Remaining: 用真实 Mentor 内容继续做质量与移动端 UX 复核。

Tests: 文字/图片/多图、四类 Analysis、无臆造、失败重试、独立观点和 Public leakage。

Production status: FEATURE_ANALYSIS_ENABLED=true；Soft Open Reset 后正式 Analysis 为 0，
2026-08-31 起的新输入永久保存。

## Analysis Fusion — COMPLETE

Implemented: Mentor-first / AXIS-fill-missing、字段 provenance、冲突记录、2–3 scenarios、
Top Scenario confidence gate 与归档层次。

Remaining: 真实 Mentor 卡片逐项复核点位、warnings 和公开文案。

Tests: 来源优先级、冲突、阈值、fallback 和 card/chart 同源。

Production status: FEATURE_AXIS_STOCK_ANALYST_ENABLED=true；Reset 后等待第一份 Soft Open
Mentor input 做真实质量复核。

## Prediction Chart — CODE COMPLETE / LIVE MOBILE UX PENDING

Implemented: AXIS 自有 Pilot-style 确定性 renderer、真实日 K、HLX 25 / 90 High-Low EMA
通道、蓝色起点、黄色关注区、红色失效线、绿色突破/目标线、右侧白色预测路径及 Mentor-first
点位；输入图片仅作内部证据，Review / Public 只展示 AXIS 根据最终点位与方向重绘的图；真实
OHLC 缺失时拒绝合成蜡烛，图片失败不阻塞文字归档。

Remaining: 真实 Mentor 输入和移动端 Discord 的视觉验收；当前策略不新增 AI 生图。

Tests: renderer、fallback、路径同源、Manager 点位重建和 source image 不转发；已用数据库保存的
RDDT 82 根真实日 K 完成本机 1600×900 视觉复核。

Production status: 新 renderer 与关键点位 Review UI 已部署到 `com.axis.bot`，源码/运行时
SHA-256 一致，Discord runtime verifier PASS；尚未形成完整移动端 UX 验收记录。

## Results — COMPLETE

Implemented: position-event 加权收益、关闭订单 Public DTO，以及统一的 Daily Results Review。
实际收盘后生成唯一 Draft；Eligible Trade 默认 Included；Manager 可 Exclude / Re-Include、编辑
公开展示、纠错、预览或 Publish Now；`16:15 ET` 自动发布，Final Snapshot 不可变保存。

Safety: Exclude 只影响当天 Public Results，保存原因与完整 Audit；不会删除 Trade、Event、
Tracking、Mentor Dataset、内部绩效或 Swing / LEAPS Summary。Active Trade（包括 Simple Swing）
不进入 Review，
亏损订单不自动隐藏，不显示 Daily Totals。

Remaining: 在第一个有 Eligible Trade 的正式交易日完成 Manager Desktop / Mobile click-through
与 `16:15 ET` 真实 Discord 发布验收。

Tests: Draft 幂等、Active 排除、三类别格式、LOTTO、Exclude 不删除历史、Re-Include、Display
Edit、Correct Result Audit、Preview、Publish Now / Scheduled 去重、Early Close 与不可变快照。

Production status: 已部署；`📋・战绩审核` ID 已写入 Guild Config，scheduled job 正常，
Soft Open Reset 后尚无首日 Eligible Production Trade。

## Card Testing — COMPLETE

Implemented: Owner-only test commands 使用内存 DTO，不写正式订单或 Results。

Remaining: 新卡片类型出现时补 preview。

Tests: 权限、命令同步和无数据库副作用。

Production status: Owner-only 频道已部署；`/test-results-review` 已同步到目标 Guild，所有
Preview 使用内存 TEST DTO，不写 Production 数据或发布到 `📊・官方战绩`。

## System Alerts — PARTIAL

Implemented: ERROR / WARNING / RECOVERY、fingerprint 去重、occurrence count 和持久化状态；
Stripe Webhook Relay 与 Subscription Reconciliation 在下一次成功轮询时按原 fingerprint
关闭故障并发送单次恢复卡，空 Relay 队列同样可确认恢复。

Remaining: 数据库、OpenAI、Discord、Jobs、Membership 与行情依赖的真实故障/恢复演练。

Tests: dedup、恢复、再次告警。

Production status: Reset 已清除开发阶段 Fake Alert；当前没有 active system alert，完整真实
故障演练尚未完成。

## Backup — PARTIAL

Implemented: PostgreSQL custom-format dump、pg_restore list 验证、SHA-256 和本地备份目录。

Remaining: 加密 off-host target、保留策略和自动监控。

Tests: Secret 不进入 argv、文件校验脚本。

Production status: Pre-Soft-Open custom dump 与配置归档已验证可读并保存 SHA-256；均位于 Git
忽略的 `var/backups/`。没有 off-host 副本证明。

## Restore — PARTIAL

Implemented: 双确认 restore 工具和操作文档。

Remaining: 在非生产环境完整 restore、数据核对与 rollback rehearsal。

Tests: 工具安全边界有自动化覆盖。

Production status: 未完成正式 restore rehearsal。

## Production Monitoring — PARTIAL

Implemented: 结构化日志、后台 job、System Alerts 与若干只读 verifier。

Remaining: 集中监控、值班/响应流程、外部健康检查和故障演练。

Tests: monitor service 与 alert policy 自动化覆盖。

Production status: 本机 LaunchAgent 运行；尚不是完整托管生产体系。

## AXIS LAB — DEFERRED

未开始：Model A / Model B、Generate / Shadow / Champion / Challenger、模型扫描、账户读取、
自动交易和会员自动化交易。频道可以预留，功能开关必须保持关闭。
## SPY 0DTE Desk — REMOVED

- 2026-10-07 起停止运行；会员频道、五分钟 Scheduler 和 Slash command 已从生产入口移除。
- 不再读取 SPY 0DTE 期权链或 K 线，不再占用 Moomoo 订阅与 API 访问。
- 原实现文件仅作为未接线的历史代码保留，不会由 Bot import、构造或启动。

## Signal Entry Quote Gate — LIVE

- 新入场信号在合约解析成功后只请求一次 Moomoo 期权快照。
- 最终入场价取“输入价与当前价中较低者”；输入价、当前价、采用价、偏离比例、来源时间和
  市场状态均写入草稿审计 payload。
- 正常交易时段、报价新鲜、偏离不超过 `25%`、字段完整且属于 Short-Term / Simple Swing
  入场时，草稿自动批准并进入既有幂等发布队列。
- 报价缺失/过期、闭市、偏离超过阈值、合约无效或字段不完整时，继续进入 Signal Review。

### Historical implementation notes

- 曾实现 Moomoo-only SPY 0DTE 正式会员卡、中文结构摘要与 1400×1500 Cosmos 风格终端 PNG。
- 已把 Cosmos 最新提交版 SPX 5 分钟方法独立迁入 AXIS：OI 加权 0DTE GEX、Zero Gamma、
  Call/Put Wall、1m/5m/15m/1h 动量、三情景相对权重及前后时间槽变化；实际运行不 import
  Cosmos，行权价步长与目标按真实 SPY chain 自适应。
- 标的、现价、5 分钟 K 线、期权链和合约根全部统一为真实 `US.SPY` / `US.SPY...`；不再混用
  SPX 或 SPXW 语义。
- 2026-09-13 真实 OpenD 验证：SPY 现价可用；2026-09-11 返回 78 根完整 5 分钟 K 线和
  390 张同日到期期权；2026-09-14 返回 310 张期权。抽样 Gamma、IV、OI、Volume、Bid/Ask、
  更新时间全部可用。
- 能力门禁通过；缺失关键字段时继续严格失败关闭且不使用 Massive fallback。
- `📍・spy-0dte` 在美国交易日 09:35 ET 起每五分钟发布一张新卡，直到实际收盘；按交易日和
  时间槽幂等，不补发错过的时间槽，并通过 `TradingCalendarService` 处理节假日与半日市。
- 非交易时段人工验收使用最新已完成交易日，并明确标注为历史收盘测试快照。
