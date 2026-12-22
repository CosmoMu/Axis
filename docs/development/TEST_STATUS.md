# AXIS Test Status

## 个股行权价漏选修复 · 2026-12-22

全量回归 **1,969 项通过，7 条警告**。新增 7 项覆盖双向整数档、搜索边界、到期日、
热榜范围、缺价、触发前报价和低 Delta。原有报价时效、价差、费用和数量校验保持不变。

按当日 14:12 美东的 CRWV 参考价 52.538 回放，修复后能查到 12/24 53C。
OpenD 只读复核时确认该合约已挂牌且有快照。触发时没有留存该合约的盘口，无法判断当时
能否通过筛选。使用已有快照复核的 47 次选约结果均与原记录一致，没有补录或重发信号。

## 个人交易控制与实盘前验收 · 2026-12-22

全量回归 **1,962 项通过，7 条警告**。本轮预警、连亏、执行、恢复与券商适配专项 235 项通过。静态检查通过。覆盖面板置底、重启及过期按钮、只读隔离、五档仓位、首笔上限、加仓半数向上取整、部分成交后撤单、切档与重复事件。

- PostgreSQL 备份已恢复至独立测试库。升级至 `20261222_0037`、回退至 `0036`、再升级均通过，五档均可保存。另用最新备份完成 `0037 → 0038 → 0037 → 0038` 独立恢复演练，生产数据库已向前迁移至 `20261222_0038`。
- 电脑端和手机端刷新对账通过。模拟账户按委托累计成交及持仓核实 1 张期权往返，未把模拟数据充当真实逐笔。离线替身已验证开仓、加仓、两次止盈、离场。
- 真实账户只读检查通过。已核实手动持有其他合约时策略仍有开仓名额，且能读取美元现金、现金购买力与合约现金可买张数。无需全账户空仓。原三分钟确认流程已通过 4 次真实账户只读演练。预警当分钟版本使用 11:00 的 NBIS 行情与当分钟真实盘口、隔离账户替身完成只读演练，验证重复拦截。14:07 的 INTC 未通过选约，已跳过。14:09 美东核对生产为 `LIVE + REAL`，本人尚未启动，真实策略委托为零。见[验收与维护记录](../operations/trading/MOOMOO_PERSONAL_EXECUTION.md)。
- 离线测试覆盖资金不足整笔跳过、券商即时和延迟拒单、同一信号不补买、仅在私密的真实账户记录投递，以及权限异常时阻止投递。线上未制造真实拒单。

## 预警入场与连续亏损保护 · 2026-12-22

- 两笔连续净亏会在当天锁定开仓、加仓，保留减仓和离场。专项覆盖加仓、分批成交、部分成交后撤单、盈亏交替、同秒顺序不明、逐笔缺失、跨日和重启。不使用手动仓、策略报价或演练结果计算当天连亏。
- 覆盖 SPY、QQQ、固定与动态个股。缺报价跳过，旧待确认预警不补单。旧三分钟确认在同一批预警上用日志对照，缺价单独列出，切换日不参与策略领先评比。
- 11 月 6 日至 12 月 11 日共 25 个交易日。按 200 美元档同时最多一笔，使用预警前一分钟已知期权成交价筛选，在触发后以相应分钟首笔成交价近似入场，使用估算费用。预警入场 6 胜 / 13 笔，估算净额 +165.70 美元，另 3 笔缺价。原策略 4 胜 / 13 笔，估算净额 −66.56 美元，另 2 笔缺价。两组可结算交易不完全相同。
- 新版最大单笔贡献 149.99 美元，去掉后合计 +15.71 美元。样本中两连亏后没有可额外拦截的交易，因此不代表验证了保护对收益的改善。回放不模拟真实排队或保证成交。新版没有真实成交样本。

## 唯一前台入场策略与盘后提醒 · 2026-12-21

FLOW 专项 978 项、全量 1,555 项通过，7 条已有弃用警告。覆盖关闭多周期时禁止 W1 回退、
常规日及提前收盘的 LOTTO 静默跟踪、原卡兼容、无 Discord 回执启动与重启、跳过 SPXW 请求。
比较脚本覆盖重复回执、缺价、有效天数、扣费净额、回撤、首次领先提醒和持续领先静默。
真实数据只读检查确认 12 月 21 日属于全范围上线前的旧记录，不触发提示。

## 全部监控个股多周期突破 · 2026-12-21

FLOW 专项 961 项、全量 1,538 项通过，7 条已有弃用警告。改动的 Python 文件通过 Ruff。
覆盖固定股与热榜股、双向触发、无回执、报价缺失、慢查询、旧回踩过期、重启去重、
止盈和退出、盘后 ETF 与个股分组。用离线 Discord 替身验证 27 个代码的预警路由和原卡更新，
压力测试覆盖 81 笔收盘记录。历史分钟成交价及近期双边报价分开核验，详见
[个股期权回放](EQUITY_MTF_REPLAY.md)。真实频道个股多周期完整链路待开市自然触发。

## SPY 未来 5 分钟方向 · 2026-12-21

SPY 与 FLOW 相关测试 90 项通过，全量 1,501 项通过，7 条已有弃用警告。
验证开盘准备期、三种方向、提前收盘、分钟线缺口、过期行情、期权覆盖不足、
方向计算失败的降级、同一时段去重及方向存档。原图保持不变，正文仅多一行。
连续暂停及置底测试覆盖历史快照标识、保留旧图、过期方向清除和恢复刷新。
修改的 Python 文件通过 Ruff。
[分钟线回放结果](SPY_CLOSE_EVALUATION.md)单独列出方向覆盖率和命中率。

## SPY LOTTO 独立突破确认卡

LOTTO 与 SPXW 专项 131 项通过，FLOW 专项 819 项通过，全量 1,282 项通过，7 条警告。
覆盖提前收市、观察后独立通知、即时确认、未触发、后续更新、消息删除、重启去重与丢失回执恢复。
已核对上一场观察卡转观望的生产回执。独立确认卡已用本地 Discord 替身验证，等待真实触发。

## SPY 与 SPXW 合约对照

新增 69 项测试，FLOW 专项 813 项通过，全量 1,276 项通过，7 条警告。
覆盖 Delta 排序、跨年与 0DTE、过期和错时行情、异常合约、配额保护、权限、冷却、重启及投递去重。
只读 OpenD 实测当天 Call、Put 及次日 Call。Discord 投递与权限验证使用本地替身，未发送测试消息。

## SPY LOTTO 尾盘卡 · 仅实时报价

本次新增 56 项测试。FLOW 专项 744 项通过，全量 1,207 项通过，7 条警告。
已覆盖正常及提前收市、期权筛选隔离、行情过期、突破确认、风控、原卡编辑、重启与丢失回执恢复。
已只读核验当日 SPY Call 和 Put 双边报价。Discord 投递测试使用本地替身，首次自然投递待核验。
[尾盘观察口径](../current/15_PRIVATE_INTRADAY_SIMULATION.md)列明现货历史回放与期权报价的区别。

## 此前日内期权信号 · 仅实时报价

[验收口径](../current/15_PRIVATE_INTRADAY_SIMULATION.md)适用于 W1 开盘区间首破与区间突破动量。
2026-12-15 交易会话的 FLOW 专项测试 501 项通过，全量 925 项通过。全量包含 7 条现有依赖弃用警告。
改动的 Python 文件通过 Ruff 检查。两份 Discord 蓝图逐字节一致。

- 新增 32 个持仓对照、观察恢复和报告测试。覆盖同一标的互斥、单笔 $300 与合计 $500 上限、
  不重复使用当日卖出款、盘口深度、80 分与相关性边界、按退出时间结算、同刻盈亏合并、
  部分止盈单独收费、浮动回撤、迟到行情、缺价冻结、同日起点与滚动资金分离。
  检查每组独立按日前数据选权重、同日重复生成、旧采集范围隔离、收盘失败重试与 HTML 输出。
  20 个交易日回放覆盖 60 组配置。历史数据没有期权盘口，不能验收分钟浮动回撤。
- 本机的两套策略均运行于 `mode=quotes_only`。7 个私密频道通过预检，已核对两个期权频道说明。
  参考权益仅在本机配置，未读取券商账户。已验证重启、收盘统计口径和原始入场回执去重。
  新规则下首次真实入场、调整、离场和收盘卡仍待对应事件验证。
- 只读 OpenD 选约探测覆盖八个标的、看涨与看跌方向。单次截面共查询 421 个候选代码，
  其中 179 个快照在时效内，96 个通过原双边报价与基本条件检查。用统一的 0.4% 假设标的目标距离检查筛选，16 个方向中
  11 个找到可用合约。只用于检查行情接口和排序，没有发出交易信号，不是回测或胜率。
- 使用本地行情样本核对未来 1–7 个自然日的到期日、临时取不到到期列表的回退、盘口深度、
  价差、Delta、时间损耗、未平仓量和成交量。验证排除 0DTE、过期行情以及不匹配的合约，
  并在重启后只跟踪原合约。缺少期权报价时不改发 ETF 或期货替代。
- 对 8 组权益逐美分遍历 $0.50 至 $10.00 的首笔卖一，验证首笔取 10% 或 $300 的较大值，
  加仓累计取 20% 或 $500 的较大值，整张向上取整。覆盖首笔超额、达到目标后不加、
  额外张数超出权益和卖一数量不足。多张加仓用例首笔 3 张 $1.00，加 2 张 $1.10，
  合计 $520，均价 $1.04。首次止盈减 2 张，余 3 张。重启不重复发送。
- 加仓需要新完成的分钟线顺向推进 1/4 风险距离、
  剩余时间大于 3 分钟、买一涨幅达到 8% 且低于 15%、卖一不超过首次的 1.15 倍。
- 核对 `risk30` 初始 −30% SL、追加金额不超过首笔、加仓后新均价 −10% 下限、浮盈 10% 后移动、
  TP1 减半向下取整及 SL 不低于均价、TP2 退出或减一、+20% 底线与最高买一回撤 15%。
  检查跨档合并、标的退出优先和重复快照去重。约 8 秒的盘口采样不能证明可成交。
- 重启确认 `flow_controls_ready primary=risk30 controls=10`。覆盖正式提醒先结束、其他方案继续跟踪、
  同轮同合约共用报价、两根连续反向收盘、旧报价不补记、异常对照隔离、重启恢复和独立配对统计。
- −30% 评分实验覆盖看涨和看跌、80 分过关、40 分退出、缺线、突破失效、时间不足、
  数量不足、跳价、宽价差、标的先失效及重复快照。原始 −30% 与重评 −30% 另做直接配对。
  历史 73 笔分钟采样无重评触发。完整高低价 65 笔中仅一例盘中触及，缺双边盘口，未推算成交。
- 旧样本 73 笔按当时的退出代码做分钟回放。上一版 27 笔毛额为正，毛额 +$8，最差单笔 −$100，
  每侧按金额 1% 外加每张 $1 加压后 −$853.34。该批样本未应用线上冷却及每日限制。
- 扩展回放覆盖相对量过滤、真实可用行权价、估算佣金、缺价处理和退出后冷却。
  单独验证 −30% 与两根收盘失效的先触发退出规则。
  区间突破 18 个交易日，新方案 22/53 笔扣佣为正，19 笔缺价。与 20% 相比，
  共有样本的改善仅来自一笔。分钟成交价无法验证双边深度、实时价差和每 8 秒的退出路径。
- 同合约、同时刻、报价和目标失效条件一致时只发一张提醒。不同触发分别发卡。
  核对共享链接、重启去重、每套策略的独立跟踪与两张收盘复盘卡。
- 按首次卖一和最终买一复算百分比及上涨比例，不以加仓均价替换。仅计入已送达且报价完整的信号。
  持平计入分母，漏发、跳过和未定价均排除，分母为零显示「—」。

## 2026-12-14 · 双策略共用管理员内测频道 · 历史模拟版本

- 全量 664 项通过，包含 FLOW 240 项。变更的 Python 文件通过 Ruff 检查。
- 本机已开启 FLOW 主开关及 `FEATURE_FLOW_TREND_ENABLED=true`。重启后七个频道通过预检，
  `event=flow_trend_ready` 确认 `delivery=channels mode=paper`。
- 回归范围包括双策略共用报价、双边报价有效期、独立盈亏、缺价退出、重启回执去重、
  历史私信不重发及已退役频道任务不启动。
- 已核验三个目标频道仅服务器所有者、Manager 和机器人可见。频道不可用时不发送私信，不改投会员频道。
- 盘后曾确认 8 个标的共 16 个候选合约。当时尚未在盘中核验「指数与黄金」和「个股期权」
  的实际进出场报价、发卡与离场更新，以及「交易战绩」的两张独立汇总卡。

## 2026-10-08 · 历史记录

## Summary

- Full pytest suite: PASS — 396 collected / passed、0 failed、0 skipped
- Ruff: PASS
- Python compileall: PASS
- Moomoo 8070 Margin Activity Mirror: CODE / MIGRATION / REAL READ GATE PASS — OpenD 当前只发现一个
  `REAL + FUTUCA + MARGIN` 账户，因此只读锁定该保证金账户，并排除 REAL CASH、TFSA 与
  SIMULATE MARGIN；真实读取账户状态、持仓、当日订单与成交均通过。初始化基线为 1 个账户、
  1 个持仓、60 个订单、62 个成交，待发布历史事件为 0，避免首次上线重放刷屏。若未来出现第二个
  REAL FUTUCA MARGIN 账户，服务会 fail closed，不会猜测账户。
- Moomoo Activity Mirror Discord runtime: PASS — `💰・真实账户记录` 已创建并写入 Guild 配置，
  AXIS BOT 仅在该私密频道获得 View Channel、Send Messages、Read Message History；真实
  reconciliation loop 正常更新，2026-10-07 收盘汇总已成功发布，包含 62 笔成交、1 项持仓及
  账户总资产、现金和购买力。频道输出使用遮罩账户标识，不公开 OpenD 内部账户 ID。
- Moomoo Activity compact cards: PASS — 仅真实 fill 发布；买入、部分卖出、清仓分类，期权代码
  中文可读格式、成本收益、卖出仓位比例、清仓累计收益、前一交易日账户资产比较均有覆盖；
  submitted/cancelled/rejected 订单状态不再发送 Discord 消息。
- Moomoo Activity AXIS embeds: PASS — 标题、收益视觉层级、仓位字段和收盘汇总分页均有覆盖。
- SPY 0DTE Desk: RETIRED — Cog、Scheduler、Slash command、Blueprint channel and runtime configuration
  removed; it no longer performs five-minute Moomoo option-chain/K-line reads.
- Signal Entry Quote Gate: PASS — explicit price comparison, lower-price selection, quote-only fill,
  25% deviation fallback, unavailable-quote fallback, audit payload and automatic READY queue are
  covered. Only complete Short-Term / Simple Swing ENTRY drafts can auto-publish.
- Static type checker: NOT CONFIGURED
- Core Gate A automated checks: PASS
- Analysis Gate B automated checks: PASS
- Analysis chart-source schema width / migration: PASS
- Database verifier: PASS
- Discord runtime verifier: PARTIAL — SPY 0DTE channel/command retirement checks pass. Five
  pre-existing Manager permission drifts remain (`card_testing_view`, `join_review_send`,
  `moomoo_trading_view`, `results_review_send`, `system_alerts_view`); this change did not mutate
  unrelated permissions.
- Discord Blueprint dry-run: `REUSE=33 / CREATE=0 / UPDATE=1 / BLOCK=0`; the sole pending update
  removes disallowed server-level `administrator` / `manage_roles` permissions from Manager.
- Moomoo production market-data migration: PASS — actual OpenD capability/entitlement gate、8-ticker
  Stock Analyst、5-ticker GEX、BID/MID/LAST tracking adapter、empty Massive key full Bot startup、
  real Discord Stock/GEX card rendering、Ruff、compileall、database verifier、Discord runtime verifier
  and Blueprint dry-run all passed.
- Moomoo capability evidence: SDK/OpenD 10.11.7108；SPY/NVDA stock snapshots + Daily/1m/5m；SPY option
  bid/ask/last/volume/OI/IV/delta/gamma/timestamp；OPRA best bid/ask；no additional option package
  required. SPX chain/snapshot work but underlying snapshot is unsupported and fails closed as
  `SPX_PROVIDER_UNSUPPORTED` without SPY proxy.
- AXIS Multi-Agent Research focused regression: PASS — functional SPY / QQQ / NVDA / TSLA /
  AAPL fixtures、permission、frozen-pack debate、partial/minimum coverage、deterministic confidence、
  numeric integrity、prompt injection、cache/single-flight/policy invalidation、1/3/5 outcome framework、
  point-in-time memory、Member Lounge gate、共享卡片 controls、30/60 秒 cooldown 与 no
  Trade/TradeDraft side effects。
- Research config/runtime: PASS — `MEMBER_LOUNGE`、Stock/GEX internal reuse、standalone Stock/GEX
  commands disabled、broker execution false。
- Research live Moomoo auxiliary smoke: PASS — MSTR Fundamentals 0.75 coverage、News 1.0、Analyst
  Consensus 1.0，三项均 AVAILABLE；没有请求或记录 Secret，也没有虚构缺失数据。
- Research Chinese/numeric integrity smoke: PASS — MSTR 5/5 components AVAILABLE、7/7 LLM calls、
  final risks 为简体中文；最新持久化 view 不含 `[未提供数值]`。来源文字 `2026 Q2` / `$132.50`
  provenance 与未验证数字整项省略均有自动化覆盖。
- Discord Blueprint v6 中文命名与 `📣・人工喊单`：PASS — Guild `1543309921066684567`，
  `REUSE=33 / CREATE=0 / UPDATE=0 / BLOCK=0`；Member / Manager 可见可发言，公开用户与
  Newcomer 不可见。
- Analysis Fusion verifier: PASS
- Analysis Pilot-style 日 K Prediction Chart：PASS — 真实 Daily OHLC、HLX 25 / 90
  High-Low EMA、Mentor-first 关键位、白色单一预测路径、缺失 OHLC 时拒绝合成蜡烛
- Stripe Test setup verifier: HISTORICAL PASS / NOT RERUN AFTER KEY ROTATION REQUIREMENT
- Stripe Test external E2E verifier: HISTORICAL PASS / NOT RERUN AFTER KEY ROTATION REQUIREMENT
- Stripe dual-environment / kill switch / livemode / pricing / reconciliation regression: PASS
- Stripe Live readiness verifier: PASS — 0 blockers / payments enabled
- AXIS website build/tests: PASS — 4 passed；ESLint 0 errors
- Daily Results Review regression: PASS
- Soft Open Reset database / Discord verification: PASS
- Short-Term / Massive real E2E: PARTIAL — live SPXW quote PASS；真实 TP / internal Expiry E2E PENDING
- Simple Tracked Swing: CODE / MIGRATION TEST PASS；真实 Discord / Massive E2E PENDING
- Swing V2 post-deploy runtime: PASS — Bot running、runtime hash match、Discord verifier PASS、
  Legacy Swing 未误注册（new Swing tracking tables remain 0 before first Simple Swing）
- GEX Explorer V7 Member Lounge: LIVE / AUTOMATED + RUNTIME PASS — 严格 `gex TICKER` parser、
  Member/Manager/Owner access、exact Guild/channel gate、真实回复 listener、Owner 卡片测试
  维护入口、Moomoo production 数据、cache/single-flight/limits/audit 均通过；deployed
  runtime 为 `MEMBER_LOUNGE`，Discord verifier PASS。
- GEX Live symbols: SPY / QQQ / NVDA / TSLA / AAPL PASS（各 10 valid expirations）；SPX
  `GEX_SPX_UNSUPPORTED`（当前 Massive entitlement blocker，未 fallback SPY）。
- GEX V3 RDDT Massive-primary / Moomoo-shadow evidence: PASS — Massive 10 valid expirations /
  338 option contracts / 240 genuine 1-minute RTH bars；Moomoo shadow comparison does not select
  public output；1800x1125 balanced PNG rendered and visually reviewed。
- GEX V3 AVGO real comparison: PASS — Massive 10 valid expirations / 654 option contracts /
  240 one-minute RTH bars；Moomoo shadow 240 bars / 240 overlapping timestamps；latest common-close
  difference `0.0545%`、timestamp difference `0s`；Call Wall / Put Wall / 0 Gamma 全部显示。
- GEX V4 tiered levels / V5 volume-flow evidence: historical PASS — 原 Gross Wall
  压力/支撑展示语义已由 V6 Net Magnet / Acceleration 取代；Massive 5 分钟正式源与 Moomoo
  shadow 边界保持不变。
- GEX V6 Net Magnet / Acceleration: PASS — AVGO Massive 78 根 5 分钟 K 线、10 valid
  expirations、654 contracts；上方正 Net GEX 磁吸 370 / 357.5、下方磁吸 355 / 332.5、
  负 Net GEX 加速区独立计算，0 Gamma 359.79。Gross Call Wall 360 / Put Wall 355 只作
  参考；自动验证 `magnets_do_not_overlap_acceleration=true`。新增回归覆盖 Gross Call Wall
  位于负 Net GEX 执行价时不得被标为磁吸。
- GEX V7 Professional Ladder: PASS — HOOD / SPY 各 10 valid expirations、78 根 Massive
  5 分钟 K 线、484 / 2134 张期权合约；shared classifier、Gamma Node、单一 Magnet、
  主要/次要支撑压力、Flip、Gross Wall separation、真实 strike 和 Net reconciliation PASS。
  1800×1600 纵向 PNG 已视觉复核，显示连续 19 行 Strike、5 expiry、TOTAL、SPOT、正/负
  GEX robust heatmap 与缺失 `—`；Moomoo shadow 78/78 overlap，未选择正式输出。
- GEX V7 Discord Live smoke: PASS — 新 runtime 已安装并运行；HOOD 真实 Massive → shared
  classifier → 1800×1600 PNG → `🧪・卡片测试` 消息 `1545703467908206655` 成功。
- AXIS Stock Analyst Member Lounge: LIVE / AUTOMATED + RUNTIME PASS — Cosmos v0.1 parity、
  Massive 8-ticker read-only、deterministic card/chart、Member/Manager/Owner permissions、30 秒
  user cooldown、60 秒 ticker cooldown、Manager/Owner bypass、cache/single-flight/provider limit、
  stale/closed label 与 no-side-effect boundary 均通过。
- Stock Analyst real Massive closed-market verification: PASS — SPY、QQQ、NVDA、TSLA、AAPL、
  META、PLTR、AMD 各 380 Daily sessions；冷请求约 290–920ms，SPY cache hit 约 4ms。
- Stock Analyst Discord runtime / chart: PASS — Bot running，Guild `/stock` command verified，
  runtime 为 `MEMBER_LOUNGE`；
  真实 SPY 1900×1160 Daily PNG 已视觉复核；不存在的 Massive symbol 正确返回
  `AXIS_STOCK_SYMBOL_NOT_FOUND`，未暴露 traceback。
- AXIS website GEX V7: build PASS、4/4 tests、ESLint 0 errors / 1 existing `<img>` warning；
  Sites Secret Store 已确认存在 `MASSIVE_API_KEY`，精确构建已保存为 Site Version 6；本轮未
  在缺少单独发布指令时替换现有公开 deployment。

## Commands executed

- .venv/bin/ruff check app tests scripts
- .venv/bin/python -m compileall -q app scripts
- .venv/bin/pytest -q
- .venv/bin/python scripts/verify_gex_explorer.py
- .venv/bin/python scripts/verify_stock_analyst.py
- .venv/bin/python scripts/verify_moomoo_discord_cards.py
- .venv/bin/python scripts/verify_database.py
- .venv/bin/python scripts/verify_analysis_fusion.py
- .venv/bin/python scripts/verify_discord_runtime.py
- .venv/bin/python scripts/verify_personal_execution.py
- .venv/bin/python scripts/verify_stripe_test_setup.py
- .venv/bin/python scripts/verify_stripe_test_e2e.py
- .venv/bin/python scripts/verify_stripe_live_readiness.py
- .venv/bin/python scripts/reconcile_stripe_memberships.py --dry-run
- website: npm test
- website: npm run lint
- .venv/bin/python scripts/bootstrap_discord.py（read-only dry-run）

没有在 pyproject.toml 或 CI 配置中发现 mypy / pyright，因此没有把未运行的 type check 标记为 PASS。

## Automated coverage

Core / Discord:

- Blueprint 精确结构、权限矩阵、unknown-resource safety、受控 rename 和 Bootstrap 幂等。
- Persistent View、Manager 控制面板、Message ID marker 和 Bot restart recovery。
- Public / Member / Manager / Owner / Bot persona。
- GENERAL Guide、Owner test commands 和 Public Identity Policy。
- Mentor Control 顶层按钮精简、详情 Edit / Delete、删除二次确认、未使用 Mentor 物理删除、
  关联 Trade 历史阻止和 `MENTOR_DELETED` Audit。
- Member Control searchable User Select、选择后详情按钮、会员开始/到期字段和 Member Role 展示。
- Stripe 首次付款 / Monthly 续费提醒、duplicate 与 subscription-create invoice 去重、金额展示，
  以及提醒后替换旧面板并持久化最新 `AXIS Member Control` Message ID。

Signal / Trade:

- Text、image、multi-image、Discord forward、真实文件签名和拒绝输入审计。
- Structured Output、router、invocation trace、missing fields 和 failure draft。
- 新建 ENTRY 使用已验证合约的一次 Moomoo 期权快照：输入价和当前价取较低者，完全缺价时使用
  当前价；报价失败保留可编辑草稿；内部保存输入价、当前价、最终价、偏差、price source 和时间戳。
- 到期日确定性分类：0DTE / AUTO_NEAREST / 七个日历日内为 Short-Term，一个日历月及以上为
  LEAPS，中间区间为 Swing；覆盖边界日、类别覆盖、Swing mode 与低置信 warning 清理。
- S-00001 / A-00001 counter、Category/Mentor/Trade select、modal edit 和并发版本。
- Swing / LEAPS 分区编辑向导、订单类型与仓位下拉、单字段输入、加仓必填项和中文缺失提示。
- LEAPS 持仓 optional：下拉允许留空，新入场默认 1/8，已有订单更新保留当前持仓，关闭操作
  自动归零；Review、批准与 Publication fallback 一致。
- Publication claim / retry / finalize、单 Draft 单 Event 和 Public DTO 防泄漏。
- Swing / LEAPS Entry / Add / TP / SL / Runner / Close、category-scoped Active View 和
  weighted Results。
- SWING / LEAPS ENTRY 新中文卡；所有 `P-*` publication reference 隐藏，只显示正式订单号。
- Mentor-first / AXIS-fill-missing 正股点位、真实 K 线、确定性 PNG、Fib 0.618 和
  Discord image attachment。
- 完整会员卡 review、点位编辑、编辑后图片重建、PT 方向递进和 Active View 持仓成本。

Short-Term:

- 简化 Review、无 Mentor/position、ST 编号和 Massive provider abstraction。
- Massive MarketTrackingService、新订单固定 TP1–TP41（10%、20%、50% 起每 25 个百分点至
  1000%）与单次触发。
- 可恢复的单合约 stale / unavailable / outlier / not-found 不触发系统级 ERROR，保存连续错误与
  精确错误码；新有效报价自动清零。认证等 provider 故障仍向上抛出并显示准确错误码。
- ST_TRACKING_V2 / V3 / V4 policy-version isolation；在途旧订单不会切换到新点位。
- High / Low Watermark、Fast Momentum Reversal、Overnight Tracking、Expiry-only Tracking 和
  policy version；Momentum TP 不推进固定编号。
- 验证任意回撤与隔夜跳空均不触发 SL / 保本 / trailing stop；合约到期只在后台幂等结束
  Tracking 并进入 Results / Audit，不向 Short-Term 频道发卡。
- LOTTO 默认 false、三类 Review toggle、编辑/Category/发布持久化与 public display。
- Short-Term ER 默认 false、明确 `ER` 输入预选、独立 Review toggle、ER + LOTTO 组合显示、
  Draft / Trade 持久化、TP 卡与 Daily Results 传递；ER 不改变追踪或收益逻辑。
- Short-Term 无 Active Button / Daily Summary；Swing / LEAPS「查看当前持仓订单」与 Summary。
- Swing / LEAPS Summary 只接受 Moomoo 目标交易日、不晚于 16:15 ET 的期权 session 最后一笔
  有效成交价，不接受盘后成交、其他日期旧报价或普通盘中实时价；
  支持 `PAGE n / total` 分页且不截断订单。Swing 活动订单显示历史最高 TP；LEAPS 改为显示
  入场以来的“最高收益”；Massive 真实 High 正规化、入场/成本边界和历史快照降级均有覆盖。
  两者均显示当日收盘收益/收盘价与成本并隐藏仓位比例。
- 极简 Daily Results 使用从入场到到期/停止追踪期间的 lifetime high；覆盖历史高点高于当日
  High 的跨日场景、ST 订单号升序、Ticker、到期日、合约代码和幂等。
- Short-Term Results New-High Suppression：相同订单只有 lifetime high 严格超过此前已发布最佳
  值才进入下一轮 Review；相同或更低值被抑制，新订单首次仍正常显示。

Simple Tracked Swing:

- Simple Entry 无 Mentor/Position/ADD/SL/Runner/chart，Category 切换和显式到期日校验。
- 与 Short-Term 共享同一个 active fixed-TP policy source，同时验证 Swing 没有 protection 或
  Momentum；policy version、TP event、High/Low Watermark 和跨日状态幂等。
- `close SW-XXXX`、完整合约与 optional `@price` parser；零/多匹配阻塞和 Dropdown 路径。
- Entry publication → tracker → verified high → Manager Close → tracker stop → lifetime-high final
  result 的端到端集成；Close 卡区分 lifetime High 与平仓收益，Results 不被 Close Reference 替代。
- Active View 精简字段且 Swing 不暴露仓位、forced refresh fallback、daily snapshot、expiry、
  restart reconciliation 和 Legacy Swing isolation。
- Simple / Legacy Swing 合并成单张 Active View、统一字段与 SW 编号排序；Legacy 使用只读实时
  quote / snapshot fallback，但不会创建 `swing_tracking` 记录。

Daily Results Review:

- 实际 Market Close + delay 与 Early Close；Public Publish 时间固定为可配置 `16:15 ET`。
- 一个 Trading Date 一个 Draft；默认包含当天停止及仍在追踪的全部 Short-Term 和已关闭的
  Swing / LEAPS。
- Short-Term、Swing、LEAPS 展示规则与 LOTTO；Short-Term ER / ER + LOTTO 标签。
- Exclude with Reason / Re-Include 不删除 Trade 或 Event history。
- Display Edit 不修改 Trade；Correct Result、Public Correction 与 actor/before/after Audit。
- Preview、Publish Now、Scheduled Publish 去重、restart-safe claim 与不可变 Final Snapshot。
- Swing / LEAPS Daily Summary 不受 Exclude 影响；Short-Term 仍无 Daily Summary。

Membership / Stripe:

- Newcomer Application、PENDING/FLAGGED/APPROVED/REJECTED、答案与两项 agreement 持久化、
  duplicate protection 和 permanent Approval。
- 首次审批自动 Free Trial、Day Pass、Monthly、Gift、Manual Extension、多 Entitlement 与 Role
  reconciliation；Approval 后中断的 Trial 创建可由 reconciliation 幂等恢复。
- Free Trial 严格 3 XNYS Trading Days：周末/美国市场休市日不计入、批准时通过
  TradingCalendarService 固化首末交易日与 expiry、终身一次、默认无 DM、无 Stripe / Card /
  Auto Renewal。
- Day Pass 保持 1 XNYS Trading Day；Trial 有效时阻止 Day Pass checkout，但允许 Monthly。
- Welcome 与完整申请/审核流程为中文，唯一 onboarding CTA 为 `申请加入 AXIS`；来源、兴趣、
  推荐人、两份协议、提交结果与 Manager 审核按钮中文化，内部状态码不变；旧 Apply /
  Start Trial / Membership CTA 均不存在。
- Newcomer 只能只读 welcome/results/member-wins；所有其他 Blueprint channel 显式 DENY。
- Approved / expired / renamed / active Monthly / never-approved / rejected rejoin 场景与 Trial permanent
  history、database unique、Role sync failure、checkout fail-closed 均有覆盖。
- Risk Scanner 七项规则、protected identity normalization、持久去重、非自动决定和 aggregate health。
- Checkout / Portal、webhook signature、dedup、Price snapshot / Grandfathering。
- renewal、failure、cancel-at-period-end、PAST_DUE 与 provider event ordering。
- Test / Live config fallback rejection、environment-scoped Price/Entitlement/Session/Event。
- `PAYMENTS_ENABLED=false` 阻止 Checkout 但不改变已签名 webhook lifecycle；`livemode` mismatch
  在 event reservation 前拒绝。
- immutable V2 create/switch/rollback、既有 V1 grandfathering 和 reconciliation safe repair。
- final-period `invoice.paid` 不清除已预约的 cancel-at-period-end。

Analysis:

- Signal / Analysis queue 隔离、四类 Analysis、text/image/multi-image 和 strict schema。
- Mentor select、关键点位逐项下拉编辑/新增/删除、edit、rewrite、archive-only、
  archive+publish、delete 和 publication retry。
- Raw / Mentor / Stock Analyst / Final Fused / Public Snapshot traceability。
- Mentor-first / fill-missing、provenance、conflict、scenario gate 和 safe fallback。
- Pilot-style 确定性 Prediction Chart、Manager 点位重建、无未来 K 线、source image 不转发和
  renderer failure isolation；使用已保存的 RDDT 82 根真实日 K 完成 1600×900 视觉复核。
- Analysis 与独立 GEX surface 保持隔离。

GEX Explorer V7 Member Lounge:

- `gex TICKER` 严格文本入口与 `/gex`、Ticker normalization、SPX 独立映射、普通聊天 no-trigger。
- Member/Manager/Owner + 会员交流 authorization、wrong-channel / Newcomer denial；Owner
  卡片测试维护入口保留。
- 10 valid expirations、0DTE / Near-Term、empty/incomplete/partial skip、minimum coverage fail-close。
- Option Volume × Gamma、独立 OI × Gamma、IV fallback、Net GEX、五级 Regime、Gamma Flip、
  Gamma Node、single Magnet、shared major/minor support/resistance 与 acceleration classifier。
- Deterministic 1800×1600 Chinese vertical composite；top summary、real 5-minute K-line、
  continuous actual-strike × expiration ladder、0DTE、TOTAL、Role、spot row、robust heat colors。
- Production Moomoo GEX surface or Moomoo minute failure is fail-closed；Massive remains an explicit
  dormant rollback adapter only；no synthetic candle fallback；PNG dimension tests PASS。
- ticker+policy+provider cache、single-flight、user cooldown、guild limit 与全部 GEX Audit event。
- 普通会员 30 秒 per-user cooldown、同 ticker 60 秒 Guild cooldown、Manager / Owner bypass；
  cooldown 与 60 秒 data cache、8 fresh requests/minute provider guard 分层验证。
- GEX 查询后 Trade count 保持 0 的 isolation test；不创建 Signal/Result/Analysis/Tracking/Moomoo。
- 真实 cold request `1627ms`；同进程 cache hit `2ms`。

Operations / Security:

- Backup 命令不在 argv 泄露密码、Docker context 排除 .env。
- System Alert dedup、occurrence count、RECOVERY 和再次告警。
- Config-reference 与 config 一致、Secret-safe error/log boundaries。

## Live verifier evidence

Database:

- revision=20260910_0032
- source_messages=113
- trade_drafts=111
- trades=88
- trade_events=87
- trade_publications=87
- analysis_drafts=2
- mentor_analyses=1
- analysis_publications=1
- market_quote_snapshots=40
- daily_results_reviews=7
- daily_results_items=126
- membership_entitlements=19
- membership_trials=12
- newcomer_profiles=18
- access_applications=12
- newcomer_risk_flags=16
- membership_prices=6
- payment_events=0
- system_alerts=6
- swing_tracking=14 / swing_tracking_events=50 / swing_daily_snapshots=45
- personal execution settings / positions / orders / fills / events / snapshots / summaries 均为 0；
  DRY_RUN 没有创建假成交或假持仓。

Feature flags:

- FEATURE_ANALYSIS_ENABLED=true
- FEATURE_AXIS_STOCK_ANALYST_ENABLED=true
- FEATURE_DAILY_SUMMARY_ENABLED=true
- FEATURE_SHORT_TERM_TRACKING_ENABLED=true
- FEATURE_LAB_ENABLED=false
- FEATURE_MODEL_AB_ENABLED=false
- FEATURE_MOOMOO_ENABLED=false
- FEATURE_PERSONAL_EXECUTION_ENABLED=false
- RESULTS_REVIEW_ENABLED=true
- GEX_EXPLORER_ENABLED=true / GEX_EXPLORER_MODE=MEMBER_LOUNGE（Owner approved and deployed 2026-09-05）
- STOCK_ANALYST_ENABLED=true / STOCK_ANALYST_MODE=MEMBER_LOUNGE（Owner directed and deployed 2026-09-05）

Discord:

- discord_runtime=PASS
- GEX Member Lounge runtime 已部署并通过 verifier；上线没有创建、删除、重命名或移动 Discord 资源；现有会员交流
  权限继续由 Blueprint 与 runtime verifier 管理。
- `⬛・公共区域` position 0、`👋・欢迎` position 0；runtime verifier 确认它是第一个公共入口，
  会员 Category 对 `@everyone` 隐藏。
- Welcome 持久卡片为纯中文审批制文案并显示 3 个美国股票市场交易日完整会员体验、无需信用卡、
  不会自动续费、中文风险与安全提示，唯一按钮为 `申请加入 AXIS`。
- Membership 卡片不再提供直接 Free Trial；Day Pass / Monthly checkout 在服务层要求 permanent
  Approval + completed Role sync，Newcomer 无法通过旧 URL / component 绕过。
- Member Wins 最新权限：`@everyone` view/send/attach，内容不计入官方 AXIS Results。
- personas=public, newcomer, member, manager, owner, bot
- GENERAL guides=idempotent
- non-admin visible AXIS command=`/research`；独立 `/gex`、`/stock` 已移除，其余 12 个 `test-*` commands 保持
  Administrator default permission + Owner runtime gate。GEX 与 Stock smoke card 均已在
  卡片测试发送成功。

Analysis Fusion:

- draft_layers=8/8
- archive_layers=4/4
- 当前历史归档 indicators/scenarios/path_points 均为 0；结构与回归测试 PASS，但仍需新的真实
  Mentor Fusion / Chart UX 验收。

Stripe Test（Pre-Soft-Open historical acceptance evidence）：

- setup=PASS
- Product=AXIS Membership
- Day Pass=USD 9.99 one-time
- Monthly=USD 99.99 monthly auto-renew
- local webhook=LISTENING
- external E2E=PASS
- Day Pass entitlement 曾达到 ACTIVE。
- Monthly entitlement 曾达到 ACTIVE，auto-renew=ENABLED，invoice.paid=PROCESSED。
- Discord Member Role E2E 曾为 PRESENT。
- Soft Open Reset 已清除这些 Stripe Test membership / payment records；当前数据库不再把它们
  视为 Production entitlement。Stripe Test 配置本身保留；当前运行环境已切换为 Live。
- 当前 Test / Live 新购 Monthly 已切换为 V2 USD 149.99；以上 USD 99.99 为 V1 历史验收证据，
  既有订阅不自动迁移。
- 2026-08-31 只读 Dashboard 审计后，Test key 按暴露处理；外部 Test verifier 未重跑，
  `STRIPE_ENABLED=false` 且 Test listener 已禁用，等待轮换。

Stripe Live readiness（2026-08-31）：

- account activation / KYC / payout bank = PASS
- Live Product / Day Pass Price / Monthly Price = PASS
- public HTTPS webhook / signing secret / private relay = PASS
- Customer Portal / support / privacy / statement descriptor / customer-facing name = PASS
- `STRIPE_MODE=live`、`STRIPE_ENABLED=true`、`PAYMENTS_ENABLED=true`
- Live blocker count=0；Live reconciliation dry-run clean（provider=0 / local=0 / repairs=0）。
- `axisdesk.fyi` webhook unsigned request=401、relay unauthenticated=401、authorized relay=200、
  payment success page=200。
- Bot service running，Stripe Live subscriptions list request=HTTP 200。
- 未进行或伪造 Live payment；第一笔真实付款、Entitlement 和 Role E2E 仍待 Owner 验收。

Schema drift check：

- 本次 Stripe Price / Entitlement / Session / Payment Event schema 与 ORM 已一致。
- Alembic 仍报告两个早于本次工作的 constraint-name-only baseline drift：
  `membership_acknowledgements` 与 `short_term_tracking`；约束逻辑存在，未在 Stripe 任务中改动。

Swing V2 migration evidence（2026-09-03）：

- before revision=`20260902_0028`
- after revision=`20260903_0029`
- pre-migration Swing=5，Active Legacy Swing=4
- post-migration classification=`LEGACY_SWING ACTIVE:4 / CLOSED:1`
- `swing_tracking`、`swing_tracking_events`、`swing_daily_snapshots` 已创建；Production Simple Swing=0
- offline SQL dry-run 与 post-migration read-only verification PASS；无删除、重编号或历史重写

## Explicit failed / pending Live gate

Short-Term verifier evidence after the verified-contract deployment:

- short_term_tracking=23
- short_term_tracking_events=116
- short_term_daily_snapshots=31
- active_tracking=17
- verified-contract mismatches=0
- active rows without any quote=0
- active rows with a current data-quality error=1 (`ST-0023 · MASSIVE_QUOTE_STALE`)
- live SL_ALERT events=0；Short-Term SL 已移除，未发布的 legacy SL event 会自动抑制

`ST-0022 · SPX 09/01 7625P` 已从错误重建的 `O:SPX...` 修复为 Review 验证的
`O:SPXW260901P07625000`，部署后实时 MID 报价、TP 和 Daily Snapshot 已更新。漏追踪窗口使用
Massive 历史 MID 按分钟核验：最高 `$5.55` 已由实时轮询重新记录，最低 `$2.175 / -19.44%`
已回补至 Low Watermark 与当日 Snapshot。Short-Term 不再生成 -50% / breakeven SL Card；
Discord Live E2E 只保留真实固定 TP 与 Momentum TP；到期只验收内部 Tracking / Results。

## Warnings

- discord.py 间接依赖 audioop，Python 3.13 将移除该模块。
- discord.ui modal 的 label API 有 deprecation warning；当前不影响 345 项测试结果。

## Owner Personal Moomoo DRY_RUN evidence（2026-09-04）

- Policy / budget / opening guard / risk ladder / publication idempotency / adapter safety automated tests: PASS。
- Safety gate: PASS；mode=`DRY_RUN`，broker writes=`DISABLED`。
- Discord runtime: PASS；`💹・交易控制` 仅 Owner 与 Bot 可见。
- Database revision=`20260904_0031`；新增执行表全部为空。
- OpenD connectivity: BLOCKED — `127.0.0.1:11111` 未监听；未伪造账户、订单、成交或持仓验证。
- 因外部 E2E 未完成，feature、DRY_RUN accepted gate、REAL environment 与 LIVE write gate 均未启用。
