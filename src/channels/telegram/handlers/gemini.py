"""Gemini CLI mode handler for Telegram — inline keyboard UI."""

import asyncio
import html
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from ....bridges.gemini.bridge import GeminiResponse
from ..formatting import md_to_telegram_html, split_text, strip_html_tags, TELEGRAM_MAX_MESSAGE_LEN
from ..rendering import render_events
from ..utils import typing_indicator

logger = logging.getLogger(__name__)

GM_PAGE_SIZE = 6

# Button labels
GM_BTN_EXIT = "\u2190 Exit Gemini"
GM_BTN_CONVERSATIONS = "\U0001f4cb Conversations"


def _gm_reply_keyboard(project_name: str) -> ReplyKeyboardMarkup:
    """Persistent reply keyboard shown while in Gemini mode."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton(GM_BTN_CONVERSATIONS),
          KeyboardButton(GM_BTN_EXIT)]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=f"Message Gemini ({project_name})...",
    )


def _render_gm_response(gm_resp: GeminiResponse) -> tuple[str, list[str]]:
    """Render a GeminiResponse into (compact_text, tool_detail_items)."""
    if gm_resp.error:
        return f"Gemini CLI error: {gm_resp.error}", []

    return render_events(gm_resp.events)


class GeminiHandler:
    """Handles /gemini command, inline keyboards, and mode-intercepted messages."""

    name = "gemini"

    def __init__(self, bridge, app, send_fn):
        self._bridge = bridge
        self._app = app
        self._send = send_fn
        self._user_locks: dict[str, asyncio.Lock] = {}
        self._tool_details: dict[str, dict] = {}
        self._detail_counter = 0
        self._projects_cache: dict[str, list] = {}
        self._conversations_cache: dict[str, list] = {}

    def register(self) -> None:
        self._app.add_handler(CommandHandler("gemini", self._cmd_gemini))
        self._app.add_handler(CommandHandler("exit", self._cmd_exit))
        self._app.add_handler(CallbackQueryHandler(self._handle_callback, pattern=r"^gm:"))

    def get_commands(self) -> list[tuple[str, str]]:
        return [("gemini", "Gemini CLI mode"), ("exit", "Exit special mode")]

    def is_active(self, user_id: str) -> bool:
        return self._bridge.is_gemini_mode(user_id)

    def match_button(self, text: str) -> str | None:
        stripped = text.strip()
        if stripped == GM_BTN_EXIT: return "exit"
        if stripped == GM_BTN_CONVERSATIONS: return "conversations"
        return None

    async def process_message(self, user_id: str, text: str, chat_id: int) -> None:
        if text.strip().lower() == "/exit":
            await self.exit_with_keyboard_remove(user_id, str(chat_id))
            return

        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            str_chat_id = str(chat_id)
            project_name = self._get_project_display_name(user_id)
            keyboard = _gm_reply_keyboard(project_name)

            try:
                async with typing_indicator(self._app.bot, chat_id):
                    gm_resp = await self._bridge.send_message(user_id, text)

                compact, tool_detail_items = _render_gm_response(gm_resp)

                if compact:
                    inline_markup = None
                    if tool_detail_items:
                        self._detail_counter += 1
                        key = str(self._detail_counter)
                        self._tool_details[key] = {"items": tool_detail_items, "msg_ids": []}
                        inline_markup = InlineKeyboardMarkup([[
                            InlineKeyboardButton("\U0001f4cb Tool details", callback_data=f"gm:tools:{key}"),
                        ]])

                    converted = md_to_telegram_html(compact)
                    chunks = split_text(converted, TELEGRAM_MAX_MESSAGE_LEN)
                    
                    for i, chunk in enumerate(chunks):
                        is_last = (i == len(chunks) - 1)
                        markup = inline_markup if (is_last and inline_markup) else keyboard
                        await self._app.bot.send_message(
                            chat_id=chat_id,
                            text=chunk,
                            parse_mode="HTML",
                            reply_markup=markup
                        )
                else:
                    await self._send(str_chat_id, "(no response)", reply_markup=keyboard)

            except Exception as e:
                logger.exception("Error in Gemini CLI message")
                await self._send(str_chat_id, f"Gemini error: {e}", reply_markup=keyboard)

    def _get_project_display_name(self, user_id: str) -> str:
        state = self._bridge.get_user_state(user_id)
        if state.active_project_path:
            return Path(state.active_project_path).name
        return "Gemini"

    async def exit_with_keyboard_remove(self, user_id: str, chat_id: str) -> None:
        self._bridge.exit_mode(user_id)
        await self._send(chat_id, "Exited Gemini mode.", reply_markup=ReplyKeyboardRemove())

    async def show_menu(self, user_id: str, chat_id: str) -> None:
        state = self._bridge.get_user_state(user_id)
        if not state.active_project:
            await self._show_project_list(user_id, chat_id=int(chat_id))
            return
        
        projects = self._bridge.list_projects()
        self._projects_cache[user_id] = projects
        idx = next((i for i, p in enumerate(projects) if p.encoded_name == state.active_project), None)
        if idx is not None:
            await self._show_conversation_list(user_id, idx, chat_id=int(chat_id))
        else:
            await self._show_project_list(user_id, chat_id=int(chat_id))

    async def _cmd_gemini(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = str(update.effective_user.id)
        if update.message.text.strip().lower().endswith("exit"):
            await self.exit_with_keyboard_remove(user_id, str(update.effective_chat.id))
            return
        
        await self._show_project_list(user_id, message=update.message)

    async def _cmd_exit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = str(update.effective_user.id)
        if self.is_active(user_id):
            await self.exit_with_keyboard_remove(user_id, str(update.effective_chat.id))
        else:
            await update.message.reply_text("You are not in Gemini mode.")

    async def _show_project_list(self, user_id: str, page: int = 0, message=None, chat_id=None, edit=False) -> None:
        projects = self._bridge.list_projects()
        self._projects_cache[user_id] = projects

        if not projects:
            text = "No Gemini projects found."
            markup = InlineKeyboardMarkup([])
        else:
            total_pages = (len(projects) + GM_PAGE_SIZE - 1) // GM_PAGE_SIZE
            start = page * GM_PAGE_SIZE
            page_projects = projects[start:start + GM_PAGE_SIZE]
            
            text = "\U0001f4c2 <b>Gemini Projects</b>"
            buttons = []
            for i, p in enumerate(page_projects):
                idx = start + i
                buttons.append([InlineKeyboardButton(f"{p.display_name} ({p.conversation_count})", callback_data=f"gm:proj:{idx}")])
            
            nav = []
            if page > 0: nav.append(InlineKeyboardButton("\u2039 Prev", callback_data=f"gm:plist:{page-1}"))
            if page < total_pages - 1: nav.append(InlineKeyboardButton("Next \u203a", callback_data=f"gm:plist:{page+1}"))
            if nav: buttons.append(nav)
            markup = InlineKeyboardMarkup(buttons)

        if edit and message:
            await message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        elif message:
            await message.reply_text(text, parse_mode="HTML", reply_markup=markup)
        else:
            await self._app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup)

    async def _show_conversation_list(self, user_id: str, proj_idx: int, page: int = 0, message=None, chat_id=None, edit=False) -> None:
        projects = self._projects_cache.get(user_id, [])
        if proj_idx >= len(projects): return
        
        project = projects[proj_idx]
        convs = self._bridge.list_conversations(project.encoded_name)
        self._conversations_cache[user_id] = convs
        
        total_pages = max(1, (len(convs) + GM_PAGE_SIZE - 1) // GM_PAGE_SIZE)
        start = page * GM_PAGE_SIZE
        page_convs = convs[start:start + GM_PAGE_SIZE]
        
        text = f"\U0001f4c1 <b>{html.escape(project.display_name)}</b>"
        buttons = []
        for i, c in enumerate(page_convs):
            idx = start + i
            preview = (c.first_message[:40] + "...") if len(c.first_message) > 40 else c.first_message
            buttons.append([InlineKeyboardButton(f"{preview} ({c.message_count})", callback_data=f"gm:conv:{proj_idx}:{idx}")])
        
        buttons.append([
            InlineKeyboardButton("\u2795 New session", callback_data=f"gm:new:{proj_idx}"),
            InlineKeyboardButton("\u2b05\ufe0f Projects", callback_data="gm:plist:0"),
        ])
        
        nav = []
        if page > 0: nav.append(InlineKeyboardButton("\u2039 Prev", callback_data=f"gm:clist:{proj_idx}:{page-1}"))
        if page < total_pages - 1: nav.append(InlineKeyboardButton("Next \u203a", callback_data=f"gm:clist:{proj_idx}:{page+1}"))
        if nav: buttons.append(nav)
        markup = InlineKeyboardMarkup(buttons)

        if edit and message:
            await message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        elif message:
            await message.reply_text(text, parse_mode="HTML", reply_markup=markup)
        else:
            await self._app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup)

    async def _handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        user_id = str(update.effective_user.id)
        data = query.data
        
        if data.startswith("gm:plist:"):
            await self._show_project_list(user_id, page=int(data.split(":")[2]), message=query.message, edit=True)
        elif data.startswith("gm:proj:"):
            await self._show_conversation_list(user_id, proj_idx=int(data.split(":")[2]), message=query.message, edit=True)
        elif data.startswith("gm:clist:"):
            _, _, p_idx, page = data.split(":")
            await self._show_conversation_list(user_id, proj_idx=int(p_idx), page=int(page), message=query.message, edit=True)
        elif data.startswith("gm:new:"):
            p_idx = int(data.split(":")[2])
            project = self._projects_cache[user_id][p_idx]
            self._bridge.activate_session(user_id, project.encoded_name, project.real_path)
            await query.message.edit_text(f"Gemini mode active: <b>{html.escape(project.display_name)}</b> (New session)", parse_mode="HTML")
            await self._send(str(update.effective_chat.id), "Send a message to Gemini.", reply_markup=_gm_reply_keyboard(project.display_name))
        elif data.startswith("gm:conv:"):
            _, _, p_idx, c_idx = data.split(":")
            project = self._projects_cache[user_id][int(p_idx)]
            conv = self._conversations_cache[user_id][int(c_idx)]
            self._bridge.activate_session(user_id, project.encoded_name, project.real_path, conv.session_id)
            await query.message.edit_text(f"Gemini mode active: <b>{html.escape(project.display_name)}</b> (Resumed session)", parse_mode="HTML")
            await self._send(str(update.effective_chat.id), "Send a message to Gemini.", reply_markup=_gm_reply_keyboard(project.display_name))
        
        elif data.startswith("gm:tools:"):
            key = data.split(":")[2]
            entry = self._tool_details.get(key)
            if entry and entry.get("items"):
                msg_ids = []
                for item in entry["items"]:
                    try:
                        msg = await self._app.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=item,
                            parse_mode="HTML"
                        )
                    except BadRequest:
                        # Fallback if HTML is malformed (common in raw tool output)
                        msg = await self._app.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=strip_html_tags(item) if 'strip_html_tags' in globals() else item,
                        )
                    msg_ids.append(msg.message_id)
                entry["msg_ids"] = msg_ids
                await query.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("\u2715 Hide details", callback_data=f"gm:tclose:{key}"),
                    ]])
                )
        elif data.startswith("gm:tclose:"):
            key = data.split(":")[2]
            entry = self._tool_details.get(key)
            if entry and entry.get("msg_ids"):
                for mid in entry["msg_ids"]:
                    try: await self._app.bot.delete_message(chat_id=update.effective_chat.id, message_id=mid)
                    except: pass
                entry["msg_ids"] = []
                await query.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("\U0001f4cb Tool details", callback_data=f"gm:tools:{key}"),
                    ]])
                )
        
        await query.answer()
