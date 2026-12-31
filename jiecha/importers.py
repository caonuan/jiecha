"""多平台官方/开源聊天导出无损归一为 ChatLab v0.0.2 文档（纯标准库，零客户端逆向）。

支持格式：
- ChatLab JSON / JSONL（原样透传）
- Telegram Desktop 官方导出的 result.json
- DiscordChatExporter 导出的 JSON
"""
from __future__ import annotations

from datetime import datetime, timezone

_TG_TYPES = frozenset({
    "public_supergroup",
    "private_supergroup",
    "private_group",
    "public_group",
    "personal_chat",
})


def _parse_iso_ts(value, default: int) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = int(value)
        return ts // 1000 if ts > 100_000_000_000 else ts
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            ts = int(text)
            return ts // 1000 if ts > 100_000_000_000 else ts
        if text:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                pass
    return int(default)


def _flatten_tg_text(raw) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _is_telegram(doc: dict) -> bool:
    return (
        "chatlab" not in doc
        and doc.get("type") in _TG_TYPES
        and doc.get("id") is not None
        and not isinstance(doc.get("id"), bool)
        and isinstance(doc.get("messages"), list)
    )


def _from_telegram(doc: dict, mtime: int) -> dict:
    kind = "private" if doc["type"] == "personal_chat" else "group"
    gid = f"tg:{doc['id']}"
    name = str(doc.get("name") or f"telegram-{doc['id']}")
    messages = []
    max_ts = mtime
    for row in doc["messages"]:
        if not isinstance(row, dict) or row.get("type") != "message":
            continue
        mid = row.get("id")
        if mid is None or isinstance(mid, bool):
            continue
        ts = _parse_iso_ts(row.get("date_unixtime") or row.get("date"), mtime)
        if ts > max_ts:
            max_ts = ts
        text = _flatten_tg_text(row.get("text")).strip()
        media_type = str(row.get("media_type") or "").strip().lower()
        msg_type = 0
        if not text:
            if row.get("photo"):
                text, msg_type = "[图片]", 1
            elif media_type == "sticker":
                emoji = str(row.get("sticker_emoji") or "").strip()
                text = f"[动画表情{emoji}]" if emoji else "[动画表情]"
            elif media_type in ("video_file", "animation", "video_message"):
                text, msg_type = "[视频]", 3
            elif media_type in ("voice_message", "audio_file"):
                text = "[语音]"
            elif row.get("file"):
                text = "[文件]"
        reply = row.get("reply_to_message_id")
        if reply is not None and not isinstance(reply, bool):
            reply_id = str(reply)
            if msg_type == 0:
                msg_type = 25
        else:
            reply_id = None
        sender = str(row.get("from_id") or row.get("actor_id") or "UNKNOWN")
        account_name = str(row.get("from") or row.get("actor") or "")
        messages.append({
            "platformMessageId": str(mid),
            "sender": sender,
            "accountName": account_name,
            "groupNickname": "",
            "timestamp": ts,
            "type": msg_type,
            "content": text,
            "replyToMessageId": reply_id,
        })
    return {
        "chatlab": {"version": "0.0.2", "exportedAt": max_ts},
        "meta": {"type": kind, "groupId": gid, "name": name, "platform": "telegram"},
        "members": [],
        "messages": messages,
    }


def _is_discord(doc: dict) -> bool:
    guild = doc.get("guild")
    channel = doc.get("channel")
    return (
        "chatlab" not in doc
        and isinstance(guild, dict)
        and isinstance(channel, dict)
        and channel.get("id") is not None
        and not isinstance(channel.get("id"), bool)
        and isinstance(doc.get("messages"), list)
    )


def _from_discord(doc: dict, mtime: int) -> dict:
    guild = doc["guild"]
    channel = doc["channel"]
    ch_type = str(channel.get("type") or "")
    kind = "private" if ch_type in ("DirectTextChat", "DM") else "group"
    gid = f"discord:{channel['id']}"
    guild_name = str(guild.get("name") or "").strip()
    ch_name = str(channel.get("name") or "").strip()
    title = f"{guild_name} / {ch_name}".strip(" /") or f"discord-{channel['id']}"
    exported_at = _parse_iso_ts(doc.get("exportedAt"), mtime)
    messages = []
    max_ts = exported_at
    for row in doc["messages"]:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if mid is None or isinstance(mid, bool):
            continue
        ts = _parse_iso_ts(row.get("timestamp"), mtime)
        if ts > max_ts:
            max_ts = ts
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        sender = str(author.get("id") or "UNKNOWN")
        account_name = str(author.get("name") or "")
        group_nick = str(author.get("nickname") or "")
        text = str(row.get("content") or "").strip()
        msg_type = 0
        if not text:
            attachments = row.get("attachments") if isinstance(row.get("attachments"), list) else []
            stickers = row.get("stickers") if isinstance(row.get("stickers"), list) else []
            if stickers:
                label = str((stickers[0] or {}).get("name") or "").strip() if isinstance(stickers[0], dict) else ""
                text = f"[动画表情：{label}]" if label else "[动画表情]"
            elif attachments:
                first = attachments[0] if isinstance(attachments[0], dict) else {}
                fname = str(first.get("fileName") or first.get("url") or "").lower()
                if fname.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
                    text, msg_type = "[图片]", 1
                elif fname.endswith((".mp4", ".mov", ".webm")):
                    text, msg_type = "[视频]", 3
                else:
                    text = "[文件]"
        ref = row.get("reference") if isinstance(row.get("reference"), dict) else {}
        reply = ref.get("messageId")
        if reply is not None and not isinstance(reply, bool) and str(reply).strip():
            reply_id = str(reply).strip()
            if msg_type == 0:
                msg_type = 25
        else:
            reply_id = None
        messages.append({
            "platformMessageId": str(mid),
            "sender": sender,
            "accountName": account_name,
            "groupNickname": group_nick,
            "timestamp": ts,
            "type": msg_type,
            "content": text,
            "replyToMessageId": reply_id,
        })
    return {
        "chatlab": {"version": "0.0.2", "exportedAt": max_ts},
        "meta": {"type": kind, "groupId": gid, "name": title, "platform": "discord"},
        "members": [],
        "messages": messages,
    }


def normalize(doc: dict, mtime: int) -> dict:
    """将已知开源/官方聊天导出格式归一化为 ChatLab v0.0.2；未知格式原样返回交由上游校验。"""
    if not isinstance(doc, dict) or "chatlab" in doc:
        return doc
    if _is_telegram(doc):
        return _from_telegram(doc, mtime)
    if _is_discord(doc):
        return _from_discord(doc, mtime)
    return doc
