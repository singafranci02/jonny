"""Siri: talk to Jarvis hands-free from the iPhone ("Hey Siri, Jarvis").

The Shortcut (Action button or Siri): dictate, POST /siri, play her reply
(an mp3 in Jarvis's British female voice, config siri.voice), and stop. It
only listens again when she asked him something. Each turn is the same text
conversation as Telegram (one history, one memory); only the reply style
changes, to a sentence or two that reads well aloud. Siri has its own key,
SIRI_TOKEN, which opens /siri and nothing else, so the main JARVIS_TOKEN
never lives on the phone.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata

log = logging.getLogger(__name__)

# the whole utterance has to be one of these, so "stop the solana jobs" still
# reaches Jarvis; a bare "no" doesn't end it either (it may answer a question)
BYE = re.compile(
    r"(stop|cancel|quit|exit|bye|bye bye|goodbye|good ?night|see (you|ya)( later)?|later|"
    r"(that'?s|that is) (all|it|everything)|nothing( else)?|no thanks?|no thank you|thanks?( you)?|"
    r"cheers|never ?mind|all good|(i'?m|i am) (good|done)|done|ok(ay)? thanks?)( jarvis)?"
)
WAIT_S = 40  # Siri drops a web request after about a minute
LATE = "Still working on that. I'll text you the answer."
URL = re.compile(r"https?://\S+")
SAY_AS = {"°": " degrees", "→": " to ", "·": ", ", "&": " and "}


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w' ]", " ", (text or "").lower())).strip()


def is_bye(text: str) -> bool:
    words = _plain(text)
    return not words or bool(BYE.fullmatch(words))


def speakable(text: str) -> str:
    """The reply as Siri should read it: no emoji, bars, markdown or links,
    and each line its own sentence."""
    text = URL.sub("the link", text or "")
    for ch, said in SAY_AS.items():
        text = text.replace(ch, said)
    text = "".join(
        " " if unicodedata.category(ch) in ("So", "Sk", "Cs") or ch in "️‍⃣*_`#>|~•" else ch
        for ch in text
    )
    lines = [re.sub(r"\s+", " ", ln).strip(" -:,") for ln in text.splitlines()]
    lines = [ln if ln[-1] in ".!?" else ln + "." for ln in lines if ln]
    return re.sub(r"\s+([.,!?])", r"\1", " ".join(lines)).strip()


async def answer(life, text: str) -> dict:
    """One Siri turn. {"say": ...}, plus "end": "yes" when the Shortcut
    should stop listening."""
    if is_bye(text):
        return {"say": "Talk soon.", "end": "yes"}
    task = asyncio.ensure_future(life.chat(text.strip(), "siri"))
    done, _ = await asyncio.wait({task}, timeout=WAIT_S)
    if not done:
        task.add_done_callback(lambda t: asyncio.ensure_future(_text_late(life, t)))
        return {"say": LATE, "end": "yes"}
    try:
        reply = task.result()
    except Exception:
        log.exception("siri turn failed")
        return {"say": "Something went wrong on the Mac. Try me on Telegram.", "end": "yes"}
    say = speakable(reply) or "Done."
    # one question, one answer: the mic only reopens when she asked him something
    return {"say": say} if say.endswith("?") else {"say": say, "end": "yes"}


async def _text_late(life, task: asyncio.Task) -> None:
    """A reply that missed Siri's wait goes to Telegram instead (already in
    the chat history, so it's sent, not logged again)."""
    if task.cancelled() or task.exception() is not None or not life.can_message():
        return
    try:
        await life.tg.send(life.owner_chat, task.result())
    except Exception:
        log.exception("couldn't text the late siri reply")
