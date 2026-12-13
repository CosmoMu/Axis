from __future__ import annotations


def community_welcome_message(user_id: int) -> str:
    return f"🎉 欢迎 <@{user_id}> 加入 AXIS！欢迎在公共交流区和大家打个招呼。"


def member_lounge_welcome_message(
    user_id: int,
    *,
    manual_alerts_channel_id: int,
) -> str:
    return (
        f"✦ 欢迎 <@{user_id}> 正式进入 AXIS 会员交流区。\n"
        "会员权限现已开启。保持独立判断，尊重风险，尊重市场。\n\n"
        f"📣 人工喊单 · <#{manual_alerts_channel_id}>\n"
        "🧠 在本频道使用 `/research` 查询市场研究。"
    )
