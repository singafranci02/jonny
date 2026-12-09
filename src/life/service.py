"""The life organiser running inside the brain server (`make serve`):

- Telegram: long-polls for your messages and button presses; text goes to
  Jarvis (main agent), which can delegate to the area agents.
- Scheduler: every 20s sends due reminders; runs the check-ins (morning
  brief, evening check-in, Sunday review) at their times; nightly backup.
- Dashboard data for the website (see api.py).

Only the server process runs this; `make chat` / `make voice` get the life
tools and delegation but don't poll Telegram or send reminders.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import timedelta

from ..context import Conversation
from . import board, coach as coaching, google as googling, lean as leaning, mac as macjobs, media, plandoc
from .areas import ensure_folders, folder_status, full_disk_access_target, inbox_name, workspace_root
from .clock import from_iso, parse_days, to_iso, utc_now
from .telegram import TelegramClient, TelegramError, reminder_keyboard

log = logging.getLogger("jarvis.life")

# Durable turns (LangGraph's checkpoint-and-resume, done on life.db): work in
# progress is checkpointed, and what a restart cut off is resumed on start.
INFLIGHT = "inflight_turns"  # Telegram messages whose reply is being worked on
RESUME_WINDOW = timedelta(minutes=20)  # older than this, just tell him instead
STRAVA_EVERY = timedelta(minutes=30)
MAC_BUSY_S, MAC_IDLE_S = 3, 15  # how often the Mac jobs are looked at, with and without one running
MAC_EDIT_EVERY = 8  # seconds between edits of a running job's card
MENU_NEWS = {  # what the one-off message says when the menu bar changes
    1: "Buttons are ready below. 📋 Board for your projects, 📝 Log for sleep, mood and training.",
    2: "New: 🏋 Train. Six taps set up your program; then each day shows the session to do.",
}
STRAVA_SETUP = (
    "Strava needs a free API app first (2 minutes):\n"
    "1. strava.com/settings/api: create an app. Category: Training. Website: anything. "
    "Authorization Callback Domain: localhost\n"
    "2. Put its Client ID and Client Secret in Jarvis's .env on the Mac mini as STRAVA_CLIENT_ID and "
    "STRAVA_CLIENT_SECRET, then make install-web\n"
    "3. Send /strava again."
)
STRAVA_CONNECT = (
    "Tap Connect Strava and approve. You'll land on a page that won't load: that's expected. "
    "Copy its address (it starts with http://localhost/exchange_token) and send it to me here."
)

HELP = (
    "I'm Jarvis. Tap the buttons below, or just text me.\n"
    "📋 Board: your projects by area. Tap one for its tracker; tap a task to tick it off\n"
    "🏋 Train: today's workout. Tap ✓ hit, ⤴ easy, ↓ missed per lift, ⚖ to set a weight, then Finish\n"
    "➕ Add: a new project\n"
    "📅 Today: what's on\n"
    "📝 Log: today in a few taps (with a body scan: protein, eating, training, sleep, salt and alcohol)\n"
    "🎯 Lean goal: send a body scan (InBody, DEXA) and it tracks your % to your target body fat; "
    "tap your weight in the morning brief, and text or photograph meals for protein and calories\n"
    "/plan: your workout plan, eating plan and latest body scan, as PDFs (also 📄 Plan in 🏋 Train)\n"
    "/strava: connect Strava, so workouts log themselves\n"
    "/google: connect Gmail, Calendar and Drive (as many accounts as you like)\n"
    "🎙 Voice notes, photos and files work too: a receipt, a letter, a screenshot, a PDF\n"
    "/mac: jobs for Claude Code on the Mac mini (\"/mac jarvis: fix the failing test\" starts one)\n\n"
    "Text works too: \"remind me to call mum Sunday 6pm\", \"plan my training week\", "
    "\"work on YardBird: draft the founder contributions note\", \"on the Mac: tidy my Downloads\""
)


@dataclass
class CheckIn:
    key: str
    label: str
    time: str  # "HH:MM" local
    days: list[int] | None  # None = every day
    task: str
    catch_up_min: int = 120
    buttons: str | None = None  # "daily-log": tap-to-log rows under the message; "weigh-in": today's weight


def _join(text: str, line: str) -> str:
    """A check-in's text with the lean goal's line under it."""
    return f"{text}\n\n{line}" if text and line else text or line


class LifeService:
    def __init__(self, session):
        self.session = session
        self.cfg = session.cfg
        self.life = session.life
        self.store = self.life.store
        self.clock = self.life.clock
        self.areas = self.life.areas
        self.labels = {a.id: a.label for a in self.areas}
        lcfg = self.cfg.get("life", {}) or {}
        tiers = self.cfg["llm"]["tiers"]
        tier = lcfg.get("coordinator_tier", "coordinator")
        self.coordinator_tier = tier if tier in tiers else "hard"
        max_turns = self.cfg["llm"].get("max_history_turns", 10)
        self.text_convo = Conversation(max_turns)
        self._cut_off: list[dict] = []
        try:
            # the chat thread survives restarts: rebuilt from the message feed
            self.text_convo.messages = self.store.thread_history(max_turns)
            self._cut_off = self.store.get_setting(INFLIGHT) or []
        except Exception as e:
            log.warning("could not restore the chat thread: %s", e)
        self._inflight: dict[str, dict] = {}
        self._inflight_lock = asyncio.Lock()
        self._running_checkins: set[str] = set()
        self._coach_ticked = None
        self.text_lock = asyncio.Lock()
        self.checkins = [
            CheckIn(
                key=c["key"],
                label=c.get("label", c["key"]),
                time=c["time"],
                days=parse_days(c.get("days", "daily")),
                task=" ".join(str(c["task"]).split()),
                catch_up_min=int(c.get("catch_up_minutes", 120)),
                buttons=c.get("buttons"),
            )
            for c in lcfg.get("checkins", []) or []
        ]
        self.backup_keep = int(lcfg.get("backup_keep", 14))
        tg_enabled = (lcfg.get("telegram", {}) or {}).get("enabled", True)
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.tg = TelegramClient(token) if (tg_enabled and token) else None
        self.owner_chat = int(chat) if chat.lstrip("-").isdigit() else None
        self.train_app_url = ((self.cfg.get("life", {}) or {}).get("train_app_url") or "").strip() or None
        self.status = {
            "telegram": "not configured" if not self.tg else "starting",
            "bot": None,
            "last_poll": None,
        }
        self._tasks: list[asyncio.Task] = []
        self.mac = getattr(self.life, "mac", None)
        self._mac_kick = asyncio.Event()
        self._mac_shown: dict[int, tuple[str, float]] = {}  # card text last shown, and when
        self._replying = 0  # Jarvis replies in flight: a new job's card waits for the reply to go first
        # voice notes → text (the server hands in its already-loaded Whisper model)
        self.transcribe = media.Transcriber(self.cfg)
        vision = lcfg.get("vision_tier", "hard")
        self.vision_tier = vision if vision in tiers else self.coordinator_tier

    # ---------------- lifecycle ----------------

    async def start(self) -> None:
        try:
            done = await asyncio.to_thread(ensure_folders, self.cfg)
            if done["created"]:
                log.info("life folders created: %s", ", ".join(done["created"]))
        except Exception as e:  # iCloud not ready / no permission: keep running
            log.warning("could not prepare the Jarvis folder: %s", e)
        if self.tg:
            self._tasks.append(asyncio.ensure_future(self._poll_loop()))
            self._tasks.append(asyncio.ensure_future(self.announce_menu()))
            self._tasks.append(asyncio.ensure_future(self.set_app_button()))
            self._tasks.append(asyncio.ensure_future(self.resume_cut_off()))
        if self.life.index is not None:  # build the index now, in its own thread
            self.life.index.refresh_soon(min_age=0)
        self._tasks.append(asyncio.ensure_future(self._scheduler_loop()))
        if self.mac is not None and self.mac.enabled:
            self._tasks.append(asyncio.ensure_future(self._mac_loop()))

    async def set_app_button(self) -> None:
        """The chat's menu button (left of the message box) opens the Train app."""
        if not (self.train_app_url and self.owner_chat):
            return
        try:
            await self.tg.call("setChatMenuButton", chat_id=self.owner_chat, menu_button={
                "type": "web_app", "text": "Train", "web_app": {"url": self.train_app_url}})
        except Exception as e:  # cosmetic: the 📝 button on the Train card works regardless
            log.warning("menu button not set: %s", e)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self.tg:
            await self.tg.close()

    def can_message(self) -> bool:
        return bool(self.tg and self.owner_chat)

    # ---------------- outbound ----------------

    async def notify(self, text: str, source: str, area: str | None = None, keyboard: dict | None = None) -> bool:
        if not self.can_message():
            return False
        await self.tg.send(self.owner_chat, text, keyboard)
        await asyncio.to_thread(self.store.log_message, "out", source, text, area)
        return True

    # ---------------- text conversation (Telegram + dashboard) ----------------

    def _note(self, channel: str, outside: list[dict], resumed: bool = False) -> str:
        parts = []
        if resumed:
            parts.append(
                "A restart cut off your first reply to this message; part of it may already be done. Check "
                "life_overview before adding or changing anything so nothing is duplicated, then reply as normal."
            )
        if outside:
            kinds = {"reminder": "reminder", "mac": "Mac job report"}
            lines = [f"- {kinds.get(m['source'], 'check-in')}: {m['text'][:600]}" for m in outside]
            parts.append("Since your last exchange, the user was sent:\n" + "\n".join(lines))
        if channel == "siri":
            parts.append(
                f"[{self.clock.label_now()}] Channel: Siri. He's talking out loud, hands-free, and your reply "
                "is played to him in the voice of an older Englishwoman. Speak as her: warm, quick, dry British "
                "wit, a little cheeky, unflappable; the odd \"love\" or \"darling\", sparingly; never gushing or "
                "twee. One short sentence (two at most, under 30 words), the answer first. Ending on a question "
                "reopens his mic, so ask only when you can't act without his answer. No lists, emoji, symbols, "
                "links or markdown; say numbers the way people say them. A capture gets a few-word receipt "
                "(\"Logged, love. Five k.\", \"Done, Sunday at six.\"). Never restate his message. If something "
                "could be read two ways, take the obvious reading. When the answer needs detail (a plan, a list, "
                "a link), say the gist; he'll ask for more."
            )
            return "\n\n".join(parts)
        parts.append(
            f"[{self.clock.label_now()}] Channel: {channel} (text chat, not voice). Text like a person "
            "in a chat: one short line, a few words when that's enough. A capture gets a terse receipt "
            "(\"Logged: 5 km run, 9:42/km.\", \"Done. Sunday 18:00.\"). Never restate his message, explain "
            "a conversion or offer alternatives. If something could be read two ways, take the obvious "
            "reading and move on: he corrects you if needed. Don't ask for anything he didn't bring up "
            "unless you can't act without it. Longer only for a plan or summary he asked for, and then "
            "at most 6 short lines. Plain text, no markdown."
        )
        return "\n\n".join(parts)

    async def chat(self, text: str, channel: str = "telegram", resumed: bool = False) -> str:
        """One text turn with Jarvis on the coordinator tier. Serialised: the
        text conversation has a single history."""
        async with self.text_lock:
            outside = await asyncio.to_thread(self.store.unseen_outbound)  # before logging this one
            await asyncio.to_thread(self.store.log_message, "in", "user", text)
            resp = await self.session.turn(
                text,
                conversation=self.text_convo,
                tier=self.coordinator_tier,
                note=self._note(channel, outside, resumed),
            )
            reply = resp.text
            await asyncio.to_thread(self.store.log_message, "out", "chat", reply)
        # a deep_research request made in THIS turn (never another channel's)
        if resp.extra.get("research_topic"):
            asyncio.ensure_future(self._research(resp.extra["research_topic"]))
        return reply

    async def _research(self, topic: str) -> None:
        try:
            # the summary joins the text conversation, not the voice one
            path, summary = await self.session.research(topic, conversation=self.text_convo)
            await self.notify(f"Research done: {topic}\n\n{summary}\n\nSaved as {path.name}", "checkin")
        except Exception as e:
            log.exception("research failed")
            await self.notify(f"The research on \"{topic}\" failed: {e}", "system")

    # ---------------- Telegram ----------------

    async def _poll_loop(self) -> None:
        offset = await asyncio.to_thread(self.store.get_setting, "telegram_offset")
        backoff = 2
        while True:
            try:
                if not self.status["bot"]:
                    me = await self.tg.get_me()
                    self.status["bot"] = me.get("username")
                updates = await self.tg.get_updates(offset, timeout=50)
                self.status.update(telegram="polling", last_poll=to_iso(utc_now()))
                backoff = 2
                for u in updates:
                    offset = u["update_id"] + 1
                    # persist first: a crash mid-reply must not replay the message
                    await asyncio.to_thread(self.store.set_setting, "telegram_offset", offset)
                    asyncio.ensure_future(self._handle_safe(u))
            except asyncio.CancelledError:
                raise
            except TelegramError as e:
                if e.code == 409 and "webhook" in str(e).lower():
                    # a webhook is set: polling needs it gone
                    try:
                        await self.tg.delete_webhook()
                        continue
                    except Exception:
                        pass
                if e.code == 409:
                    # another process polls this bot (e.g. a second Mac running
                    # `make serve`): back off rather than fight over updates
                    self.status["telegram"] = "conflict: another Jarvis is polling this bot"
                else:
                    self.status["telegram"] = f"error: {e}"
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except Exception as e:  # network down etc.
                self.status["telegram"] = f"error: {e}"
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _handle_safe(self, update: dict) -> None:
        try:
            if "callback_query" in update:
                await self._on_button(update["callback_query"])
            elif "message" in update:
                await self._on_message(update["message"])
        except Exception:
            log.exception("telegram update %s failed", update.get("update_id"))

    async def _on_message(self, msg: dict) -> None:
        chat_id = (msg.get("chat") or {}).get("id")
        text = (msg.get("text") or "").strip()
        if self.owner_chat is None:
            # first-run helper: tell the owner which id to configure
            if text.startswith("/start"):
                await self.tg.send(
                    chat_id,
                    f"Hi! Your chat id is {chat_id}. Put TELEGRAM_CHAT_ID={chat_id} in Jarvis's .env "
                    "on the Mac mini, then restart Jarvis (make install-web).",
                )
            return
        if chat_id != self.owner_chat:
            return  # ignore everyone else
        if not text:
            if media.kind(msg):
                await self._on_media(chat_id, msg)
            else:
                await self.tg.send(chat_id, "I can read text, voice notes, photos and files.")
            return
        if text.startswith(("/start", "/help", "/menu")):
            await self.tg.send(chat_id, HELP, board.menu_keyboard())
            await asyncio.to_thread(self.store.set_setting, "menu_version", board.MENU_VERSION)
            return
        google = self._google()
        if text.startswith("/google") or google is not None and google.looks_like_callback(text):
            await self._on_google(chat_id, text)
            return
        if text.startswith("/strava") or self._strava() and self._strava().looks_like_callback(text):
            await self._on_strava(chat_id, text)
            return
        if re.match(r"/plan(@\w+)?(\s|$)", text):
            await asyncio.to_thread(self.store.log_message, "in", "command", text)
            await self.send_plan(chat_id)
            return
        if (text == board.MENU_TRAIN or text.startswith("/train")) and self._coach():
            await asyncio.to_thread(self.store.log_message, "in", "command", text)
            await self.tg.send(chat_id, *(await asyncio.to_thread(coaching.today_card, self._coach(), self.train_app_url)))
            return
        if text == board.MENU_BOARD or text.startswith("/board"):
            await self.send_board(chat_id)
            return
        if text == board.MENU_ADD:
            await self._ask_input(chat_id, {"kind": "new_project", "area": None},
                                  "New project: what's it called?", "Project name")
            return
        if text == board.MENU_LOG:
            lean = await asyncio.to_thread(self._lean)
            if lean is not None:
                line = await asyncio.to_thread(lean.summary)
                await self.tg.send(chat_id, line, await asyncio.to_thread(leaning.day_keyboard, lean))
            else:
                await self.tg.send(chat_id, "Log today:", board.log_keyboard(await self._log_values()))
            return
        if self.mac is not None and re.match(r"/mac(@\w+)?(\s|$)", text, re.I):
            await self._on_mac_command(chat_id, text)
            return
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if reply_to and await self._answer_prompt(chat_id, reply_to, text):
            return
        if reply_to and self.mac is not None:
            job = await asyncio.to_thread(self.mac.by_message, reply_to)
            if job is not None:  # a reply to a job's card or summary: the job's next instruction
                await self._mac_follow_up(chat_id, job, text)
                return
        if text == board.MENU_TODAY or text.startswith("/today"):
            await asyncio.to_thread(self.store.log_message, "in", "command", text)
            summary = await asyncio.to_thread(self.store.today_text, lambda a: self.labels.get(a, a))
            await self.tg.send(chat_id, summary)
            return

        await self._reply(chat_id, text, key=str(msg.get("message_id") or to_iso(utc_now())))

    async def _reply(self, chat_id: int, text: str, key: str, resumed: bool = False) -> None:
        """Answer a message through Jarvis. While the turn runs, the message
        is checkpointed in life.db: if a restart cuts the turn off, the
        checkpoint is still there when Jarvis starts again (resume_cut_off)."""
        await self._checkpoint(key, {"key": key, "text": text, "at": to_iso(utc_now()), "resumed": resumed})
        typing = asyncio.ensure_future(self._keep_typing())
        self._replying += 1
        try:
            try:
                reply = await self.chat(text, "telegram", resumed=resumed)
            except Exception as e:
                log.exception("chat turn failed")
                reply = f"Sorry, something went wrong on my side ({type(e).__name__}). Try again in a moment."
            finally:
                typing.cancel()
            # skipped when a shutdown cancels the turn: the checkpoint stays
            await self._checkpoint(key, None)
            try:
                await self.tg.send(chat_id, reply)  # retries transient failures itself
            except Exception as e:
                log.error("reply not delivered: %s", e)
                await asyncio.to_thread(
                    self.store.log_message, "out", "system", f"(This reply couldn't be delivered to Telegram: {e})"
                )
        finally:
            self._replying -= 1
            self._mac_kick.set()  # a job this turn made: its card goes now, after the reply

    async def _checkpoint(self, key: str, entry: dict | None) -> None:
        async with self._inflight_lock:
            if entry is None:
                self._inflight.pop(key, None)
            else:
                self._inflight[key] = entry
            await asyncio.to_thread(self.store.set_setting, INFLIGHT, list(self._inflight.values()))

    async def resume_cut_off(self) -> None:
        """Messages whose reply a restart cut off: answered now, once. If
        that's too late (the Mac was off a while) or the retry was cut off
        too, he gets one line instead of silence."""
        cut_off, self._cut_off = self._cut_off, []
        if not cut_off or not self.can_message():
            return
        for e in cut_off:
            try:
                fresh = utc_now() - from_iso(e["at"]) < RESUME_WINDOW
                if fresh and not e.get("resumed"):
                    log.info("resuming a reply cut off by a restart")
                    await self._reply(self.owner_chat, e["text"], key=e["key"], resumed=True)
                else:
                    short = " ".join(e["text"].split())
                    short = short if len(short) <= 60 else short[:59] + "…"
                    await self.notify(f"A restart cut off my reply to \"{short}\". Send it again if it still matters.",
                                      "system")
            except Exception:
                log.exception("could not resume a cut-off reply")
        async with self._inflight_lock:  # drop leftovers the loop above didn't re-save
            await asyncio.to_thread(self.store.set_setting, INFLIGHT, list(self._inflight.values()))

    async def _on_media(self, chat_id: int, msg: dict) -> None:
        """A voice note becomes text and goes on as if typed; a photo or file
        is saved in the Jarvis folder, read, and handed to Jarvis."""
        kind = media.kind(msg)
        item = media.attachment(msg)
        caption = (msg.get("caption") or "").strip()
        if (item.get("file_size") or 0) > media.MAX_BYTES:
            await self.tg.send(chat_id, "That's over 20 MB, Telegram's limit for bots. Put it in the Jarvis folder "
                                        "instead and tell me where.")
            return
        typing = asyncio.ensure_future(self._keep_typing())
        try:
            data = await self.tg.download(item["file_id"])
            if kind == "voice":
                try:
                    text = await asyncio.to_thread(self.transcribe, data)
                except Exception as e:
                    log.exception("voice note not transcribed")
                    await self.tg.send(chat_id, f"I couldn't transcribe that ({type(e).__name__}). Try again, or type it.")
                    return
                if not text:
                    await self.tg.send(chat_id, "I couldn't make out any words in that voice note.")
                    return
                said = {k: v for k, v in msg.items() if k not in media.VOICE_KEYS and k != "caption"}
                typing.cancel()
                await self._on_message({**said, "text": f"{caption}\n{text}".strip()})  # as if he'd typed it
                return
            folder = workspace_root(self.cfg) / inbox_name(self.cfg) / "Telegram"
            path = await asyncio.to_thread(media.save, folder, media.file_name(msg, self.clock.now()), data)
            where = str(path.relative_to(workspace_root(self.cfg)))
            if kind == "photo":
                mime = (msg.get("document") or {}).get("mime_type") or "image/jpeg"
                text = media.photo_message(caption, where, await self._describe(data, mime, caption))
            else:
                text = await asyncio.to_thread(media.file_message, caption, where, path.name, data)
        except Exception as e:
            log.exception("telegram %s not handled", kind)
            await self.tg.send(chat_id, f"I couldn't take that {kind} in ({type(e).__name__}). Try again in a moment.")
            return
        finally:
            typing.cancel()
        await self._reply(chat_id, text, key=str(msg.get("message_id") or to_iso(utc_now())))

    async def _describe(self, data: bytes, mime: str, caption: str) -> str | None:
        """What a photo shows, with its text copied out (one vision call)."""
        ready = await asyncio.to_thread(media.prepare_image, data, mime)
        if ready is None:
            return None
        image, image_mime = ready
        ask = media.DESCRIBE + (f"\nHis caption: {caption}" if caption else "")
        content = [{"type": "image", "source": {"type": "base64", "media_type": image_mime,
                                                "data": base64.b64encode(image).decode()}},
                   {"type": "text", "text": ask}]
        try:
            resp = await self.session.llm.chat("You read images carefully and literally.",
                                               [{"role": "user", "content": content}], tier=self.vision_tier)
        except Exception as e:
            log.warning("photo not described: %s", e)
            return None
        return (resp.text or "").strip() or None

    def _strava(self):
        return getattr(self.life, "strava", None)

    def _coach(self):
        return getattr(self.life, "coach", None)

    def _lean(self):
        """The lean goal, once there is a body scan (before that, the plain log rows)."""
        lean = getattr(self.life, "lean", None)
        return lean if lean is not None and lean.active() else None

    def _google(self):
        return getattr(self.life, "google", None)

    async def _on_google(self, chat_id: int, text: str) -> None:
        """/google lists his accounts and sends a sign-in link; the pasted
        localhost address finishes one; /google remove <account> takes one off."""
        g = self._google()
        if g is None:
            await self.tg.send(chat_id, "Google isn't available here.")
            return
        if not g.keys():
            await self.tg.send(chat_id, googling.SETUP)
            return
        if g.looks_like_callback(text):
            try:
                account = await asyncio.to_thread(g.finish_connect, text)
            except Exception as e:
                await self.tg.send(chat_id, f"Google didn't connect: {e}")
                return
            await asyncio.to_thread(self.store.log_message, "in", "command", "/google (connected an account)")
            n = len(await asyncio.to_thread(g.accounts))
            more = f" That's {n} accounts." if n > 1 else ""
            await self.tg.send(chat_id, f"Connected {account}: Gmail, Calendar and Drive are ready.{more} "
                                        "/google adds another.")
            return
        await asyncio.to_thread(self.store.log_message, "in", "command", text.split()[0])
        parts = text.split(maxsplit=2)
        if len(parts) >= 2 and parts[1].lower() in ("remove", "disconnect"):
            try:
                name = await asyncio.to_thread(g.disconnect, parts[2] if len(parts) > 2 else "")
            except Exception as e:
                await self.tg.send(chat_id, f"Couldn't: {e}")
                return
            await self.tg.send(chat_id, f"Removed {name}.")
            return
        accounts = await asyncio.to_thread(g.accounts)
        broken = set(await asyncio.to_thread(g.broken))
        lines = [f"{'⚠ sign in again: ' if a in broken else '✓ '}{a}" for a in accounts]
        head = ("Connected:\n" + "\n".join(lines) + "\n\n") if accounts else ""
        tail = "\n\n/google remove <account> takes one off." if accounts else ""
        url = await asyncio.to_thread(g.connect_url)
        await self.tg.send(chat_id, head + googling.CONNECT + tail,
                           {"inline_keyboard": [[{"text": "Connect Google", "url": url}]]})

    async def _on_coach_button(self, q: dict, message: dict, chat_id: int, action: str, rest: str) -> None:
        """Training taps: setup (co), lift outcome (cx), weight (cw), finish
        (cf), week (cv), today (ct), run done/skipped (cr)."""
        c, mid = self._coach(), message.get("message_id")
        parts = rest.split(":")
        if action == "co":
            i, value = int(parts[0]), (parts[1] if len(parts) > 1 else "")
            draft = (await asyncio.to_thread(self.store.get_setting, "coach_draft") or {}) if value else {}
            if value:
                draft[coaching.SETUP_STEPS[i][0]] = value
                i += 1
            await asyncio.to_thread(self.store.set_setting, "coach_draft", draft)
            await self.tg.answer_callback(q["id"])
            if i < len(coaching.SETUP_STEPS):
                await self.tg.edit_text(chat_id, mid, *coaching.setup_step(i))
                return
            overview = await asyncio.to_thread(lambda: c.setup(
                goal=draft["goal"], lift_days=int(draft["lift_days"]), run_days=int(draft["run_days"]),
                equipment=draft["equipment"], experience=draft["experience"], minutes=int(draft["minutes"])))
            await asyncio.to_thread(self.store.log_message, "in", "button", "Training program set up", c.area)
            text, kb = await asyncio.to_thread(coaching.today_card, c, self.train_app_url)
            await self.tg.edit_text(chat_id, mid, f"✅ Program ready\n{overview}\n\n{text}", kb)
            return
        if action == "cx":
            sid, key, o = int(parts[0]), parts[1], parts[2]
            await asyncio.to_thread(c.record, sid, key, coaching.OUTCOMES[o])
            await self.tg.answer_callback(q["id"], f"{coaching.MARK[coaching.OUTCOMES[o]]} {coaching.LIB[key].short}")
        elif action == "cw":
            sid, key = int(parts[0]), parts[1]
            await self.tg.answer_callback(q["id"])
            await self._ask_input(chat_id, {"kind": "lift_weight", "key": key, "card": mid},
                                  f"Working weight for {coaching.LIB[key].name}, in kg?", "e.g. 62.5")
            return
        elif action == "cf":
            summary = await asyncio.to_thread(c.finish, int(parts[0]))
            await asyncio.to_thread(self.store.log_message, "in", "button", f"Finished lifting: {summary}", c.area)
            await self.tg.answer_callback(q["id"], "✅ Logged")
            text, kb = await asyncio.to_thread(coaching.today_card, c, self.train_app_url)
            await self.tg.edit_text(chat_id, mid, f"{text}\n\n{summary}", kb)
            return
        elif action == "cr":
            await asyncio.to_thread(c.complete_run, int(parts[0]), parts[1] if parts[1] in ("done", "skipped") else "done")
            await self.tg.answer_callback(q["id"], "✅" if parts[1] == "done" else "⏭")
        elif action == "cv":
            await self.tg.answer_callback(q["id"])
            await self.tg.edit_text(chat_id, mid, *(await asyncio.to_thread(coaching.week_card, c, int(parts[0] or 0))))
            return
        else:
            await self.tg.answer_callback(q["id"])
        await self.tg.edit_text(chat_id, mid, *(await asyncio.to_thread(coaching.today_card, c, self.train_app_url)))

    async def _coach_tick(self) -> None:
        """Keep this week's sessions on the calendar and tick off runs Strava saw."""
        c = self._coach()
        if c is None or not c.profile():
            return
        now = utc_now()
        if self._coach_ticked and now - self._coach_ticked < timedelta(minutes=10):
            return
        self._coach_ticked = now
        await asyncio.to_thread(c.plan_week, coaching.monday(self.clock.today()))
        await asyncio.to_thread(c.autocomplete_runs)

    async def _on_strava(self, chat_id: int, text: str) -> None:
        """/strava connects (or reports and syncs); the pasted localhost
        address from Strava's consent page finishes connecting."""
        strava = self._strava()
        if strava is None:
            await self.tg.send(chat_id, "Strava isn't available here.")
            return
        if not strava.keys():
            await self.tg.send(chat_id, STRAVA_SETUP)
            return
        if strava.looks_like_callback(text):
            try:
                name = await asyncio.to_thread(strava.finish_connect, text)
                summary = await asyncio.to_thread(strava.sync)
            except Exception as e:
                await self.tg.send(chat_id, f"Strava didn't connect: {e}")
                return
            await asyncio.to_thread(self.store.log_message, "in", "command", "/strava (connected)")
            await self.tg.send(chat_id, f"Strava connected, {name}. {summary.splitlines()[0]}")
            return
        await asyncio.to_thread(self.store.log_message, "in", "command", "/strava")
        if strava.tokens() and "connect" not in text:
            try:
                summary = await asyncio.to_thread(strava.sync)
            except Exception as e:
                summary = f"Sync failed: {e}"
            await self.tg.send(chat_id, f"{summary.splitlines()[0]} (/strava connect to link again)")
            return
        url = await asyncio.to_thread(strava.connect_url)
        await self.tg.send(chat_id, STRAVA_CONNECT, {"inline_keyboard": [[{"text": "Connect Strava", "url": url}]]})

    async def _maybe_sync_strava(self) -> None:
        strava = self._strava()
        if strava is None or not strava.connected():
            return
        last = await asyncio.to_thread(self.store.get_setting, "strava_last_sync")
        if last and utc_now() - from_iso(last) < STRAVA_EVERY:
            return
        try:
            await asyncio.to_thread(strava.sync)
            self._coach_ticked = None  # new runs: tick off planned ones now
        except Exception as e:  # quiet: the next sweep tries again
            log.warning("strava sync failed: %s", e)
            await asyncio.to_thread(self.store.set_setting, "strava_last_sync", to_iso(utc_now()))

    async def _keep_typing(self) -> None:
        while True:
            await self.tg.typing(self.owner_chat)
            await asyncio.sleep(4.5)

    async def _on_button(self, q: dict) -> None:
        message = q.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if self.owner_chat is None or chat_id != self.owner_chat:
            await self.tg.answer_callback(q["id"])
            return
        action, _, rest = (q.get("data") or "").partition(":")
        if action in ("done", "snooze"):
            await self._on_reminder_button(q, message, chat_id, action, rest)
        elif action == "cp":
            await self.tg.answer_callback(q["id"])
            await self.send_plan(chat_id)
        elif action in ("co", "cx", "cw", "cf", "cv", "ct", "cr") and self._coach():
            try:
                await self._on_coach_button(q, message, chat_id, action, rest)
            except Exception as e:
                log.exception("coach button %r failed", q.get("data"))
                await self.tg.answer_callback(q["id"], f"Couldn't: {e}"[:190])
        elif action == "ln" and self._lean() is not None:
            try:
                await self._on_lean_button(q, message, chat_id, rest)
            except Exception as e:
                log.exception("lean button %r failed", q.get("data"))
                await self.tg.answer_callback(q["id"], f"Couldn't: {e}"[:190])
        elif action == "mj" and self.mac is not None:
            try:
                await self._on_mac_button(q, message, chat_id, rest)
            except Exception as e:
                log.exception("mac button %r failed", q.get("data"))
                await self.tg.answer_callback(q["id"], f"Couldn't: {e}"[:190])
        elif action in ("bd", "pj", "ps", "pn", "pa", "pc", "lg", "tk"):
            try:
                await self._on_board_button(q, message, chat_id, action, rest)
            except Exception:
                log.exception("board button %r failed", q.get("data"))
                await self.tg.answer_callback(q["id"], "Something went wrong there.")
        else:
            await self.tg.answer_callback(q["id"])

    async def _on_reminder_button(self, q: dict, message: dict, chat_id: int, action: str, rest: str) -> None:
        rid_text, _, arg = rest.partition(":")
        rid = int(rid_text) if rid_text.isdigit() else -1
        reminder = await asyncio.to_thread(self.store.get_reminder, rid)
        if reminder is None:
            await self.tg.answer_callback(q["id"], "That reminder no longer exists.")
            return
        if action == "done":
            await asyncio.to_thread(self.store.complete, rid)
            status = "✅ Done"
        elif action == "snooze":
            until = self.clock.tomorrow_morning() if arg == "tomorrow" else utc_now() + timedelta(minutes=int(arg or 60))
            await asyncio.to_thread(self.store.snooze, rid, until)
            status = f"⏰ Snoozed until {self.clock.when(until)}"
        else:
            await self.tg.answer_callback(q["id"])
            return
        await self.tg.answer_callback(q["id"], status)
        original = message.get("text") or f"⏰ {reminder['text']}"
        await self.tg.edit_text(chat_id, message["message_id"], f"{original}\n\n{status}")
        await asyncio.to_thread(
            self.store.log_message, "in", "button", f"{status}: {reminder['text']}", reminder["area"]
        )

    # ---------------- Mac jobs: Claude Code on this Mac (see mac.py) ----------------

    async def _mac_loop(self) -> None:
        while True:
            try:
                await self.mac_sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("mac sweep failed")
            try:
                busy = await asyncio.to_thread(self.mac.busy)
                await asyncio.wait_for(self._mac_kick.wait(), timeout=MAC_BUSY_S if busy else MAC_IDLE_S)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(MAC_IDLE_S)
            self._mac_kick.clear()

    async def mac_sweep(self) -> None:
        """Run the jobs (start, follow, end), then bring Telegram up to date:
        each active job's card, and each ended job's summary, once."""
        await asyncio.to_thread(self.mac.tick)
        if not self.can_message():
            return
        for job in await asyncio.to_thread(self.mac.to_show):
            await self._mac_card(job)
            if job["status"] in macjobs.ENDED and not job["reported"]:
                await self._mac_report(job)

    async def _mac_card(self, job: dict, force: bool = False) -> None:
        text, keyboard = macjobs.card(job)
        if job["card_id"] is None:
            if job["status"] not in macjobs.ACTIVE or self._replying:
                return  # an ended job just gets its summary; a new one waits for Jarvis's reply
            mid = await self.tg.send(self.owner_chat, text, keyboard)
            await asyncio.to_thread(self.mac.update, job["id"], card_id=mid)
            self._mac_shown[job["id"]] = (text, time.monotonic())
            return
        shown, at = self._mac_shown.get(job["id"], (None, 0.0))
        if text == shown:
            return
        if job["status"] == "running" and not force and time.monotonic() - at < MAC_EDIT_EVERY:
            return
        await self.tg.edit_text(self.owner_chat, job["card_id"], text, keyboard)
        self._mac_shown[job["id"]] = (text, time.monotonic())

    async def _mac_report(self, job: dict) -> None:
        text = macjobs.report(job)
        mid = await self.tg.send(self.owner_chat, text, reply_to=job["card_id"])
        await asyncio.to_thread(self.mac.update, job["id"], reported=1, result_id=mid)
        await asyncio.to_thread(self.store.log_message, "out", "mac", text)
        self._mac_shown.pop(job["id"], None)

    async def _on_mac_button(self, q: dict, message: dict, chat_id: int, rest: str) -> None:
        jid, _, op = rest.partition(":")
        job = await asyncio.to_thread(self.mac.get, int(jid)) if jid.isdigit() else None
        if job is None:
            await self.tg.answer_callback(q["id"], "That job no longer exists.")
            return
        if job["card_id"] is None:
            await asyncio.to_thread(self.mac.update, job["id"], card_id=message.get("message_id"))
        before = job["status"]
        if op == "go":
            job = await asyncio.to_thread(self.mac.approve, job["id"])
        elif op == "x":
            job = await asyncio.to_thread(self.mac.cancel, job["id"])
        elif op == "stop":
            job = await asyncio.to_thread(self.mac.stop, job["id"])
        label = {"queued": "▶ Starting", "cancelled": "✖ Cancelled", "stopped": "■ Stopped"}.get(job["status"])
        if job["status"] == before or label is None:
            label = f"It's {job['status']} already"
        else:
            await asyncio.to_thread(self.store.log_message, "in", "button", f"{label}: Mac job #{job['id']}")
        await self.tg.answer_callback(q["id"], label)
        await self._mac_card({**job, "card_id": message.get("message_id")}, force=True)
        self._mac_kick.set()

    async def _mac_follow_up(self, chat_id: int, job: dict, text: str) -> None:
        await asyncio.to_thread(self.store.log_message, "in", "mac", f"(to Mac job #{job['id']}) {text}")
        try:
            new = await asyncio.to_thread(self.mac.follow_up, job, text, True)
        except Exception as e:
            await self.tg.send(chat_id, f"Couldn't: {e}")
            return
        if new["id"] == job["id"]:  # not started yet: it went into the brief
            await self._mac_card(new, force=True)
        self._mac_kick.set()

    async def _on_mac_command(self, chat_id: int, text: str) -> None:
        """/mac lists the jobs; /mac [project:] task starts one now (typing it is the go-ahead)."""
        await asyncio.to_thread(self.store.log_message, "in", "command", text)
        targets = self.mac.targets()
        project, task = macjobs.parse_command(text, targets)
        if not task:
            jobs = await asyncio.to_thread(self.mac.recent, 5)
            lines = [f"#{j['id']} {j['target']} · {j['status']}: {macjobs._short(j['task'], 60)}" for j in jobs]
            await self.tg.send(chat_id, (
                "/mac project: task, and Claude Code does it on the Mac now. Projects: " + ", ".join(targets)
                + "\n\n" + ("\n".join(lines) or "No jobs yet.")))
            return
        try:
            await asyncio.to_thread(self.mac.create, project or macjobs.GENERAL, task, True)
        except Exception as e:
            await self.tg.send(chat_id, f"Couldn't: {e}")
            return
        self._mac_kick.set()

    # ---------------- board, menu and tap-to-log (no model calls) ----------------

    async def announce_menu(self) -> None:
        """Send the menu bar once per MENU_VERSION, so the buttons appear
        without the user having to type /start again."""
        try:
            if not self.can_message():
                return
            if await asyncio.to_thread(self.store.get_setting, "menu_version") == board.MENU_VERSION:
                return
            await self.tg.send(self.owner_chat, MENU_NEWS.get(board.MENU_VERSION, MENU_NEWS[1]), board.menu_keyboard())
            await asyncio.to_thread(self.store.set_setting, "menu_version", board.MENU_VERSION)
        except Exception as e:
            log.warning("could not send the menu bar: %s", e)

    def _area(self, area_id: str | None):
        return next((a for a in self.areas if a.id == area_id), None)

    async def _board_view(self, area_id: str | None = None) -> tuple[str, dict]:
        projects = await asyncio.to_thread(self.store.projects)
        counts = await asyncio.to_thread(self.store.task_counts)
        return board.board_view(projects, self.areas, area_id, counts)

    async def _card(self, item: dict) -> tuple[str, dict]:
        """A project card with its tracker (open tasks, and the last 3 days' ticks)."""
        tasks = await asyncio.to_thread(self.store.project_tasks, item["id"], 3)
        return board.project_card(item, self._area(item["area"]), tasks)

    async def send_board(self, chat_id: int) -> None:
        await self.tg.send(chat_id, *(await self._board_view()))

    async def _ask_input(self, chat_id: int, pending: dict, prompt: str, placeholder: str) -> None:
        """Ask for typed text with a force-reply prompt; the reply to that
        exact message is the answer (anything else is normal chat)."""
        mid = await self.tg.send(chat_id, prompt, board.force_reply(placeholder))
        await asyncio.to_thread(self.store.set_setting, "pending_input", {**pending, "prompt_id": mid})

    async def _answer_prompt(self, chat_id: int, reply_to: int, text: str) -> bool:
        pending = await asyncio.to_thread(self.store.get_setting, "pending_input")
        if not pending or pending.get("prompt_id") != reply_to:
            return False
        await asyncio.to_thread(self.store.set_setting, "pending_input", None)
        await asyncio.to_thread(self.store.log_message, "in", "button", text)
        if pending["kind"] == "next_step":
            item = await asyncio.to_thread(lambda: self.store.update_item(int(pending["item"]), next_step=text))
            if item is None:
                await self.tg.send(chat_id, "That project no longer exists.")
                return True
            await self.tg.send(chat_id, *(await self._card(item)))
        elif pending["kind"] == "lift_weight":
            c = self._coach()
            try:
                kg = float(text.lower().replace("kg", "").replace(",", ".").strip())
                await asyncio.to_thread(c.set_weight, pending["key"], kg)
            except (ValueError, TypeError) as e:
                await self.tg.send(chat_id, f"Couldn't set that: {e}. Tap ⚖ again.")
                return True
            await self.tg.send(chat_id, *(await asyncio.to_thread(coaching.today_card, c, self.train_app_url)))
        elif pending["kind"] in ("lean_weight", "lean_waist"):
            lean = self._lean()
            weight = pending["kind"] == "lean_weight"
            try:
                value = float(re.sub(r"[^0-9.,]", "", text).replace(",", "."))
                await asyncio.to_thread(lean.log_weight if weight else lean.log_waist, value)
            except (ValueError, TypeError, AttributeError):
                await self.tg.send(chat_id, f"Couldn't log that. Send just the number, in {'kg' if weight else 'cm'}.")
                return True
            ph = await asyncio.to_thread(lean.physique)
            await self.tg.send(chat_id, f"{'⚖' if weight else '📏'} {value:g} {'kg' if weight else 'cm'} · "
                                        f"physique {leaning.bar(ph['pct'])} {ph['pct']}%")
        elif pending["kind"] == "new_project":
            title = " ".join(text.split())[:120]
            if pending.get("area") and self._area(pending["area"]):
                await self._create_project(chat_id, pending["area"], title)
            else:
                await asyncio.to_thread(self.store.set_setting, "pending_project_title", title)
                await self.tg.send(chat_id, f"Which area for \"{title}\"?", board.area_picker(self.areas))
        return True

    async def _create_project(self, chat_id: int, area_id: str, title: str, message_id: int | None = None) -> None:
        item = await asyncio.to_thread(self.store.add_item, area_id, "project", title)
        text, keyboard = await self._card(item)
        if message_id is None:
            await self.tg.send(chat_id, text, keyboard)
        else:
            await self.tg.edit_text(chat_id, message_id, text, keyboard)

    async def _log_values(self) -> dict:
        ids = [a.id for a in self.areas]

        def read() -> dict:
            out = {}
            for key in board.LOG_ROWS:
                area, metric, _ = board.log_target(key, ids)
                out[key] = self.store.today_value(area, metric)
            return out

        return await asyncio.to_thread(read)

    async def _on_board_button(self, q: dict, message: dict, chat_id: int, action: str, rest: str) -> None:
        mid = message.get("message_id")
        first, _, second = rest.partition(":")
        if action == "bd":
            area = first if self._area(first) else None
            await self.tg.answer_callback(q["id"])
            await self.tg.edit_text(chat_id, mid, *(await self._board_view(area)))
            return
        if action == "tk":
            task = await asyncio.to_thread(self.store.get_item, int(first)) if first.isdigit() else None
            parent = await asyncio.to_thread(self.store.get_item, task["parent_id"]) if task and task.get("parent_id") else None
            if parent is None:
                await self.tg.answer_callback(q["id"], "That task is no longer on a tracker.")
                return
            if task["status"] == "open":
                await asyncio.to_thread(lambda: self.store.update_item(task["id"], status="done"))
                await asyncio.to_thread(self.store.log_message, "in", "button", f"☑ {task['title']} ({parent['title']})",
                                        parent["area"])
            await self.tg.answer_callback(q["id"], f"☑ {task['title'][:60]}")
            await self.tg.edit_text(chat_id, mid, *(await self._card(parent)))
            return
        if action == "pa":
            await self.tg.answer_callback(q["id"])
            await self._ask_input(chat_id, {"kind": "new_project", "area": first or None},
                                  "New project: what's it called?", "Project name")
            return
        if action == "pc":
            title = await asyncio.to_thread(self.store.get_setting, "pending_project_title")
            if not title or not self._area(first):
                await self.tg.answer_callback(q["id"], "Tap ➕ Add and send the name again.")
                return
            await asyncio.to_thread(self.store.set_setting, "pending_project_title", None)
            await self.tg.answer_callback(q["id"], "Added")
            await self._create_project(chat_id, first, title, mid)
            return
        if action == "lg":
            if first not in board.LOG_ROWS:
                await self.tg.answer_callback(q["id"])
                return
            value = float(second)
            area, metric, unit = board.log_target(first, [a.id for a in self.areas])
            await asyncio.to_thread(self.store.set_today_log, area, metric, value, unit)
            label = board.log_confirmation(first, value)
            await asyncio.to_thread(self.store.log_message, "in", "button", label, area)
            await self.tg.answer_callback(q["id"], f"{label} ✓")
            await self.tg.edit_keyboard(chat_id, mid, board.log_keyboard(await self._log_values()))
            return

        # project actions: pj / ps / pn carry the project id first
        item = await asyncio.to_thread(self.store.get_item, int(first)) if first.isdigit() else None
        if item is None or item["kind"] != "project":
            await self.tg.answer_callback(q["id"], "That project no longer exists.")
            return
        if action == "pn":
            await self.tg.answer_callback(q["id"])
            await self._ask_input(chat_id, {"kind": "next_step", "item": item["id"]},
                                  f"Next step for \"{item['title']}\"?", "Next step")
            return
        if action == "ps" and second in ("todo", "doing", "waiting", "done"):
            patch = {"status": "done"} if second == "done" else {"stage": second}
            item = await asyncio.to_thread(lambda: self.store.update_item(item["id"], **patch))
            label = f"{board.STAGE_ICON[second]} {board.STAGE_NAME[second]}"
            await asyncio.to_thread(self.store.log_message, "in", "button", f"{label}: {item['title']}", item["area"])
            await self.tg.answer_callback(q["id"], label)
        else:
            await self.tg.answer_callback(q["id"])
        await self.tg.edit_text(chat_id, mid, *(await self._card(item)))

    # ---------------- scheduler ----------------

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await self.send_due_reminders()
                await asyncio.to_thread(self.store.set_setting, "scheduler_last_sweep", to_iso(utc_now()))
                await self._due_checkins()
                await self._maybe_backup()
                await self._maybe_build_plans()
                await self._maybe_sync_strava()
                await self._coach_tick()
                if self.life.index is not None:  # never blocks: refreshes in its own thread when stale
                    await asyncio.to_thread(self.life.index.refresh_soon)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler sweep failed")
            await asyncio.sleep(20)

    async def send_due_reminders(self) -> int:
        if not self.can_message():
            return 0  # leave them pending until Telegram is configured
        sent = 0
        for r in await asyncio.to_thread(self.store.claim_due):
            repeat = "" if r["recurrence"] == "none" else f" · repeats {r['recurrence']}"
            try:
                await self.tg.send(
                    self.owner_chat,
                    f"⏰ {r['text']}\n{self.labels.get(r['area'], r['area'])}{repeat}",
                    reminder_keyboard(r["id"]),
                )
            except Exception as e:
                log.warning("reminder %s send failed: %s", r["id"], e)
                await asyncio.to_thread(self.store.release, r["id"])
                continue
            await asyncio.to_thread(self.store.mark_sent, r)
            await asyncio.to_thread(
                self.store.log_message, "out", "reminder", f"⏰ {r['text']} (reminder #{r['id']})", r["area"]
            )
            sent += 1
        return sent

    async def _due_checkins(self) -> None:
        if not self.can_message():
            return
        for ci in self.checkins:
            slot = self.clock.last_slot(ci.time, ci.days)
            key = f"checkin_last:{ci.key}"
            last = await asyncio.to_thread(self.store.get_setting, key)
            if last is None:
                # first run after install: start counting from now, don't fire late
                await asyncio.to_thread(self.store.set_setting, key, to_iso(slot))
                continue
            running = f"checkin_running:{ci.key}"
            if ci.key not in self._running_checkins:
                cut = await asyncio.to_thread(self.store.get_setting, running)
                if cut:
                    # a restart cut this check-in off mid-run: run it again, once, if still in time
                    await asyncio.to_thread(self.store.set_setting, running, None)
                    if cut.get("attempt", 1) < 2 and utc_now() - from_iso(cut["slot"]) <= timedelta(
                            minutes=ci.catch_up_min):
                        log.info("resuming check-in %s cut off by a restart", ci.key)
                        asyncio.ensure_future(self._run_checkin_safe(ci, cut["slot"], attempt=2))
                        continue
            if last >= to_iso(slot):
                continue
            await asyncio.to_thread(self.store.set_setting, key, to_iso(slot))
            if utc_now() - slot > timedelta(minutes=ci.catch_up_min):
                log.info("skipped check-in %s: the Mac was off at %s", ci.key, slot)
                continue
            asyncio.ensure_future(self._run_checkin_safe(ci, to_iso(slot)))

    async def _run_checkin_safe(self, ci: CheckIn, slot: str | None = None, attempt: int = 1) -> None:
        running = f"checkin_running:{ci.key}"
        self._running_checkins.add(ci.key)
        await asyncio.to_thread(self.store.set_setting, running, {"slot": slot or to_iso(utc_now()), "attempt": attempt})
        try:
            await self.run_checkin(ci)
        except Exception as e:
            log.exception("check-in %s failed", ci.key)
            await self.notify(f"My {ci.label} check-in failed ({type(e).__name__}). I'll try again next time.", "system")
        finally:
            self._running_checkins.discard(ci.key)
        # skipped when a shutdown cancels the run: the marker stays for the next start
        await asyncio.to_thread(self.store.set_setting, running, None)

    async def run_checkin(self, ci: CheckIn) -> str:
        """A scheduled turn: a fresh conversation on the coordinator tier,
        whose final answer is sent to Telegram."""
        resp = await self.session.turn(
            f"[scheduled check-in: {ci.label}] {ci.task}",
            conversation=Conversation(4),
            tier=self.coordinator_tier,
            note=(
                f"[{self.clock.label_now()}] Automated check-in: nobody is waiting on a live reply. Your "
                "reply text is sent to the user on Telegram as one message, like a text from a friend: "
                "as few words as possible, no greeting or sign-off, skip anything empty. Plain text, no "
                "markdown. Reply with just NOTHING if there is genuinely nothing worth sending."
            ),
            learn=False,
        )
        text = (resp.text or "").strip()
        if text.upper() == "NOTHING":
            text = ""
        text, keyboard = await self._checkin_extras(ci, text)
        if text:
            await self.notify(text, "checkin", keyboard=keyboard)
        if resp.extra.get("research_topic"):
            asyncio.ensure_future(self._research(resp.extra["research_topic"]))
        return text

    async def _checkin_extras(self, ci: CheckIn, text: str) -> tuple[str, dict | None]:
        """The buttons (and the lean goal's line) that go under a check-in.
        With a body scan, the evening rows score the day and the morning
        brief carries a one-tap weigh-in, so they're sent even when the
        check-in itself has nothing to say."""
        lean = await asyncio.to_thread(self._lean)
        if ci.buttons == "daily-log":
            if lean is None:
                return text, (board.log_keyboard(await self._log_values()) if text else None)
            line = await asyncio.to_thread(lean.summary)
            return _join(text, line), await asyncio.to_thread(leaning.day_keyboard, lean)
        if ci.buttons == "weigh-in" and lean is not None:
            line = await asyncio.to_thread(lean.morning)
            sunday = self.clock.today().weekday() == 6
            return _join(text, line), await asyncio.to_thread(leaning.morning_keyboard, lean, sunday)
        return text, None

    async def _on_lean_button(self, q: dict, message: dict, chat_id: int, rest: str) -> None:
        """A tap on the evening rows or the morning weigh-in: log it, then
        refresh the score line and the ticks in the same message."""
        lean = self._lean()
        key, _, val = rest.partition(":")
        if key in ("wo", "xo"):
            await self.tg.answer_callback(q["id"])
            weight = key == "wo"
            await self._ask_input(chat_id, {"kind": "lean_weight" if weight else "lean_waist"},
                                  "Weight this morning, in kg?" if weight else "Waist at the navel, relaxed, in cm?",
                                  "e.g. 86.4" if weight else "e.g. 91.5")
            return
        value = float(val)
        if key == "w":
            await asyncio.to_thread(lean.log_weight, value)
        elif key == "x":
            await asyncio.to_thread(lean.log_waist, value)
        elif key in leaning.ROWS:
            await asyncio.to_thread(lean.set, key, value)
        else:
            await self.tg.answer_callback(q["id"])
            return
        label = leaning.tap_label(key, value)
        await asyncio.to_thread(self.store.log_message, "in", "button", label, lean._area(key))
        await self.tg.answer_callback(q["id"], f"{label} ✓")
        old = message.get("text") or ""
        base = "" if old.startswith("🎯") else old.split("\n\n🎯")[0]
        if key in ("w", "x"):
            buttons = [b.get("callback_data", "") for row in (message.get("reply_markup") or {}).get("inline_keyboard", [])
                       for b in row]
            waist = any(d.startswith("ln:x") for d in buttons)
            line = await asyncio.to_thread(lean.morning)
            keyboard = await asyncio.to_thread(leaning.morning_keyboard, lean, waist)
        else:
            line = await asyncio.to_thread(lean.summary)
            keyboard = await asyncio.to_thread(leaning.day_keyboard, lean)
        await self.tg.edit_text(chat_id, message["message_id"], _join(base, line), keyboard)

    def checkin_by_key(self, key: str) -> CheckIn | None:
        return next((c for c in self.checkins if c.key == key), None)

    # ---------------- his plan as PDFs ----------------

    def plan_docs(self) -> plandoc.PlanDocs | None:
        """The workout and eating plan PDFs in the Fitness folder (the area
        the coach logs to), or None without one."""
        coach = self._coach()
        area = self._area(coach.area if coach is not None else "fitness")
        if area is None:
            return None
        return plandoc.PlanDocs(workspace_root(self.cfg) / area.folder, self.store, self.clock,
                                coach, getattr(self.life, "lean", None))

    async def send_plan(self, chat_id: int) -> None:
        docs = self.plan_docs()
        if docs is None:
            await self.tg.send(chat_id, "No Fitness folder, so no plan yet.")
            return
        await self.tg.typing(chat_id)
        try:
            files = await asyncio.to_thread(docs.files)
        except Exception as e:
            log.warning("plan PDFs failed: %s", e)
            await self.tg.send(chat_id, f"Couldn't make the PDFs: {e}")
            return
        if not files:
            await self.tg.send(chat_id, "No plan yet. Text me \"plan my training\" and I'll write one.")
            return
        for f in files:
            await self.tg.send_document(chat_id, f)
        await asyncio.to_thread(self.store.log_message, "out", "plan", ", ".join(f.name for f in files))

    async def _maybe_build_plans(self) -> None:
        """Nightly, so the PDFs in iCloud show this week and his latest
        numbers (rewritten only when something in them changed)."""
        now = self.clock.now()
        today = now.date().isoformat()
        if now.hour < 3 or await asyncio.to_thread(self.store.get_setting, "plan_docs_last") == today:
            return
        await asyncio.to_thread(self.store.set_setting, "plan_docs_last", today)
        docs = self.plan_docs()
        if docs is None:
            return
        try:
            await asyncio.to_thread(docs.build)
        except Exception as e:
            log.warning("nightly plan PDFs failed: %s", e)

    async def _maybe_backup(self) -> None:
        now = self.clock.now()
        today = now.date().isoformat()
        if now.hour < 3 or await asyncio.to_thread(self.store.get_setting, "backup_last") == today:
            return
        # one attempt per day: a blocked iCloud folder shouldn't retry (and
        # log) every 20 seconds
        await asyncio.to_thread(self.store.set_setting, "backup_last", today)
        try:
            await asyncio.to_thread(self.backup)
        except Exception as e:
            log.warning("nightly backup failed: %s", e)

    def backup(self) -> str:
        folder = workspace_root(self.cfg) / "_backups"
        dest = folder / f"life-{self.clock.today().isoformat()}.db"
        self.store.backup_to(dest)
        olds = sorted(folder.glob("life-*.db"))
        for old in olds[: max(0, len(olds) - self.backup_keep)]:
            old.unlink(missing_ok=True)
        return str(dest)

    # ---------------- dashboard + status ----------------

    def status_dict(self) -> dict:
        sweep = self.store.get_setting("scheduler_last_sweep")
        return {
            "telegram": {
                **self.status,
                "configured": bool(self.tg),
                "chat_id_set": self.owner_chat is not None,
                "last_poll": self.clock.when(self.status["last_poll"]) if self.status["last_poll"] else None,
            },
            "scheduler_last_sweep": self.clock.when(sweep) if sweep else None,
            "scheduler_ok": bool(sweep) and utc_now() - from_iso(sweep) < timedelta(minutes=2),
            "folder": folder_status(self.cfg),
            "full_disk_access_target": full_disk_access_target(),
            "timezone": self.clock.tz_name,
            "index": self.life.index.status() if self.life.index is not None else None,
            "mac": self.mac.status() if self.mac is not None else None,
            "google": self._google().status() if self._google() is not None else None,
            "coordinator_model": self.cfg["llm"]["tiers"][self.coordinator_tier]["model"],
            "area_model": self.cfg["llm"]["tiers"].get(self.life.agents.tier_name, {}).get("model"),
            "checkins": [
                {"key": c.key, "label": c.label, "next": self.clock.when(self.clock.next_slot(c.time, c.days))}
                for c in self.checkins
            ],
        }

    def dashboard(self) -> dict:
        when = self.clock.when
        s = self.store
        now = self.clock.now()
        return {
            "now": self.clock.label_now(),
            "date_label": f"{now:%A %d %B}",
            "hour": now.hour,
            "areas": [
                {"id": a.id, "name": a.name, "emoji": a.emoji, "folder": a.folder, "blurb": a.blurb}
                for a in self.areas
            ],
            "upcoming": [
                {"id": r["id"], "area": r["area"], "text": r["text"], "when": when(r["due_at"]),
                 "recurrence": r["recurrence"]}
                for r in s.upcoming_reminders(days=7, limit=30)
            ],
            "awaiting": [
                {"id": r["id"], "area": r["area"], "text": r["text"], "when": when(r["last_sent_at"] or r["due_at"])}
                for r in s.awaiting_reminders(8)
            ],
            "items": [
                {"id": i["id"], "area": i["area"], "kind": i["kind"], "title": i["title"],
                 "priority": i["priority"], "due_date": i["due_date"]}
                for i in s.open_items(limit=200)
            ],
            "logs": [
                {"id": l["id"], "area": l["area"], "metric": l["metric"], "value": l["value"],
                 "unit": l["unit"], "note": l["note"], "when": when(l["logged_at"])}
                for l in s.get_logs(days=14, limit=60)
            ],
            "messages": [
                {"id": m["id"], "direction": m["direction"], "source": m["source"], "area": m["area"],
                 "text": m["text"], "when": when(m["created_at"])}
                for m in s.recent_messages(25)
            ],
            "default_due": self.clock.input_value((now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)),
            "status": self.status_dict(),
        }
