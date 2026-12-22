# AXIS 个人交易执行维护手册

**2026 年 12 月 22 日 · 5/3/1 前台策略 · 真实账户只读验收中**

日常操作请看[个人交易控制使用说明](AXIS_PERSONAL_TRADING_GUIDE.md)。订单、仓位、风控及旧版短线和波段规则见[当前规格](../../current/09_OWNER_PERSONAL_MOOMOO_EXECUTION_SPEC.md)。本手册只适用于服务器所有者的个人账户。

## 当前验收记录

| 检查项 | 已取得的证据 | 适用边界 |
| --- | --- | --- |
| 真实账户 | OpenD 只读账户、持仓、委托和逐笔成交对账通过 | 尚未向真实账户提交或撤销委托 |
| 旧版生产拦截 | 曾因已有手动仓触发 `FLOW_ACCOUNT_NOT_FLAT` | 此记录只适用于旧版。当前允许手动持有其他合约，不接管手动仓。 |
| 生产通过路径 | **待验收** | 等待无持仓或委托冲突、满足全部条件的自然信号，核对本地只读记录与券商零写入 |
| 独立模拟账户 | 本机脚本完成一张期权的买入与卖出，持仓 0 → 1 → 0 | 以模拟委托累计成交和持仓核实，未使用真实资金 |
| 交易五动作 | 离线券商替身覆盖开仓、加仓、两次止盈、离场 | 未在券商模拟盘连续执行全部五个动作 |
| 私密面板 | 电脑端和所有者手机端均已验证刷新对账 | 暂停开仓和暂停管理在电脑端已验证重启保持，演练后已复位 |
| 恢复演练 | PostgreSQL 备份已独立恢复，已验证迁移回退和告警重启恢复 | 回退仅适用于数据兼容的版本 |
| 实盘 | **尚未启用** | 完成验收后仍须单独决策和授权 |

## 运行配置与账户隔离

下列为当前运行方式。仓库初始默认关闭个人执行，模式默认为 `DRY_RUN + SIMULATE`。核查实际运行目录的 `.env`，不要用仓库默认值推断生产状态。Discord 结构变更开关 `DRY_RUN` 与个人执行模式分别生效。

```dotenv
FEATURE_PERSONAL_EXECUTION_ENABLED=true
FEATURE_PERSONAL_FLOW_531_ENABLED=true
FEATURE_FLOW_SIMULATION_ENABLED=true
FEATURE_FLOW_TREND_ENABLED=true
FEATURE_MOOMOO_ACTIVITY_MIRROR_ENABLED=true
PERSONAL_EXECUTION_MODE=DRY_RUN
PERSONAL_BROKER_ENV=REAL
PERSONAL_AUTO_TRADING_ENABLED=false
PERSONAL_DRY_RUN_VALIDATED=false
```

1. 核对 `pyproject.toml` 固定的 SDK 版本。所有者在本机手动登录 OpenD，核对配置的网关地址与端口。只读验收无需交易解锁。程序不调用 `unlock_trade`，不保存交易密码。
2. `DISCORD_OWNER_USER_ID` 必须与服务器所有者一致。`💹・交易控制` 和 `💰・真实账户记录` 只允许所有者和机器人访问。复核其他角色是否拥有可绕过频道限制的管理员权限。检查前台信号来源权限，权限异常时先停止个人流程。
3. 只在运行环境的 `.env` 配置 `MOOMOO_ACC_ID`、`MOOMOO_SECURITY_FIRM` 和独立的 `MOOMOO_SIMULATE_ACC_ID`。真实和模拟账户不得相同。禁止把实际标识、凭据、原始回包或余额放进日志、工单、聊天、文档或 Git。
4. `Settings.personal_broker_account_id` 按环境选取账户。每次复核指定账户、环境、有效状态 `ACTIVE`、美股权限、非主账户及券商机构。禁止自动猜测账户。真实账户要求币种为美元。模拟端允许机构字段为 `N/A`，美元金额不可确认时保留缺失，禁止按零或其他币种计算预算。
5. 切换模式或账户环境会清除旧账户引用及对账时间，关闭自动跟随、自动风控和手动同步，恢复 `OWNER_ONLY` 并同时暂停开仓和管理。重新核实账户及开关，切勿直接沿用演练状态。

### 仓位与关键参数

使用 [OpenD 美元账户字段](https://openapi.moomoo.com/moomoo-api-doc/en/trade/get-funds.html) 的 `us_cash`、`usd_net_cash_power` 与净值核算可用金额，再按委托限价读取[合约的现金可买张数](https://openapi.moomoo.com/moomoo-api-doc/en/trade/get-max-trd-qtys.html) `max_cash_buy`。不使用融资额度。无法验证金额或可买张数时跳过并提示核查。明确资金不足时记录 `FLOW_FUNDS_FAILED`，同一信号不因余额变化而补买。

当前 5/3/1 个人仓位默认档为首笔目标 200 美元、初始上限 300 美元，最多再加仓一次，加仓上限 200 美元。面板另有 500 美元、5%、10%、20% 可选档。比例档分别计算两次额度，所有档位均按实际首笔成交张数的一半向上取整限制加仓。各档规则和操作以[个人交易控制使用说明](AXIS_PERSONAL_TRADING_GUIDE.md)为准。

`20261222_0037` 为个人设置新增 `flow_size_mode`，为买单新增档位和开仓净值快照。回退会移除快照，有在途委托或持仓时不得回退。面板的「当前仓位设置」持续用于之后每一笔新开仓，直到再次修改。已有仓位保留开仓时的档位。核对重启、面板置底和连续新信号后的设置，避免使用信号频道的参考仓位判断个人张数。

| 配置 | 默认值与用途 |
| --- | --- |
| `PERSONAL_RECONCILE_SECONDS` | 每 15 秒对账。手动刷新可复用不足 4 秒的最近成功结果。 |
| `PERSONAL_POSITION_EQUITY_PCT`、`PERSONAL_POSITION_BUDGET_MIN`、`PERSONAL_POSITION_BUDGET_MAX` | 旧版跟随流程的净值比例和预算上下限。核查 5/3/1 仓位时请查看个人控制面板当前档位。 |
| `PERSONAL_ENTRY_MAX_CHASE_PCT`、`PERSONAL_MAX_QUOTE_AGE_SECONDS`、`PERSONAL_MAX_BID_ASK_SPREAD_PCT` | 0.05、15 秒、0.20。5/3/1 买单自事件起另有 15 秒时限。 |
| `PERSONAL_MIN_OPTION_VOLUME`、`PERSONAL_MIN_OPEN_INTEREST` | 可选的成交量与未平仓量下限。 |
| `MOOMOO_ACTIVITY_SUMMARY_TIME_ET` | 默认美东 16:15。通过账户镜像发送真实记录，启用 5/3/1 时跳过旧个人日汇总。 |
| `PERSONAL_SHORT_TERM_ENTRY_TTL_MINUTES`、`PERSONAL_SWING_ENTRY_TTL_MINUTES` | 旧版短线 5 分钟、波段 30 分钟。 |
| `PERSONAL_TRAILING_STOP_PCT`、`PERSONAL_MARKET_OPEN_GUARD_ENABLED`、`PERSONAL_MARKET_OPEN_GUARD_MINUTES` | 旧版移动止损 0.30，开盘保护默认开启 5 分钟。当前 5/3/1 按 `risk30` 管理。 |

## 分开验证三条路径

### 一、离线回归

在项目根目录使用已安装项目依赖的虚拟环境运行。测试使用替身，无需交易解锁。

```bash
.venv/bin/pytest -q tests/test_flow_execution.py tests/test_personal_execution.py \
  tests/test_moomoo_personal_execution.py tests/test_paper_reconciliation.py \
  tests/test_personal_control_privacy.py tests/test_personal_execution_isolation.py \
  tests/test_personal_system_alerts.py
```

修改个人执行逻辑后再运行完整回归。维护历史流程时，另检查 `AUTO / FOLLOW / SKIP`、跟随范围、手动仓导入、开盘保护、重复合约、短线和波段买单过期、波段平仓映射。不要为这些测试打开生产旧入口。

### 二、OpenD 只读检查

```bash
.venv/bin/python scripts/verify_personal_execution.py
```

脚本从项目根目录加载配置。部署使用独立运行目录时，可向异步函数 `verify` 传入 `Settings.load(runtime)` 的结果。检查执行模式、交易开关、连接和账户范围，任何一项不满足时先排查阻断原因。脚本不发送委托。

- 真实账户须返回 `result=READ_ONLY_PASS`、`source=INDIVIDUAL_FILLS` 和 `live_switch=NOT_AUTHORIZED`。逐笔成交查询失败必须中止，严禁改走模拟对账。
- 模拟账户的 `sample=BASELINE_ONLY` 和 `simulation_lifecycle=PENDING` 仅确认读通。即使订单和持仓均为空，也没有完成交易往返验证。

### 三、独立模拟盘往返

**此步骤会向模拟账户发送委托。** 仅在专用、隔离的 `DRY_RUN + SIMULATE` 配置下使用 `scripts/verify_paper_round_trip.py`，显式传入 `--simulate-one-round-trip` 和有效的 SPY 或 QQQ 美股期权代码。保持 `PERSONAL_AUTO_TRADING_ENABLED=false`，锁定不同的真实与模拟账户。不要切换生产机器人配置，也不要把脚本接入启动或定时任务。

- 要求本机网关、交易时段内且距收盘超过 10 分钟。目标合约没有持仓和已有委托。先确认一张买入成交并可卖，再执行一张卖出，最终确认该合约持仓归零。
- 模拟环境不支持逐笔查询时，`PaperReconciler` 核对 `dealt_qty` 和 `dealt_avg_price` 的累计变化与实际持仓增减。成交均价和手续费分开处理。重复采样不重复记账，部分成交后撤单保留已成交数量，状态逆序、关键字段缺失或持仓不符时停止。严禁拼造券商逐笔成交。
- 成功标记为 `paper_lifecycle=PASS source=ORDER_TOTALS_AND_POSITIONS live_switch=NOT_AUTHORIZED`。超时或撤单回执不明确时先核对模拟委托和仓位，禁止盲目重跑。

## 日常巡检和异常处理

- **面板置底**。频道出现新消息后合并刷新，事件批次完成时也会刷新，另有 30 秒周期检查。若末尾已有面板，原地更新。否则发送新面板、提交 `GuildConfig.moomoo_panel_message_id`，再清理机器人自己的旧面板。中断后从最近 100 条消息及已保存的消息标识恢复。若有残留旧卡，只使用当前有效卡。排查权限和 `personal_panel_retire_failed`，不要清空频道。
- **开仓冲突检查**。允许账户手动持有其他合约，策略不接管。目标合约已有持仓、同一账户另有未平策略仓或有在途委托时，阻止新开仓。
- **买入资金检查**。先确定档位和计划张数。若可用资金不足以支付本次开仓或加仓的全部计划，整笔跳过，不缩量。核对仅所有者与机器人可见的 `💰・真实账户记录` 出现「操作失败」提示，只读验收时须标明「未下单」。档位预算不足一张、账户或行情数据缺失应分别记录原因，不能误报为可用资金不足。
- **待验收的合格信号**。确认没有上述冲突、两个暂停均已复位且对账正常。等待自然触发后核对同一信号只有一条 `FLOW_ENTRY`，状态为 `DRY_RUN_VALIDATED`，有 `FLOW_DRY_RUN` 事件。确认券商侧未因此新增委托、成交或持仓。禁止为通过验收而清仓、补单、回放或伪造记录。
- **对账中断**。`MOOMOO_PERSONAL_RECONCILIATION_FAILED` 首次失败告警，对账成功后检查恢复卡，重启后同样检查未恢复告警。`personal_control_delivery_blocked` 表示私密投递受阻，应先修复身份或频道权限。严禁向公共频道转发账户详情。
- **委托不明**。`FLOW_RECONCILIATION_REQUIRED` 或 `FLOW_EXIT_UNFILLED` 需核对券商委托、逐笔成交与剩余可卖量。`CANCELLING_ALL`、`CANCELLING_PART` 仍占用预留，`FILL_CANCELLED` 需人工复核。禁止把字段缺失当作空仓，禁止直接重发或插入虚假成交。纠正需留下可审计事件。
- **恢复数据**。先用 `scripts/backup_database.py` 备份 PostgreSQL，使用 `scripts/restore_database.py` 前确认目标为独立恢复库，并完成服务器和恢复确认。核验记录与约束后再做迁移演练。`20261222_0036` 可在无新用途数据时回退到 `20261212_0035`。已有 `FLOW_*` 委托时保留历史，改用兼容版本，禁止删单强行降级。

## 实盘放行与紧急停用

**本轮未授权实盘。** 单条 `DRY_RUN_VALIDATED`、模拟往返或离线测试通过都不能自动改变 `PERSONAL_DRY_RUN_VALIDATED`。先补齐生产只读成功路径，复核上述验收和未决事项，提交所有者单独决定。

获批后仍须满足以下全部条件。

1. 启动配置要求 `PERSONAL_DRY_RUN_VALIDATED=true`、`PERSONAL_EXECUTION_MODE=LIVE`、`PERSONAL_BROKER_ENV=REAL` 和 `PERSONAL_AUTO_TRADING_ENABLED=true`。`LIVE + SIMULATE` 被禁止。
2. `MOOMOO_ACTIVITY_ENV=REAL`，`MOOMOO_ACTIVITY_ACCOUNT_IDS` 只含同一指定账户，`MOOMOO_ACTIVITY_SECURITY_FIRM` 与个人执行机构一致。所有者本人在 OpenD 手动完成交易解锁。
3. 运行时要求所有者本人更新控制项、最近一次成功对账不足 60 秒、自动风控开启、手动同步关闭且未暂停管理。买入还要求自动跟随开启且未暂停开仓。面板不能绕过启动配置。

出现异常时立即暂停开仓和管理，在券商端核实未完成委托与实际仓位。将运行配置恢复为 `PERSONAL_AUTO_TRADING_ENABLED=false`、`PERSONAL_EXECUTION_MODE=DRY_RUN` 并使其生效。确认已恢复只读，核对在途委托终态及剩余持仓。暂停不会自动平仓，也不会批量撤单。
