# Discord Bootstrap 操作说明

目标 Guild：`1543309921066684567`

## 安全边界

- 默认命令只读取 Guild、Role、Category、Channel 和权限覆盖。
- `.env` 中 `APPLY_CHANGES=false`、`DRY_RUN=true` 时不允许写入。
- dry-run 报告写入本地 `var/discord/dry-run.json`；`var/` 不进入 Git。
- 脚本不删除任何资源，默认不自动改名，也不自动移动保存 ID 所指向的频道。
- 唯一的顺序 reconciliation 是把已登记的 `⬛・公共区域` 与 `👋・欢迎` 置于第一个公共
  位置；不重排其他 AXIS Channel，也不直接编辑任何未登记资源。
- `--allow-axis-renames` 只能重命名 `discord_ids.json` 已登记的 AXIS Role、Category 与 Channel；
  未提供该参数时，名称差异仍会触发 `BLOCK`。
- 已保存 ID 优先；ID 不存在时才按目标 Category 内的完全同名和资源类型恢复。
- 同名重复、同名异类、目标 Guild 不一致、Bot managed Role 名称不一致时立即停止。
- 长期控制面板在数据库阶段创建；Message ID 入库前不创建面板。

## 首次只读盘点与 dry-run

1. 在 Discord Developer Portal 创建或选择 Bot，并把 Bot 邀请到目标服务器。
2. 只在本机仓库根目录 `.env` 填入 `DISCORD_BOT_TOKEN`。不要把 Token 发到聊天。
3. 保持：

   ```text
   DISCORD_GUILD_ID=1543309921066684567
   APPLY_CHANGES=false
   DRY_RUN=true
   ```

4. 执行：

   ```bash
   .venv/bin/python scripts/bootstrap_discord.py
   ```

5. 检查终端摘要与 `var/discord/dry-run.json`。此命令的服务器修改数必须为 `0`。

## 经人工确认后应用

只有 dry-run 中没有 `BLOCK`，且资源清单由 Owner 确认后，才把 `.env` 改为：

```text
APPLY_CHANGES=true
DRY_RUN=false
```

然后使用目标 Guild ID 二次确认：

```bash
.venv/bin/python scripts/bootstrap_discord.py \
  --apply \
  --confirm-guild-id 1543309921066684567
```

完成后立即把 `.env` 恢复为 `APPLY_CHANGES=false`、`DRY_RUN=true`，并再次运行 dry-run。
重复运行不应出现 `CREATE`；非项目资源不得出现在 `UPDATE` 或 `BLOCK` 的目标中。

当前蓝图为 4 个 Category、26 个 Channel。`💰・真实账户记录` 位于会员专区，仅 Owner 与
AXIS BOT 可见。Manager 必须没有服务器级 Administrator 权限，否则即使拒绝其查看频道也能读取历史消息。
`📣・人工喊单` 只对 Member、Manager、Owner 与
AXIS BOT 可见，其中 Member 与 Manager 可以发送普通消息；该频道不挂载任何产品功能。
`📋・战绩审核` 只对 Manager、Owner 与
AXIS BOT 可见；Manager 可以使用 Bot interaction，但不能发送普通消息。`🚨・系统警报` 与
`🧪・卡片测试` 只对 Owner 与 AXIS BOT 可见；Owner 权限通过
`DISCORD_OWNER_USER_ID` 的 user-specific overwrite 实现，Manager 明确 DENY VIEW。
AXIS LAB 仍为 deferred，Bootstrap 不会因本轮功能改动它的现有权限。
新用户入口必须验证 `⬛・公共区域 position=0`、`👋・欢迎 position=0`，同时
`🟢・会员专区` 对 `@everyone` 不可见。

## 品牌命名更新

需要更新已登记的 AXIS Role、Category 或 Channel 名称时，先执行：

```bash
.venv/bin/python scripts/bootstrap_discord.py --allow-axis-renames
```

确认计划只包含预期的 `category_name` 与 `channel_name` 后，再临时开启写入锁并执行：

```bash
.venv/bin/python scripts/bootstrap_discord.py \
  --allow-axis-renames \
  --apply \
  --confirm-guild-id 1543309921066684567
```

完成后仍须恢复只读锁，并使用不带重命名参数的普通 dry-run 验证幂等。

## Bot 最小权限

Bootstrap 至少需要 `View Channels`、`Manage Channels`、`Manage Roles`。完整 MVP 还需要
`Send Messages`、`Manage Messages`、`Read Message History`、`Embed Links`、`Attach Files`
和 `Use Application Commands`。若 Bot 要固定 Member Wins 顶部说明，还需要 Discord 新拆分的
`Pin Messages`。Bot 的 managed Role 必须位于 `Manager` 和 `Member` 上方。

`Manager` Role 不得拥有服务器级 `Administrator` 或 `Manage Roles`；Bootstrap 会在
已匹配的 AXIS `Manager` Role 上移除这两个权限，但不会更改任何非项目 Role。
