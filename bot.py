"""Telegram bot for rating sticker packs with Best / Mid / Underrated tiers."""

from __future__ import annotations

import asyncio
import html
import logging
import math
import os
import re
from pathlib import Path
from typing import Any

from telegram import (
    BotCommand,
    ChatMember,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import card_renderer
import database

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Conversation states
(
    SELECT_PACK,
    PICK_BEST,
    PICK_MID,
    PICK_UNDERRATED,
    PICK_SCORE,
    ENTER_COMMENT,
) = range(6)

# Tier metadata used in prompts and result cards
TIERS = (
    ("best", "🏆 Best", "Your absolute favorite sticker in the pack"),
    ("mid", "⚖️ Mid", "Average or just-okay sticker in the pack"),
    ("underrated", "💎 Underrated", "Hidden gem that deserves more love"),
)

PACK_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/addstickers/([A-Za-z0-9_]+)",
    re.IGNORECASE,
)
PACK_SHORT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
MAX_COMMENT_LENGTH = 500


def extract_pack_name(text: str) -> str | None:
    """Extract a Telegram sticker pack short name from a URL or plain text."""
    cleaned = text.strip()
    match = PACK_LINK_RE.search(cleaned)
    if match:
        return match.group(1)
    if PACK_SHORT_NAME_RE.match(cleaned):
        return cleaned
    return None


def format_score(score: float | int) -> str:
    """Format 8.0 as '8' and 7.5 as '7.5' (up to 2 decimal places)."""
    return card_renderer.format_score_value(score)


def parse_score(raw: str) -> float | None:
    """Parse a rating from 0 to 10 (supports decimals up to 2 places)."""
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(value) or not (0.0 <= value <= 10.0):
        return None
    return round(value, 2)


def make_score_bar(score: float | int) -> str:
    """Build a compact visual bar out of 10."""
    filled = max(0, min(10, int(round(float(score)))))
    return "🟦" * filled + "⬜" * (10 - filled)


def format_rating_summary(rating: dict[str, Any]) -> str:
    """Format the summary message for a submitted or saved sticker pack rating."""
    pack_name = rating["pack_name"]
    pack_title = html.escape(rating["pack_title"])
    pack_url = f"https://t.me/addstickers/{html.escape(pack_name)}"
    reviewer = html.escape(rating["first_name"])
    score = float(rating["score"])
    score_text = format_score(score)
    comment = rating.get("comment")

    lines = [
        f"⭐ <b>Sticker Pack Rating</b>",
        f"📦 <b>Pack:</b> <a href=\"{pack_url}\">{pack_title}</a>",
        f"👤 <b>Rated by:</b> {reviewer}",
        f"🎯 <b>Score:</b> <b>{score_text}/10</b>",
        make_score_bar(score),
    ]

    if comment:
        lines.append("")
        lines.append(f"💬 <b>Comment:</b> {html.escape(comment)}")

    return "\n".join(lines)


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Cancel", callback_data="cancel_flow")]]
    )


def score_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(str(n), callback_data=f"score:{n}") for n in range(1, 4)],
            [InlineKeyboardButton(str(n), callback_data=f"score:{n}") for n in range(4, 7)],
            [InlineKeyboardButton(str(n), callback_data=f"score:{n}") for n in range(7, 10)],
            [InlineKeyboardButton("10", callback_data="score:10")],
            [InlineKeyboardButton("Cancel", callback_data="cancel_flow")],
        ]
    )


def comment_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Skip Comment", callback_data="skip_comment")],
            [InlineKeyboardButton("Cancel", callback_data="cancel_flow")],
        ]
    )


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⭐ Rate a Sticker Pack", callback_data="start_rate")],
            [InlineKeyboardButton("🗂 My Ratings", callback_data="my_ratings")],
        ]
    )


def after_rating_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⭐ Rate Another Pack", callback_data="start_rate"),
                InlineKeyboardButton("🗂 My Ratings", callback_data="my_ratings"),
            ]
        ]
    )


async def _fetch_tier_media(
    bot, rating: dict[str, Any]
) -> dict[str, card_renderer.TierMedia] | None:
    """Download full stickers first (for crisp WebM video & WebP), falling back to thumbnails."""
    media: dict[str, card_renderer.TierMedia] = {}
    for key, _, _ in TIERS:
        candidates: list[str] = []
        file_id = rating.get(f"{key}_file_id")
        thumb_id = rating.get(f"{key}_thumb_id")
        if file_id:
            candidates.append(file_id)
        if thumb_id and thumb_id not in candidates:
            candidates.append(thumb_id)

        decoded: card_renderer.TierMedia | None = None
        for fid in candidates:
            try:
                tg_file = await bot.get_file(fid)
                raw = bytes(await tg_file.download_as_bytearray())
                decoded = card_renderer.decode_tier_media(raw)
                if decoded is not None:
                    break
            except Exception as exc:
                logger.warning("Could not load %s media (%s): %s", key, fid, exc)

        if decoded is None:
            return None
        media[key] = decoded
    return media


async def send_rating_card(
    target_message: Message,
    bot,
    rating: dict[str, Any],
    *,
    show_actions: bool = True,
) -> None:
    """Send all 3 tiered stickers, rating, and comment in a single message (PNG or looping MP4)."""
    caption = format_rating_summary(rating)
    markup = after_rating_keyboard() if show_actions else None

    media = await _fetch_tier_media(bot, rating)
    if media is not None:
        has_video = any(item.kind == "video" for item in media.values())
        if has_video:
            try:
                mp4_result = await asyncio.to_thread(
                    card_renderer.render_rating_card_mp4,
                    pack_title=rating["pack_title"],
                    pack_name=rating["pack_name"],
                    reviewer=rating["first_name"],
                    score=float(rating["score"]),
                    media=media,
                )
            except Exception as exc:
                logger.warning("Animated card render failed, falling back to native stickers: %s", exc)
                mp4_result = None

            if mp4_result is not None:
                mp4_buf, duration = mp4_result
                await target_message.reply_animation(
                    animation=mp4_buf,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    width=card_renderer.CARD_W,
                    height=card_renderer.CARD_H,
                    duration=max(1, round(duration)),
                    filename="rating_card.mp4",
                )
                return
        else:
            images = {k: v.image for k, v in media.items() if v.image is not None}
            card_png = card_renderer.render_rating_card_png(
                pack_title=rating["pack_title"],
                pack_name=rating["pack_name"],
                reviewer=rating["first_name"],
                score=float(rating["score"]),
                images=images,
            )
            await target_message.reply_photo(
                photo=card_png,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return

    # Fallback: send summary + 3 native stickers so video/animated stickers still show as-is
    summary_msg = await target_message.reply_text(
        caption,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=markup,
    )
    for key, label, _ in TIERS:
        file_id = rating[f"{key}_file_id"]
        emoji = rating.get(f"{key}_emoji") or ""
        badge = f"{label} · {emoji}" if emoji else label
        await summary_msg.reply_sticker(
            sticker=file_id,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(badge, callback_data=f"tier_info:{key}")]]
            ),
        )


def _draft_chat_key(update: Update) -> int:
    chat = update.effective_chat
    return chat.id if chat else 0


def _get_draft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    drafts = context.user_data.setdefault("drafts", {})
    return drafts.setdefault(_draft_chat_key(update), {})


def _clear_draft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    drafts = context.user_data.get("drafts")
    if isinstance(drafts, dict):
        drafts.pop(_draft_chat_key(update), None)


def _group_privacy_tip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    """Return a short reminder if used in a group while Privacy Mode is still ON."""
    chat = update.effective_chat
    if not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return ""
    if getattr(context.bot, "can_read_all_group_messages", True):
        return ""
    return (
        "\n\n<i>Group tip: reply directly to my messages when sending stickers "
        "(or disable Privacy Mode in @BotFather / make me a group admin).</i>"
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send welcome message and quick-start buttons."""
    text = (
        "👋 <b>Welcome to the Sticker Pack Rating Bot!</b>\n\n"
        "Pick any Telegram sticker pack, choose one sticker for each tier:\n"
        "• 🏆 <b>Best</b>\n"
        "• ⚖️ <b>Mid</b>\n"
        "• 💎 <b>Underrated</b>\n\n"
        "Then rate the pack out of <b>10</b> and add an optional comment!\n\n"
        "Tap <b>Rate a Sticker Pack</b> below or send /rate to begin."
    )
    if update.message:
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=home_keyboard()
        )


async def begin_rating(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point for /rate command or 'Rate a Sticker Pack' button."""
    _clear_draft(update, context)
    prompt = (
        "📦 <b>Step 1/5 — Select a Sticker Pack</b>\n\n"
        "Send me <b>any sticker</b> from the pack you want to rate,\n"
        "or paste its link (e.g. <code>https://t.me/addstickers/Animals</code>)."
        + _group_privacy_tip(update, context)
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            prompt, parse_mode=ParseMode.HTML, reply_markup=cancel_keyboard()
        )
    elif update.message:
        await update.message.reply_text(
            prompt, parse_mode=ParseMode.HTML, reply_markup=cancel_keyboard()
        )
    return SELECT_PACK


async def receive_pack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Validate the selected sticker pack from a sticker, URL, or short name."""
    message = update.message
    if not message:
        return SELECT_PACK

    pack_name: str | None = None
    if message.sticker:
        pack_name = message.sticker.set_name
        if not pack_name:
            await message.reply_text(
                "⚠️ That sticker doesn't belong to a public sticker pack. "
                "Please send another sticker or paste a pack link.",
                reply_markup=cancel_keyboard(),
            )
            return SELECT_PACK
    elif message.text:
        pack_name = extract_pack_name(message.text)

    if not pack_name:
        await message.reply_text(
            "⚠️ I couldn't read a sticker pack from that.\n"
            "Please send a <b>sticker</b> from the pack or a link like "
            "<code>https://t.me/addstickers/PackName</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_keyboard(),
        )
        return SELECT_PACK

    try:
        sticker_set = await context.bot.get_sticker_set(pack_name)
    except (BadRequest, TelegramError) as exc:
        logger.warning("Failed to fetch sticker set %s: %s", pack_name, exc)
        await message.reply_text(
            "⚠️ I couldn't find that sticker pack. Double-check the link/name or "
            "send a sticker directly from the pack.",
            reply_markup=cancel_keyboard(),
        )
        return SELECT_PACK

    if len(sticker_set.stickers) < 3:
        await message.reply_text(
            f"⚠️ <b>{html.escape(sticker_set.title)}</b> only has "
            f"{len(sticker_set.stickers)} sticker(s). "
            "Please choose a pack with at least <b>3 stickers</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_keyboard(),
        )
        return SELECT_PACK

    draft = _get_draft(update, context)
    draft.clear()
    draft["pack_name"] = sticker_set.name
    draft["pack_title"] = sticker_set.title
    draft["used_unique_ids"] = set()

    pack_url = f"https://t.me/addstickers/{html.escape(sticker_set.name)}"
    await message.reply_text(
        f"✅ Selected pack: <a href=\"{pack_url}\"><b>{html.escape(sticker_set.title)}</b></a> "
        f"({len(sticker_set.stickers)} stickers)\n\n"
        "🏆 <b>Step 2/5 — Pick the BEST sticker</b>\n"
        "Send your favorite sticker from this pack.",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=cancel_keyboard(),
    )
    return PICK_BEST


async def _handle_tier_pick(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    tier_key: str,
    current_state: int,
    next_state: int,
    next_prompt: str,
) -> int:
    """Validate and save a sticker for the current tier."""
    message = update.message
    draft = _get_draft(update, context)
    expected_pack = draft.get("pack_name")

    if not message or not expected_pack:
        return SELECT_PACK

    if not message.sticker:
        await message.reply_text(
            "Please send a <b>sticker</b> from the selected pack.",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_keyboard(),
        )
        return current_state

    sticker = message.sticker
    if not sticker.set_name or sticker.set_name.lower() != expected_pack.lower():
        pack_url = f"https://t.me/addstickers/{html.escape(expected_pack)}"
        await message.reply_text(
            f"⚠️ That sticker isn't from <a href=\"{pack_url}\">"
            f"<b>{html.escape(draft['pack_title'])}</b></a>.\n"
            "Open the pack link above and send a sticker from it!",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=cancel_keyboard(),
        )
        return current_state

    used_ids: set[str] = draft.setdefault("used_unique_ids", set())
    if sticker.file_unique_id in used_ids:
        await message.reply_text(
            "⚠️ You already picked that sticker for another tier! "
            "Choose a different sticker from the pack.",
            reply_markup=cancel_keyboard(),
        )
        return current_state

    used_ids.add(sticker.file_unique_id)
    draft[f"{tier_key}_file_id"] = sticker.file_id
    draft[f"{tier_key}_emoji"] = sticker.emoji or ""
    if sticker.is_animated or sticker.is_video:
        draft[f"{tier_key}_thumb_id"] = sticker.thumbnail.file_id if sticker.thumbnail else None
    else:
        draft[f"{tier_key}_thumb_id"] = sticker.file_id

    reply_markup = score_keyboard() if next_state == PICK_SCORE else cancel_keyboard()
    await message.reply_text(
        next_prompt,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
    )
    return next_state


async def receive_best(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_tier_pick(
        update,
        context,
        tier_key="best",
        current_state=PICK_BEST,
        next_state=PICK_MID,
        next_prompt=(
            "✅ Got your 🏆 <b>Best</b> sticker!\n\n"
            "⚖️ <b>Step 3/5 — Pick the MID sticker</b>\n"
            "Send an average / just-okay sticker from this pack."
        ),
    )


async def receive_mid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_tier_pick(
        update,
        context,
        tier_key="mid",
        current_state=PICK_MID,
        next_state=PICK_UNDERRATED,
        next_prompt=(
            "✅ Got your ⚖️ <b>Mid</b> sticker!\n\n"
            "💎 <b>Step 4/5 — Pick the UNDERRATED sticker</b>\n"
            "Send a hidden gem from this pack."
        ),
    )


async def receive_underrated(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_tier_pick(
        update,
        context,
        tier_key="underrated",
        current_state=PICK_UNDERRATED,
        next_state=PICK_SCORE,
        next_prompt=(
            "✅ Got all 3 tier stickers!\n\n"
            "🎯 <b>Step 5/5 — Rate this pack out of 10</b>\n"
            "Tap a number below, or type any decimal (e.g. <code>7.5</code>, <code>8.2</code>, <code>9.5</code>):"
        ),
    )


def _comment_prompt(score: float) -> str:
    return (
        f"🎯 Score selected: <b>{format_score(score)}/10</b>\n\n"
        "💬 <b>Optional Comment</b>\n"
        "Type a short review, tap <b>Skip Comment</b> below, or type <code>skip</code>."
    )


async def receive_score_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    if not query or not query.data:
        return PICK_SCORE
    await query.answer()
    score = parse_score(query.data.split(":", 1)[1])
    if score is None:
        return PICK_SCORE
    _get_draft(update, context)["score"] = score
    # Remove old score buttons and send a fresh comment prompt so Skip stays in view
    try:
        await query.edit_message_text(
            f"🎯 Score selected: <b>{format_score(score)}/10</b>",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass
    target_msg = query.message
    if target_msg:
        await target_msg.reply_text(
            _comment_prompt(score),
            parse_mode=ParseMode.HTML,
            reply_markup=comment_keyboard(),
        )
    return ENTER_COMMENT


async def receive_score_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.message
    if not message or not message.text:
        return PICK_SCORE
    score = parse_score(message.text)
    if score is None:
        await message.reply_text(
            "⚠️ Please enter a number from <b>0</b> to <b>10</b> "
            "(decimals like <code>7.5</code> are supported), or tap a button.",
            parse_mode=ParseMode.HTML,
            reply_markup=score_keyboard(),
        )
        return PICK_SCORE

    _get_draft(update, context)["score"] = score
    await message.reply_text(
        _comment_prompt(score),
        parse_mode=ParseMode.HTML,
        reply_markup=comment_keyboard(),
    )
    return ENTER_COMMENT


async def _finalize_rating(
    update: Update,
    target_message: Message,
    user,
    context: ContextTypes.DEFAULT_TYPE,
    comment: str | None,
) -> int:
    draft = _get_draft(update, context)
    rating_id = database.save_rating(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name or "User",
        pack_name=draft["pack_name"],
        pack_title=draft["pack_title"],
        best_file_id=draft["best_file_id"],
        best_emoji=draft.get("best_emoji"),
        best_thumb_id=draft.get("best_thumb_id"),
        mid_file_id=draft["mid_file_id"],
        mid_emoji=draft.get("mid_emoji"),
        mid_thumb_id=draft.get("mid_thumb_id"),
        underrated_file_id=draft["underrated_file_id"],
        underrated_emoji=draft.get("underrated_emoji"),
        underrated_thumb_id=draft.get("underrated_thumb_id"),
        score=draft["score"],
        comment=comment,
    )
    saved = database.get_rating_by_id(rating_id)
    _clear_draft(update, context)

    if saved:
        await send_rating_card(target_message, context.bot, saved, show_actions=True)
    return ConversationHandler.END


async def receive_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.message
    user = update.effective_user
    if not message or not user:
        return ENTER_COMMENT

    comment = (message.text or "").strip()
    if comment.lower() in {"skip", "/skip"}:
        return await _finalize_rating(update, message, user, context, None)
    if len(comment) > MAX_COMMENT_LENGTH:
        await message.reply_text(
            f"⚠️ Comment is too long ({len(comment)} chars). "
            f"Please keep it under {MAX_COMMENT_LENGTH} characters or tap Skip.",
            reply_markup=comment_keyboard(),
        )
        return ENTER_COMMENT

    return await _finalize_rating(update, message, user, context, comment)


async def skip_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if update.callback_query and update.callback_query.message and user:
        await update.callback_query.answer("Skipped comment")
        return await _finalize_rating(
            update, update.callback_query.message, user, context, None
        )
    if update.message and user:
        return await _finalize_rating(update, update.message, user, context, None)
    return ConversationHandler.END


async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel an active rating session."""
    _clear_draft(update, context)
    if update.callback_query:
        await update.callback_query.answer("Cancelled")
        await update.callback_query.message.reply_text(
            "Rating cancelled. Start again anytime with /rate.",
            reply_markup=home_keyboard(),
        )
    elif update.message:
        await update.message.reply_text(
            "Rating cancelled. Start again anytime with /rate.",
            reply_markup=home_keyboard(),
        )
    return ConversationHandler.END


async def my_ratings_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the user's recent saved ratings as clickable buttons."""
    user = update.effective_user
    target_msg = update.callback_query.message if update.callback_query else update.message
    if update.callback_query:
        await update.callback_query.answer()
    if not user or not target_msg:
        return

    ratings = database.get_user_ratings(user.id, limit=10)
    if not ratings:
        await target_msg.reply_text(
            "📭 You haven't rated any sticker packs yet.\nTap below to rate your first one!",
            reply_markup=home_keyboard(),
        )
        return

    buttons = [
        [
            InlineKeyboardButton(
                f"{format_score(r['score'])}/10 — {r['pack_title'][:28]}",
                callback_data=f"view_rating:{r['id']}",
            )
        ]
        for r in ratings
    ]
    await target_msg.reply_text(
        "🗂 <b>Your Recent Ratings</b>\nTap any rating to view all 3 tiered stickers:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def view_rating_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Display a previously saved rating with its 3 stickers."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()

    rating_id = int(query.data.split(":", 1)[1])
    rating = database.get_rating_by_id(rating_id)
    if not rating:
        await query.message.reply_text("⚠️ Rating not found.")
        return
    await send_rating_card(query.message, context.bot, rating, show_actions=False)


async def pack_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show average score and recent comments for a sticker pack."""
    message = update.message
    if not message:
        return
    if not context.args:
        await message.reply_text(
            "Usage: <code>/packstats pack_link_or_name</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    pack_name = extract_pack_name(" ".join(context.args))
    if not pack_name:
        await message.reply_text("⚠️ Please provide a valid sticker pack link or short name.")
        return

    stats = database.get_pack_stats(pack_name)
    if not stats:
        await message.reply_text("📭 No ratings yet for that pack. Be the first with /rate!")
        return

    pack_url = f"https://t.me/addstickers/{html.escape(stats['pack_name'])}"
    lines = [
        f"📊 <b>Pack Stats</b>",
        f"📦 <a href=\"{pack_url}\"><b>{html.escape(stats['pack_title'])}</b></a>",
        f"⭐ Average Score: <b>{stats['avg_score']}/10</b>",
        f"🗳 Total Ratings: <b>{stats['total_ratings']}</b>",
    ]
    if stats["recent_comments"]:
        lines.append("\n💬 <b>Recent Comments:</b>")
        for item in stats["recent_comments"]:
            lines.append(
                f"• <b>{html.escape(item['first_name'])}</b> ({format_score(item['score'])}/10): "
                f"{html.escape(item['comment'])}"
            )
    await message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def tier_info_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Show a short popup describing the tier badge beneath a sticker."""
    query = update.callback_query
    if not query or not query.data:
        return
    tier_key = query.data.split(":", 1)[1]
    descriptions = {key: f"{label}: {desc}" for key, label, desc in TIERS}
    await query.answer(descriptions.get(tier_key, "Tier pick"))


async def on_bot_added_to_group(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Greet a group when added and warn if Group Privacy Mode is still enabled."""
    member_update = update.my_chat_member
    if not member_update:
        return
    chat = member_update.chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    old_status = member_update.old_chat_member.status
    new_status = member_update.new_chat_member.status
    inactive = (ChatMember.LEFT, ChatMember.BANNED)
    if old_status not in inactive or new_status in inactive:
        return

    can_read_all = getattr(context.bot, "can_read_all_group_messages", True)
    is_admin = new_status == ChatMember.ADMINISTRATOR
    text = (
        "👋 <b>Sticker Pack Rating Bot is ready!</b>\n\n"
        "Use /rate to pick a sticker pack, select <b>Best</b>, <b>Mid</b>, and "
        "<b>Underrated</b> stickers, and score it out of 10."
    )
    if not can_read_all and not is_admin:
        text += (
            "\n\n⚠️ <b>Group setup tip:</b> Privacy Mode is currently ON, so I can only "
            "see stickers sent as a <i>reply</i> to my prompts.\n"
            "For seamless use, either <b>make me a group admin</b> or disable Privacy Mode "
            "in <b>@BotFather</b> (<code>/setprivacy</code> → Disable), then re-add me."
        )
    try:
        await context.bot.send_message(
            chat_id=chat.id, text=text, parse_mode=ParseMode.HTML
        )
    except TelegramError as exc:
        logger.warning("Could not send group greeting in %s: %s", chat.id, exc)


async def stale_button_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Stop loading spinner when someone taps another user's or an expired flow button."""
    query = update.callback_query
    if query:
        await query.answer(
            "This button belongs to another user's rating or has expired.",
            show_alert=False,
        )


async def post_init(application: Application) -> None:
    """Register bot commands and check Group Privacy Mode status."""
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Open the bot menu"),
            BotCommand("rate", "Rate a sticker pack (Best/Mid/Underrated)"),
            BotCommand("myratings", "View your saved ratings"),
            BotCommand("packstats", "Check average rating for a pack"),
            BotCommand("cancel", "Cancel the current rating"),
        ]
    )
    me = await application.bot.get_me()
    logger.info("Connected as @%s (groups enabled: %s)", me.username, me.can_join_groups)
    if not me.can_read_all_group_messages:
        logger.warning(
            "Group Privacy Mode is ENABLED on @%s! In groups, Telegram hides stickers/text "
            "unless the user replies directly to the bot, the bot is a Group Admin, or you "
            "disable it in @BotFather (/setprivacy -> Disable) and re-add the bot.",
            me.username,
        )


def build_application(token: str) -> Application:
    """Create and configure the Telegram Application instance."""
    application = Application.builder().token(token).post_init(post_init).build()

    conv_handler = ConversationHandler(
        entry_points=[
            CommandHandler("rate", begin_rating),
            CallbackQueryHandler(begin_rating, pattern="^start_rate$"),
        ],
        states={
            SELECT_PACK: [
                MessageHandler(filters.Sticker.ALL | (filters.TEXT & ~filters.COMMAND), receive_pack)
            ],
            PICK_BEST: [
                MessageHandler(filters.Sticker.ALL | (filters.TEXT & ~filters.COMMAND), receive_best)
            ],
            PICK_MID: [
                MessageHandler(filters.Sticker.ALL | (filters.TEXT & ~filters.COMMAND), receive_mid)
            ],
            PICK_UNDERRATED: [
                MessageHandler(
                    filters.Sticker.ALL | (filters.TEXT & ~filters.COMMAND),
                    receive_underrated,
                )
            ],
            PICK_SCORE: [
                CallbackQueryHandler(
                    receive_score_callback,
                    pattern=r"^score:(?:10(?:\.0+)?|[0-9](?:\.\d+)?)$",
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_score_text),
            ],
            ENTER_COMMENT: [
                CallbackQueryHandler(skip_comment, pattern="^skip_comment$"),
                CommandHandler("skip", skip_comment),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_comment),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_flow),
            CallbackQueryHandler(cancel_flow, pattern="^cancel_flow$"),
        ],
        allow_reentry=True,
    )

    application.add_handler(
        ChatMemberHandler(on_bot_added_to_group, ChatMemberHandler.MY_CHAT_MEMBER)
    )
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(conv_handler)
    application.add_handler(CommandHandler("myratings", my_ratings_handler))
    application.add_handler(CallbackQueryHandler(my_ratings_handler, pattern="^my_ratings$"))
    application.add_handler(CallbackQueryHandler(view_rating_callback, pattern=r"^view_rating:\d+$"))
    application.add_handler(CommandHandler("packstats", pack_stats_command))
    application.add_handler(CallbackQueryHandler(tier_info_callback, pattern=r"^tier_info:\w+$"))
    application.add_handler(
        CallbackQueryHandler(
            stale_button_callback,
            pattern=r"^(score:(?:10(?:\.0+)?|[0-9](?:\.\d+)?)|skip_comment|cancel_flow)$",
        )
    )

    return application


def load_env_file(env_path: Path | None = None) -> None:
    """Load simple KEY=VALUE pairs from a local .env file without extra packages."""
    path = env_path or (Path(__file__).resolve().parent / ".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def main() -> None:
    load_env_file()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or token == "your_telegram_bot_token_here":
        raise SystemExit(
            "BOT_TOKEN is missing!\n"
            "1. Copy .env.example to .env\n"
            "2. Get a token from @BotFather on Telegram\n"
            "3. Set BOT_TOKEN=<your_token> inside .env"
        )

    database.init_db()
    logger.info("Database ready at %s", database.DB_PATH)

    app = build_application(token)
    logger.info("Bot is starting (long polling)...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
