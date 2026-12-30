import asyncio
import io
import os
import re
import signal
import time
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone

import aiohttp
from telebot.async_telebot import AsyncTeleBot
from telebot.asyncio_helper import (ApiHTTPException, ApiInvalidJSONException,
                                    ApiTelegramException, RequestTimeout)
from telebot.types import InputFile, ReactionTypeEmoji, User

from telethon import TelegramClient, events, utils
from telethon.errors import (AuthKeyDuplicatedError, AuthKeyUnregisteredError,
                             BotResponseTimeoutError, SessionRevokedError,
                             UserDeactivatedBanError)
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import MessageMediaWebPage, ReactionEmoji

# ---------------------------------------------------------------------------
# Existing configuration (unchanged)
# ---------------------------------------------------------------------------

# Read token directly from Railway variables
BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')

# VERIFIED against Telegram's getChat on 2026-08-25, because the labels on
# these two numbers were the wrong way round everywhere - in the code, in the
# tests and in CLAUDE.md - and nothing had ever checked them:
#
#   7578145913  first_name 'Larry'  @Larryyxx
#   7418675217  first_name 'Ethan'  @ethannxxxx
#
# Both accounts belong to the SAME person, so nothing ever reached a stranger.
# It still mattered: _user_ids below seeded each handle with the OTHER one's
# id, so on every fresh boot - and Railway wipes memory on every deploy - a DM
# addressed to @larryyxx arrived on the @ethannxxxx account and vice versa.
# The Larry account is the one that is actually IN the handling groups, so the
# "send the screenshot" notices were landing on the account that cannot see the
# group they are about. It self-healed once either account spoke in a watched
# chat (remember_user), which is exactly the window after a deploy.
#
# Named constants, so a future reader never has to hold the numbers in their
# head. Do not re-inline them.
LARRY_ID = 7578145913        # @Larryyxx - the bot owner account
ETHAN_ID = 7418675217        # @ethannxxxx - the personal account

# Who notify_admin() reaches: the operational alerts - forwarding is down, a
# send failed, a ❤ could not be placed, catch-up left something behind.
#
# LARRY, deliberately, confirmed 2026-08-25: both accounts belong to the same
# person, and the bot owner is the Larry one. The comments throughout this file
# that say "Ethan is told" are loose shorthand for "the admin account" - they
# do not mean @ethannxxxx, and this line is the authority, not them.
ADMIN_ID = int(os.getenv('ADMIN_ID') or LARRY_ID)
KEYWORDS = ['You received']

FORWARD_RULES = {
    # MH X LARRY GROUP 2 (channel) -> CHIME PICCASO
    -1003894781195: [-5350880041],
    # Chime Rev & out no-7 -> CHIME GAFFER
    -1002335630148: [-5580596463],
    # MH x LARRY VENMO -> PICCASO VENMO
    #
    # PICCASO VENMO only since 2026-12-18 - the user's call: venmo runs for
    # piccaso alone, payments AND cashouts, and GAFFER VENMO is off entirely
    # (see FORMER_TARGETS). It fanned out to both until 2026-08-18, fed GAFFER
    # VENMO only until 2026-10-14, and both again until today. Putting GAFFER
    # VENMO back means adding it here AND to CASHOUT_ROUTES, with a
    # FEED_STARTED stamp so the boot sweep does not back-fill what it missed.
    #
    # The source was -5339749243 until 2026-08-18. That group was RE-CREATED,
    # and a new group gets a new id even under the same name with the same
    # people in it, so the old id resolved to nothing and every venmo payment
    # went unforwarded for half an hour with only a console line to show for
    # it. warn_missing_sources() now says so out loud.
    -1004298140797: [-5306739731],
}

# Sources where ONLY bot messages may be forwarded, never humans. Messages from
# people in these chats are ignored even if they match a keyword.
BOT_ONLY_SOURCES = {
    -1002335630148,
    # MH X LARRY GROUP 2 since 2026-10-14, so its route runs exactly as Chime
    # Rev's does. Until then a human pasting a notification there was forwarded
    # (unbooked); now only the notification bot's posts count, as everywhere.
    -1003894781195,
    # Added with the venmo cashout route on 2026-08-18, for the same reason
    # Chime Rev is here: the moment a group also HANDLES cashouts, people talk
    # in it. A crew member pasting a payment notification by hand - or quoting
    # one back while discussing it - would otherwise be forwarded and booked as
    # a fresh deposit. Only the notification bot's own posts count.
    -1004298140797,
}

# ---------------------------------------------------------------------------
# Telethon configuration (new)
#
# Telethon is used for READING ONLY. It logs in as your user account so it can
# see messages posted by other bots, which the Bot API never delivers. Nothing
# is ever sent from the user account - every outgoing message still goes out
# through `bot` (your bot token) below.
# ---------------------------------------------------------------------------

API_ID = os.getenv('TELEGRAM_API_ID')
API_HASH = os.getenv('TELEGRAM_API_HASH')

# Preferred for deployment: a StringSession produced by telethon_login.py.
# Falls back to a local .session file for running on your Mac.
TELETHON_SESSION = os.getenv('TELETHON_SESSION')
TELETHON_SESSION_NAME = os.getenv('TELETHON_SESSION_NAME', 'user_session')

# Which bot's messages to relay. Usernames or numeric ids, comma separated.
# Matching is case insensitive and a leading @ is optional.
# Empty (the default) accepts ANY bot in the source chats, which is what you
# want while more than one notification bot is in play. Humans are never
# accepted on this path. Set it to pin a specific bot, e.g.
# SOURCE_BOTS=Hasan_Transection_Bot
SOURCE_BOTS = os.getenv('SOURCE_BOTS', '')

# Which chats Telethon watches. Defaults to the source chats of FORWARD_RULES.
TELETHON_SOURCE_CHATS = os.getenv('TELETHON_SOURCE_CHATS', '')

TELETHON_ENABLED = bool(API_ID and API_HASH)

# The one exception to "reading only" above, and it is a narrow one: the cashout
# escalation has to reach people PRIVATELY, and a bot cannot do that. A bot may
# only message someone who has already pressed Start on it, and it can never
# address a person by @username at all - only by numeric id. The user account
# has neither limit. So when the bot cannot deliver an escalation DM, the user
# account sends it instead (and reacts, where a channel denies the bot).
# Set USERBOT_SEND=0 to keep the account strictly read-only, accepting that only
# people who have started the bot will get the private warning.
USERBOT_SEND = os.getenv('USERBOT_SEND', '1') != '0'

# Reacting is not sending, and lumping the two together costs the one thing that
# must not be lost. USERBOT_SEND exists to stop the account posting MESSAGES on
# your behalf. The ❤ is a single mark on a message that is already there, and it
# is the ONLY durable record that a cashout was actioned - the open requests
# live in memory and a redeploy wipes them.
#
# The bot token frequently cannot react on somebody else's message in a group,
# so the user account is not a nicety here, it is the route that usually works.
# Tying it to USERBOT_SEND meant turning off userbot messaging silently turned
# off the ❤ as well, and a paid cashout then reads as still outstanding.
USERBOT_REACT = os.getenv('USERBOT_REACT', '1') != '0'

# Railway overlaps deploys: the replacement container boots while the outgoing
# one is still alive. For Telethon that is fatal - two IPs on one auth key and
# Telegram destroys the key permanently, which silently stops every forward
# until someone logs in again. Holding the new container back past the
# changeover keeps the two from ever being connected at the same moment. Costs
# one quiet minute after a deploy.
ON_RAILWAY = bool(os.getenv('RAILWAY_ENVIRONMENT') or os.getenv('RAILWAY_SERVICE_ID')
                  or os.getenv('RAILWAY_PROJECT_ID'))
TELETHON_START_DELAY = int(os.getenv('TELETHON_START_DELAY', '45' if ON_RAILWAY else '0'))

# The Bot API poll is held back for exactly the same reason, which the getUpdates
# 409 was long written off as "harmless". It is not. Telegram hands each update
# to exactly ONE poller, so two containers do not duplicate - they SPLIT. The
# outgoing container is the one holding the open cashout requests in memory, so
# a /out that happens to land on the incoming container finds nothing pending
# and is ignored as ordinary traffic. A real cashout goes unanswered and nothing
# reports it.
#
# Waiting costs nothing here: Telegram queues updates server-side for 24 hours
# and delivers the backlog the moment polling starts. Unlike the userbot, which
# is genuinely deaf while held back, this only defers.
BOT_START_DELAY = int(os.getenv('BOT_START_DELAY', str(TELETHON_START_DELAY)))

# On connect, look back over this window and forward anything that was missed
# while the listener was down. 0 disables the sweep. The cap is a guard against
# a misconfiguration dumping hours of history into a group.
CATCHUP_LOOKBACK_MINUTES = int(os.getenv('CATCHUP_LOOKBACK_MINUTES', '180'))
CATCHUP_MAX = int(os.getenv('CATCHUP_MAX', '25'))
CATCHUP_SCAN_LIMIT = int(os.getenv('CATCHUP_SCAN_LIMIT', '300'))

# The target is read back further than the source. A target group carries more
# traffic than its source - every forward, plus /add and /out confirmations,
# milestones and idle prompts - so an equal limit can run out of room before it
# has covered the same window, and anything past that point would look
# undelivered when it is sitting right there.
CATCHUP_TARGET_SCAN_LIMIT = int(os.getenv('CATCHUP_TARGET_SCAN_LIMIT',
                                          str(CATCHUP_SCAN_LIMIT * 3)))

# ---------------------------------------------------------------------------
# Runtime state (unchanged)
# ---------------------------------------------------------------------------

forwarded_count = 0
today_count = 0
start_time = datetime.now()
last_messages = []

userbot_status = 'disabled'

# Forward target -> when a payment was last booked there, this process. Read by
# /test only; nothing else depends on it.
_last_payment = {}

# Set once run_userbot() has a client, so the shutdown handler can release it.
_active_client = None

bot = AsyncTeleBot(BOT_TOKEN)


# ---------------------------------------------------------------------------
# Trying a failed send again
#
# telebot reports every network failure as "Request timeout", but there are two
# very different things behind it. Either the connection was never opened, so
# Telegram cannot have the message; or it broke afterwards, and Telegram may
# have posted it without the bot hearing so. Only the first is ever tried
# again. The user's rule, 2026-12-24: nothing may be posted twice.

# Seconds to wait before each further attempt.
SEND_RETRY_DELAYS = (2, 5, 10, 20)

# The request failed before a byte of it left.
_NEVER_CONNECTED = tuple(
    getattr(aiohttp, name)
    for name in ('ClientConnectorError', 'ConnectionTimeoutError')
    if hasattr(aiohttp, name))


def never_sent(error):
    """True only when Telegram certainly never received the request."""
    return (isinstance(error, RequestTimeout)
            and isinstance(error.__cause__, _NEVER_CONNECTED))


def maybe_sent(error):
    """True when the post may be in the group although the send failed.

    A plain refusal from Telegram (no rights, chat not found) is neither this
    nor never_sent(): it was not posted, and trying again changes nothing."""
    if isinstance(error, RequestTimeout):
        return not never_sent(error)
    if isinstance(error, ApiTelegramException):
        return error.error_code >= 500
    return isinstance(error, (ApiHTTPException, ApiInvalidJSONException))


async def send_with_retry(send, what, before_retry=None):
    """Run `send` again for as long as it certainly never reached Telegram.

    `send` is called afresh each time and has to work out any TOTALS inside
    itself: another payment can move the books during the wait, and a figure
    worked out before it would overwrite that one.

    `before_retry` runs after each wait; returning False gives up."""
    for delay in (*SEND_RETRY_DELAYS, None):
        try:
            return await send()
        except Exception as e:
            if delay is None or not never_sent(e):
                raise
            print(f"🔌 [RETRY] could not connect to Telegram for {what} - "
                  f"nothing was sent, trying again in {delay}s", flush=True)
            await asyncio.sleep(delay)
            if before_retry is not None and before_retry() is False:
                raise


def send_failure_text(error):
    """What a failed send means for the person who has to fix it by hand."""
    if maybe_sent(error):
        return ("⚠️ It MAY be posted already: the connection broke before "
                "Telegram answered. CHECK THE GROUP FIRST, and only send it by "
                "hand if it is not there. The bot will not send it again.")
    if never_sent(error):
        return ("It was NOT posted: the bot could not connect to Telegram, and "
                f"tried {len(SEND_RETRY_DELAYS) + 1} times. Send it by hand.")
    return (f"It was NOT posted. Telegram said: {error}\n"
            "Check the bot is still a member there and allowed to post, then "
            "send it by hand.")


async def notify_admin(msg):
    try:
        await send_with_retry(lambda: send_group(ADMIN_ID, msg), 'an admin alert')
    except Exception as e:
        print(f"Notify Admin Error: {e}", flush=True)


class _ConflictWatcher:
    """Notices when a second process is polling this same bot token.

    It has to hook telebot's exception_handler rather than wrap bot.polling():
    with none_stop=True, polling() catches the 409 internally, logs it and
    carries on, so nothing ever propagates out for a try/except to see.

    A 409 is worth shouting about because it is never only a polling problem.
    Every process polling this token is also running run_userbot() with the
    same TELETHON_SESSION from a different IP, and that is what makes Telegram
    destroy the auth key and stop all forwarding.

    It is also not the harmless thing it was once written off as. Telegram gives
    each update to exactly ONE poller, so two containers SPLIT the updates
    rather than duplicating them - and the open cashout requests live in the
    memory of one of them. A /out delivered to the wrong container finds nothing
    pending and is dropped as ordinary traffic."""

    # run_bot() now waits BOT_START_DELAY before its first poll, so the deploy
    # changeover should be over before this can fire at all. A conflict is
    # therefore no longer the expected cost of a deploy, and the threshold is
    # low: it means the hold was too short, or there really are two services.
    ALERT_AFTER = int(os.getenv('BOT_CONFLICT_ALERTS', '5'))

    def __init__(self):
        self.conflicts = 0
        self.warned = False

    async def handle(self, exception):
        text = str(exception)
        if '409' not in text and 'terminated by other getUpdates' not in text:
            return False        # not ours: let telebot log it as usual

        self.conflicts += 1
        print(f"⚠️ [CONFLICT x{self.conflicts}] Another process is polling this "
              f"token.", flush=True)

        if self.conflicts >= self.ALERT_AFTER and not self.warned:
            self.warned = True
            await notify_admin(
                "🚨 TWO BOT INSTANCES ARE RUNNING on the same token.\n\n"
                "Telegram keeps cutting one of them off (getUpdates 409), and it "
                "splits incoming messages between them - a /out can land on the "
                "instance that never saw the request, and be ignored.\n\n"
                "Both are also using the same TELETHON_SESSION from different IPs, "
                "which destroys the session key and stops ALL forwarding.\n\n"
                f"Polling waits {BOT_START_DELAY}s on start-up specifically to let a "
                "deploy changeover finish, so this is either a second Railway "
                "service on this repo, or that hold is too short - raise "
                "BOT_START_DELAY. Replacing TELETHON_SESSION while this is true "
                "will just burn the new one too.")
        return True             # handled: suppress the repeated stack-trace log


_conflict_watcher = _ConflictWatcher()
bot.exception_handler = _conflict_watcher


def get_uptime():
    uptime = datetime.now() - start_time
    hours = int(uptime.total_seconds() // 3600)
    minutes = int((uptime.total_seconds() % 3600) // 60)
    return f"{hours}h {minutes}m"


# ---------------------------------------------------------------------------
# Shared forwarding pipeline
#
# Both input paths (Bot API for humans, Telethon for bots) funnel into
# process_incoming() so the keyword filter, routing, counters, logging and
# error handling exist in exactly one place.
# ---------------------------------------------------------------------------

def _id_variants(chat_id):
    """Telegram writes supergroup ids as -100<internal> in some places and
    -<internal> in others. Return the alternate spelling of a chat id so a rule
    matches regardless of which form the config uses."""
    text = str(chat_id)
    if text.startswith('-100'):
        return [int('-' + text[4:])]
    if text.startswith('-'):
        return [int('-100' + text[1:])]
    return []


def resolve_rule_key(chat_id):
    """Exact match first so existing behaviour is untouched, then fall back to
    the alternate id spelling."""
    if chat_id in FORWARD_RULES:
        return chat_id
    for variant in _id_variants(chat_id):
        if variant in FORWARD_RULES:
            return variant
    return None


# Nepal time. A fixed offset rather than a zoneinfo lookup: Nepal has no DST,
# and Railway's container has no tzdata installed.
LOCAL_TZ = timezone(timedelta(hours=5, minutes=45))

# Matches the timestamp the notification bot embeds, e.g. "03:35 AM - 30 Jul 2026"
_STAMP_RE = re.compile(
    r'\b\d{1,2}:\d{2}\s*[AaPp][Mm]\s*-\s*\d{1,2}\s+[A-Za-z]{3}\s+\d{4}')

# The notification bot's own clock runs roughly 14 minutes fast, so the time it
# writes into the message is wrong. Rewrite it to when the message was actually
# sent, in Nepal time. Set FIX_TIMESTAMPS=0 to forward the text untouched.
FIX_TIMESTAMPS = os.getenv('FIX_TIMESTAMPS', '1') != '0'


def correct_timestamp(text, sent_at):
    """Replace the bot's embedded timestamp with the real send time. Text with
    no recognisable timestamp is returned unchanged."""
    if not FIX_TIMESTAMPS or sent_at is None:
        return text
    stamp = sent_at.astimezone(LOCAL_TZ).strftime('%I:%M %p - %d %b %Y')
    return _STAMP_RE.sub(stamp, text, count=1)


_seen_messages = OrderedDict()


def _is_duplicate(key):
    """Telethon replays recent messages after a reconnect. Drop anything we
    have already forwarded."""
    if key in _seen_messages:
        return True
    _seen_messages[key] = True
    while len(_seen_messages) > 500:
        _seen_messages.popitem(last=False)
    return False


# ---------------------------------------------------------------------------
# Target group ledger
#
# Each target group keeps its OWN running totals, controlled only by Ethan and
# Larry. A forwarded payment adds to Total In; /add and /out adjust either side.
# The two total lines of a forwarded notification are rewritten to show this
# ledger, so the target group shows your books rather than the source group's.
#
# The bot never does arithmetic on the source group's figures - it reads them
# once to open the ledger, and from then on the ledger is its own.
# ---------------------------------------------------------------------------

MILESTONE_IN_STEP = int(os.getenv('MILESTONE_IN_STEP', '5000'))
MILESTONE_OUT_STEP = int(os.getenv('MILESTONE_OUT_STEP', '1000'))
MILESTONE_MENTIONS = os.getenv('MILESTONE_MENTIONS', '@ethannxxxx @Larryyxx')

# Only these accounts may move the numbers. Numeric ids, so a username change
# can neither break nor hijack it. @ethannxxxx and @Larryyxx.
LEDGER_ADMINS = {ETHAN_ID, LARRY_ID}

# Every chat that receives forwards.
TARGET_CHATS = {t for targets in FORWARD_RULES.values() for t in targets}

# Groups the bot still keeps for, though nothing is routed to them any more.
# What a group stops getting is FORWARDS - not its books and not its rules.
# PICCASO VENMO sat here from 2026-08-18 until it was fed again on 2026-10-14.
# GAFFER VENMO since 2026-12-18, when venmo became piccaso only: its books stay
# readable (/add, /out, /set, recovery) and anything posted there stays
# redacted, but nothing is forwarded to it and it asks for no cashouts.
FORMER_TARGETS = {-5100231154}

# When a target started (or started again) receiving forwards. catch_up() never
# hands such a group anything older: the sweep reads back up to
# CATCHUP_LOOKBACK_MINUTES of the source, and everything from before this moment
# is "missing" from the new target only because it was never meant to go there.
# Delivering it would post and BOOK hours of payments the group never had.
# Self-expiring once it is older than the sweep window.
FEED_STARTED = {
    -5306739731: datetime(2026, 10, 14, 11, 6, tzinfo=timezone.utc),  # PICCASO VENMO
}

# What send_group() scrubs on the way out - see strip_identities(). Redaction
# follows who is READING a group, not which table its id is in today, and the
# audience of a group that stopped being fed has not changed at all.
REDACTED_CHATS = TARGET_CHATS | FORMER_TARGETS

# Whose books the bot keeps: /add, /out and /set, and the recovery that reads
# them back after a deploy. The two belong together and must never be split -
# a group where the commands work but recovery does not would show figures the
# next redeploy silently reverts, which is the one thing the ledger rules exist
# to prevent. Payments arriving is a separate question from books being kept.
LEDGER_CHATS = TARGET_CHATS | FORMER_TARGETS

BOT_ID = int(BOT_TOKEN.split(':')[0]) if BOT_TOKEN and ':' in BOT_TOKEN else None

_TOTAL_IN_RE = re.compile(r'Total\s*In\s*:?\s*([\d,]+(?:\.\d+)?)', re.I)
_TOTAL_OUT_RE = re.compile(r'Total\s*Out\s*:?\s*([\d,]+(?:\.\d+)?)', re.I)

# Same patterns, split so the number can be substituted in place.
_TOTAL_IN_SUB = re.compile(r'(Total\s*In\s*:?\s*)([\d,]+(?:\.\d+)?)', re.I)
_TOTAL_OUT_SUB = re.compile(r'(Total\s*Out\s*:?\s*)([\d,]+(?:\.\d+)?)', re.I)

_RECEIVED_RE = re.compile(r'You\s+received\s+\$?\s*([\d,]+(?:\.\d+)?)', re.I)
# Amount for /add and /out, with an optional minus written either way round:
# "/add -100" and "/add-100" both take 100 back off Total In. The joined form
# needs its own handler as well - Telegram reads the command as the word after
# the slash, so "/add-100" is the command "add-100" and never reaches a
# commands=['add'] handler at all. This only parses it.
_CMD_AMOUNT_RE = re.compile(r'^/\w+(?:@\w+)?\s*(-?)\s*\$?\s*([\d,]+(?:\.\d+)?)')

# The command word itself, tolerating the joined form: "/add-100" -> "add".
_CMD_NAME_RE = re.compile(r'^/(\w+)')

# Which spellings need routing past telebot's command matcher.
_JOINED_LEDGER_RE = re.compile(r'^/(?:add|out)(?:@\w+)?-', re.I)
_SET_RE = re.compile(r'^/set(?:@\w+)?\s+(in|out)\s+\$?\s*([\d,]+(?:\.\d+)?)', re.I)

# target chat id -> {'in': float, 'out': float}
_ledger = {}


def _to_float(raw):
    try:
        return float(raw.replace(',', ''))
    except (AttributeError, ValueError):
        return None


def parse_received_amount(text):
    """The dollar figure out of 'You received $15.0 from Gabriel W.'"""
    m = _RECEIVED_RE.search(text)
    return _to_float(m.group(1)) if m else None


def rewrite_totals(text, total_in, total_out):
    """Swap the two total lines for the ledger's figures, preserving the rest of
    the line exactly. Text without a totals block is returned untouched."""
    if not _TOTAL_IN_SUB.search(text):
        return text
    text = _TOTAL_IN_SUB.sub(lambda m: f"{m.group(1)}{total_in:,.2f}", text, count=1)
    text = _TOTAL_OUT_SUB.sub(lambda m: f"{m.group(1)}{total_out:,.2f}", text, count=1)
    return text


def parse_totals(text):
    """Pull (total_in, total_out) out of a notification. Either may be None."""
    def num(pattern):
        m = pattern.search(text)
        if not m:
            return None
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return num(_TOTAL_IN_RE), num(_TOTAL_OUT_RE)


def crossed_milestone(previous, current, step):
    """Highest step boundary newly crossed, or None.

    A decrease returns None: the bot's totals reset at the start of a new cycle,
    and a reset must not replay alerts for ground already covered."""
    if step <= 0 or previous is None or current is None or current <= previous:
        return None
    if int(current // step) > int(previous // step):
        return int(current // step) * step
    return None


def _money(value):
    return f"{value:,.2f}$" if value is not None else "n/a"


def _step_label(step):
    return f"{step // 1000}K" if step >= 1000 and step % 1000 == 0 else f"{step:,}"


def in_milestone_text(level, total_in, total_out):
    return (f"🎉 MILESTONE HIT — ${level:,} IN! 🎉\n\n"
            f"➕ Total In : {_money(total_in)}\n"
            f"➖ Total Out: {_money(total_out)}\n\n"
            "Outstanding work, team! 🔥\n\n"
            "Every single deposit stacked up to this — that is\n"
            "consistency, not luck. The engine is running and\n"
            "the numbers speak for themselves.\n\n"
            f"Onward to the next {_step_label(MILESTONE_IN_STEP)}! 💪\n\n"
            f"{MILESTONE_MENTIONS}\n\n"
            "-ETHAN")


def out_milestone_text(level, total_in, total_out):
    return (f"⚠️ OUT ALERT — ${level:,} CROSSED ⚠️\n\n"
            f"➕ Total In : {_money(total_in)}\n"
            f"➖ Total Out: {_money(total_out)}\n\n"
            "The out is climbing and needs a look before it\n"
            "runs further ahead. Worth a quick review of what\n"
            "is going out and why.\n\n"
            f"Please check in: {MILESTONE_MENTIONS}\n\n"
            "-ETHAN")


async def check_milestones(target, before, after):
    """Post an alert to one target group when its ledger crosses a threshold.

    `before` and `after` are (total_in, total_out) for that group's ledger."""
    alerts = []
    level = crossed_milestone(before[0], after[0], MILESTONE_IN_STEP)
    if level:
        alerts.append(('IN', level, in_milestone_text(level, after[0], after[1])))
    level = crossed_milestone(before[1], after[1], MILESTONE_OUT_STEP)
    if level:
        alerts.append(('OUT', level, out_milestone_text(level, after[0], after[1])))

    for kind, level, body in alerts:
        print(f"🏁 [MILESTONE {kind}] ${level:,} crossed in {target}", flush=True)
        try:
            await send_group(target, body)
            print(f"   🎯 {kind} milestone sent to {target}", flush=True)
        except Exception as e:
            print(f"   ❌ milestone send failed for {target}: {e}", flush=True)


def ledger_snapshot(target):
    """Current figures for a target, or zeroes if it has no ledger yet."""
    led = _ledger.get(target)
    return (led['in'], led['out']) if led else (0.0, 0.0)


def ledger_preview_payment(target, text):
    """What a forwarded payment WOULD do, without committing anything.

    Returns (before, after) as (in, out) tuples, or None when there is nothing
    to show - a message with no totals block and no ledger yet."""
    if target not in _ledger:
        # Opening balance is the source group's current figures. The payment in
        # this very message is already inside that figure, so it is not added
        # again - otherwise the first message would be counted twice.
        src_in, src_out = parse_totals(text)
        if src_in is None and src_out is None:
            return None
        opening = (src_in or 0.0, src_out or 0.0)
        return opening, opening

    before = ledger_snapshot(target)
    amount = parse_received_amount(text) or 0.0
    return before, (before[0] + amount, before[1])


def ledger_commit(target, after, note=''):
    """Store new figures.

    Called ONLY once the message carrying them is on the wire. The ledger is
    always exactly what the newest message in the group shows, so a failed send
    can never leave the books ahead of what anyone can see."""
    opening = target not in _ledger
    _ledger[target] = {'in': after[0], 'out': after[1]}
    print(f"📒 [LEDGER] {target} {'opened at' if opening else 'now'} "
          f"in={after[0]:,.2f} out={after[1]:,.2f}{note}", flush=True)


# ---------------------------------------------------------------------------
# Idle payment watchdog
#
# When a target group stops receiving payments, ask the group whether there is a
# problem. Repeats every interval while it stays quiet, with different wording
# each time, and resets the moment a payment arrives.
# ---------------------------------------------------------------------------

IDLE_ALERT_MINUTES = int(os.getenv('IDLE_ALERT_MINUTES', '90'))
# No prompt is sent once a group has been quiet longer than this - the user's
# call, 2026-10-14. With prompts every 90 minutes that is two (1h30 and 3h),
# then nothing until a payment or /resume restarts the clock. 0 means no limit.
IDLE_STOP_MINUTES = int(os.getenv('IDLE_STOP_MINUTES', '240'))
IDLE_ALERT_CHATS = {-5580596463, -5350880041}      # CHIME GAFFER, CHIME PICCASO

IDLE_NAMES = {-5580596463: 'CHIME GAFFER', -5350880041: 'CHIME PICCASO'}
# Short names so the groups can be targeted from a private chat.
IDLE_ALIASES = {'gaffer': -5580596463, 'piccaso': -5350880041}

# Rotated so a repeat never reads identically. The duration line differs every
# time in any case, so even a full cycle cannot produce a duplicate message.
_IDLE_BODIES = [
    ("⏳ No payments here for {duration}.",
     "Is everything okay on the payment side, or are you\n"
     "facing any issues? Let us know if there is any!"),
    ("⏳ Still quiet — {duration} without a payment.",
     "Checking in again. Is everything running fine on\n"
     "your side, or is something holding payments up?\n"
     "Let us know if there is any issue!"),
    ("⏳ {duration} with no payments.",
     "Any update on the payments? If something is stuck\n"
     "or not working, tell us and we will sort it out.\n"
     "Let us know if there is any issue!"),
    ("⏳ {duration} quiet now.",
     "Nothing has come through in a while. Is there a\n"
     "problem at your end? A quick word either way would\n"
     "help — let us know if there is any issue!"),
]

# target -> {'last': datetime|None, 'since': datetime, 'sent': int}
_idle_state = {}


def _idle_slot(target):
    return _idle_state.setdefault(target, {'last': None,
                                           'since': datetime.now(timezone.utc),
                                           'sent': 0,
                                           'paused': False})


def _humanise(minutes):
    hours, mins = divmod(int(minutes), 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour" + ("s" if hours != 1 else ""))
    if mins:
        parts.append(f"{mins} minute" + ("s" if mins != 1 else ""))
    return " ".join(parts) or "0 minutes"


async def note_payment(target):
    """A payment landed: restart the clock and the wording rotation.

    A payment also lifts a pause - if money is moving again, whatever was wrong
    has cleared, and a pause nobody remembers would silently kill the watchdog."""
    if target not in IDLE_ALERT_CHATS or chat_paused(target):
        return
    slot = _idle_slot(target)
    now = datetime.now(timezone.utc)
    slot['last'] = now
    slot['since'] = now
    slot['sent'] = 0

    if slot['paused']:
        # Silently re-armed. Nothing is posted: the group never sees chatter
        # about the watchdog's own state.
        slot['paused'] = False
        print(f"🔔 [IDLE] {target} auto-resumed on payment", flush=True)


def set_idle_paused(target, paused):
    slot = _idle_slot(target)
    slot['paused'] = paused
    if not paused:
        # Fresh clock, so resuming after a long pause cannot fire instantly.
        slot['since'] = datetime.now(timezone.utc)
        slot['sent'] = 0


def idle_alert_text(target, quiet_minutes, index):
    """Just the elapsed time and the question - no figures. The ledger belongs
    in payment messages, not in a prompt asking whether something is wrong."""
    header, question = _IDLE_BODIES[index % len(_IDLE_BODIES)]
    return (f"{header.format(duration=_humanise(quiet_minutes))}\n\n"
            f"{question}\n\n"
            "-ETHAN")


async def idle_watchdog():
    if IDLE_ALERT_MINUTES <= 0:
        print("ℹ️ [IDLE] watchdog disabled (IDLE_ALERT_MINUTES=0)", flush=True)
        return

    for target in IDLE_ALERT_CHATS:
        _idle_slot(target)          # clock starts now, not at epoch
    print(f"⏳ [IDLE] watching {len(IDLE_ALERT_CHATS)} groups, "
          f"prompt every {_humanise(IDLE_ALERT_MINUTES)} of silence", flush=True)

    while True:
        await asyncio.sleep(60)
        now = datetime.now(timezone.utc)
        for target in sorted(IDLE_ALERT_CHATS):
            if chat_paused(target):
                continue            # out of service: no prompt, no clock
            slot = _idle_slot(target)
            if slot['paused']:
                continue
            quiet = (now - slot['since']).total_seconds() / 60.0
            due = IDLE_ALERT_MINUTES * (slot['sent'] + 1)
            if IDLE_STOP_MINUTES and due > IDLE_STOP_MINUTES:
                continue            # quiet too long: stop asking until a payment
            if quiet < due:
                continue
            try:
                await send_group(target, idle_alert_text(target, due, slot['sent']))
                slot['sent'] += 1
                print(f"⏳ [IDLE] {target} quiet {_humanise(due)}, "
                      f"prompt #{slot['sent']} sent", flush=True)
            except Exception as e:
                print(f"❌ [IDLE] prompt failed for {target}: {e}", flush=True)


# ---------------------------------------------------------------------------
# Cashout requests
#
# Payments travel outward, source -> target. Cashout requests travel the other
# way: the chime groups ask for money to go OUT, and that request has to be seen
# and actioned by the crew on the other side.
#
#   CHIME PICCASO --"CASHOUT REQUEST"--> MH X LARRY GROUP 2
#   CHIME GAFFER  --"CASHOUT REQUEST"--> Chime Rev & out no-7
#
# The request is posted with the crew tagged. If nobody answers it inside the
# timeout it is re-tagged in the group AND each of them is warned privately.
# When somebody finally replies with /out, that reply is sent back to the chime
# group the request came from and the forwarded request is hearted.
#
# This is a SEPARATE table from FORWARD_RULES on purpose. Putting these pairs in
# there would drag the chime groups into TARGET_CHATS and make the ledger, the
# milestones and the idle watchdog all fire on the wrong side of the flow.
# ---------------------------------------------------------------------------

CASHOUT_KEYWORD = os.getenv('CASHOUT_KEYWORD', 'CASHOUT REQUEST')

def _parse_cashout_routes(raw):
    """asked_in:handled_in[:out_goes_to], comma separated.

    The third field is optional and defaults to the group that asked, which is
    the ordinary case: a cashout is requested in a chime group and the /out
    answering it comes back to that same group. Give it explicitly to send the
    /out somewhere else.

    Config rather than code so a group can be changed from Railway without a
    redeploy. A malformed entry is dropped with a warning rather than taking
    the whole bot down - one bad route must not stop the others working."""
    routes = {}
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        parts = [p.strip() for p in item.split(':')]
        if len(parts) not in (2, 3):
            print(f"⚠️ [CASHOUT] ignoring route {item!r} - expected "
                  "asked_in:handled_in or asked_in:handled_in:out_goes_to", flush=True)
            continue
        try:
            source, handling = int(parts[0]), int(parts[1])
            out_to = int(parts[2]) if len(parts) == 3 else source
        except ValueError:
            print(f"⚠️ [CASHOUT] ignoring route {item!r} - chat ids must be numbers",
                  flush=True)
            continue
        routes[source] = {'handling': handling, 'out_to': out_to}
    return routes


CASHOUT_ROUTES = _parse_cashout_routes(os.getenv(
    'CASHOUT_ROUTES',
    '-5350880041:-1003894781195,'        # CHIME PICCASO -> MH X LARRY GROUP 2
    '-5580596463:-1002335630148,'        # CHIME GAFFER  -> Chime Rev & out no-7
    # GAFFER VENMO -> MH x LARRY VENMO was here until 2026-12-18: venmo is
    # piccaso only now, so MH x LARRY VENMO is no longer a shared handling group.
    '-5306739731:-1004298140797'))       # PICCASO VENMO -> MH x LARRY VENMO

# Reverse lookup, for recognising a message posted in a handling group: every
# group that asks there, in route order. MH x LARRY VENMO is the one handling
# group serving two (2026-10-14), and that is why this is a list - a /out there
# must go back to the group that asked and NEVER to the other one, so nothing
# downstream may assume a handling group has a single origin.
_CASHOUT_HANDLERS = {}
for _source, _route in CASHOUT_ROUTES.items():
    _CASHOUT_HANDLERS.setdefault(_route['handling'], []).append(_source)


def shared_handling(handling):
    """Does more than one group ask in this handling group?"""
    return len(_CASHOUT_HANDLERS.get(handling, [])) > 1

CHAT_NAMES = {
    -5350880041: 'CHIME PICCASO',
    -5580596463: 'CHIME GAFFER',
    -1003894781195: 'MH X LARRY GROUP 2',
    -1002335630148: 'Chime Rev & out no-7',
    # The venmo groups were never named here, so every log line and every alert
    # about them read as a bare number - which is part of why a dead source id
    # sat there unnoticed on 2026-08-18.
    -1004298140797: 'MH x LARRY VENMO',
    -5100231154: 'GAFFER VENMO',
    -5306739731: 'PICCASO VENMO',
    -5339749243: 'MH x LARRY VENMO (old, re-created 2026-08-18)',
}

# Labels for any group added later, so the logs and the admin alerts stay
# readable instead of falling back to raw ids. CHAT_NAMES=-100123=SOME GROUP,...
for _item in os.getenv('CHAT_NAMES', '').split(','):
    if '=' in _item:
        _cid, _, _label = _item.partition('=')
        try:
            CHAT_NAMES[int(_cid.strip())] = _label.strip()
        except ValueError:
            print(f"⚠️ [CASHOUT] ignoring chat name {_item!r} - id must be a number",
                  flush=True)

# Tagged on the forwarded request and again on every reminder.
CASHOUT_MENTIONS = os.getenv('CASHOUT_MENTIONS',
                             '@Maynuddin23 @MHSUPPORTZONE @maynuddin233')

# Anyone here speaking in the handling group counts as "they responded" and puts
# the reminder clock back to zero. The request itself stays OPEN until a real
# /out lands - an acknowledgement is not a cashout.
CASHOUT_RESPONDERS = {h.strip().lower().lstrip('@') for h in
                      os.getenv('CASHOUT_RESPONDERS',
                                'Maynuddin23,MHSUPPORTZONE,maynuddin233').split(',')
                      if h.strip()}

def _handle_list(raw):
    return [h.strip().lstrip('@') for h in raw.split(',') if h.strip()]


def _parse_group_crew(raw):
    """chat_id=handle handle,chat_id=handle - crew for ONE group only.

    Keyed by the HANDLING group, because that is the side crew work on: the
    group a request is posted into and the group the /out comes back from.

    A malformed entry is dropped with a warning rather than taking the bot
    down with it - one unreadable id must not cost the other routes their
    crew, exactly as _parse_cashout_routes decided."""
    groups = {}
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        cid, _, handles = item.partition('=')
        try:
            chat_id = int(cid.strip())
        except ValueError:
            print(f"⚠️ [CASHOUT] ignoring group crew {item!r} - expected "
                  "chat_id=handle", flush=True)
            continue
        names = [h.strip().lstrip('@') for h in handles.split() if h.strip()]
        if names:
            groups.setdefault(chat_id, []).extend(names)
    return groups


# Two audiences, two different messages.
#
# Ethan and Larry are told WHERE a request came from and where it is stuck,
# because chasing it is their job and that means knowing which groups are
# involved. Their ids are seeded in _user_ids below, so it reaches them from the
# bot itself rather than from the user account.
CASHOUT_ADMIN_HANDLES = _handle_list(
    os.getenv('CASHOUT_ADMIN_DM_HANDLES', 'ethannxxxx,larryyxx'))

# The crew get the same alert with none of the routing. Which groups a request
# travelled between is not theirs to see - they need the request itself and
# what to do about it, nothing more.
CASHOUT_CREW_HANDLES = _handle_list(
    os.getenv('CASHOUT_CREW_DM_HANDLES', 'Maynuddin23,MHSUPPORTZONE,maynuddin233'))

# Crew who work ONE handling group rather than both.
#
# The three above are crew everywhere. Somebody taken on for one side is not
# crew on the other, and that difference is not cosmetic: tagging them in the
# other group asks them to pay a cashout that was never theirs, and counting a
# reaction of theirs there would stop the chase for the people who actually
# have to do it.
#
# Everything else about them is identical to the three above - tagged on the
# request and on every reminder, their reaction acknowledges it, their /out is
# relayed, booked and hearted, they get the last-resort DM, and their name is
# stripped out of anything bound for a chime group.
CASHOUT_GROUP_CREW = _parse_group_crew(os.getenv(
    'CASHOUT_GROUP_CREW',
    # prutok sha - Chime Rev & out no-7, and MH X LARRY GROUP 2 since
    # 2026-12-17 (the user's call: he works that group too and was never tagged)
    '-1002335630148=NPR_CA,-1003894781195=NPR_CA'))

# Told how a request is progressing rather than that it is stuck: picked up,
# then completed. Larry sends the screenshot afterwards, so he is the one who
# needs to know the moment there is something to send.
CASHOUT_PROGRESS_HANDLES = _handle_list(
    os.getenv('CASHOUT_PROGRESS_DM_HANDLES', 'larryyxx'))

# Asked of the crew when a request they are already holding CHANGES, and only
# then. Telegram is where the work happens, but an edit is the one event that
# can be missed by somebody who has already read the request and moved on - so
# it is also the one worth a second channel. Deliberately names nobody: the crew
# know who they are texting, and the two sides never learn each other's people.
# Set CASHOUT_SIGNAL_NOTE= (empty) to drop the line.
CASHOUT_SIGNAL_NOTE = os.getenv(
    'CASHOUT_SIGNAL_NOTE', 'Please text us on Signal as well to confirm.')

# How long a request may sit before the first chase, and the master switch for
# the whole ladder: 0 disables chasing altogether.
CASHOUT_TIMEOUT_MINUTES = int(os.getenv('CASHOUT_TIMEOUT_MINUTES', '5'))


def _minute_ladder(raw, fallback):
    """A comma-separated list of minutes, sorted and de-duplicated.

    Anything unreadable falls back rather than emptying the ladder. A typo in a
    Railway variable must not be the thing that quietly stops cashouts being
    chased - that failure looks exactly like a quiet day."""
    try:
        rungs = sorted({int(m.strip()) for m in raw.split(',') if m.strip()})
    except ValueError:
        print(f"⚠️ [CASHOUT] unreadable CASHOUT_NUDGE_MINUTES {raw!r} - "
              f"using {fallback}", flush=True)
        return list(fallback)
    return [m for m in rungs if m > 0] or list(fallback)


# The group ladder, in minutes SINCE THE REQUEST WAS POSTED - absolute marks,
# not gaps between reminders. An unanswered request is re-tagged in the handling
# group at 5, 8 and 12 minutes, and then the group falls silent.
#
# Acknowledging it does not move these. A reaction used to silence the group and
# start a private ladder instead; it no longer does, because what is being
# chased is the /out, and "seen" is not "paid".
CASHOUT_NUDGE_MINUTES = _minute_ladder(
    os.getenv('CASHOUT_NUDGE_MINUTES', '5,8,12'), [5, 8, 12])

# A request nobody has acknowledged by this point earns the crew one private
# word - once, and only ever for silence. Reacting to it stops this from firing
# at all; see CASHOUT_SEEN_DM_MINUTES. 0 removes the private step.
#
# It may fall BETWEEN two group rungs, and that is fine: it does not end the
# group ladder, and the ladder does not end it.
CASHOUT_CREW_DM_MINUTES = int(os.getenv('CASHOUT_CREW_DM_MINUTES', '10'))

# Once the crew HAVE acknowledged it, the group is left alone and this is how
# long they get before Larry is told it is still not processed. Measured from
# the acknowledgement, not from when the request opened.
CASHOUT_SEEN_DM_MINUTES = int(os.getenv('CASHOUT_SEEN_DM_MINUTES', '6'))

# A hard cap on group rounds, on top of the ladder above; 0 lets the ladder
# alone decide. Stopping is not giving up: the request stays OPEN, so a late
# /out is still forwarded, booked and hearted.
CASHOUT_MAX_NUDGES = int(os.getenv('CASHOUT_MAX_NUDGES', '3'))

# How long to hold the "answered without a /out" alert before sending it.
#
# The crew routinely post the message first and EDIT the /out onto it a few
# seconds later. Firing the moment the first version lands turns the ordinary
# way they work into an alert, every single time. Holding it means the edit
# arrives first and there is nothing to report. 0 sends immediately.
CASHOUT_ISSUE_DELAY_SECONDS = int(os.getenv('CASHOUT_ISSUE_DELAY_SECONDS', '60'))

# The same request arriving twice inside this many seconds is one request
# delivered twice, not two cashouts, and only the first is posted. Beyond the
# window an identical request is taken at face value - asking for the same
# amount to the same cashtag twice in a day is ordinary. 0 disables the guard.
CASHOUT_DEDUP_SECONDS = int(os.getenv('CASHOUT_DEDUP_SECONDS', '120'))

CASHOUT_HEART = os.getenv('CASHOUT_HEART', '❤')

# ---------------------------------------------------------------------------
# Mention watch
# ---------------------------------------------------------------------------
#
# The groups are MUTED. An @ in one of them therefore reaches nobody until
# somebody happens to scroll back through it, which is exactly the silent
# failure this bot exists to remove elsewhere. A private message is the only
# thing that actually arrives.

# Watched in the four groups on the cashout routes - both chime groups and both
# handling groups. The VENMO targets are deliberately out: nobody is chased
# there. Override with a comma-separated list of ids.
def _default_mention_chats():
    chats = []
    for _source, _route in CASHOUT_ROUTES.items():
        for _cid in (_source, _route['handling']):
            if _cid not in chats:
                chats.append(_cid)
    return chats


def _with_variants(chat_ids):
    """Both spellings of every id, so a match cannot depend on which form
    Telegram happened to use - see _id_variants."""
    both = set()
    for chat_id in chat_ids:
        both.add(chat_id)
        both.update(_id_variants(chat_id))
    return both


_raw_mention_chats = os.getenv('MENTION_CHATS', '').strip()
MENTION_CHATS = _with_variants(
    [int(c.strip()) for c in _raw_mention_chats.split(',') if c.strip()]
    if _raw_mention_chats else _default_mention_chats())

# Whose mentions to watch for, and who hears about them.
MENTION_WATCH_HANDLES = _handle_list(
    os.getenv('MENTION_WATCH_HANDLES', 'ethannxxxx,larryyxx'))
MENTION_ALERT_HANDLES = _handle_list(
    os.getenv('MENTION_ALERT_HANDLES', 'ethannxxxx,larryyxx'))

# "@handle" as a whole word. The lookbehind stops an email tail or a doubled @
# from counting, and \b stops @larryyxx matching inside @larryyxxx.
_MENTION_RE = (re.compile(
    r'(?<![\w@])@(' + '|'.join(re.escape(h) for h in MENTION_WATCH_HANDLES) + r')\b',
    re.I) if MENTION_WATCH_HANDLES else None)

# ---------------------------------------------------------------------------
# Taking a group out of service
#
# A PAUSE, not an unwiring. Deleting a group from FORWARD_RULES and
# CASHOUT_ROUTES would stop it too, but putting it back means rebuilding those
# tables by hand and hoping the rebuild is exact - and they are what the
# report, the mention watch, the idle watchdog and the ledger all derive
# themselves from. The routes stay exactly as they are. One gate makes the bot
# deaf and mute in the listed chats, and taking an id back out of the list is
# the whole of turning it on again, with every rule it had before still
# written down where it always was.
#
# Paused means paused: nothing forwarded, no cashout opened, answered, hearted
# or chased, no ledger moved, no milestone, no idle prompt, no mention DM, no
# retraction, no report, and no reply to a command typed there.
#
# It is also SILENT, and that is the one place it differs from the emergency
# stop. The stop reports what it swallowed, because it is an incident and
# somebody has to pick the money up by hand. A pause is a decision that those
# groups are not the bot's business for now, so it reads as absent: nothing in
# the groups, nothing to the crew, and nothing to Ethan and Larry beyond the
# console and the line /status leads with.
# ---------------------------------------------------------------------------

# Worked from a private chat with /group off and /group on, and the state
# SURVIVES A REDEPLOY - the same way the emergency stop does, by living in a
# message the bot posted to Ethan and Larry rather than in memory. See
# set_groups_paused() and recover_group_switch() below.
#
# This default is only what is true before the first marker exists. Once
# somebody has worked the switch, the marker is the authority and this line
# stops mattering - it is kept as the state the bot boots into while the
# private chat is being read back, which is deliberately the SILENT one.
PAUSED_CHATS_DEFAULT = os.getenv('PAUSED_CHATS', '-1003894781195,-5350880041')


def _parse_chat_list(raw):
    ids = []
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        try:
            ids.append(int(item))
        except ValueError:
            print(f"⚠️ [PAUSED] ignoring {item!r} - chat ids must be numbers",
                  flush=True)
    return ids


# As configured, for anything a person reads; with both id spellings, for
# anything the code tests membership against - see _id_variants.
PAUSED_CHAT_IDS = _parse_chat_list(PAUSED_CHATS_DEFAULT)
PAUSED_CHATS = _with_variants(PAUSED_CHAT_IDS)


def set_paused_chats(chat_ids):
    """Replace the out-of-service set, keeping both spellings in step.

    One function rather than two assignments: the readable list and the
    membership set have to move together, and a gate testing a set that no
    longer matches the list somebody was shown is the worst of both."""
    global PAUSED_CHAT_IDS, PAUSED_CHATS
    PAUSED_CHAT_IDS = sorted(set(chat_ids), key=lambda c: (chat_name(c), c))
    PAUSED_CHATS = _with_variants(PAUSED_CHAT_IDS)


def _parse_resume_marks(raw):
    """chat_id@2026-08-18T14:30 - when a group came back, UTC.

    Set this in the same change that takes an id out of PAUSED_CHATS. It is
    what stops the boot sweep handing a resumed group the history it
    deliberately missed; see catch_up(). Self-expiring - once the resume is
    further back than CATCHUP_LOOKBACK_MINUTES it does nothing at all, and the
    entry can be deleted whenever anyone next passes it."""
    marks = {}
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        cid, _, stamp = item.partition('@')
        try:
            chat_id = int(cid.strip())
            when = datetime.fromisoformat(stamp.strip())
        except ValueError:
            print(f"⚠️ [PAUSED] ignoring resume mark {item!r} - expected "
                  "chat_id@YYYY-MM-DDTHH:MM", flush=True)
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        marks[chat_id] = when
        for variant in _id_variants(chat_id):
            marks[variant] = when
    return marks


RESUMED_CHATS = _parse_resume_marks(os.getenv('RESUMED_CHATS', ''))


def note_resumed(chat_ids, when):
    """Remember that these chats came back at this moment."""
    for chat_id in chat_ids:
        RESUMED_CHATS[chat_id] = when
        for variant in _id_variants(chat_id):
            RESUMED_CHATS[variant] = when


def _live_resume_marks():
    """The resume marks that still matter, one entry per chat.

    A mark older than the boot sweep's own window cannot change what that
    sweep does, so it is dropped rather than carried in the marker for ever.
    Variants are collapsed out: this is what gets written down, and writing
    each chat twice would make the record harder to read than the thing it
    records."""
    horizon = datetime.now(timezone.utc) - timedelta(minutes=CATCHUP_LOOKBACK_MINUTES)
    live = {}
    for chat_id, when in RESUMED_CHATS.items():
        if when < horizon:
            continue
        if any(variant in live for variant in _id_variants(chat_id)):
            continue
        live[chat_id] = when
    return live


def chat_paused(chat_id):
    """Is this exact chat out of service?"""
    return chat_id in PAUSED_CHATS


def resumed_at(chat_id):
    """When this chat came back, or None."""
    return RESUMED_CHATS.get(chat_id)


def route_paused(chat_id):
    """Is this chat, or the group at the other end of its route, out of service?

    Half a route running is worse than none of it. A request forwarded into a
    group nobody is reading is a cashout nobody will pay; a payment booked in
    a chime group whose source has been silenced leaves the books telling a
    story the groups cannot see. So pausing either end stops the pair."""
    if chat_paused(chat_id):
        return True

    source = _canonical(chat_id, CASHOUT_ROUTES)
    if source is not None:
        route = CASHOUT_ROUTES[source]
        return chat_paused(route['handling']) or chat_paused(route['out_to'])

    handling = _canonical(chat_id, _CASHOUT_HANDLERS)
    if handling is not None:
        # Out only when EVERY group asking there is: a shared handling group
        # keeps working for the one still in service.
        return all(chat_paused(origin) or chat_paused(CASHOUT_ROUTES[origin]['out_to'])
                   for origin in _CASHOUT_HANDLERS[handling])

    rule_key = resolve_rule_key(chat_id)
    if rule_key is not None:
        return any(chat_paused(target) for target in FORWARD_RULES[rule_key])
    return False


def route_members(chat_id):
    """Every chat that goes out of service together with this one.

    A route is ONE unit, and naming either end takes the whole of it: the
    chime group that asks, the handling group that pays it, wherever the /out
    is sent if that is somewhere else, and the payment direction between the
    same two groups. Leaving half a route running is the exact shape of
    trouble route_paused() exists to prevent, and it would be far too easy to
    create from a phone by naming one group and assuming the other followed."""
    members = {chat_id}

    sources = []
    source = _canonical(chat_id, CASHOUT_ROUTES)
    if source is not None:
        sources.append(source)
    handling = _canonical(chat_id, _CASHOUT_HANDLERS)
    if handling is not None:
        sources.extend(_CASHOUT_HANDLERS[handling])
    for source in sources:
        route = CASHOUT_ROUTES[source]
        members.update((source, route['handling'], route['out_to']))

    for member in list(members):
        rule_key = resolve_rule_key(member)
        if rule_key is not None:
            members.add(rule_key)
            members.update(FORWARD_RULES[rule_key])
    return members


# What a group may be called when working the switch by hand. Short, because
# these get typed on a phone, and every group answers to something obvious.
GROUP_ALIASES = {
    'piccaso': -5350880041,
    'gaffer': -5580596463,
    'larry2': -1003894781195,
    'mhlarry': -1003894781195,
    'rev': -1002335630148,
    'chimerev': -1002335630148,
}

for _item in os.getenv('GROUP_ALIASES', '').split(','):
    if '=' in _item:
        _alias, _, _cid = _item.partition('=')
        try:
            GROUP_ALIASES[_alias.strip().lower()] = int(_cid.strip())
        except ValueError:
            print(f"⚠️ [PAUSED] ignoring alias {_item!r} - id must be a number",
                  flush=True)


def resolve_group(argument):
    """A name or a raw id typed by a person -> the chats it stands for.

    Returns None for anything not recognised. A raw id is accepted because the
    aliases cannot cover a group added in Railway, and being unable to work
    the switch is worse than typing a number."""
    argument = (argument or '').strip().lower().lstrip('@')
    if not argument:
        return None
    named = GROUP_ALIASES.get(argument)
    if named is None:
        try:
            named = int(argument)
        except ValueError:
            return None
        if (_canonical(named, CASHOUT_ROUTES) is None
                and _canonical(named, _CASHOUT_HANDLERS) is None
                and resolve_rule_key(named) is None
                and named not in TARGET_CHATS):
            return None                 # a number, but not a group we work
    return route_members(named)


def _known_groups():
    """Every chat on a route this bot works, in a stable, readable order."""
    known = set()
    for chat in list(CASHOUT_ROUTES) + list(FORWARD_RULES):
        known.update(route_members(chat))
    return sorted(known, key=lambda c: (chat_name(c), c))


def group_switch_state_text(state_ids=None):
    """What is in and out of service, for a person reading it on a phone.

    `state_ids` is passed explicitly while the switch is being worked, because
    the message has to describe the state it is the record OF - which, on the
    way back into service, is not yet the state the bot is in."""
    paused = (set(_with_variants(state_ids)) if state_ids is not None
              else PAUSED_CHATS)
    known = _known_groups()
    out = [chat_name(c) for c in known if c in paused]
    live = [chat_name(c) for c in known if c not in paused]

    lines = []
    if out:
        lines.append('⏸️ OUT OF SERVICE\n' + '\n'.join(f'  • {name}' for name in out))
    else:
        lines.append('▶️ Every group is in service.')
    if live:
        lines.append('▶️ RUNNING\n' + '\n'.join(f'  • {name}' for name in live))
    return '\n\n'.join(lines)


# The durable record, and the notification, in one message - exactly as the
# emergency stop does it. Railway wipes the disk on every deploy, so a switch
# held only in memory would put two groups back into service on the next push
# with nobody having asked for it.
GROUP_PAUSE_MARK = '⏸️ GROUPS OUT OF SERVICE'
GROUP_RESUME_MARK = '▶️ GROUPS BACK IN SERVICE'

# Machine-readable lines at the foot of that message. The marker is read back
# by a bot that cannot remember what it wrote, so the state has to be IN the
# text rather than implied by it.
_GROUP_STATE_RE = re.compile(r'^STATE[ \t]*(.*)$', re.M)
_GROUP_RESUMED_RE = re.compile(r'^RESUMED[ \t]*(.*)$', re.M)


def group_switch_marker(pausing, changed, state_ids, who=None):
    """The message that is both the record and the notification."""
    stamp = datetime.now(LOCAL_TZ).strftime('%I:%M %p - %d %b %Y')
    names = ', '.join(chat_name(c) for c in changed) or 'nothing'
    state = ','.join(str(c) for c in sorted(state_ids))
    resumed = ','.join(f"{c}@{when.strftime('%Y-%m-%dT%H:%M')}"
                       for c, when in sorted(_live_resume_marks().items()))

    if pausing:
        head = (f"{GROUP_PAUSE_MARK}\n\n{names}\n\n"
                "Nothing is being forwarded, chased, booked or answered in "
                "them, and nothing about them is being reported - not to the "
                "crew, and not to you. Cashout requests already open there are "
                "kept, not cancelled.\n\n"
                "Send /group on to put them back.")
    else:
        head = (f"{GROUP_RESUME_MARK}\n\n{names}\n\n"
                "Working again exactly as before. The boot sweep will not go "
                "back over the time they were out of service, so nothing from "
                "that window is about to be forwarded or booked.")

    return (f"{head}\n\n"
            f"{group_switch_state_text(state_ids)}\n\n"
            f"Changed at {stamp}{f' by {who}' if who else ''}.\n"
            f"STATE {state}\n"
            f"RESUMED {resumed}")


async def set_groups_paused(chats, pausing, who=None):
    """Take groups out of service, or put them back. Returns who was not told.

    The order differs by direction and both directions fail safe, exactly as
    the emergency stop does. TAKING OUT sets the state FIRST: a marker that
    fails to post must never leave a group being worked when somebody has just
    said to stop. PUTTING BACK posts the marker first and only then lifts the
    pause, so a group is never live without a record saying it should be.

    The resume mark is taken at the same moment as the change, and it is what
    stops the next deploy's sweep replaying the window nobody was working."""
    changed = sorted(chats, key=lambda c: (chat_name(c), c))
    now = datetime.now(timezone.utc)
    after = (set(PAUSED_CHAT_IDS) | set(changed)) if pausing else (
        set(PAUSED_CHAT_IDS) - set(changed))

    if pausing:
        # At once. The point of the switch is that it takes effect when it is
        # pressed, and a marker that fails to post must not leave a group
        # being worked after somebody has said to stop.
        set_paused_chats(after)
    else:
        # Recorded before the marker is written, so the marker carries it and
        # the next deploy's sweep knows where the missed window ends.
        note_resumed(changed, now)

    failed = await dm_handles(CASHOUT_ADMIN_HANDLES,
                              group_switch_marker(pausing, changed, after, who))
    await warn_unreachable(failed)

    if not pausing:
        # The record exists. Only now do the groups go live again.
        set_paused_chats(after)

    print(f"{'⏸️' if pausing else '▶️'} [PAUSED] "
          f"{', '.join(chat_name(c) for c in changed)} "
          f"{'taken out of service' if pausing else 'back in service'}"
          f"{f' by {who}' if who else ''}"
          f"{f' - could not reach {failed}' if failed else ''}", flush=True)
    return failed


# ---------------------------------------------------------------------------
# Payment retraction
# ---------------------------------------------------------------------------
#
# A payment is forwarded and booked within seconds of landing, so by the time
# anyone can see that it should not count, the money is already on the target's
# books and the copy is already sitting in the group. Reacting to the ORIGINAL
# in the source group undoes both: the forwarded copy is deleted, and the amount
# comes back off that target's Total In.
#
# ANY reaction retracts - the user's explicit choice. There is deliberately no
# confirmation step, so a stray tap on a payment in one of these groups really
# does take the money off the books.
#
# Chime Rev & out no-7 (-> CHIME GAFFER), since 2026-09-24 MH x LARRY VENMO
# (-> GAFFER VENMO), and since 2026-10-14 MH X LARRY GROUP 2 (-> CHIME
# PICCASO), so every route undoes a payment the same way.
RETRACT_SOURCES_DEFAULT = '-1002335630148,-1004298140797,-1003894781195'
RETRACT_SOURCES = _with_variants(
    [int(c.strip()) for c in
     os.getenv('RETRACT_SOURCES', RETRACT_SOURCES_DEFAULT).split(',')
     if c.strip()])

# (rule key, source message id) -> [(target, message id there, amount booked)]
#
# In memory, so a redeploy forgets it and a later reaction finds nothing. That
# is an acceptable limit rather than a hidden one: Telegram will not let a bot
# delete a group message more than 48 hours old either, so this was never going
# to work retrospectively.
_delivered = OrderedDict()
RETRACT_MEMORY = int(os.getenv('RETRACT_MEMORY', '400'))

# How deep to read the target group when the record above is gone. A redeploy
# wipes it, and deploys are frequent, so the memory alone made this work only
# for payments forwarded since the last restart - which is not what anyone
# means by "undo that one".
RETRACT_SCAN_LIMIT = int(os.getenv('RETRACT_SCAN_LIMIT', '300'))


def remember_delivery(source_key, target, message_id, amount):
    """Note what a forward put where, so a reaction can undo exactly that.

    The trailing None is the Telethon entity, which only the history fallback
    has. This id came from our own send, so the bot token can address it
    directly and no entity is needed."""
    if source_key is None or message_id is None:
        return
    _delivered.setdefault(source_key, []).append((target, message_id, amount, None))
    while len(_delivered) > RETRACT_MEMORY:
        _delivered.popitem(last=False)

# @username -> numeric id. A bot can only DM an id, so the ones we know are
# seeded here and the rest are learned the first time that person speaks in a
# watched chat. @Larryyxx and @ethannxxxx, matching LEDGER_ADMINS.
# Seeded so the two of them are reachable before either has spoken. Both were
# pointed at the wrong person until 2026-08-25 - see LARRY_ID above.
_user_ids = {'larryyxx': LARRY_ID, 'ethannxxxx': ETHAN_ID}

# Set once the userbot knows who it is, so it never DMs its own account.
_userbot_username = ''

# /out anywhere in the message, as a word. "/out", "/out 500", "ok /out done".
_OUT_CMD_RE = re.compile(r'(?:^|\s)/out\b', re.I)

# The figure inside that reply, wherever it sits. The ledger's own _CMD_AMOUNT_RE
# is anchored to the start of the message, which is right for a typed command but
# would miss "ok /out 500" - and this text was typed by someone else, in another
# group, with no reason to keep to that shape.
_OUT_AMOUNT_RE = re.compile(r'/out(?:@\w+)?\s+\$?\s*([\d,]+(?:\.\d+)?)', re.I)

# handling chat id -> [request, ...], oldest first
_pending_cashouts = {}

# Every request the bot has put in front of the crew, keyed by WHEN IT WAS
# WRITTEN: (handling, tag, amount, epoch second of the original message).
#
# The user's rule (2026-12-17): a request is posted to the crew ONCE, never
# again. Until then the only thing standing between an old request and a
# second post was _is_duplicate() - 500 keys shared with every payment, so it
# forgot a request within hours and forgot everything on a restart. An edit
# then fell through and opened the request afresh. It cost real money three
# times: alexisgodsby $120 (24 Nov), William-Castillo-62 $130 (11 Dec) and
# him144 $55 (14 Dec, a request PICCASO had CANCELLED), each paid a second time.
#
# The send time is the key because it is the one thing every arrival of the
# same message agrees on - both input paths, an edit (Telegram keeps the
# original date), a replay after a reconnect, and the bot's own ❤ coming back
# as an edit. The message ids do not: both chime groups are basic groups,
# where the bot and the user account number messages differently. A genuine
# second request is a NEW message with a later send time, so it still posts.
#
# Seeded at boot from the handling groups' history (recover_open_requests), so
# a restart does not wipe it. 'slack' is how far apart two send times may be
# and still be the same message: exact when the original was read, wider when
# only the copy's posting time is known.
_posted_requests = OrderedDict()
POSTED_REQUESTS_MEMORY = int(os.getenv('POSTED_REQUESTS_MEMORY', '5000'))

# How old a message may be and still be edited INTO a request that opens one.
# Typing a request and fixing it seconds later is ordinary; editing a message
# written days ago is never a new cashout. 0 disables opening from an edit.
CASHOUT_EDIT_OPEN_MINUTES = int(os.getenv('CASHOUT_EDIT_OPEN_MINUTES', '15'))

# How long after a request was posted an edit to it may still tag the crew.
# Past this the request is stale - often already paid some other way - and a
# fresh tag reads as "pay this now". Larry is told instead.
CASHOUT_EDIT_RETAG_MINUTES = int(os.getenv('CASHOUT_EDIT_RETAG_MINUTES', '30'))

# @staffhelper's own word that a request is called off.
_STATUS_CANCELLED_RE = re.compile(r'status\s*[:=\-]\s*cancel+ed\b', re.IGNORECASE)


def _posted_key(handling, text, sent_at):
    if sent_at is None:
        return None
    return (handling, (request_tag(text or '') or '').lower(),
            request_amount(text or ''), int(sent_at.timestamp()))


def remember_posted(handling, text, sent_at, posted_at, slack=2, source=None,
                    copy_time=False):
    """Record that this request is in front of the crew - see _posted_requests.

    copy_time: `sent_at` is the COPY's posting time, read back at boot, not the
    original's. The original was written at or before it, never after - so
    only messages up to `slack` seconds EARLIER match, and a genuinely new
    request sent after the copy is never mistaken for it."""
    key = _posted_key(handling, text, sent_at)
    if key is None:
        return
    key = key + (source,)
    _posted_requests[key] = {'posted': posted_at, 'slack': slack, 'source': source,
                             'copy_time': copy_time}
    _posted_requests.move_to_end(key)
    while len(_posted_requests) > POSTED_REQUESTS_MEMORY:
        _posted_requests.popitem(last=False)


def _too_old_to_open(sent_at, now=None):
    """Was this message written too long ago for an edit to open a request?"""
    if sent_at is None:
        return True
    now = now or datetime.now(timezone.utc)
    return (now - sent_at).total_seconds() > CASHOUT_EDIT_OPEN_MINUTES * 60


def already_posted(handling, text, sent_at, source=None):
    """The record of this same request having been posted already, or None.

    Per asking group, like the other duplicate guards: GAFFER VENMO and PICCASO
    VENMO asking for the same thing at the same moment are two cashouts. A copy
    read back at boot does not say which group asked, so it matches either -
    refusing a post can be put right by hand, a second payment cannot."""
    key = _posted_key(handling, text, sent_at)
    if key is None:
        return None
    _, tag, amount, epoch = key
    for (h, t, a, e, _), seen in reversed(_posted_requests.items()):
        gap = e - epoch                 # how long after the request it was posted
        close = (-2 <= gap <= seen['slack'] if seen.get('copy_time')
                 else abs(gap) <= seen['slack'])
        if h == handling and t == tag and a == amount and close \
                and (seen['source'] is None or source is None
                     or seen['source'] == source):
            return seen
    return None

# handling chat id -> {fingerprint: when it was claimed}
#
# _pending_cashouts is only written AFTER the request has been posted, and
# posting is an await on a network call. asyncio runs the next ready task inside
# that await, so a second copy of the same request arriving in the window
# compares itself against a list that is still empty, passes, and posts again -
# two identical messages in the handling group, two escalation ladders and two
# things to answer for one cashout. That is a single-container bug: it needs no
# second Railway process, only two copies close enough together.
#
# The claim is taken BEFORE the send, with no await between deciding and
# recording, so nothing can interleave. This is what _pending_cashouts cannot
# be: a record of a request that is still in flight.
#
# It is held for the length of the send and no longer - once the request is on
# _pending_cashouts, that list answers the question and the claim is dropped.
# Giving the claim its own window would mean two clocks that can disagree, and
# a claim outliving the request it stood for would refuse the genuine second
# cashout that arrives right after the first is paid.
_cashout_claims = {}


CLAIM_HOLD_SECONDS = 420


def _renew_claim(handling, fingerprint):
    """Another attempt is starting: the claim is held from now."""
    claims = _cashout_claims.get(handling)
    if claims and fingerprint in claims:
        claims[fingerprint] = datetime.now(timezone.utc)


def _claim_cashout(handling, fingerprint, now):
    """Reserve this request text, or report that somebody already holds it.

    Contains no await on purpose. The look and the claim have to be one
    indivisible step, or this is just the same race one level down."""
    if not CASHOUT_DEDUP_SECONDS:
        return True
    claims = _cashout_claims.setdefault(handling, {})
    for held, claimed in list(claims.items()):
        # Only reachable if a send neither returned nor raised for the whole
        # window. Nothing should sit here that long; this is the safety net that
        # stops one wedged send from muting a route for good.
        # Never shorter than one request can take (telebot gives up at 300s),
        # or a second copy gets in while the first is still being sent.
        if (now - claimed).total_seconds() > max(CASHOUT_DEDUP_SECONDS,
                                                 CLAIM_HOLD_SECONDS):
            del claims[held]
    if fingerprint in claims:
        return False
    claims[fingerprint] = now
    return True


def _release_cashout(handling, fingerprint):
    """Give the claim back when the post never happened.

    A claim held for a message that failed to send would swallow the next
    genuine attempt, and the group would then be told nothing at all - a silent
    miss, which is worse than the duplicate this guards against."""
    claims = _cashout_claims.get(handling)
    if claims:
        claims.pop(fingerprint, None)
        if not claims:
            _cashout_claims.pop(handling, None)


# ---------------------------------------------------------------------------
# Emergency stop
#
# One switch that takes the whole cashout flow out of service: nothing
# forwarded, nothing chased, no ledger moved. For when something is going wrong
# and the right move is to stop the bot touching real money until a person has
# looked at it.
#
# It has to survive a redeploy, and that is the hard part. Railway wipes the
# disk and boots a replacement container on every push, so a switch held only in
# memory would turn itself back ON at the worst possible moment - the incident
# is very often the reason somebody is about to push. So the state lives in a
# message, the same way the ledger does, and is read back on boot.
#
# That message goes in the PRIVATE chat with Ethan and Larry, never in a group.
# Which means the marker has to be readable from a private chat, and a bot
# cannot read its own history at all - only the userbot can. It works because
# the userbot IS one of their accounts, so the bot's DM to them is a
# conversation the userbot can open and read back. See recover_cashout_switch().
#
# Silent in the groups, but never silent to a person: anything real that arrives
# while the stop is on is reported to Ethan and Larry rather than dropped.
# ---------------------------------------------------------------------------

CASHOUT_STOP_MARK = '⏸️ CASHOUT FORWARDING STOPPED'
CASHOUT_RESUME_MARK = '▶️ CASHOUT FORWARDING RESUMED'

_cashout_stopped = False
_cashout_stopped_by = None


def cashout_stopped():
    return _cashout_stopped


async def set_cashout_stopped(stopping, who=None):
    """Take the cashout flow out of service, or put it back.

    The order differs by direction, and both directions fail safe. STOPPING
    sets the flag FIRST: the point of the switch is that it takes effect at
    once, and a marker that fails to post must never leave the flow running.
    RESUMING posts the marker first and only then clears the flag, so the flow
    is never live without a record saying so.

    Returns the chats the marker could not be posted to. An empty list means the
    state will survive the next redeploy."""
    global _cashout_stopped, _cashout_stopped_by

    if stopping:
        _cashout_stopped = True
        _cashout_stopped_by = who

    stamp = datetime.now(LOCAL_TZ).strftime('%I:%M %p - %d %b %Y')
    if stopping:
        body = (f"{CASHOUT_STOP_MARK}\n\n"
                "Cashout requests are NOT being forwarded and nothing is being "
                "chased. Nothing has been posted in any group.\n\n"
                f"Stopped at {stamp}"
                f"{f' by {who}' if who else ''}.\n\n"
                "Send /cashout on to start it again.")
    else:
        body = (f"{CASHOUT_RESUME_MARK}\n\n"
                "Cashout requests are being forwarded again as normal.\n\n"
                f"Resumed at {stamp}"
                f"{f' by {who}' if who else ''}.")

    # Private only. Nothing about the switch is ever posted in a group - not the
    # stop, not the resume. This message is also the durable record, which is
    # why it is sent even when nobody needs telling.
    failed = await dm_handles(CASHOUT_ADMIN_HANDLES, body)
    await warn_unreachable(failed)

    if not stopping:
        # The record exists. Only now does the flow go live again.
        _cashout_stopped = False
        _cashout_stopped_by = None

    print(f"{'⏸️' if stopping else '▶️'} [SWITCH] cashout forwarding "
          f"{'STOPPED' if stopping else 'RESUMED'}"
          f"{f' by {who}' if who else ''}"
          f"{f' - could not reach {failed}' if failed else ''}", flush=True)
    return failed


async def _note_while_stopped(chat_id, text, user_id, username):
    """Report anything real that the stop swallowed.

    The switch must not become a silent hole. A cashout request that arrived
    while the flow was out of service, or a /out answering one, is real money
    that nobody would otherwise hear about - which is the failure this whole bot
    exists to prevent. Ordinary chatter in those groups is not reported."""
    text = text or ''
    source = _canonical(chat_id, CASHOUT_ROUTES)
    if source is not None and CASHOUT_KEYWORD.lower() in text.lower():
        what = f"A CASHOUT REQUEST arrived in {chat_name(source)}"
    elif _canonical(chat_id, _CASHOUT_HANDLERS) is not None and _OUT_CMD_RE.search(text):
        what = f"A /out was sent in {chat_name(chat_id)}"
    else:
        return                              # not something the flow would act on

    print(f"⏸️ [SWITCH] ignored while stopped: {what}", flush=True)
    await warn_unreachable(await dm_handles(
        CASHOUT_ADMIN_HANDLES,
        f"⏸️ {what}, but cashout forwarding is STOPPED.\n\n"
        f"{' '.join(text.split())[:300]}\n\n"
        "It has NOT been forwarded, booked or chased, and nobody else has been "
        "told. Handle it by hand, or send /cashout on to start the flow again."))


def is_caption_out(text):
    """Does this media caption carry a /out?

    Both input paths drop captioned media before anything else, and that is
    right for the payment side: a notification is always plain text, so reading
    a screenshot as one could only ever invent a payment that never happened.

    The single exception is a /out. The crew habitually reply to a request with
    the Cash App screenshot proving they sent it and write the /out as its
    caption, and that message is the answer to a request the bot is still
    chasing - dropping it leaves the request open, the ❤ unplaced, the
    reminders running and the money unbooked.

    Only /out passes. A captioned CASHOUT REQUEST still opens nothing, and the
    caption never reaches process_incoming."""
    return bool(text) and bool(_OUT_CMD_RE.search(text))


def chat_name(chat_id):
    return CHAT_NAMES.get(chat_id, str(chat_id))


def _canonical(chat_id, table):
    """Match a chat id against a config table under either id spelling."""
    if chat_id in table:
        return chat_id
    for variant in _id_variants(chat_id):
        if variant in table:
            return variant
    return None


def remember_user(sender):
    """Learn @username -> id from anyone who speaks in a watched chat.

    This is what makes the escalation DM reachable by the bot: the crew are
    configured by username, but the Bot API can only send to an id."""
    username = (getattr(sender, 'username', '') or '').lower()
    user_id = getattr(sender, 'id', None)
    if username and user_id and _user_ids.get(username) != user_id:
        _user_ids[username] = user_id
        print(f"👤 [CASHOUT] learned @{username} = {user_id}", flush=True)


def group_crew(handling):
    """The crew who work this handling group only - [] for anywhere else."""
    if handling is None:
        return []
    key = _canonical(handling, CASHOUT_GROUP_CREW)
    return list(CASHOUT_GROUP_CREW.get(key, [])) if key is not None else []


def crew_handles(handling):
    """Who is DMed about a request waiting in this group: everyone's crew,
    then this group's own. Order matters only in that it keeps the existing
    three where they have always been."""
    known = {h.lower() for h in CASHOUT_CREW_HANDLES}
    return list(CASHOUT_CREW_HANDLES) + [h for h in group_crew(handling)
                                         if h.lower() not in known]


def crew_mentions(handling):
    """The tag line posted into this group, on the request and every reminder.

    Falls back to exactly CASHOUT_MENTIONS where a group has nobody of its
    own, so the groups that had no group crew read byte for byte as before."""
    tagged = {m.lower().lstrip('@') for m in CASHOUT_MENTIONS.split()}
    extra = ' '.join('@' + h for h in group_crew(handling)
                     if h.lower() not in tagged)
    return f"{CASHOUT_MENTIONS} {extra}".strip() if extra else CASHOUT_MENTIONS


def _is_responder(user_id, username, handling=None):
    """Whose engagement counts as the CREW picking a request up.

    Ethan and Larry deliberately do NOT count, though they did until
    2026-08-09 (`user_id in LEDGER_ADMINS`). Acknowledgement now stops the
    group chase outright, so an admin reacting would silence the very
    reminders meant to reach the crew - and an admin looking at a request is
    not the crew acting on it.

    `handling` says WHERE they spoke, which is what makes a one-group crew
    member count there and nowhere else. It defaults to None so a caller with
    no group in hand still gets the everywhere-crew answer."""
    name = (username or '').lower()
    if name in CASHOUT_RESPONDERS:
        return True
    return name in {h.lower() for h in group_crew(handling)}


# A Telegram @username: 5-32 characters, starting with a letter. The lookbehind
# is what keeps "bob@larryyxx" from matching, exactly as the mention watch does.
_HANDLE_RE = re.compile(r'(?<![\w@])@[A-Za-z][A-Za-z0-9_]{3,31}')


def _crew_identifiers():
    """Every handle the config knows the crew by, lowercased and without the @.

    Read from the live config rather than hardcoded, so adding somebody to
    CASHOUT_CREW_HANDLES, CASHOUT_MENTIONS or CASHOUT_GROUP_CREW covers this
    too and there is no second list to forget.

    EVERY group's crew, not just one group's. Redaction is about what may
    leave, and a /out written in one handling group is relayed into a chime
    group - a name is a name wherever it was typed."""
    words = set()
    for handle in list(CASHOUT_CREW_HANDLES) + list(CASHOUT_RESPONDERS):
        words.add(str(handle).lower().lstrip('@'))
    for handle in CASHOUT_MENTIONS.split():
        words.add(handle.strip().lower().lstrip('@'))
    for handles in CASHOUT_GROUP_CREW.values():
        for handle in handles:
            words.add(str(handle).lower().lstrip('@'))
    return {w for w in words if w}


# Whose word counts as Ethan's or Larry's when the numeric id is not to hand.
# Ids first and always - a username can be changed by its owner, an id cannot.
ADMIN_HANDLES = {h.lower() for h in
                 (CASHOUT_ADMIN_HANDLES + MENTION_WATCH_HANDLES) if h}


def mentions_crew(text):
    """Does this text name any of the crew?

    Both spellings, exactly as strip_identities() treats them: "@Maynuddin23"
    and a bare "Maynuddin23" are the same person being addressed, and a rule
    that only saw the @ would be worked around by accident the first time
    somebody typed a name without one.

    Read from _crew_identifiers(), so a crew member added to any of the four
    config lists is covered here with no second list to keep in step."""
    if not text:
        return False
    lowered = text.lower()
    for handle in _crew_identifiers():
        # Same word-boundary rule as the redaction: "maynuddin23" must not
        # match inside "maynuddin233", and "@x" inside an email address is not
        # a mention of x.
        if re.search(r'(?<![\w@])@?' + re.escape(handle) + r'(?!\w)', lowered):
            return True
    return False


def is_admin_crew_note(text, user_id=None, username=None):
    """Ethan or Larry tagging the crew: chatter about the work, not the work.

    They talk to the crew in these groups - chasing a request, asking about
    one, quoting one back. Every word of that lands in a chat the bot is also
    reading for traffic, and two of those words are the ones it routes on. So
    "@Maynuddin23 what happened to that CASHOUT REQUEST" opened a second,
    duplicate request and started the whole escalation ladder over a question,
    and "@Maynuddin23 he says he never got the 200 you received" was forwarded
    into a chime group as a payment notification.

    Two conditions, both required:

      - Ethan or Larry wrote it. Nobody else's message is touched, so a real
        request from a chime group is unaffected however it is worded.
      - It names the crew. Their own /out, /add and ordinary posts still work
        exactly as before - this only catches a message addressed AT the crew.

    The second condition is not arbitrary. The two sides of a route never learn
    each other's people (see strip_identities and strip_foreign_handles), so a
    crew handle appearing in a chime group cannot have come from a customer -
    it can only be one of ours talking about the job.

    Identification is POSITIVE only. An unattributed post - Telegram credits a
    channel's messages to the channel, and an anonymous admin's to the group -
    is not treated as theirs, because guessing the other way would let this
    swallow a genuine notification. In MH X LARRY GROUP 2, which is a channel,
    an anonymous admin post is therefore still read as ordinary traffic."""
    if user_id is not None and user_id in LEDGER_ADMINS:
        return mentions_crew(text)
    if user_id is None and (username or '').lower().lstrip('@') in ADMIN_HANDLES:
        return mentions_crew(text)
    return False


# ---------------------------------------------------------------------------
# Who is on which side
# ---------------------------------------------------------------------------
#
# The two sides of a route must never learn each other's people - not the
# @username, not the display name, nothing (the user's standing rule, restated
# "by any cost" on 2026-09-24). @handles were always stripped; plain names were
# not, because nothing knew whose names they were. This is that knowledge:
# everyone seen in a group, filed under the side that group belongs to, read
# from each group's member list at boot and topped up by whoever speaks.
#
# Ethan, Larry, the bot and the user account are never filed: they are in the
# groups on both sides, so there is nothing about them to hide. Nor is anyone
# found on BOTH sides, for the same reason. Bots are skipped - the payment
# notifier's name must not be stripped out of anything.
_side_people = {'chime': {}, 'handling': {}}     # side -> user id -> identifiers
_userbot_id = None

# Words a person's name must never be allowed to take out of a request, or the
# request stops being one. Also anything under three letters.
_NAME_STOPWORDS = {'cashout', 'request', 'tag', 'name', 'amount', 'out', 'venmo',
                   'chime', 'cash', 'app', 'the', 'and', 'from', 'sent', 'paid',
                   'done', 'total'}


def _side_of(chat_id):
    """'handling', 'chime', or None for a chat on neither side of a route."""
    if chat_id is None:
        return None
    if _canonical(chat_id, _CASHOUT_HANDLERS) is not None:
        return 'handling'
    if (_canonical(chat_id, CASHOUT_ROUTES) is not None
            or chat_id in REDACTED_CHATS
            or any(v in REDACTED_CHATS for v in _id_variants(chat_id))):
        return 'chime'
    return None


def _person_identifiers(user):
    """Every way this person could be written: handle, first, last, full name."""
    first = (getattr(user, 'first_name', None) or '').strip()
    last = (getattr(user, 'last_name', None) or '').strip()
    handle = (getattr(user, 'username', None) or '').strip().lstrip('@')
    found = set()
    for candidate in (handle, first, last, f"{first} {last}".strip()):
        key = ' '.join(candidate.split()).lower()
        if (len(key) >= 3 and re.search(r'[a-z]', key)
                and key not in _NAME_STOPWORDS):
            found.add(key)
    return found


def note_person(chat_id, user):
    """File this person under the side of the route this chat belongs to."""
    side = _side_of(chat_id)
    uid = getattr(user, 'id', None)
    if side is None or uid is None:
        return
    if getattr(user, 'bot', False) or getattr(user, 'is_bot', False):
        return
    if uid in LEDGER_ADMINS or uid == BOT_ID or uid == _userbot_id:
        return
    found = _person_identifiers(user)
    if found:
        _side_people[side].setdefault(uid, set()).update(found)


def names_from(side):
    """Everything identifying the people on `side` who are ONLY on that side."""
    other = 'handling' if side == 'chime' else 'chime'
    names = set()
    for uid, found in _side_people[side].items():
        if uid not in _side_people[other]:
            names |= found
    return names


def _strip_names(text, names):
    """Take these names out, whole words only, leaving tags and cashtags alone.

    Every $cashtag and @tag is masked first: a crew member called "Jenny" must
    not carve the destination out of "$jenny-buhr", or the cashout cannot be
    paid. Longest first, so a full name goes before the first name inside it."""
    if not text or not names:
        return text
    held = []

    def hold(match):
        held.append(match.group(0))
        return f"\x00{len(held) - 1}\x00"

    working = re.sub(r'[$@][A-Za-z][\w.\-]*', hold, text)
    for name in sorted(names, key=len, reverse=True):
        working = re.sub(r'(?<![\w\x00])' + re.escape(name) + r'(?![\w\x00])', '',
                         working, flags=re.I)
    return re.sub(r'\x00(\d+)\x00', lambda m: held[int(m.group(1))], working)


def _tidy(text):
    text = re.sub(r'[ \t]{2,}', ' ', text)
    text = re.sub(r'[ \t]+(\r?\n)', r'\1', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


async def learn_sides(client):
    """Read every group's member list, so names are known before anyone speaks.

    A redeploy wipes what was learned from people speaking, and the first
    request after one must be cleaned as thoroughly as any other. A group that
    cannot be read is logged and skipped - the live top-up still covers it."""
    chats = set(_CASHOUT_HANDLERS) | set(CASHOUT_ROUTES) | set(REDACTED_CHATS)
    for chat in sorted(chats):
        entity = await _resolve_one(client, chat)
        if entity is None:
            continue
        try:
            async for user in client.iter_participants(entity):
                note_person(chat, user)
        except Exception as e:
            print(f"⚠️ [SIDES] could not read the members of {chat_name(chat)}: {e}",
                  flush=True)
    print(f"🙈 [SIDES] {len(_side_people['chime'])} people on the chime side, "
          f"{len(_side_people['handling'])} on the handling side", flush=True)


def strip_identities(text, username=None, full_name=None, crew_names=False):
    """Take every crew handle and name out of something bound for a chime group.

    The /out is relayed verbatim, which is right for the figure and wrong for
    the people: a crew member typing "sent by @Maynuddin23" on their own
    screenshot would put that straight into the group that asked. The chime
    groups are never told who handles their cashouts.

    ANY @mention goes, not only the ones in the config - somebody new on the
    crew is exactly the case a fixed list would miss. Bare names go too, since
    a handle written without its @ is still a name.

    Only what is RELAYED is cleaned. book_cashout_out() reads the original, so
    the amount can never be redacted out from under the ledger."""
    if not text:
        return text

    cleaned = _HANDLE_RE.sub('', text)

    names = set(_crew_identifiers())
    if username:
        names.add(str(username).lower().lstrip('@'))
    # Longest first, so "maynuddin233" is not left as a stray "3" by "maynuddin23".
    phrases = sorted(names, key=len, reverse=True)
    if full_name and full_name.strip():
        phrases.insert(0, full_name.strip().lower())

    for phrase in phrases:
        if phrase:
            cleaned = re.sub(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', '',
                             cleaned, flags=re.I)

    # Everyone known to be on the handling side, not only the configured crew
    # and the sender - "Maynuddin sent it" names somebody too. Only for the
    # crew's own words (the /out relay): the door also carries forwarded
    # payments, whose payer names are customers and are compared by the
    # catch-up sweep, and must never be touched.
    if crew_names:
        cleaned = _strip_names(cleaned, names_from('handling'))

    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    cleaned = re.sub(r'[ \t]+(\r?\n)', r'\1', cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    cleaned = cleaned.strip()

    # Redacting everything away would leave nothing to send, and an empty
    # message is a failed send - which leaves the request open and the cashout
    # unanswered. The instruction itself is what has to survive.
    return cleaned or '/out'


def strip_foreign_handles(text):
    """Take every @username out of something crossing INTO a handling group.

    The other half of the rule above, and the half that had no guard until
    2026-08-18. `strip_identities()` stops a crew handle reaching a chime
    group; this stops a chime handle reaching the crew. The two sides never
    learn each other's people, in either direction.

    The leak was the request itself. A CASHOUT REQUEST is written in a chime
    group and forwarded verbatim, so "asked by @gaffer_boss" typed there put
    that name straight in front of the crew - and the same text goes out again
    in their chase DM.

    ONLY @handles go. The figure, the cashtag and the customer's name are the
    whole of what the crew are being asked to act on, and a request stripped of
    those is a cashout nobody can pay. That is also why this cannot live at the
    outbound door the way redaction does: the crew tag line the bot adds itself
    is made of the very @handles that must survive, so the cleaning belongs to
    the text coming IN, not to the message going out."""
    if not text:
        return text

    # The TAG is exempt - and it is the tag itself that is exempt, not the line
    # it sits on. A venmo tag is written "@michelle-surman-2", indistinguishable
    # from a person's handle to a regex, and stripping it leaves the crew a
    # cashout with no destination: it is the one @ from the chime side they are
    # meant to see.
    #
    # Held out by token rather than by line because the callers do not all pass
    # whole lines. _cashout_preview() collapses the request to ONE line before
    # this runs, so exempting "the line with the tag on it" would exempt the
    # entire request - and put every chime handle straight into the chase DM.
    tag = _REQ_TAG_LINE_RE.search(text or '')
    token = tag.group(1) if tag else ''
    held = token.startswith('@')
    # Every mention, not just the first: the same token twice is the same tag,
    # and stripping the second left the crew a mangled "-surman-2".
    # Whole token only, so a longer handle that merely STARTS with the tag
    # ("@mich" held, "@michelle" not) is still taken out.
    working = (re.sub(re.escape(token) + r'(?![\w.\-])', '\x00tag\x00', text)
               if held else text)

    cleaned = _HANDLE_RE.sub('', working)
    if held:
        cleaned = cleaned.replace('\x00tag\x00', token)
    # And every plain name of the people on the chime side - "asked by John"
    # carries no @ and used to reach the crew untouched.
    cleaned = _tidy(_strip_names(cleaned, names_from('chime')))
    # Never the original as a fallback: that handed a message made only of
    # handles straight back, handles and all.
    return cleaned


# A cashtag, never an amount: $jenny-buhr and $Hawkins-Floral-Decor match,
# $500 does not, because the character after the $ must be a letter.
_CASHTAG_RE = re.compile(r'\$[A-Za-z][\w.\-]*')


def clean_out_for_relay(text, username=None, full_name=None):
    """What the chime group is shown when the /out named somebody.

    A /out with nothing to hide is relayed **verbatim**, exactly as it always
    has been - the crew's own wording is theirs and the group that asked is
    used to seeing it.

    When it does name somebody, subtracting the words leaves a sentence with
    holes in it - "/out 25 - sent by" - which reads like a bug and still hints
    that a name was removed. So the message is rebuilt instead, from the only
    two things the group that asked actually needs: the figure and the cashtag.
    The screenshot still travels; only the words around it are replaced."""
    cleaned = strip_identities(text, username, full_name, crew_names=True)
    if cleaned == text:
        return text                     # nothing was hidden - leave it alone

    amount = _OUT_AMOUNT_RE.search(text or '')
    cashtag = _CASHTAG_RE.search(cleaned)

    rebuilt = f"/out {amount.group(1)}" if amount else '/out'
    if cashtag:
        rebuilt += f"\n{cashtag.group(0)}"
    print(f"🧾 [CASHOUT] the /out named somebody - relaying it as "
          f"{rebuilt.splitlines()[0]!r} only", flush=True)
    return rebuilt


async def send_group(chat_id, text, **kwargs):
    """The one door out. Everything the bot says goes through here.

    A crew handle must never reach a TARGET group - CHIME PICCASO, CHIME
    GAFFER or either VENMO group. Those groups are told figures and never who
    moved them, and that has to hold for every message, not only the /out
    relay: a forwarded payment, a milestone, a correction, anything added
    later. Guarding the door rather than each caller is what makes "never"
    true, including for code that does not exist yet.

    Everywhere else is a pass-through. It has to be: the handling groups are
    tagged with those exact handles on every request, which is the whole point
    of CASHOUT_MENTIONS, and the DMs to Ethan and Larry deliberately name the
    crew member who is stuck."""
    # A paused group hears nothing at all. The feature gates upstream should
    # mean nothing ever reaches this line, but "should" is not what a live
    # group deserves: one check at the only door out is what makes the silence
    # true for code that does not exist yet, exactly as the redaction below
    # makes "no crew name" true.
    if chat_paused(chat_id):
        print(f"⏸️ [PAUSED] not posting into {chat_name(chat_id)}: "
              f"{' '.join((text or '').split())[:80]}", flush=True)
        return None

    if chat_id in REDACTED_CHATS:
        text = strip_identities(text)
    return await bot.send_message(chat_id, text, **kwargs)


async def edit_group(chat_id, message_id, text, **kwargs):
    """Rewrite something the bot already posted. The same door, same guards.

    A separate function rather than a flag on send_group() because the failure
    modes are different and the caller has to be able to tell them apart: the
    message may be gone, or Telegram may refuse an edit that changes nothing.
    Neither is worth an alert, and neither is a reason to skip whatever the
    caller was going to do next.

    Returns True if the group now shows the new text."""
    if chat_paused(chat_id):
        print(f"⏸️ [PAUSED] not editing in {chat_name(chat_id)}", flush=True)
        return False

    if chat_id in REDACTED_CHATS:
        text = strip_identities(text)
    try:
        await bot.edit_message_text(text, chat_id=chat_id,
                                    message_id=message_id, **kwargs)
        return True
    except Exception as e:
        # "message is not modified" means the group already shows this text,
        # which is the outcome asked for - not a failure.
        if 'not modified' in str(e).lower():
            return True
        print(f"⚠️ [EDIT] could not rewrite {message_id} in "
              f"{chat_name(chat_id)}: {e}", flush=True)
        return False


async def dm_handles(handles, text, receipts=None):
    """Private warning to each of these handles. Returns those it could not reach.

    Bot first, because a message from the bot is the one that fits the rest of
    the system. The user account is the fallback for anyone the bot cannot reach
    - see USERBOT_SEND.

    Pass `receipts` a list to collect where each copy landed, which is what makes
    a message retractable later - see delete_crew_notice(). Which client sent it
    travels with the id, because an id only means anything alongside the chat it
    was sent through."""
    unreachable = []
    for handle in handles:
        key = handle.lower()
        sent = False

        user_id = _user_ids.get(key)
        if user_id:
            try:
                delivered = await send_group(user_id, text)
                sent = True
                if receipts is not None and getattr(delivered, 'message_id', None):
                    receipts.append(('bot', user_id, delivered.message_id))
                print(f"✉️ [CASHOUT] DM sent to @{handle} via bot", flush=True)
            except Exception as e:
                # Almost always "bot can't initiate conversation with a user".
                print(f"⚠️ [CASHOUT] bot DM to @{handle} failed: {e}", flush=True)

        if not sent and USERBOT_SEND and _active_client is not None:
            try:
                delivered = await _active_client.send_message(handle, text)
                sent = True
                if receipts is not None and getattr(delivered, 'id', None):
                    receipts.append(('user', handle, delivered.id))
                # Messaging the logged-in account itself is allowed on purpose.
                # Telegram files it under Saved Messages, which that person does
                # see - and if the session belongs to someone ON this list, the
                # alternative is the person most likely to act on it being the
                # only one who never hears about it.
                where = ' (Saved Messages)' if key == _userbot_username else ''
                print(f"✉️ [CASHOUT] DM sent to @{handle} via user account{where}",
                      flush=True)
            except Exception as e:
                print(f"⚠️ [CASHOUT] user-account DM to @{handle} failed: {e}", flush=True)

        if not sent:
            unreachable.append(handle)

    return unreachable


async def warn_unreachable(unreachable):
    """One alert covering everyone who heard nothing, however many rounds it took."""
    if not unreachable:
        return
    names = ', '.join('@' + h for h in unreachable)
    print(f"❌ [CASHOUT] nobody could be DMed at: {names}", flush=True)
    await notify_admin(
        f"⚠️ Could not privately warn {names} about an overdue cashout.\n\n"
        "Ask them to open the bot and press Start, which lets the bot DM "
        "them directly. Until then only the group mention reaches them.")


# Telegram's various ways of saying "that message is not there any more".
_GONE_MARKERS = ('message to react not found', 'message_id_invalid',
                 'message not found', 'message to reply not found',
                 'message to delete not found')


def _looks_deleted(error):
    text = str(error).lower()
    return any(marker in text for marker in _GONE_MARKERS)


async def heart_request(chat_id, message_id, user_only=False):
    """❤ a cashout request, marking it actioned.

    Falls back to the user account because the bot may not be able to react on
    someone else's message in that chat, and the account already can. A message
    that has been deleted is not an error and gets no retry - there is nothing
    left to mark.

    `user_only` is for an id the user account read (a recovered request). In a
    basic group that id means nothing to the bot - or worse, names a different
    message - so the bot is not tried at all.

    Both routes failing is NOT a cosmetic miss. The ❤ is the durable record that
    a request was actioned. A cashout that was paid but never marked reads as
    still outstanding to anyone scrolling the group - and since 2026-09-24 it
    would also be re-opened by recover_open_requests() if its /out could not be
    paired either. So when neither route can place it, Ethan is told, with the
    error, rather than it ending as one line in a log nobody is reading."""
    if user_only:
        return await _heart_via_user(
            chat_id, message_id,
            'skipped - the request id was read by the user account')
    bot_error = None
    try:
        await bot.set_message_reaction(chat_id, message_id,
                                       [ReactionTypeEmoji(CASHOUT_HEART)])
        print(f"❤️ [CASHOUT] hearted {message_id} in {chat_name(chat_id)}", flush=True)
        return True
    except Exception as e:
        if _looks_deleted(e):
            print(f"🗑️ [CASHOUT] request {message_id} in {chat_name(chat_id)} is "
                  "gone - nothing to heart, leaving it.", flush=True)
            return False
        bot_error = e
        print(f"⚠️ [CASHOUT] bot could not react in {chat_name(chat_id)}: {e}",
              flush=True)
    return await _heart_via_user(chat_id, message_id, bot_error)


# CHIME PICCASO's requests are posted by @staffhelper with a "Status" button
# under them. Pressing it offers the choices, and pressing "Completed" there
# rewrites the request to "Status : COMPLETED" - that is what marks it done on
# their side. Pressed only when a crew /out completes the request - the same
# moment Larry is DMed "completed". CHIME PICCASO only; every other group is
# untouched.
STATUS_BUTTON_CHATS = {-5350880041}             # CHIME PICCASO
STATUS_BUTTON_SENDER = 'staffhelper'
STATUS_BUTTON_TEXT = 'status'
STATUS_DONE_TEXT = 'complete'
_STATUS_DONE_RE = re.compile(r'status\s*[:=\-]\s*completed?\b', re.IGNORECASE)
# How far back to look when the stored id cannot be trusted - see below.
STATUS_SEARCH_LIMIT = 200
# @staffhelper edits its message after each press; how long to wait for it.
STATUS_STEP_TRIES = 6
STATUS_STEP_SECONDS = 1.0


def _button(message, word):
    """The first button whose label contains `word`, or None. Matched loosely -
    an emoji or different case on the label must not stop the press."""
    for row in getattr(message, 'buttons', None) or []:
        for button in row:
            if word in (getattr(button, 'text', '') or '').lower():
                return button
    return None


def _message_text(message):
    return getattr(message, 'raw_text', None) or getattr(message, 'message', '') or ''


def _status_completed(message):
    """@staffhelper already shows this request as "Status : COMPLETED"."""
    return bool(_STATUS_DONE_RE.search(_message_text(message)))


async def _is_staffhelper(message):
    """Posted by @staffhelper, directly or "via" it."""
    sender = getattr(message, 'sender', None)
    if sender is None and hasattr(message, 'get_sender'):
        try:
            sender = await message.get_sender()
        except Exception:
            sender = None
    names = {(getattr(who, 'username', '') or '').lower()
             for who in (sender, getattr(message, 'via_bot', None))}
    return STATUS_BUTTON_SENDER in names


def _same_request(message, request):
    """The message carries the request's own tag and figure. Both must read -
    an unreadable one is never taken as a match."""
    text = _message_text(message)
    tag, amount = request_tag(request['text']), request_amount(request['text'])
    if tag is None or amount is None:
        return False
    found = request_tag(text)
    return (found is not None and found.lower() == tag.lower()
            and request_amount(text) == amount)


async def _find_status_request(client, entity, request):
    """The @staffhelper message this request was opened from, or (None, why).

    CHIME PICCASO is a basic group, where the bot and the user account number
    messages each their own way, so the stored id may be the bot's and point at
    some other message altogether. It is trusted only when that message is
    @staffhelper's, carries this request's tag and figure and is still open;
    otherwise recent history is searched. The same customer asking for the same
    figure again is ordinary, so requests already COMPLETED are passed over -
    and two still-open ones are never guessed between, because pressing the
    wrong one marks somebody else's cashout done."""
    by_id = await client.get_messages(entity, ids=request['origin_msg_id'])
    if (by_id is not None and await _is_staffhelper(by_id)
            and _same_request(by_id, request) and not _status_completed(by_id)):
        return by_id, None
    open_ones, done = [], []
    async for message in client.iter_messages(entity, limit=STATUS_SEARCH_LIMIT):
        if _same_request(message, request) and await _is_staffhelper(message):
            (done if _status_completed(message) else open_ones).append(message)
    if len(open_ones) == 1:
        return open_ones[0], None
    if open_ones:
        return None, (f'{len(open_ones)} open @{STATUS_BUTTON_SENDER} requests '
                      'carry that tag and amount - not guessing which')
    if done:
        return done[0], None        # already marked - nothing left to press
    return None, None               # not a @staffhelper request at all


async def _press(button):
    try:
        await button.click()
    except BotResponseTimeoutError:
        pass                        # it reached @staffhelper; it did not answer


async def _reread(client, entity, message):
    """The message again, after @staffhelper has had a moment to edit it."""
    await asyncio.sleep(STATUS_STEP_SECONDS)
    return await client.get_messages(entity, ids=message.id) or message


async def _mark_completed(client, entity, message):
    """Status -> Completed on one @staffhelper request. None, or what stopped it."""
    done = _button(message, STATUS_DONE_TEXT)
    if done is None:
        status = _button(message, STATUS_BUTTON_TEXT)
        if status is None:
            return 'the request has no "Status" button'
        await _press(status)
        for _ in range(STATUS_STEP_TRIES):
            message = await _reread(client, entity, message)
            done = _button(message, STATUS_DONE_TEXT)
            if done is not None or _status_completed(message):
                break
        if done is None:
            return ('"Status" was pressed but no "Completed" choice appeared'
                    if not _status_completed(message) else None)
    await _press(done)
    for _ in range(STATUS_STEP_TRIES):
        message = await _reread(client, entity, message)
        if _status_completed(message):
            return None
    return ('"Completed" was pressed but the request does not show '
            '"Status : COMPLETED"')


async def press_status_button(request):
    """Mark a completed CHIME PICCASO request COMPLETED with @staffhelper.

    Through the user account, never the bot: the Bot API cannot press a button
    on another bot's message. A request typed by a person carries no button and
    is left alone. Anything else that stops it tells the admin account, because
    a request left showing pending looks unpaid and may be paid twice.

    True once it shows COMPLETED, False if that failed (the admin is told),
    None when there is no @staffhelper request to press - the caller ❤s it."""
    chat_id = request['origin']
    if chat_id not in STATUS_BUTTON_CHATS:
        return None
    client = _active_client
    problem = None
    if client is None:
        problem = 'the user account is not connected'
    else:
        try:
            entity = await _resolve_one(client, chat_id)
            if entity is None:
                problem = 'the user account could not resolve that chat'
            else:
                message, problem = await _find_status_request(client, entity,
                                                              request)
                if message is None and problem is None:
                    return None     # not a @staffhelper request
                if message is not None and _status_completed(message):
                    print(f"🔘 [STATUS] {message.id} in {chat_name(chat_id)} "
                          "already shows COMPLETED", flush=True)
                    return True
                if message is not None:
                    problem = await _mark_completed(client, entity, message)
                    if problem is None:
                        print(f"🔘 [STATUS] marked {message.id} COMPLETED in "
                              f"{chat_name(chat_id)}", flush=True)
                        return True
        except Exception as e:
            problem = e
    print(f"❌ [STATUS] could not mark COMPLETED in {chat_name(chat_id)}: "
          f"{problem}", flush=True)
    await notify_admin(
        f"⚠️ A cashout in {chat_name(chat_id)} was completed but could NOT be "
        f"set to \"Status : COMPLETED\" on @{STATUS_BUTTON_SENDER}.\n\n"
        f"{_cashout_preview(request)}\n\n"
        f"Reason: {problem}\n\n"
        "The money side is done - the /out was sent and the totals are booked. "
        "Press Status -> Completed on that request by hand.")
    return False


async def _heart_via_user(chat_id, message_id, bot_error):
    """The user-account half of heart_request(), and the alert if it fails too."""
    user_error = None
    if USERBOT_REACT and _active_client is not None:
        try:
            entity = await _resolve_one(_active_client, chat_id)
            if entity is not None:
                await _active_client(SendReactionRequest(
                    peer=entity, msg_id=message_id,
                    reaction=[ReactionEmoji(emoticon=CASHOUT_HEART)]))
                print(f"❤️ [CASHOUT] hearted {message_id} in {chat_name(chat_id)} "
                      "via user account", flush=True)
                return True
            user_error = 'the user account could not resolve that chat'
        except Exception as e:
            user_error = e
            print(f"❌ [CASHOUT] user-account reaction failed in "
                  f"{chat_name(chat_id)}: {e}", flush=True)
    else:
        user_error = ('no user account available - USERBOT_REACT is off'
                      if not USERBOT_REACT else
                      'the user account is not connected yet')

    await notify_admin(
        f"⚠️ A cashout in {chat_name(chat_id)} was completed but could NOT be "
        f"marked with the {CASHOUT_HEART}.\n\n"
        f"Request message: {message_id}\n"
        f"Bot: {bot_error}\n"
        f"User account: {user_error}\n\n"
        "The money side is done - the /out was sent and the totals are booked. "
        "Only the mark is missing, so that request will look outstanding in the "
        "group. Placing it by hand settles it.\n\n"
        "If this keeps happening the bot is most likely not an administrator in "
        "that group, or the group restricts which reactions may be used.")
    return False


async def open_cashout_request(source, text, sent_at, origin_msg_id):
    """Post a cashout request into its handling group and start the clock.

    `origin_msg_id` is the request as it sits in the chime group. That is the
    message that gets the ❤ once the cashout is actioned, so the group that
    asked can see at a glance which of its requests have been dealt with."""
    route = CASHOUT_ROUTES[source]
    handling = route['handling']

    # _is_duplicate keys off the message id, which catches the same message
    # reaching both input paths. It cannot catch the same REQUEST arriving as
    # two different messages - a double send, or two copies carrying different
    # ids - and that lands as two identical posts in the handling group, two
    # sets of reminders and two things to answer for one cashout.
    fingerprint = ' '.join((text or '').split()).lower()
    now = datetime.now(timezone.utc)
    if CASHOUT_DEDUP_SECONDS:
        for open_request in _pending_cashouts.get(handling, []):
            # Per group: the same words from two groups sharing a handling
            # group are two cashouts, not one sent twice.
            if (open_request.get('fingerprint') != fingerprint
                    or open_request.get('origin') != source):
                continue
            age = (now - open_request['opened']).total_seconds()
            if age <= CASHOUT_DEDUP_SECONDS:
                print(f"🔁 [CASHOUT] identical request already open in "
                      f"{chat_name(handling)} ({age:.0f}s ago) - not posting a "
                      "second copy", flush=True)
                return

    # The check above can only see requests that finished posting. This covers
    # the one still in flight - see _cashout_claims.
    claim = f"{source}:{fingerprint}"
    if not _claim_cashout(handling, claim, now):
        print(f"🔁 [CASHOUT] identical request already being posted to "
              f"{chat_name(handling)} - not posting a second copy", flush=True)
        return

    # The request is written on the chime side and travels verbatim, so it is
    # cleaned on the way in - see strip_foreign_handles(). The tag line is
    # added AFTER, because those handles are the point of the message.
    body = (f"{strip_foreign_handles(correct_timestamp(text, sent_at))}"
            f"\n\n{crew_mentions(handling)}")

    def before_retry():
        # The emergency stop may have been pulled during the wait.
        _renew_claim(handling, claim)
        return not _cashout_stopped

    try:
        sent = await send_with_retry(lambda: send_group(handling, body),
                                     'a cashout request', before_retry)
    except Exception as e:
        if maybe_sent(e):
            # It may be in front of the crew, so another copy of the SAME
            # message must not post it a second time.
            remember_posted(handling, text, sent_at, now, source=source)
        _release_cashout(handling, claim)
        print(f"❌ [CASHOUT] could not post {chat_name(source)} request to "
              f"{chat_name(handling)}: {e}", flush=True)
        await notify_admin(
            f"🚨 A CASHOUT REQUEST from {chat_name(source)} could not be posted to "
            f"{chat_name(handling)}.\n\n"
            f"{' '.join((text or '').split())[:200]}\n\n"
            f"{send_failure_text(e)}\n\n"
            "The bot is not tracking this one: when the crew have paid it, send "
            "/out with the amount there yourself to relay and book it.")
        return

    if sent is None:
        # The door refused it - the handling group is out of service. The gate
        # in observe_cashout() means this should be unreachable; it is handled
        # rather than left to raise, because a request record with no message
        # id behind it would strand the claim and take the listener down with
        # it. Silent, like everything else about a paused group.
        _release_cashout(handling, claim)
        return

    request = _request_record(source, text, origin_msg_id, sent.message_id, now)
    request['sent_at'] = sent_at
    _pending_cashouts.setdefault(handling, []).append(request)
    # Posted ONCE - this is what refuses every later arrival of it.
    remember_posted(handling, text, sent_at, now, source=source)
    # Handover. The request is now on the books, and the check at the top of
    # this function can see it, so the claim has done its job. Releasing here
    # rather than on a clock of its own keeps _pending_cashouts the single
    # answer to "is this a duplicate" - two windows that could disagree is how
    # the guard would start refusing genuine second cashouts.
    _release_cashout(handling, claim)
    print(f"📤 [CASHOUT] {chat_name(source)} -> {chat_name(handling)} "
          f"(msg {sent.message_id}), waiting {CASHOUT_TIMEOUT_MINUTES}m for /out",
          flush=True)

    # Larry follows a cashout from here: submitted, picked up, completed.
    missed = await dm_handles(CASHOUT_PROGRESS_HANDLES,
                              cashout_submitted_text(request, handling))
    await warn_unreachable(missed)


def _request_record(source, text, origin_msg_id, message_id, opened):
    """One open request, as the rest of the flow expects to find it.

    Shared by open_cashout_request() and recover_open_requests(), so a request
    picked back up after a redeploy has exactly the shape of one opened live."""
    return {
        'origin': source,
        # What the duplicate guard compares.
        'fingerprint': ' '.join((text or '').split()).lower(),
        # Resolved once, at open time, so re-pointing a route in Railway cannot
        # strand a request that is already in flight.
        'out_to': CASHOUT_ROUTES[source]['out_to'],
        'text': text,
        'origin_msg_id': origin_msg_id,    # in the chime group - gets the ❤
        'message_id': message_id,          # in the handling group - reminders reply to it
        'opened': opened,                  # the ladder is measured from here
        # Moved by a reply OR a reaction. Records that somebody engaged; it no
        # longer moves the ladder, which runs on absolute time from 'opened'.
        'last_seen': opened,
        'seen': False,                     # somebody has acknowledged it
        'seen_at': None,                   # ...and when, which picks Larry's mark
        'seen_by': None,                   # ...and who, for his notice
        'progress_told': False,            # Larry has been told it was picked up
        'larry_told': False,               # ...and that it is STILL not processed
        # Where the crew's 17-minute chase landed, so it can be taken back once
        # the /out arrives - see delete_crew_notice().
        'crew_notice': [],
        # ...and the same for the loud half of the ladder: every group reminder
        # posted for THIS request, so they go with it - see
        # delete_group_notice(). Per request, not per group: two cashouts open
        # in one handling group each have their own, and paying one must not
        # clear the reminders still chasing the other.
        'group_notice': [],
        # Each private escalation fires at most ONCE per request. Repeating them
        # every round is what made the chase unreadable, so the group post is
        # the recurring part and a DM is a one-off "this one needs you".
        'crew_told': False,
        'admin_told': False,
        'issue_told': False,               # answered with something that is not a /out
        'issue_due': None,                 # ...and when to say so, if the edit never comes
        'issue_who': None,                 # ...and who it was
        'mismatch_told': False,            # paid a different figure than it asked for
        'nudges': 0,
        'exhausted': False,
        # Picked back up after a redeploy - see recover_open_requests().
        'recovered': False,
        # The origin id was read by the USER ACCOUNT. In a basic group (both
        # chime groups are) each account numbers messages its own way, so the
        # bot must never be handed this id - it would ❤ or reply to some other
        # message. heart_request() and update_cashout_request() check this.
        'origin_via_user': False,
    }


def _recovered_by_tag(source, text):
    """A recovered request this edit is most likely changing.

    A recovered request knows its original only by the USER ACCOUNT's id, so
    the same edit arriving down the bot's path, with the bot's id, cannot find
    it by id - and would otherwise fall through and open a second request, tag
    the crew and run the ladder over a cashout already in hand. Matched on the
    tag, which an edit to the amount leaves alone. An edit that changes the tag
    itself cannot be told apart from a new request; that one is not caught."""
    tag = (request_tag(text or '') or '').lower()
    if not tag:
        return None
    for request in _pending_cashouts.get(CASHOUT_ROUTES[source]['handling'], []):
        if (request.get('recovered') and request['origin'] == source
                and (request_tag(request['text'] or '') or '').lower() == tag):
            return request
    return None


def find_open_request(handling, origin_msg_id):
    """The open request that came from THIS message in the chime group.

    Matched on the origin id rather than on the text, because the text is
    exactly what an edit changes."""
    for request in _pending_cashouts.get(handling, []):
        if request.get('origin_msg_id') == origin_msg_id:
            return request
    return None


async def update_cashout_request(source, request, text, sent_at):
    """The request was edited in the chime group after it was forwarded.

    Two things have to happen, and the second is the one that matters. The copy
    in the handling group is rewritten, so nobody reading back is looking at a
    figure that no longer stands. Then the crew are tagged again, because a
    silent rewrite is the dangerous version: they read a request once, and if it
    changes underneath them the copy they pay is the one they remember.

    The ladder is NOT restarted. It runs on absolute minutes from `opened`, and
    the money has been waiting since then however many times the wording moved -
    resetting it would buy an edited request another five minutes of quiet.
    Nor is an acknowledgement taken back: replaying the rungs already past would
    post a burst of reminders at once, and the tagged notice this sends is
    louder than any of them.

    Left alone deliberately: a request that has already been paid. It is out of
    the queue, the ❤ is on it, and the money has gone - re-tagging the crew over
    a change to the wording could only ask them to pay it twice."""
    handling = CASHOUT_ROUTES[source]['handling']
    before = request['text']

    # The request is written on the chime side and travels verbatim, so it is
    # cleaned on the way in - identical to open_cashout_request(), because this
    # has to produce the message that one would have produced.
    body = (f"{strip_foreign_handles(correct_timestamp(text, sent_at))}"
            f"\n\n{crew_mentions(handling)}")
    rewritten = await edit_group(handling, request['message_id'], body)

    # Recorded whether or not the edit landed. Everything downstream reads
    # request['text'] - the amount the /out is checked against, Larry's
    # completion notice, the report - and all of that has to follow the request
    # as it now stands, not as it was first written.
    request['text'] = text
    request['fingerprint'] = ' '.join((text or '').split()).lower()

    # Never posted again, and never re-tagged once it has gone stale - the
    # user's rule, 2026-12-17: "if something is pending it should notify
    # Larry instead of reposting the cashout request". A request still waiting
    # after half an hour has very often been paid some other way already (by
    # venmo instead of chime, or by a screenshot with no /out that was booked
    # by hand), and a fresh tag on the crew reads as "pay this now".
    age = (datetime.now(timezone.utc) - request['opened']).total_seconds()
    stale = age > CASHOUT_EDIT_RETAG_MINUTES * 60
    if not rewritten or stale:
        why = ("the copy in front of the crew could not be rewritten"
               if not rewritten else
               f"it has been pending since {_local_stamp(request['opened'])}")
        print(f"🛑 [CASHOUT] {chat_name(source)} request edited, {why} - crew "
              "NOT tagged, Larry told", flush=True)
        missed = await dm_handles(
            CASHOUT_PROGRESS_HANDLES,
            "🛑 A PENDING CASHOUT REQUEST WAS EDITED — CREW NOT TAGGED\n\n"
            f"Before: {' '.join((before or '').split())[:200]}\n"
            f"Now: {' '.join((text or '').split())[:200]}\n\n"
            f"From: {chat_name(source)}\nWaiting in: {chat_name(handling)}\n"
            f"Why: {why}.\n\n"
            "Nothing was reposted and the crew were not told. Check whether it "
            "was already paid before asking anyone to send it.")
        await warn_unreachable(missed)
        return

    notice = await send_group(handling,
                              cashout_edited_text(before, text, handling),
                              reply_to_message_id=request['message_id'])
    # Goes with the request when it is settled, exactly like a chase does -
    # otherwise a live tag on the crew outlives the cashout it points at, which
    # on this flow is how somebody pays twice. Bare message ids, like the
    # reminders it sits alongside - see delete_group_notice().
    if notice is not None:
        request['group_notice'].append(notice.message_id)

    # ...and back to the side that made the change. Sent whatever happened
    # above: the crew being told and the askers being asked are two separate
    # obligations, and a failure on one is not a reason to skip the other.
    # Not as a reply when the id came from the user account (a recovered
    # request): the bot would be replying to some other message. The notice
    # quotes the before and after, so it still reads on its own.
    reply = ({} if request.get('origin_via_user')
             else {'reply_to_message_id': request['origin_msg_id']})
    await send_group(source, cashout_edited_origin_text(before, text), **reply)

    print(f"✏️ [CASHOUT] {chat_name(source)} request edited - "
          f"{chat_name(handling)} updated, crew told, {chat_name(source)} asked "
          "to confirm", flush=True)

    missed = await dm_handles(CASHOUT_ADMIN_HANDLES,
                              cashout_edited_dm_text(request, handling, before))
    await warn_unreachable(missed)


async def book_cashout_out(origin, text):
    """Move the chime group's Total Out by the figure in the /out reply.

    The forwarded /out is posted BY the bot, so the ordinary /out handler never
    sees it - that one is reachable only by Ethan and Larry, and stays that way.
    The money still has to leave the books, so it is booked here instead, in
    exactly the shape /out itself posts.

    That shape is not cosmetic. recover_ledgers() rebuilds the books after a
    deploy by reading back the newest bot message carrying BOTH totals, so
    booking silently - without posting the figures - would let the next redeploy
    roll this cashout straight back off the books."""
    match = _OUT_AMOUNT_RE.search(text)
    amount = _to_float(match.group(1)) if match else None
    if amount is None or amount <= 0:
        # A bare "/out" with no figure. The instruction still gets forwarded and
        # hearted; there is simply nothing to book.
        print(f"📒 [CASHOUT] no amount in the /out - {chat_name(origin)} totals "
              "left alone", flush=True)
        return None

    async def post():
        # Read on every attempt - see send_with_retry().
        before = ledger_snapshot(origin)
        after = (before[0], before[1] + amount)
        await send_group(origin,
                         f"📤 Out = -{amount:,.2f}$\n\n"
                         f"📊 Group Total:\n"
                         f"➕ Total In : {after[0]:,.2f}$\n"
                         f"➖ Total Out: {after[1]:,.2f}$")
        return before, after

    try:
        before, after = await send_with_retry(post, 'a cashout booking')
    except Exception as e:
        # Nothing committed - the same rule the rest of the ledger keeps: the
        # books never move ahead of what the group can actually see.
        print(f"❌ [CASHOUT] Total Out NOT moved in {chat_name(origin)}, "
              f"send failed: {e}", flush=True)
        await notify_admin(
            f"🚨 A cashout of {amount:,.2f}$ was NOT booked in "
            f"{chat_name(origin)}: its Total Out line could not be posted.\n\n"
            + ("The line MAY be showing there even so, because the connection "
               "broke before Telegram answered. Either way the bot's own total "
               "does not include it.\n\n" if maybe_sent(e) else f"{e}\n\n")
            + "Check the group's totals and correct them with /set out <amount>.")
        return None

    ledger_commit(origin, after, f" (cashout /out {amount:,.2f})")
    await check_milestones(origin, before, after)
    return amount


def describe_user(username, full_name):
    """Both the @handle and the display name, whichever of them Telegram gave us."""
    if username and full_name:
        return f"@{username} ({full_name})"
    if username:
        return f"@{username}"
    if full_name:
        return full_name
    return "someone tagged on the request"


def cashout_submitted_text(request, handling):
    return (f"📨 CASHOUT REQUEST HAS BEEN SUBMITTED\n\n"
            f"{_cashout_preview(request)}\n\n"
            f"From: {chat_name(request['origin'])}\n"
            f"Sent to: {chat_name(handling)}, crew tagged.\n\n"
            "Waiting on a reaction, then the /out.")


# The ONE shape a cashout request may take, fixed 2026-08-25:
#
#     !! Cashout Request !!
#     Tag name : $CelsoValero88
#     Amount : 150
#
# All THREE parts required - the header, the tag and the figure. The keyword on
# its own is not a request, and treating it as one is what let a message merely
# TALKING about a cashout open a real one.
#
# Tolerant about punctuation and case, strict about the three parts being
# there. That balance is the whole design: too loose and chatter opens
# cashouts; too tight and a real request typed slightly differently is dropped
# in silence, which is far worse - it is money nobody is asked for.
# The tag may be a Cash App $cashtag OR a Venmo @handle. Only $ was accepted
# until 2026-08-27, which rejected "Tag name: @michelle-surman-2 ( Venmo )" -
# a real request, dropped, and the cashout went unforwarded.
_REQ_TAG_LINE_RE = re.compile(
    r'tag(?:\s*name)?\s*[:\-=]\s*([@$]?[A-Za-z][\w.\-]*)', re.I)
_REQ_AMOUNT_LINE_RE = re.compile(
    r'amount\s*[:\-=]\s*\$?\s*([\d,]+(?:\.\d+)?)', re.I)


def is_cashout_request(text):
    """Does this message have all three parts? Nothing else opens a request."""
    if not text or CASHOUT_KEYWORD.lower() not in text.lower():
        return False
    return bool(_REQ_TAG_LINE_RE.search(text)) and bool(
        _REQ_AMOUNT_LINE_RE.search(text))


def cashout_malformed_text(source, text):
    """A message carrying the keyword that is NOT a request.

    Sent because the alternative is silence, and silence here looks exactly
    like a quiet day - which is the failure this whole bot exists to remove. If
    somebody meant to ask for money and mistyped the shape, nobody finds out
    until the customer chases."""
    return ("⚠️ A CASHOUT REQUEST WAS NOT PICKED UP\n\n"
            f"{' '.join((text or '').split())[:200]}\n\n"
            f"In: {chat_name(source)}\n\n"
            "It says Cashout Request but is missing the tag line, the amount "
            "line, or both — so nothing was forwarded and nobody was tagged.\n\n"
            "The shape that works:\n"
            "!! Cashout Request !!\n"
            "Tag name : $CelsoValero88\n"
            "Amount : 150")


def _local_stamp(when):
    return when.astimezone(LOCAL_TZ).strftime('%d %b %H:%M') if when else 'unknown'


def _pending_for_tag(handling, text):
    """Open requests in this handling group for the same tag, oldest first."""
    tag = (request_tag(text or '') or '').lower()
    if not tag:
        return []
    return [r for r in _pending_cashouts.get(handling, [])
            if (request_tag(r['text'] or '') or '').lower() == tag]


def cashout_repost_refused_text(source, handling, text, sent_at, why, pending):
    """For Larry: an old request came back and was NOT put in front of the crew."""
    reason = {
        'edited': "It was EDITED, long after it was first sent.",
        'again': "It came in AGAIN (a replay after a restart or reconnect).",
        'cancelled': "It now says CANCELLED.",
    }.get(why, why)
    if pending:
        first = pending[0]
        state = (f"PENDING in {chat_name(handling)}: open since "
                 f"{_local_stamp(first['opened'])}, still waiting on a /out"
                 + (f" ({len(pending)} open for this tag)" if len(pending) > 1 else ''))
    else:
        state = f"Nothing is open for this tag in {chat_name(handling)}."
    return ("🛑 OLD CASHOUT REQUEST — NOT POSTED AGAIN\n\n"
            f"{' '.join((text or '').split())[:200]}\n\n"
            f"From: {chat_name(source)}\n"
            f"First sent: {_local_stamp(sent_at)}\n"
            f"{reason}\n\n"
            f"{state}\n\n"
            "Nothing was sent to the crew and nothing was booked. If it really "
            "still needs paying, check whether it was paid already, then post "
            "it yourself.")


# Each refused arrival is told to Larry once, not once per path or per replay.
_refusals_told = OrderedDict()


async def refuse_repost(source, handling, text, sent_at, why, prior=None,
                        is_edit=False):
    """Keep an old request away from the crew, and tell Larry when it matters.

    Silent when it is plainly the same request coming back unchanged: the
    bot's own ❤ arrives as an edit, @staffhelper marks a request COMPLETED,
    and Telegram re-fires edits for link previews - none of which Larry needs
    to hear about. Told for everything else: an edit nobody can explain, a
    CANCELLED, or a replay."""
    cancelled = bool(_STATUS_CANCELLED_RE.search(text or ''))
    if cancelled:
        why = 'cancelled'
    print(f"🛑 [CASHOUT] {chat_name(source)}: request sent "
          f"{_local_stamp(sent_at)} came back ({why}) - NOT posted to "
          f"{chat_name(handling)} again", flush=True)
    if _STATUS_DONE_RE.search(text or '') and not cancelled:
        return
    pending = _pending_for_tag(handling, text)
    if is_edit and prior is not None and not cancelled and not pending:
        return
    told = (source, _posted_key(handling, text, sent_at),
            ' '.join((text or '').split()))
    if told in _refusals_told:
        return
    _refusals_told[told] = True
    while len(_refusals_told) > 500:
        _refusals_told.popitem(last=False)
    missed = await dm_handles(
        CASHOUT_PROGRESS_HANDLES,
        cashout_repost_refused_text(source, handling, text, sent_at, why, pending))
    await warn_unreachable(missed)


def request_tag(text):
    """The cashtag a request is asking to be paid to, or None.

    `$jenny-buhr` and `$Hawkins-Floral-Decor` match; `$500` does not, because a
    letter must follow the $. That is the same rule clean_out_for_relay() uses
    to decide what survives redaction, and it has to stay the same rule: what
    the crew are shown is what they should be told has changed."""
    line = _REQ_TAG_LINE_RE.search(text or '')
    if line:
        tag = line.group(1)
        return tag if tag[0] in '@$' else '$' + tag
    match = _CASHTAG_RE.search(text or '')
    return match.group(0) if match else None


def _request_changes(before, after, for_crew=False):
    """What actually moved between two versions of a request, a line each.

    The figure is not the only thing that matters and never was - a cashout
    goes to a TAG, and paying the right amount to the wrong one is the worse
    mistake of the two, because the money is gone and it is not coming back. A
    tag that has been REMOVED is called out for the same reason: the crew must
    not fall back on the one they remember.

    Silent about anything it cannot read on both sides. A guessed figure or a
    guessed tag on a message telling somebody what to pay is worse than saying
    nothing and letting them read the request itself."""
    lines = []

    was, now = request_amount(before), request_amount(after)
    if was is not None and now is not None and was != now:
        lines.append(f"Amount: {_money(was)} -> {_money(now)}")

    was_tag, now_tag = request_tag(before), request_tag(after)
    if was_tag and now_tag:
        if was_tag.lower() != now_tag.lower():
            lines.append(f"Tag: {was_tag} -> {now_tag}")
    elif was_tag and not now_tag:
        lines.append(f"Tag: {was_tag} -> no longer given")
    elif now_tag and not was_tag:
        lines.append(f"Tag: now {now_tag}")

    # Everything else that moved, line by line - a note added, a line
    # reworded. Until 2026-09-24 only the tag and the amount were spelled out,
    # so any other edit said "HAS BEEN EDITED" and left the reader to find it.
    # The tag, amount and keyword lines are left out: they are reported above,
    # or carry nothing. Case and spacing alone are not a change.
    # For the crew the lines are cleaned BEFORE they are compared, so an edit
    # that only changed a chime handle is no change at all to them - rather
    # than two identical lines hinting that something was taken out.
    # The WHOLE request is cleaned, not line by line: the venmo tag is exempt
    # only when the cleaner can see the tag line it belongs to.
    clean = strip_foreign_handles if for_crew else (lambda t: t)
    was_lines = _other_lines(clean(before))
    now_lines = _other_lines(clean(after))
    was_keys = {_line_key(l) for l in was_lines}
    now_keys = {_line_key(l) for l in now_lines}
    for line in [l for l in was_lines if _line_key(l) not in now_keys][:EDIT_DIFF_MAX_LINES]:
        lines.append(f"Was: {line[:120]}")
    for line in [l for l in now_lines if _line_key(l) not in was_keys][:EDIT_DIFF_MAX_LINES]:
        lines.append(f"Now: {line[:120]}")

    return ('\n' + '\n'.join(lines)) if lines else ''


# How many "Was:"/"Now:" lines an edit notice lists, each way. A request is a
# few lines long; an edit that moves more than this is a rewrite, and the
# notice already tells them to read it again.
EDIT_DIFF_MAX_LINES = 4


def _line_key(line):
    return ' '.join(line.split()).lower()


def _other_lines(text):
    """The lines of a request that are not its keyword, tag or amount."""
    out = []
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        if (CASHOUT_KEYWORD.lower() in line.lower()
                or _REQ_TAG_LINE_RE.search(line) or _REQ_AMOUNT_LINE_RE.search(line)):
            continue
        out.append(' '.join(line.split()))
    return out


def cashout_edited_text(before, after, handling):
    """Posted into the handling group when a request is edited.

    Unsigned and routed nowhere, exactly like the chase: this is the second of
    only two things the bot says in a handling group, and nothing of Ethan's or
    of the chime side belongs in either.

    The crew are tagged because a silent rewrite is the dangerous version. They
    read the request once, and if the figure changes underneath them the copy
    they remember is the one they pay."""
    # for_crew: a changed line comes from the chime side, and a chime handle
    # must never reach the crew - see strip_foreign_handles().
    return (f"✏️ THE REQUEST ABOVE HAS BEEN EDITED"
            f"{_request_changes(before, after, for_crew=True)}\n\n"
            "Please read it again before sending anything.\n\n"
            f"{crew_mentions(handling)}")


def cashout_edited_origin_text(before, after):
    """Posted back into the chime group that edited its own request.

    Addressed to the side that MADE the change, which is the side that has to
    confirm it. The crew never see this and have nothing to do with Signal -
    they read the request in their own group and send the money.

    Signed, and tagging nobody: this is the chime side being spoken to, where
    every other thing the bot posts carries the sign-off.

    It must never contain the words CASHOUT REQUEST. This is the one message
    the bot posts INTO a route source, so the keyword would make it a request
    the bot had asked itself for the moment anything went wrong with the
    own-message guard."""
    ask = f"\n{CASHOUT_SIGNAL_NOTE}" if CASHOUT_SIGNAL_NOTE else ""
    return (f"✏️ THIS REQUEST HAS BEEN EDITED"
            f"{_request_changes(before, after)}\n\n"
            f"The updated version has been passed on.{ask}\n\n"
            "-ETHAN")


def cashout_edited_dm_text(request, handling, before):
    """For Ethan and Larry both, with the routing they alone are told.

    Not on the progress list with the rest of Larry's notices, and that is the
    point: submitted, picked up and completed are a cashout going normally,
    where Ethan has nothing to do. A request rewritten while the crew are
    holding it is money changing shape mid-flight, and it is the two of them who
    have to decide whether it still stands."""
    ask = (f"\n{chat_name(request['origin'])} has been asked to confirm on "
           "Signal too.\n" if CASHOUT_SIGNAL_NOTE else "")
    return ("✏️ A CASHOUT REQUEST HAS BEEN EDITED\n\n"
            f"{_cashout_preview(request)}"
            f"{_request_changes(before, request['text'])}\n\n"
            f"From: {chat_name(request['origin'])}\n"
            f"Updated in: {chat_name(handling)}, crew told.\n"
            f"{ask}\n"
            "Still waiting on the /out.")


def cashout_issue_text(request, handling, who, user_id):
    """For Ethan and Larry: a request was taken on, then answered with anything
    except the /out. Names WHO, because the next step is asking them."""
    return ("⚠️ SOMETHING IS WRONG WITH A CASHOUT\n\n"
            f"{_cashout_preview(request)}\n\n"
            f"From: {chat_name(request['origin'])}\n"
            f"Waiting in: {chat_name(handling)}\n\n"
            f"{who} acknowledged it, then sent a message or a screenshot "
            "instead of the /out.\n"
            f"Their id: {user_id}\n\n"
            "Please check the group's messages.")


async def flag_cashout_issue(handling, request, user_id, username, full_name=None):
    """A crew member who already acknowledged a request posts something that is
    not a /out.

    Different in kind from silence: somebody is engaged with this request and
    still not sending the /out, which usually means they have hit a problem.
    Ethan and Larry hear about it; the crew are NOT told - they are the ones
    being asked about, and they already have the request in front of them.

    This ARMS the alert rather than sending it. The crew routinely post the
    message first and edit the /out onto it seconds later, so firing on the
    first version turns the ordinary way they work into an alert every time.
    Holding it for CASHOUT_ISSUE_DELAY_SECONDS lets the edit land first - and
    an edit that carries a /out settles the request, which drops it from the
    queue and means this never fires at all.

    Armed once per request. A second message during the hold does NOT push the
    deadline out, or somebody typing steadily would defer it forever."""
    if request['issue_told'] or request['issue_due']:
        return
    who = describe_user(username, full_name)
    request['issue_who'] = (who, user_id)
    if CASHOUT_ISSUE_DELAY_SECONDS <= 0:
        await send_cashout_issue(handling, request)
        return
    request['issue_due'] = (datetime.now(timezone.utc)
                            + timedelta(seconds=CASHOUT_ISSUE_DELAY_SECONDS))
    print(f"⏳ [CASHOUT] {who} answered an acknowledged request in "
          f"{chat_name(handling)} without a /out - holding "
          f"{CASHOUT_ISSUE_DELAY_SECONDS}s for an edit", flush=True)


async def send_cashout_issue(handling, request):
    """Send the held alert. Once per request, like every other one here."""
    if request['issue_told']:
        return
    request['issue_told'] = True
    request['issue_due'] = None
    who, user_id = request['issue_who']
    print(f"⚠️ [CASHOUT] no /out edit arrived in {chat_name(handling)} - "
          f"telling Ethan and Larry about {who}", flush=True)
    missed = await dm_handles(CASHOUT_ADMIN_HANDLES,
                              cashout_issue_text(request, handling, who, user_id))
    await warn_unreachable(missed)


async def flush_pending_issue(handling, request):
    """Send a held alert once its hold is up.

    Runs on every watchdog pass, BEFORE the exhausted guard - the chase being
    over does not mean a problem raised during it should be swallowed. A /out
    arriving in the meantime removes the request from the queue entirely, so
    this is never reached for one that got answered."""
    if not request['issue_due'] or request['issue_told']:
        return
    if datetime.now(timezone.utc) < request['issue_due']:
        return
    await send_cashout_issue(handling, request)


def cashout_picked_up_text(request, who):
    return (f"👀 The cashout process is being handled by {who}.\n\n"
            f"{_cashout_preview(request)}\n\n"
            "Waiting on the /out now.")


def cashout_completed_text(request, out_to, amount):
    figure = f" OF {amount:,.2f}$" if amount else ""
    return (f"✅ CASHOUT{figure} TO {chat_name(out_to)} COMPLETED SUCCESSFULLY\n\n"
            f"{_cashout_preview(request)}\n\n"
            f"Please send the required screenshot to {chat_name(out_to)}.")


async def note_cashout_seen(chat_id, message_id, user_id, username, full_name=None):
    """A tagged responder reacted to the forwarded request.

    A reaction is an acknowledgement, so it carries exactly the standing a reply
    does: the handling group STOPS being chased about it. It does NOT close the
    request - only a real /out does that - so the request stays open and Larry
    is told, once, that it is acknowledged and still not processed.

    Larry is told once, the first time a request is picked up. Reacting is tied
    to one specific message, so unlike a plain reply in the group there is no
    doubt about WHICH request has been taken on."""
    handling = _canonical(chat_id, _CASHOUT_HANDLERS)
    if handling is None:
        return False
    if not _is_responder(user_id, username, handling):
        return False               # a reaction from anyone else means nothing
    for request in _pending_cashouts.get(handling, []):
        if request['message_id'] != message_id:
            continue
        request['last_seen'] = datetime.now(timezone.utc)
        _mark_acknowledged(request, describe_user(username, full_name))
        print(f"👀 [CASHOUT] @{username or user_id} reacted in {chat_name(handling)} "
              "- group chasing stops, Larry gets the word instead", flush=True)

        if not request['progress_told']:
            request['progress_told'] = True     # once per request, not per reaction
            missed = await dm_handles(
                CASHOUT_PROGRESS_HANDLES,
                cashout_picked_up_text(request, describe_user(username, full_name)))
            await warn_unreachable(missed)
        return True
    return False


# The figure a cashout request is ASKING for. "Amount : 25" is the shape the
# notification bot uses; the loose "$25" is the fallback for one typed by hand.
# Neither can match a cashtag, because a digit must follow the $.
_REQUEST_AMOUNT_RE = re.compile(r'amount\s*[:\-]?\s*\$?\s*([\d,]+(?:\.\d+)?)', re.I)
_LOOSE_AMOUNT_RE = re.compile(r'\$\s*([\d,]+(?:\.\d+)?)')


def request_amount(text):
    """What a cashout request is asking for, or None if it cannot be read."""
    match = _REQUEST_AMOUNT_RE.search(text or '') or _LOOSE_AMOUNT_RE.search(text or '')
    return _to_float(match.group(1)) if match else None


def out_amount(text):
    """What a /out actually paid, or None if it cannot be read."""
    paid = _OUT_AMOUNT_RE.search(text or '')
    return _to_float(paid.group(1)) if paid else None


def cashout_shortfall_text(request, handling, asked, paid):
    """For Larry: the figure that went is not the figure that was asked for."""
    gap = asked - paid
    word = 'SHORT BY' if gap > 0 else 'OVER BY'
    return (f"⚠️ CASHOUT PAID {word} {abs(gap):,.2f}$\n\n"
            f"From: {chat_name(request['origin'])}\n"
            f"Paid in: {chat_name(handling)}\n\n"
            f"{_cashout_preview(request)}\n\n"
            f"Asked for: {asked:,.2f}$\n"
            f"Paid: {paid:,.2f}$\n\n"
            f"The /out has been relayed and {paid:,.2f}$ booked to "
            f"{chat_name(request.get('out_to', request['origin']))} — the books "
            "follow what was actually sent, not what was asked for.")


async def flag_amount_mismatch(handling, request, text):
    """The /out does not pay what the request asked for.

    Immediate, not on any timer: an underpayment is only cheap to fix while
    somebody still remembers the cashout, and nothing else in the flow would
    ever mention it. The request is settled and hearted either way - the money
    HAS moved, and pretending otherwise would strand a real payment.

    Larry only, and once. Reading the figure off the SCREENSHOT is not possible
    here; this compares what was asked with what the /out says was paid, which
    is the same error caught one step earlier."""
    asked = request_amount(request.get('text'))
    paid = out_amount(text)
    if asked is None or paid is None or asked == paid:
        return                      # nothing to compare, or nothing wrong
    if request.get('mismatch_told'):
        return
    request['mismatch_told'] = True
    print(f"⚠️ [CASHOUT] {chat_name(handling)} paid {paid:,.2f} against a request "
          f"for {asked:,.2f} - telling Larry", flush=True)
    await warn_unreachable(await dm_handles(
        CASHOUT_PROGRESS_HANDLES,
        cashout_shortfall_text(request, handling, asked, paid)))


# The customer a /out names: the first word after its figure, when it looks
# like a tag - a $cashtag, or a word (with or without @) carrying a hyphen,
# underscore or digit (CelsoValero88, Ryan-Torre-1, @Jennifer-Hand05-19). A plain word ("done", "sent", "Gabriel")
# is not taken for one, so an ordinary /out is never held over its wording.
_OUT_TAG_RE = re.compile(r'/out(?:@\w+)?\s+\$?\s*-?[\d,]+(?:\.\d+)?\s+([$@]?[\w.-]+)', re.I)


def _out_tag(text):
    match = _OUT_TAG_RE.search(text or '')
    if not match:
        return None
    word = match.group(1).rstrip('.,')
    bare = word.lstrip('$@')
    if len(bare) < 3:
        return None
    # The crew sign their own /out ("/out 25 @Maynuddin23 sending now"), and
    # Ethan or Larry may be named - a person on our side is never a customer.
    if bare.lower() in _crew_identifiers() or bare.lower() in ADMIN_HANDLES:
        return None
    # A $ is always a customer. An @ alone is not: on the chime side it is a
    # person ("/out 25 @somebrandnewguy handled it"), so an @word - like a bare
    # word - counts only when it is shaped like a tag. A venmo /out to
    # @alexisgodsby therefore falls back to the figure, exactly as before.
    if word[0] == '$' or re.search(r'[-_\d]', bare):
        return '$' + bare
    return None


def _tag_key(tag):
    return re.sub(r'[^a-z0-9]', '', (tag or '').lower())


def _same_tag(request, named):
    """Does this open request ask for the customer the /out names?

    Tolerant of how the crew write it - case, $ or @, a missing -1 suffix -
    because holding back a real /out over spelling strands a cashout."""
    a, b = _tag_key(request_tag(request.get('text') or '')), _tag_key(named)
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 6 and (a.startswith(b) or b.startswith(a)))


def _replied_request(queue, reply_to):
    """The open request a reply points at - itself or one of its reminders."""
    if not reply_to:
        return None
    for request in queue:
        if request['message_id'] == reply_to or reply_to in request.get('group_notice', []):
            return request
    return None


def _repeats_settling(queue, live, reply_to, text):
    """Is this /out the same payment as one that is still being relayed?"""
    replied = _replied_request(queue, reply_to)
    if replied is not None:
        return bool(replied.get('settling'))
    if not live:
        return True
    named, paid = _out_tag(text), out_amount(text)
    if named:
        return not any(_same_tag(r, named) for r in live)
    if paid is None:
        return True                     # cannot be told apart: do not guess
    return not any(request_amount(r['text'] or '') == paid for r in live)


def _match_request(queue, reply_to, text=None, strict=False):
    """Which open request a /out is answering.

    An explicit reply is unambiguous, so it wins.

    Otherwise the AMOUNT decides. Taking the oldest request blindly was wrong in
    the one case that matters: with two requests open, a /out paying the second
    settled and hearted the FIRST. The person who asked was left with an
    unmarked request still being chased, and somebody else's - for a different
    figure entirely - was marked done without being paid. Seen live in
    Chime Rev & out no-7 on 2026-08-04.

    The oldest is still the fallback, for a /out with no figure or a figure
    matching nothing, because settling the wrong request is recoverable and
    dropping a real /out strands a cashout. Among several asking for the same
    amount the oldest wins, which is the order they are worked in.

    `strict` is for a handling group more than one group asks in. There the
    guess is never allowed to cross groups - the user's rule, 2026-10-14: a /out
    goes back to the group that asked and NEVER to the other one. A reply still
    decides outright. Otherwise the candidates (the requests for that figure,
    or every open one) must all come from ONE group; if they span two, this
    returns None and the /out is held until somebody replies to the request."""
    if reply_to:
        for request in queue:
            if request['message_id'] == reply_to:
                return request
        # A reply to one of its reminders points at the request just as surely.
        for request in queue:
            if reply_to in request.get('group_notice', []):
                return request

    candidates = []
    paid = _OUT_AMOUNT_RE.search(text or '')
    if paid:
        wanted = _to_float(paid.group(1))
        if wanted is not None:
            candidates = [r for r in queue if request_amount(r.get('text')) == wanted]
    if not candidates:
        candidates = list(queue)

    if strict and len({r['origin'] for r in candidates}) > 1:
        return None
    return candidates[0]


# ---------------------------------------------------------------------------
# Albums
#
# The crew habitually answer with SEVERAL screenshots at once - the payment and
# the history behind it - and Telegram sends an album as separate messages that
# merely share a media_group_id. Only ONE of them carries the caption, so
# copying "the message the /out was on" relayed one picture and silently
# dropped the rest. Seen live in Chime Rev on 2026-08-09: two screenshots sent,
# one arrived in CHIME GAFFER.
#
# The parts arrive either side of the captioned one, so both directions have to
# work: siblings already seen are flushed when the /out lands, and siblings
# arriving afterwards are copied on sight.

_album_parts = OrderedDict()          # (chat, group_id) -> {'ids', 'to', 'sent'}
ALBUM_MEMORY = 40                     # albums remembered at once
ALBUM_RELAY_SECONDS = int(os.getenv('ALBUM_RELAY_SECONDS', '180'))


def _album_slot(handling, group_id):
    key = (handling, str(group_id))
    slot = _album_parts.get(key)
    if slot is None:
        slot = {'ids': [], 'to': None, 'sent': set(),
                'at': datetime.now(timezone.utc)}
        _album_parts[key] = slot
        while len(_album_parts) > ALBUM_MEMORY:
            _album_parts.popitem(last=False)
    return slot


async def _copy_album_part(handling, out_to, message_id):
    """One extra picture, on its own, carrying no words.

    caption='' is deliberate rather than left alone: Telegram allows only one
    caption per album so a sibling normally has none, but copy_message keeps
    whatever is there, and anything a crew member typed could carry a name into
    a group that must never see one."""
    try:
        await send_with_retry(
            lambda: bot.copy_message(out_to, handling, message_id, caption=''),
            'an extra screenshot')
        print(f"🖼️ [CASHOUT] extra screenshot copied to {chat_name(out_to)}",
              flush=True)
        return True
    except Exception as e:
        print(f"⚠️ [CASHOUT] could not copy an extra screenshot to "
              f"{chat_name(out_to)}: {e}", flush=True)
        return False


async def note_album_part(handling, group_id, message_id):
    """A picture that belongs to an album, seen in a handling group.

    If the /out has already been dealt with, this one is late and goes across
    immediately. Otherwise it is remembered until the /out arrives - which is
    the ordinary case, since the caption sits on the first of the album."""
    if not group_id or message_id is None:
        return
    slot = _album_slot(handling, group_id)
    if message_id not in slot['ids']:
        slot['ids'].append(message_id)

    if slot['to'] is None or message_id in slot['sent']:
        return
    if (datetime.now(timezone.utc) - slot['at']).total_seconds() > ALBUM_RELAY_SECONDS:
        return
    slot['sent'].add(message_id)
    await _copy_album_part(handling, slot['to'], message_id)


async def relay_album_siblings(handling, group_id, out_to, captioned_id):
    """The /out has gone across. Send the rest of its album after it.

    Registered rather than done once and forgotten: the parts that have not
    arrived yet are the common case, and note_album_part() carries them over as
    they land."""
    if not group_id:
        return
    slot = _album_slot(handling, group_id)
    slot['to'] = out_to
    slot['at'] = datetime.now(timezone.utc)
    slot['sent'].add(captioned_id)

    for message_id in list(slot['ids']):
        if message_id in slot['sent']:
            continue
        slot['sent'].add(message_id)
        await _copy_album_part(handling, out_to, message_id)


async def _out_maybe_landed(out_to, relay, error):
    """The connection broke while a /out was being sent. Counts as landed.

    The crew HAVE paid, whatever the group can see. Sending it again could post
    it twice, and leaving the request open would go on asking the crew for
    money already sent. So it is settled and booked - the booking posts its own
    line in the group - and a person checks the one thing that is in doubt."""
    print(f"⚠️ [CASHOUT] /out to {chat_name(out_to)} may or may not have "
          f"landed: {error} - not sending it again", flush=True)
    await notify_admin(
        f"⚠️ CHECK {chat_name(out_to)}: a /out may not be showing there.\n\n"
        f"{relay}\n\n"
        "The connection broke before Telegram answered, so the bot did not send "
        "it again in case it posted twice. The cashout is being treated as paid. "
        "If the /out or its screenshot is missing, post it by hand.")
    return True


async def _deliver_out(out_to, handling, text, username=None, full_name=None,
                       message_id=None, has_media=False, media_group_id=None):
    """Put the /out in front of the group that asked. True if it landed.

    Shared by the ordinary completion and the manual one below, so the two
    cannot drift: the screenshot, the redaction and the fall-back to plain text
    have to behave identically whichever route settles the cashout.

    The screenshot is the proof the money went, and the group that asked is the
    group that wants to see it. copy_message, NEVER forward_message - a forward
    carries a "Forwarded from" header naming the account it came from and links
    back to the handling group, and the chime groups are never told who handles
    their cashouts or that the handling group exists at all."""
    relay = clean_out_for_relay(text, username, full_name)

    if has_media and message_id is not None:
        try:
            await send_with_retry(
                lambda: bot.copy_message(out_to, handling, message_id,
                                         caption=relay),
                'a /out screenshot')
            print(f"🖼️ [CASHOUT] screenshot + /out copied to {chat_name(out_to)}",
                  flush=True)
            # One picture is often only part of the proof. Send the rest of the
            # album after it - AFTER the /out has landed, so an extra screenshot
            # failing can never cost the instruction itself.
            await relay_album_siblings(handling, media_group_id, out_to, message_id)
            return True
        except Exception as e:
            if maybe_sent(e):
                return await _out_maybe_landed(out_to, relay, e)
            # Losing the picture is a nuisance; losing the /out strands the
            # cashout. Fall through and send the instruction on its own.
            print(f"⚠️ [CASHOUT] could not copy the screenshot to "
                  f"{chat_name(out_to)}: {e} - sending the /out by itself",
                  flush=True)

    try:
        await send_with_retry(lambda: send_group(out_to, relay), 'a /out')
        return True
    except Exception as e:
        if maybe_sent(e):
            return await _out_maybe_landed(out_to, relay, e)
        print(f"❌ [CASHOUT] /out could not be sent to {chat_name(out_to)}: {e}",
              flush=True)
        await notify_admin(
            f"🚨 A /out could not be sent to {chat_name(out_to)}.\n\n{relay}\n\n"
            f"It was NOT posted and nothing was booked: {e}\n\n"
            "The crew have already answered this one, so do not ask them to pay "
            "it again. Send /out with the amount there yourself, as a reply to "
            "the request, to relay and book it.")
        return False


async def force_complete_cashout(handling, text, user_id, username,
                                 full_name=None, message_id=None, has_media=False,
                                 media_group_id=None, by_admin=True):
    """A /out completed with nothing open here. Two ways to earn that.

    The standing rule is that a /out with no request pending is ordinary traffic
    and is left completely alone. Open requests live in MEMORY, so a redeploy
    wipes them - and a redeploy is exactly the moment somebody needs to finish a
    cashout the bot has forgotten. One case is allowed through:

    - **Ethan or Larry**, whose word is taken at face value. Nobody else.

    A crew /out with nothing open is NEVER relayed, screenshot or not - the
    user's call on 2026-09-24, for chime and venmo alike. From 2026-08-27 a
    screenshot let it through, which forwarded crew /outs nobody had asked
    for. Instead both admins are told it was not relayed, so a real one (after
    a redeploy wiped the request) can still be finished with their own /out.

    There is nothing to ❤: the request this answers is not in memory, so its
    message id is not either. The money side is what matters here, and it is
    done exactly as the ordinary completion does it."""
    sources = _CASHOUT_HANDLERS.get(handling)
    if not sources:
        return
    if len(sources) > 1:
        # Nothing open, and more than one group asks here: there is no request
        # to say which group this pays, and guessing could hand one group's
        # money to the other. Ethan and Larry can book it in the right group.
        print(f"✋ [CASHOUT] admin /out in {chat_name(handling)} with nothing "
              "open - cannot tell which group, not relayed", flush=True)
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES,
            f"✋ A /out in {chat_name(handling)} was NOT relayed.\n\n"
            f"{' '.join((text or '').split())[:200]}\n\n"
            "Nothing is open there, and "
            f"{' and '.join(chat_name(s) for s in sources)} both ask in that "
            "group, so the bot cannot tell which one it pays.\n\n"
            "Nothing was sent or booked. To finish it, type the /out in the "
            "group it belongs to."))
        return
    source = sources[0]
    out_to = CASHOUT_ROUTES.get(source, {}).get('out_to', source)

    why = "by hand" if by_admin else "on the screenshot"
    print(f"🔧 [CASHOUT] no request open in {chat_name(handling)} - completing "
          f"{why} for {username or user_id}", flush=True)

    if not await _deliver_out(out_to, handling, text, username, full_name,
                              message_id, has_media, media_group_id):
        return                          # nothing landed, so nothing is booked

    booked = await book_cashout_out(out_to, text)

    await warn_unreachable(await dm_handles(
        CASHOUT_ADMIN_HANDLES,
        (f"🔧 A /out was completed by hand in {chat_name(handling)}.\n\n"
         "Nothing was open there — most likely the request was lost in a "
         "redeploy — so it was taken at face value.\n\n"
         if by_admin else
         f"🧾 A /out arrived in {chat_name(handling)} with a screenshot, and "
         "nothing was open there.\n\n"
         f"Sent by {describe_user(username, full_name)}. The screenshot is the "
         "proof the money moved, so it was relayed and booked rather than "
         "ignored — most likely the request was lost in a redeploy, or never "
         "opened.\n\n")
        + f"Sent to: {chat_name(out_to)}\n"
        f"Booked: {f'{booked:,.2f}$' if booked else 'nothing (no figure in the /out)'}\n\n"
        "No ❤ was placed: the original request is not in memory, so there is "
        "nothing to mark. Worth adding by hand if it is still there."))


def cashout_out_held_text():
    """Posted in the handling group. Names no group: the crew are never told
    which chime group asks, only which message to answer."""
    return ("⚠️ This /out was NOT sent anywhere.\n\n"
            "More than one cashout is open here, from different groups, and it "
            "could be paying either. Send it again as a REPLY to the cashout "
            "request it pays.")


async def hold_unclear_out(handling, queue, text, message_id, username,
                           full_name=None):
    """A /out in a shared handling group that could belong to either group.

    Nothing is relayed, booked or hearted - guessing is exactly how one group's
    cashout would land in the other's. The crew are asked to reply to the
    request instead, and Ethan and Larry are told what is being held."""
    print(f"✋ [CASHOUT] /out in {chat_name(handling)} could answer requests from "
          f"{', '.join(sorted({chat_name(r['origin']) for r in queue}))} - held, "
          "asking for a reply", flush=True)
    try:
        try:
            await send_group(handling, cashout_out_held_text(),
                             reply_to_message_id=message_id)
        except Exception as e:
            if maybe_sent(e):
                raise                   # it may be there already
            # The id may be one only the user account knows; say it unattached.
            await send_group(handling, cashout_out_held_text())
    except Exception as e:
        print(f"⚠️ [CASHOUT] could not post the hold notice in "
              f"{chat_name(handling)}: {e}", flush=True)
    lines = '\n'.join(f"• {chat_name(r['origin'])}: {_cashout_preview(r)}"
                      for r in queue)
    await warn_unreachable(await dm_handles(
        CASHOUT_ADMIN_HANDLES,
        f"✋ A /out in {chat_name(handling)} was HELD.\n\n"
        f"{' '.join((text or '').split())[:200]}\n\n"
        f"Sent by {describe_user(username, full_name)}, not as a reply, while "
        f"requests from more than one group are open:\n{lines}\n\n"
        "Nothing was sent or booked. The crew were asked to reply to the "
        "request it pays."))


async def handle_cashout_reply(handling, text, user_id, username, reply_to,
                               full_name=None, message_id=None, has_media=False,
                               media_group_id=None):
    """A message in a handling group.

    Ordinary traffic is never touched - including an ordinary /out - unless a
    request we forwarded is genuinely outstanding. The one exception is a /out
    from Ethan or Larry, which completes a cashout even with nothing open; see
    force_complete_cashout().

    `message_id` and `has_media` are what let the screenshot travel with the
    /out - see _deliver_out()."""
    text = text or ''
    queue = _pending_cashouts.get(handling)
    if not queue:
        # Nothing open. Only Ethan's and Larry's word completes a cashout
        # here - see force_complete_cashout(). The crew's /out is never
        # relayed to the chime group with no request behind it, screenshot or
        # not: the user's call on 2026-09-24, for both chime and venmo.
        by_admin = user_id in LEDGER_ADMINS
        if _OUT_CMD_RE.search(text) and by_admin:
            await force_complete_cashout(handling, text, user_id, username,
                                         full_name, message_id, has_media,
                                         media_group_id, by_admin=True)
        elif _OUT_CMD_RE.search(text):
            # A crew /out, still ordinary traffic - but no longer SILENT.
            # Somebody typing this usually means money has just left, and a day
            # passed before the last one was noticed.
            print(f"⚠️ [CASHOUT] crew /out in {chat_name(handling)} with nothing "
                  f"open - not relayed ({username or user_id})", flush=True)
            if out_amount(text) is not None or has_media:
                await warn_unreachable(await dm_handles(
                    CASHOUT_ADMIN_HANDLES,
                    f"⚠️ A /out WAS NOT RELAYED from {chat_name(handling)}.\n\n"
                    f"{' '.join((text or '').split())[:200]}\n\n"
                    f"Sent by {describe_user(username, full_name)}"
                    f"{' on a screenshot' if has_media else ''}, with no "
                    "request open there — so nothing was sent to the group that "
                    "asks and nothing was booked.\n\n"
                    "If it really answers a cashout, reply to it with /out to "
                    "relay and book it."))
        return
    responder = _is_responder(user_id, username, handling)
    # Loose for everything that only reaches Ethan and Larry; the /out itself
    # is matched strictly further down.
    target = _match_request(queue, reply_to, text)

    # Read BEFORE the loop below sets it. The first thing a crew member says is
    # an acknowledgement; a later one, with still no /out, is not.
    was_acknowledged = target['seen']

    if responder:
        # Somebody is on it. The handling group stops being chased about these;
        # they stay open until a /out actually arrives.
        now = datetime.now(timezone.utc)
        who = describe_user(username, full_name)
        for request in queue:
            request['last_seen'] = now
            _mark_acknowledged(request, who)
        print(f"💬 [CASHOUT] @{username or user_id} replied in "
              f"{chat_name(handling)} - group chasing stops", flush=True)

    if not _OUT_CMD_RE.search(text):
        if responder and was_acknowledged:
            await flag_cashout_issue(handling, target, user_id, username, full_name)
        return

    # A /out already on its way for a request can sit in send_with_retry() for
    # a while. The crew sending it again meanwhile must not relay and book it
    # twice, nor slide onto somebody else's request.
    if any(r.get('settling') for r in queue):
        live = [r for r in queue if not r.get('settling')]
        if _repeats_settling(queue, live, reply_to, text):
            print(f"🔁 [CASHOUT] /out in {chat_name(handling)} repeats one "
                  "already being sent - ignored", flush=True)
            await warn_unreachable(await dm_handles(
                CASHOUT_ADMIN_HANDLES,
                f"🔁 A second /out in {chat_name(handling)} was ignored.\n\n"
                f"{' '.join(text.split())[:200]}\n\n"
                "The first one was still being sent, so this was taken as the "
                "same payment. If it was a separate cashout, send /out for it "
                "yourself."))
            return
        queue = live
        target = _match_request(queue, reply_to, text)

    request = target
    if shared_handling(handling):
        request = _match_request(queue, reply_to, text, strict=True)
        if request is None:
            await hold_unclear_out(handling, queue, text, message_id,
                                   username, full_name)
            return

    # A /out that NAMES a customer pays that customer - never somebody else's
    # request (the user's call, 2026-12-17). Before this the figure decided
    # and, failing that, the oldest open request: on 24 Nov a /out for
    # Wanda-Campbell-19 (paid on Larry's own order, nothing to do with any
    # group) settled GAFFER's stale alexisgodsby request, was booked to
    # GAFFER, and set off the chain that paid alexisgodsby twice. A reply to
    # the request still decides outright; a /out with no tag is unchanged.
    named = _out_tag(text)
    if named and not _replied_request(queue, reply_to):
        same = [r for r in queue if _same_tag(r, named)]
        if not same:
            open_now = ', '.join(
                f"{request_tag(r['text'] or '') or '?'} "
                f"{request_amount(r['text'] or '') or 0:,.2f}$" for r in queue)
            print(f"🏷️ [CASHOUT] /out names {named} but nothing open in "
                  f"{chat_name(handling)} is for them - not relayed", flush=True)
            await warn_unreachable(await dm_handles(
                CASHOUT_ADMIN_HANDLES,
                f"⚠️ A /out WAS NOT RELAYED from {chat_name(handling)}.\n\n"
                f"{' '.join(text.split())[:200]}\n\n"
                f"Sent by {describe_user(username, full_name)}"
                f"{' on a screenshot' if has_media else ''}. It names {named}, "
                "but no open request there is for that customer "
                f"(open: {open_now}) — so it did not settle anyone else's "
                "request, nothing was sent to the group that asks and nothing "
                "was booked.\n\n"
                "If it really pays one of them, reply to that request with /out."))
            return
        if request not in same:
            paid = out_amount(text)
            request = next((r for r in same
                            if request_amount(r['text'] or '') == paid), same[0])
            if shared_handling(handling) and len({r['origin'] for r in same}) > 1:
                await hold_unclear_out(handling, queue, text, message_id,
                                       username, full_name)
                return
    # Normally the group that asked, but a route may send the /out elsewhere.
    out_to = request.get('out_to', request['origin'])

    # The screenshot is the proof the money went, and the group that asked is
    # the group that wants to see it.
    #
    # copy_message, NEVER forward_message. A forward carries a "Forwarded from"
    # header naming the account it came from, and links back to the handling
    # group - the chime groups are never told who handles their cashouts, or
    # that the handling group exists at all. A copy arrives as an ordinary
    # message from the bot: the picture, the /out as its caption, and no trace
    # of the sender, their username or the chat it was taken from.
    # Left open deliberately if this fails: the request is not settled until the
    # /out has actually landed somewhere anyone can see it. The ORIGINAL text is
    # kept for book_cashout_out() below, so the redaction inside _deliver_out()
    # can never change the figure that reaches the ledger.
    request['settling'] = True
    try:
        landed = await _deliver_out(out_to, handling, text, username, full_name,
                                    message_id, has_media, media_group_id)
    finally:
        request.pop('settling', None)
    if not landed:
        return

    # Looked up again: the queue can have changed while the /out was sent.
    waiting = _pending_cashouts.get(handling, [])
    if request in waiting:
        waiting.remove(request)
    if not waiting:
        _pending_cashouts.pop(handling, None)

    # Booked where the /out was posted, never anywhere else. recover_ledgers()
    # rebuilds a group's books from the totals in that group's own messages, so
    # moving one group's ledger while posting the figures into another would
    # corrupt both.
    booked = await book_cashout_out(out_to, text)

    waited = (datetime.now(timezone.utc) - request['opened']).total_seconds() / 60.0
    print(f"✅ [CASHOUT] /out sent to {chat_name(out_to)} after "
          f"{_humanise(waited)} ({request['nudges']} reminder(s))", flush=True)

    # The ❤ goes on the original request in the chime group, not on the copy in
    # the handling group: it is the group that asked which needs to see, at a
    # glance, which of its requests have been dealt with.
    #
    # CHIME PICCASO marks it with @staffhelper's own button INSTEAD - Status,
    # then Completed - and no ❤ (the user's call, 2026-10-26). The ❤ is only
    # the fallback: a request that is not @staffhelper's has no button, and a
    # press that failed must not leave a paid request looking unpaid.
    if not await press_status_button(request):
        await heart_request(request['origin'], request['origin_msg_id'],
                            user_only=request.get('origin_via_user', False))

    # ...and the chase is unsaid, now that it is wrong - privately to the crew,
    # and in the handling group where the same words are still tagging them.
    # After the booking, deliberately: the books moving is what makes it wrong,
    # and deleting first would leave the instruction gone if the booking failed.
    await delete_crew_notice(request)
    await delete_group_notice(handling, request)

    # Paying 150 against a request for 200 settles the request like any other
    # /out - the money really did move - but it is not what was asked for, and
    # nothing else in the flow would ever say so.
    await flag_amount_mismatch(handling, request, text)

    # Last, once the request is marked done in the chime group: Larry is told it
    # completed and which group the screenshot goes to. Sent even if the ❤ could
    # not be applied - the money has moved either way, and he still has to send
    # the proof.
    missed = await dm_handles(CASHOUT_PROGRESS_HANDLES,
                              cashout_completed_text(request, out_to, booked))
    await warn_unreachable(missed)


async def observe_cashout(chat_id, text, message_id, sent_at,
                          user_id=None, username=None, reply_to=None,
                          full_name=None, has_media=False, is_edit=False,
                          media_group_id=None, from_bot=False):
    """Single entry point for both input paths.

    Called for every message in a watched chat that the gates upstream let
    through. Decides whether it opens a cashout request, answers one, flags a
    problem with one, or is none of our business.

    `has_media` is what lets a screenshot with NO caption count: posting one
    instead of the /out is itself the signal that something has gone wrong."""
    if not text and not has_media:
        return
    if BOT_ID is not None and user_id == BOT_ID:
        return                              # never act on our own posts

    # A paused group is not the bot's business at all. This sits ABOVE the
    # emergency stop deliberately: the stop reports what it swallows, and a
    # group that has been taken out of service must not be generating those
    # reports. Logged only when it was something the flow would have acted on,
    # so the console does not fill with ordinary chatter.
    if route_paused(chat_id):
        if text and (CASHOUT_KEYWORD.lower() in text.lower()
                     or _OUT_CMD_RE.search(text)):
            print(f"⏸️ [PAUSED] {chat_name(chat_id)} is out of service - that "
                  "cashout traffic was left alone.", flush=True)
        return

    # The emergency stop sits here, above every branch, so ONE check covers
    # opening a request, answering one and flagging a problem with one. Anything
    # real that this swallows is reported rather than dropped.
    if _cashout_stopped:
        await _note_while_stopped(chat_id, text, user_id, username)
        return

    source = _canonical(chat_id, CASHOUT_ROUTES)
    if source is not None:
        # An edit to a request already forwarded is a change to work in flight,
        # not a new piece of work. Checked BEFORE the keyword, because editing
        # the keyword OUT still has to reach the crew - a request that quietly
        # stops saying CASHOUT REQUEST is exactly what they must not miss.
        #
        # Falling through when nothing is open is deliberate: it is what lets a
        # message edited INTO a request open one, and the dedup key below is
        # what stops an already-settled request being re-opened by an edit.
        if is_edit:
            open_request = find_open_request(
                CASHOUT_ROUTES[source]['handling'], message_id)
            if open_request is None:
                open_request = _recovered_by_tag(source, text)
            if open_request is not None:
                if _is_duplicate(('cashout-edit', source, message_id,
                                  ' '.join((text or '').split()))):
                    return              # the same edit down the other path
                if ' '.join((text or '').split()) == \
                        ' '.join((open_request['text'] or '').split()):
                    return              # Telegram re-fires on a link preview
                await update_cashout_request(source, open_request, text, sent_at)
                return

        if not text or CASHOUT_KEYWORD.lower() not in text.lower():
            return
        # Ethan or Larry asking the crew about a cashout is not a new cashout.
        # Without this, a message like "@Maynuddin23 what about that CASHOUT
        # REQUEST" opens a second request for money already asked for, tags the
        # crew again and runs the whole chase ladder over a question - and the
        # duplicate is indistinguishable from a real one once it is posted.
        #
        # Below the dedup key rather than above it, so the two input paths
        # report this once between them instead of both saying it.
        if _is_duplicate(('cashout', source, message_id)):
            return
        if is_admin_crew_note(text, user_id, username):
            print(f"💬 [CHATTER] {chat_name(source)}: that is Ethan or Larry "
                  "talking to the crew - not opening a request.", flush=True)
            return

        # The three-part shape, and nothing else - see is_cashout_request().
        # Reported rather than dropped: a mistyped request is money nobody is
        # being asked for, and silence is indistinguishable from a quiet day.
        if not is_cashout_request(text):
            print(f"⚠️ [CASHOUT] {chat_name(source)}: keyword without the tag "
                  "and amount lines - not a request.", flush=True)
            missed = await dm_handles(CASHOUT_ADMIN_HANDLES,
                                      cashout_malformed_text(source, text))
            await warn_unreachable(missed)
            return

        # Posted ONCE, never again - the user's rule, 2026-12-17. However this
        # request has come back (an edit, a replay, our own ❤ arriving as an
        # edit, @staffhelper changing its status), if it is the same message it
        # stays away from the crew and Larry is told instead. See
        # _posted_requests for the money this cost before.
        handling = CASHOUT_ROUTES[source]['handling']
        prior = already_posted(handling, text, sent_at, source)
        if prior is not None:
            await refuse_repost(source, handling, text, sent_at,
                                'edited' if is_edit else 'again', prior, is_edit)
            return
        if _STATUS_CANCELLED_RE.search(text):
            await refuse_repost(source, handling, text, sent_at, 'cancelled',
                                None, is_edit)
            return
        if is_edit and _too_old_to_open(sent_at):
            # Nothing is open for it and nothing says it was ever posted - but
            # a message written this long ago being edited is never a new
            # cashout. Most likely it was posted before the bot's memory of it
            # began; either way, a person decides.
            await refuse_repost(source, handling, text, sent_at, 'edited',
                                None, is_edit)
            return

        await open_cashout_request(source, text, sent_at, message_id)
        return

    handling = _canonical(chat_id, _CASHOUT_HANDLERS)
    if handling is not None:
        # Another bot in a handling group is never the crew answering. MAYAN'S
        # BOT refuses a /out with "Only bot admin/staff can use /out. Your ID:
        # ..." - which carries the word /out, so it settled the open request and
        # was relayed, Larry's id and all, into the group that asked. Only the
        # handling side: on the source side @staffhelper, a bot, IS the request.
        if from_bot:
            if _OUT_CMD_RE.search(text or ''):
                print(f"🤖 [CASHOUT] a bot's message in {chat_name(handling)} "
                      "mentions /out - not a /out, left alone.", flush=True)
            return

        # An edit is a NEW event for a message we have already seen, so it
        # cannot share the original's key or it would be dropped as a replay -
        # which is exactly how the /out edited onto a screenshot went missing.
        # The edited TEXT is part of the key, so the same edit arriving down
        # both input paths is still one event, while a second, different edit
        # (fixing the figure) gets its turn.
        key = (('cashout-edit', handling, message_id,
                ' '.join((text or '').split())) if is_edit
               else ('cashout-reply', handling, message_id))
        if _is_duplicate(key):
            return

        # A /out is acted on ONCE per message, however often it is edited
        # afterwards. Editing the cashtag on a /out that has already been
        # relayed and booked must not book it twice - and with the request
        # settled and gone, Ethan's or Larry's edit would reach
        # force_complete_cashout(), which takes a /out at face value.
        if _OUT_CMD_RE.search(text or '') and _is_duplicate(
                ('out-done', handling, message_id)):
            return

        # Remembered before anything else: an album part that is not the
        # captioned one carries no /out and would otherwise be dropped here as
        # ordinary media, which is exactly how the extra screenshots went
        # missing.
        if has_media:
            await note_album_part(handling, media_group_id, message_id)

        await handle_cashout_reply(handling, text, user_id, username, reply_to,
                                   full_name, message_id=message_id,
                                   has_media=has_media,
                                   media_group_id=media_group_id)


async def _confirm_gone(client, chat, msg_id):
    """Has that message really been deleted?

    Only needed when Telegram did not say which chat a deletion happened in.
    Anything other than a definite "not there" leaves the request alone."""
    try:
        entity = await _resolve_one(client, chat)
        if entity is None:
            return False
        found = await client.get_messages(entity, ids=[msg_id])
        return not (found and found[0] is not None)
    except Exception as e:
        print(f"⚠️ [CASHOUT] could not confirm deletion in {chat_name(chat)}: {e} "
              "- leaving it open.", flush=True)
        return False


async def close_deleted_cashouts(client, chat_id, deleted_ids):
    """Drop any open request that has been deleted from EITHER end.

    A request lives as two messages: the original in the chime group and the
    copy the bot posted in the handling group. Deleting either one means it has
    been dealt with - withdrawn, or handled and tidied away. Chasing it after
    that is nagging about something nobody can see, and if the handling-group
    copy is the one that went, the reminders cannot even be posted: they reply
    to it. Treat it as settled: out of the queue, no reminder, no reaction.

    Telegram only says WHICH chat a deletion happened in when it was a channel.
    With no chat to go on, a bare message id could belong to any watched chat,
    and dropping the wrong request would silently strand a real cashout - the
    /out answering it would find nothing pending. So in that case the message
    is looked up before anything is dropped."""
    if not deleted_ids:
        return
    gone = set(deleted_ids)

    known = None
    if chat_id is not None:
        known = _canonical(chat_id, CASHOUT_ROUTES) or _canonical(chat_id, _CASHOUT_HANDLERS)
        if known is None:
            return                  # a deletion in some chat we do not care about

    for handling, queue in list(_pending_cashouts.items()):
        for request in list(queue):
            ends = ((request['origin'], request['origin_msg_id'], 'request'),
                    (handling, request['message_id'], 'forwarded copy'))
            for chat, msg_id, label in ends:
                if msg_id not in gone:
                    continue
                if known is not None and chat != known:
                    continue
                if known is None and not await _confirm_gone(client, chat, msg_id):
                    continue
                queue.remove(request)
                print(f"🗑️ [CASHOUT] {label} in {chat_name(chat)} was deleted after "
                      f"{request['nudges']} reminder(s) - treating it as handled. "
                      "No chasing, no reaction.", flush=True)
                if label == 'request':
                    await withdraw_request(handling, request)
                break
        if not queue:
            _pending_cashouts.pop(handling, None)


def cashout_deleted_text(request, handling, removed, failed):
    """For Ethan and Larry: a request was withdrawn by the side that asked.

    The last line is the point of the message. Nothing was booked, because
    nothing was booked until a /out arrives - but the crew may have SENT the
    money already and simply not typed one, and once the request and its copy
    are gone there is no record left in either group that it was ever asked
    for. That is the one thing worth checking by hand, and nobody else is in a
    position to check it."""
    # Not "delete it by hand": Larry is not a Telegram administrator in Chime
    # Rev & out no-7, so in the group where it matters most he cannot. /del is
    # the route that works for both of them - see message_command().
    trouble = ("\n\n⚠️ Could not remove: " + ", ".join(failed)
               + ". Still visible in the group — reply to it with /del."
               ) if failed else ""
    return ("🗑️ A CASHOUT REQUEST WAS DELETED\n\n"
            f"{_cashout_preview(request)}\n\n"
            f"Deleted in: {chat_name(request['origin'])}\n"
            f"Was waiting in: {chat_name(handling)}\n"
            f"Open for: {_humanise((datetime.now(timezone.utc) - request['opened']).total_seconds() / 60.0)}"
            f", {request['nudges']} reminder(s)\n"
            + ("Acknowledged by the crew before it went.\n" if request['seen'] else "")
            + f"\nTaken out of {chat_name(handling)}: {removed}."
            + trouble
            + "\n\nNo /out ever came, so nothing was booked. If the crew had "
              "already sent it, that money left without a record — worth checking.")


async def withdraw_request(handling, request):
    """The chime group deleted its own request. Take it back off the crew.

    One direction only, and deliberately. A request deleted where it was ASKED
    has been withdrawn, so the copy standing in front of the crew is an
    instruction to send money nobody is asking for any more. A copy deleted in
    the HANDLING group means the opposite - the crew tidying up after
    themselves - and the original belongs to the group that wrote it, which the
    bot does not delete on their behalf.

    Everything the request put in that group goes with it, not just the copy:
    the reminders and the crew's chase DM all read "still waiting on a /out",
    and a live tag about a request nobody can see any more is how somebody pays
    for something that was called off."""
    removed, failed = [], []

    try:
        await bot.delete_message(handling, request['message_id'])
        removed.append('the forwarded request')
    except Exception as e:
        if _looks_deleted(e):
            removed.append('the forwarded request (already gone)')
        else:
            print(f"⚠️ [CASHOUT] could not delete the forwarded request in "
                  f"{chat_name(handling)}: {e}", flush=True)
            failed.append('the forwarded request')

    reason = f"A cashout request was DELETED in {chat_name(request['origin'])}"
    tail = ("Nothing was booked. Check by hand whether the crew had already "
            "sent it.")
    notices = len(request['group_notice'])
    if notices:
        await delete_group_notice(handling, request, reason=reason, tail=tail)
        removed.append(f"{notices} reminder(s)")
    if request['crew_notice']:
        await delete_crew_notice(request, reason=reason, tail=tail)
        removed.append("the crew's chase DM")

    print(f"🗑️ [CASHOUT] withdrawn from {chat_name(handling)}: "
          f"{', '.join(removed) or 'nothing to remove'}", flush=True)

    missed = await dm_handles(
        CASHOUT_ADMIN_HANDLES,
        cashout_deleted_text(request, handling,
                             ', '.join(removed) or 'nothing was left to remove',
                             failed))
    await warn_unreachable(missed)


def cashout_nudge_text(waited_minutes, handling=None):
    """Deliberately unsigned.

    This is the one message the bot posts into a handling group, and nothing of
    Ethan's belongs there. The milestone and idle messages ARE signed, because
    those only ever go to the chime groups.

    Sent whether or not anybody has acknowledged the request. A reaction says
    somebody has seen it, not that the money has gone, so it no longer buys
    silence in the group - only a /out stops this."""
    return (f"⏰ OUT REQUEST HAS CROSSED {_humanise(waited_minutes)} TIMEFRAME\n\n"
            "This cashout request is still waiting on a /out.\n\n"
            f"{crew_mentions(handling)}")


def _cashout_preview(request):
    return ' '.join((request['text'] or '').split())[:200]


def cashout_admin_dm_text(request, handling, waited_minutes):
    """For Ethan and Larry: the full picture, routing included."""
    return (f"⏰ OUT REQUEST HAS CROSSED {_humanise(waited_minutes)} TIMEFRAME\n\n"
            f"From: {chat_name(request['origin'])}\n"
            f"Waiting in: {chat_name(handling)}\n\n"
            f"{_cashout_preview(request)}\n\n"
            + ("Acknowledged in the group, but still no /out.\n"
               if request.get('seen') else "Nobody has sent a /out for it yet.\n")
            + f"Tagged in the group: {crew_mentions(handling)}")


def cashout_acknowledged_text(request, handling, waited_minutes):
    """For Larry: they have put their hand up, and the money still has not moved.

    Routing included, like every other message to Ethan and Larry - which groups
    a request travelled between is theirs. It says plainly that the group has
    stopped being chased, because from here nobody else is going to be prompted:
    this notice IS the chase."""
    who = request.get('seen_by') or 'Somebody'
    return (f"👀 ACKNOWLEDGED BUT STILL NOT PROCESSED — {_humanise(waited_minutes)}\n\n"
            f"From: {chat_name(request['origin'])}\n"
            f"Waiting in: {chat_name(handling)}\n\n"
            f"{_cashout_preview(request)}\n\n"
            f"{who} acknowledged it in the group, but no /out has been sent.\n"
            "The group is no longer being reminded about it, and the crew get no "
            "further private chase. It stays open - a late /out still counts.")


def cashout_crew_dm_text(request, waited_minutes):
    """For the crew: the request and what to do about it.

    No group names and no 'waiting in' line - which groups a request moved
    between is not something they need, and the handling group is where they are
    already being tagged anyway.

    Cleaned like the group post, and for the same reason: this carries the
    request text, so an @ typed on the chime side would reach the crew here
    even though it was taken out of the group copy. The admins' notices keep
    it - names and routing are theirs."""
    return (f"⏰ OUT REQUEST HAS CROSSED {_humanise(waited_minutes)} TIMEFRAME\n\n"
            f"{strip_foreign_handles(_cashout_preview(request))}\n\n"
            "This is still waiting on a /out. Please action it.")


def _ladder_rounds():
    """How many group reminders the ladder allows in total."""
    total = len(CASHOUT_NUDGE_MINUTES)
    return min(total, CASHOUT_MAX_NUDGES) if CASHOUT_MAX_NUDGES else total


def _rungs_due(waited):
    """How many group reminders should have gone out by now."""
    return min(sum(1 for m in CASHOUT_NUDGE_MINUTES if waited >= m),
               _ladder_rounds())


def _mark_acknowledged(request, who=None):
    """Record an acknowledgement, once.

    Only the FIRST one counts. Re-stamping the time on every later reaction or
    message would keep pushing Larry's notice out, which is the recurring chase
    this shape exists to avoid."""
    if request['seen']:
        return
    request['seen'] = True
    request['seen_at'] = datetime.now(timezone.utc)
    request['seen_by'] = who
    # An acknowledgement is new information, so it reopens a chase that had
    # already run out: somebody has just picked up a request everything had
    # given up on, and it is still not paid. chase_acknowledged() fires once
    # and sets this again, so there is no loop.
    request['exhausted'] = False


def _ladder_text():
    """'5, 8 and 12' - the group rungs, for /help and /status.

    Rendered from the live ladder rather than written out, so the help cannot
    drift away from what the bot actually does."""
    rungs = [str(m) for m in CASHOUT_NUDGE_MINUTES[:_ladder_rounds()]]
    if len(rungs) > 1:
        return ', '.join(rungs[:-1]) + ' and ' + rungs[-1]
    return rungs[0] if rungs else ''


async def post_group_nudge(handling, request, waited, round_no):
    """The loud part of the ladder: re-tag the crew in the handling group.

    Ethan and Larry are DMed alongside the FIRST reminder only - chasing is
    their job, so they need it early, and repeating it every round is what
    buried the signal.

    The crew are deliberately NOT DMed here. They are tagged right there in the
    group, and their private word comes only once this ladder has run out - see
    dm_crew_last_resort()."""
    request['nudges'] = round_no
    try:
        # Remembered for the same reason the crew's DM is: a late /out makes
        # this post untrue, and it is taken back rather than left tagging the
        # crew about a cashout that is already paid.
        sent = await send_group(handling, cashout_nudge_text(waited, handling),
                               reply_to_message_id=request['message_id'])
        if getattr(sent, 'message_id', None):
            request['group_notice'].append(sent.message_id)
        print(f"⏰ [CASHOUT] reminder #{round_no} in {chat_name(handling)} "
              f"after {_humanise(waited)}", flush=True)
    except Exception as e:
        print(f"❌ [CASHOUT] reminder failed in {chat_name(handling)}: {e}", flush=True)

    if not request['admin_told']:
        request['admin_told'] = True
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES, cashout_admin_dm_text(request, handling, waited)))


async def dm_crew_last_resort(handling, request, waited):
    """The group ladder has run out and there is still no /out.

    This is the ONLY timer that reaches the crew privately, and it fires after
    the group reminders rather than alongside them. Once it has gone the chasing
    stops: the request stays OPEN, so a late /out is still forwarded, booked and
    hearted, and deleting either copy still settles it."""
    request['crew_told'] = True
    print(f"📣 [CASHOUT] nobody acknowledged it after {_humanise(waited)} in "
          f"{chat_name(handling)} - telling the crew privately, once", flush=True)
    # Remember where each copy landed. A late /out makes this message untrue,
    # and it is taken back rather than left sitting in their inbox.
    await warn_unreachable(await dm_handles(crew_handles(handling),
                                            cashout_crew_dm_text(request, waited),
                                            receipts=request['crew_notice']))


async def delete_crew_notice(request, reason='A cashout was completed',
                             tail='The money side is already done and booked — '
                                  'ask them not to send it again.'):
    """Take back the crew's last-resort chase once the /out has landed.

    That DM says the request is "still waiting on a /out". The moment one
    arrives it is no longer true, and a chase left sitting in their inbox is
    read as work still outstanding - which on this flow means somebody paying a
    second time. Deleting it is the only way to unsay it; Telegram has no edit
    that removes a notification already delivered.

    Only the CREW's copy. Ethan's and Larry's notices are a record of what
    happened rather than an instruction, and they stay put.

    A failure here is not cosmetic - the stale instruction is still live - so
    Ethan is told, with the figure already booked so nobody pays it again."""
    notices, request['crew_notice'] = request['crew_notice'], []
    failed = []
    for kind, where, msg_id in notices:
        try:
            if kind == 'bot':
                await bot.delete_message(where, msg_id)
            elif _active_client is not None:
                await _active_client.delete_messages(where, [msg_id])
            else:
                failed.append(str(where))
                continue
            print(f"🗑️ [CASHOUT] took back the chase DM to {where}", flush=True)
        except Exception as e:
            print(f"⚠️ [CASHOUT] could not take back the chase DM to {where}: {e}",
                  flush=True)
            failed.append(str(where))

    if failed:
        await notify_admin(
            f"⚠️ {reason}, but the earlier "
            f"{_humanise(CASHOUT_CREW_DM_MINUTES)} chase DM to the crew could not "
            f"be deleted ({', '.join(failed)}).\n\n"
            f"It still reads as waiting on a /out. {tail}")


async def delete_group_notice(handling, request, reason=None, tail=None):
    """Take back the group reminders once the /out has landed.

    Same reasoning as delete_crew_notice(), in the open. Every reminder reads
    "this cashout request is still waiting on a /out" and ends in
    CASHOUT_MENTIONS, so what is left behind is not a stale note but a live tag
    on the crew about a cashout that has already been paid - and on this flow a
    chase somebody acts on twice is somebody paying twice. The request itself
    stays exactly where it is: the forwarded copy, the /out under it and the ❤
    in the chime group are the record, and none of them is touched.

    A reminder that has already been deleted by hand is not a failure. Anything
    else is - the tag is still live - so Ethan is told, with the figure already
    booked so nobody sends it again. The crew are never told: they are the ones
    being chased, and the group is where they can already see the /out."""
    reason = reason or f"A cashout in {chat_name(handling)} was completed"
    tail = tail or ("The money side is already done and booked — ask them not to "
                    "send it again.")
    notices, request['group_notice'] = request['group_notice'], []
    failed = []
    for msg_id in notices:
        try:
            await bot.delete_message(handling, msg_id)
            print(f"🗑️ [CASHOUT] took back reminder {msg_id} in "
                  f"{chat_name(handling)}", flush=True)
        except Exception as e:
            if _looks_deleted(e):
                continue
            print(f"⚠️ [CASHOUT] could not take back reminder {msg_id} in "
                  f"{chat_name(handling)}: {e}", flush=True)
            failed.append(str(msg_id))

    if failed:
        await notify_admin(
            f"⚠️ {reason}, but "
            f"{len(failed)} earlier reminder(s) could not be deleted from the "
            f"group ({', '.join(failed)}).\n\n"
            f"They still tag the crew saying it is waiting on a /out. {tail}")


async def chase_acknowledged(handling, request, waited):
    """Somebody reacted, or spoke in the handling group.

    The group falls silent from that moment: they have acknowledged it there, so
    re-tagging them is noise. Larry is told once instead, CASHOUT_SEEN_DM_MINUTES
    after the acknowledgement rather than straight away - "still not processed"
    is not worth saying at the instant somebody reacts, and six minutes later it
    is. Measured from the acknowledgement, so reacting late does not shorten it.

    The crew's last-resort DM does NOT fire for an acknowledged request. Once
    they have put their hand up it is Larry's to carry, not theirs to be chased
    over again in private."""
    if request['larry_told']:
        return
    quiet = (datetime.now(timezone.utc) - request['seen_at']).total_seconds() / 60.0
    if quiet < CASHOUT_SEEN_DM_MINUTES:
        return

    request['larry_told'] = True
    request['exhausted'] = True
    print(f"👤 [CASHOUT] acknowledged but still no /out after {_humanise(waited)} in "
          f"{chat_name(handling)} - telling Larry, once. The group is not chased "
          "again; the request stays open.", flush=True)
    await warn_unreachable(await dm_handles(
        CASHOUT_PROGRESS_HANDLES, cashout_acknowledged_text(request, handling, waited)))


async def chase_cashout(handling, request, waited):
    """One pass of the ladder for one open request.

    The rungs are absolute minutes since the request was posted, not gaps
    between reminders, so nothing that happens in between can push them out.

    Two shapes, and which one applies is decided by whether anybody has
    acknowledged it. Silence is chased in the open, on the group ladder;
    an acknowledgement moves it to a single private word to Larry."""
    if request['seen']:
        await chase_acknowledged(handling, request, waited)
        return

    due = _rungs_due(waited)
    if due > request['nudges']:
        await post_group_nudge(handling, request, waited, due)
        if due >= _ladder_rounds():
            print(f"🔕 [CASHOUT] group reminders stopped in {chat_name(handling)} "
                  f"after {due} round(s) ({_humanise(waited)})", flush=True)

    if (CASHOUT_CREW_DM_MINUTES > 0 and not request['crew_told']
            and waited >= CASHOUT_CREW_DM_MINUTES):
        await dm_crew_last_resort(handling, request, waited)

    # Chasing is over only once BOTH channels have run out. The crew DM can
    # fall between two group rungs - at 10 minutes it sits between the 8 and
    # the 12 - and firing it must not cancel the rest of the ladder, nor the
    # ladder finishing cancel it.
    ladder_done = request['nudges'] >= _ladder_rounds()
    crew_done = request['crew_told'] or CASHOUT_CREW_DM_MINUTES <= 0
    if ladder_done and crew_done and not request['exhausted']:
        request['exhausted'] = True
        print(f"🔕 [CASHOUT] {chat_name(handling)} request left alone after "
              f"{_humanise(waited)}. It stays open - a late /out still counts.",
              flush=True)


async def cashout_watchdog():
    """Chase every request that has gone quiet past the timeout."""
    if CASHOUT_TIMEOUT_MINUTES <= 0:
        print("ℹ️ [CASHOUT] escalation disabled (CASHOUT_TIMEOUT_MINUTES=0)", flush=True)
        return

    for source, route in CASHOUT_ROUTES.items():
        line = f"📤 [CASHOUT] {chat_name(source)} -> {chat_name(route['handling'])}"
        if route['out_to'] != source:
            line += f", /out to {chat_name(route['out_to'])}"
        print(line, flush=True)
    ladder = ', '.join(f"{m}m" for m in CASHOUT_NUDGE_MINUTES[:_ladder_rounds()])
    print(f"📤 [CASHOUT] {len(CASHOUT_ROUTES)} route(s), group reminders at "
          f"{ladder}"
          + (f", crew DM at {CASHOUT_CREW_DM_MINUTES}m"
             if CASHOUT_CREW_DM_MINUTES > 0 else ", no crew DM"), flush=True)

    while True:
        await asyncio.sleep(20)
        now = datetime.now(timezone.utc)

        # Out of service: no reminders, no escalation DMs. The open requests are
        # deliberately KEPT rather than dropped - stopping is a pause, and
        # resuming has to find them still there.
        if _cashout_stopped:
            continue

        for handling, queue in list(_pending_cashouts.items()):
            # Nothing is chased into a group that is out of service. The open
            # requests are KEPT rather than dropped, the same way the
            # emergency stop keeps them - a pause is a pause, and resuming has
            # to find them still there.
            if route_paused(handling):
                continue
            for request in list(queue):
                # Before the exhausted guard: a problem raised while the chase
                # was still running must still be reported after it stops.
                await flush_pending_issue(handling, request)

                if request['exhausted']:
                    continue

                # One clock, running from when the request was posted. Which
                # rung is due is a function of that elapsed time alone, so
                # replaying a pass cannot double-post and a reaction cannot
                # push the ladder out.
                waited = (now - request['opened']).total_seconds() / 60.0
                await chase_cashout(handling, request, waited)


async def process_incoming(chat_id, text, origin, from_bot=False, sent_at=None,
                           source_msg_id=None, user_id=None, username=None):
    global forwarded_count, today_count

    print(f"📩 [MSG RECEIVED] ({origin}) Chat ID: {chat_id} | Text: '{text}'", flush=True)

    fixed = correct_timestamp(text, sent_at)
    if fixed != text:
        print(f"🕒 [TIME FIXED] -> {_STAMP_RE.search(fixed).group(0)}", flush=True)

    rule_key = resolve_rule_key(chat_id)
    if rule_key is None:
        print(f"⚠️ [SKIP] Chat ID {chat_id} is not in FORWARD_RULES.", flush=True)
        return

    if route_paused(rule_key):
        print(f"⏸️ [PAUSED] {chat_name(rule_key)} is out of service - "
              "nothing forwarded.", flush=True)
        return

    if rule_key in BOT_ONLY_SOURCES and not from_bot:
        print(f"⚠️ [SKIP] Chat {chat_id} forwards bot messages only.", flush=True)
        return

    lowered = text.lower()
    if not any(kw.lower() in lowered for kw in KEYWORDS):
        print("⚠️ [SKIP] Message does not contain keyword 'You received'.", flush=True)
        return

    # Ethan or Larry quoting a payment back at the crew is not a new payment.
    # BOT_ONLY_SOURCES covers this on every route now, where nothing a human
    # types is forwarded at all. Before MH X LARRY GROUP 2 joined it on
    # 2026-10-14, "@Maynuddin23 he says he never got the 200 you received" went
    # straight into CHIME PICCASO looking like a fresh deposit; this stays as
    # the second guard for any source added later without it.
    #
    # `from_bot` is in the condition to make the safe half of it structural: a
    # genuine notification comes from the notification bot, so this can never
    # hold one back however it happens to be worded.
    if not from_bot and is_admin_crew_note(text, user_id, username):
        print(f"💬 [CHATTER] {chat_name(rule_key)}: that is Ethan or Larry "
              "talking to the crew - not forwarding it.", flush=True)
        return

    # A remembered client's payment is Larry's money: in AUTO mode it is
    # hearted and never forwarded; in ASK mode it goes as normal and Larry is
    # asked. Notifications only - a human quoting one is never acted on.
    mode = client_mode(text) if from_bot else None
    if mode == 'auto' and await auto_heart_payment(chat_id, rule_key,
                                                   source_msg_id, text):
        return

    print("✅ [KEYWORD MATCH] Forwarding message...", flush=True)
    source_key = (rule_key, source_msg_id) if source_msg_id is not None else None
    for target in FORWARD_RULES[rule_key]:
        await deliver_to_target(target, fixed, text, from_bot, source_key)
    if mode == 'ask':
        await ask_about_payment(chat_id, rule_key, source_msg_id, text, sent_at)


async def deliver_to_target(target, fixed, text, from_bot, source_key=None):
    """Send one notification to one group and move that group's books.

    Split out of process_incoming so the start-up catch-up can deliver to a
    single target: a message can be missing from one group while another
    already has it, and re-sending to the group that has it would duplicate.

    `source_key` identifies the message this came from, so a later reaction on
    that original can find this copy again and undo it - see retract_payment."""
    global forwarded_count, today_count

    # Checked here as well as in process_incoming: the boot sweep calls this
    # one directly, and a group that has just come back must not be handed the
    # history it deliberately missed.
    if chat_paused(target):
        print(f"⏸️ [PAUSED] {chat_name(target)} is out of service - "
              "not delivering.", flush=True)
        return False

    async def post():
        # Each target keeps its own books, so the totals shown are per target.
        # Read on every attempt - see send_with_retry().
        movement = ledger_preview_payment(target, text) if from_bot else None
        body = fixed
        if movement:
            body = rewrite_totals(fixed, movement[1][0], movement[1][1])
        elif target in _ledger:
            # Human-pasted text. Show the ledger so the group never displays two
            # different sets of numbers, but do not book an amount we cannot
            # trust - only the notification bot moves the books.
            body = rewrite_totals(fixed, *ledger_snapshot(target))
        # Always sent with the bot token, never from the user account.
        return movement, body, await send_group(target, body)

    try:
        movement, body, sent = await send_with_retry(post, 'a payment')
    except Exception as e:
        # Nothing committed: the ledger stays level with the last message
        # the group can actually see.
        print(f"❌ [FORWARD ERROR] Target {target}: {e}", flush=True)
        await notify_admin(
            f"🚨 A PAYMENT could not be posted to {chat_name(target)}, and was "
            f"not added to its totals.\n\n{' '.join(text.split())[:200]}\n\n"
            f"{send_failure_text(e)}")
        return False

    if movement:
        ledger_commit(target, movement[1])
        _last_payment[target] = datetime.now(timezone.utc)  # for /test
        await note_payment(target)  # a real payment landed: reset the clock
    remember_delivery(source_key, target, getattr(sent, 'message_id', None),
                      (movement[1][0] - movement[0][0]) if movement else 0.0)
    print(f"🚀 [FORWARD SUCCESS] Sent to {target}", flush=True)
    forwarded_count += 1
    today_count += 1
    last_messages.append(body[:50])
    if len(last_messages) > 10:
        last_messages.pop(0)

    # After the payment confirmation, so the alert lands beneath it.
    if movement:
        await check_milestones(target, movement[0], movement[1])
    return True


def retract_text(amount, after):
    """Carries BOTH totals, like every other message that moves the ledger.

    recover_ledgers() rebuilds the books from the newest bot message showing
    both, and the message being deleted here was one of them - so without this
    the next redeploy would read an older figure and quietly put the payment
    back on."""
    # Word for word what "/add -10" posts, because that is exactly what this
    # is: Total In adjusted downwards. A retraction the group has never seen
    # before would read as a different kind of event; this one is already
    # familiar, and the payment vanishing at the same moment says the rest.
    heading = (f"✏️ Total In adjusted by -{amount:,.2f}$" if amount > 0
               else "✏️ Forwarded payment retracted")
    return (f"{heading}\n\n"
            f"📊 Group Total:\n"
            f"➕ Total In : {after[0]:,.2f}$\n"
            f"➖ Total Out: {after[1]:,.2f}$")


async def _source_message_text(client, chat_id, message_id):
    """Read the original back, since a reaction carries only ids and no text."""
    try:
        entity = await _resolve_one(client, chat_id)
        if entity is None:
            return None
        found = await client.get_messages(entity, ids=[message_id])
        if not found or found[0] is None:
            return None
        return found[0].raw_text or None
    except Exception as e:
        print(f"⚠️ [RETRACT] could not read the original in {chat_name(chat_id)}: {e}",
              flush=True)
        return None


async def _source_message_date(client, chat_id, message_id):
    """When the original was posted - the earliest its copy can be."""
    try:
        entity = await _resolve_one(client, chat_id)
        found = await client.get_messages(entity, ids=[message_id]) if entity else None
        return getattr(found[0], 'date', None) if found and found[0] else None
    except Exception:
        return None


async def _find_forwarded_copy(client, target, text, not_before=None):
    """Locate the copy we posted in the target, by content.

    Reuses the catch-up sweep's signature, which is the only thing common to
    both sides: the timestamp and the totals are BOTH rewritten on the way out,
    so the name and the amount are all that survive forwarding. Newest match
    wins - if the same amount really was received twice, the one being reacted
    to is the recent one."""
    want = _catchup_signature(text)
    try:
        entity = await _resolve_one(client, target)
        if entity is None:
            return None, None
        async for msg in client.iter_messages(entity, limit=RETRACT_SCAN_LIMIT):
            # Never older than the payment itself: a copy posted before the
            # original existed is a different payment from the same person.
            when = getattr(msg, 'date', None)
            if not_before is not None and when is not None and when < not_before:
                break
            if msg.raw_text and _catchup_signature(msg.raw_text) == want:
                # The entity travels with the id. A message id only means
                # anything alongside the chat it was read from, and handing the
                # Bot API an id found this way is what produced "message to
                # delete not found" on 2026-08-03.
                return msg.id, entity
    except Exception as e:
        print(f"⚠️ [RETRACT] could not search {chat_name(target)}: {e}", flush=True)
    return None, None


async def retract_from_history(rule_key, message_id):
    """Work out what a forward did by reading the groups, not memory.

    This is what makes retraction survive a redeploy. The amount comes from the
    original's own text - which is exactly what was asked for: take off what
    the "You received" line says."""
    client = _active_client
    if client is None:
        return None
    text = await _source_message_text(client, rule_key, message_id)
    if not text:
        return None
    not_before = await _source_message_date(client, rule_key, message_id)
    if not_before is not None:
        not_before -= timedelta(minutes=2)
    amount = parse_received_amount(text)
    if amount is None:
        print(f"↩️ [RETRACT] message {message_id} carries no amount - not a payment",
              flush=True)
        return None

    found = []
    for target in FORWARD_RULES.get(rule_key, []):
        copy_id, entity = await _find_forwarded_copy(client, target, text,
                                                     not_before)
        if copy_id is None:
            print(f"↩️ [RETRACT] no copy of that payment found in "
                  f"{chat_name(target)} within {RETRACT_SCAN_LIMIT} messages",
                  flush=True)
            continue
        found.append((target, copy_id, amount, entity))
    if found:
        print(f"↩️ [RETRACT] recovered {amount:,.2f} from the group history "
              "(not in memory - forwarded before the last restart)", flush=True)
    return found or None


async def retract_payment(chat_id, message_id, user_id, by_bot=False):
    """Undo a forwarded payment, because its original was reacted to.

    A payment is forwarded and booked within seconds, so undoing it means
    reaching into the target group after the fact: delete the copy, take the
    amount back off Total In.

    The order is deliberate and matches the rest of the ledger. The correction
    is POSTED first, then the books are committed, then the copy is deleted -
    so the figures can never run ahead of what the group can see, and a delete
    that fails still leaves the corrected totals as the newest ones for
    recover_ledgers() to find.

    Returns True if anything was retracted."""
    if chat_id not in RETRACT_SOURCES:
        return False
    if route_paused(chat_id):
        print(f"⏸️ [PAUSED] {chat_name(chat_id)} is out of service - "
              "not retracting.", flush=True)
        return False
    rule_key = resolve_rule_key(chat_id)
    if rule_key is None:
        return False
    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [RETRACT] {user_id} may not retract in {chat_name(chat_id)}",
              flush=True)
        return False
    if not by_bot and was_bot_hearted(rule_key, message_id):
        # The bot's own ❤ coming back as a reaction update: a remembered
        # client's payment that was never forwarded, or an "Is this yours?"
        # that has already been taken back. Nothing to do.
        print(f"↩️ [RETRACT] {message_id} in {chat_name(chat_id)} was hearted by "
              "the bot itself - nothing to retract.", flush=True)
        return False

    # Popped, not read: a second reaction on the same message must do nothing.
    entries = _delivered.pop((rule_key, message_id), None)
    if not entries:
        # Nothing in memory. A redeploy wipes it, so fall back to reading the
        # groups - the messages themselves are the durable record here, exactly
        # as they are for the ledger.
        entries = await retract_from_history(rule_key, message_id)
    if not entries:
        print(f"↩️ [RETRACT] nothing to retract for message {message_id} in "
              f"{chat_name(chat_id)} - no copy found, or never forwarded.",
              flush=True)
        return False

    for target, target_msg_id, amount, entity in entries:
        # An empty ledger is "not loaded yet", NOT "zero". Subtracting from a
        # guess wrote 0.00/0.00 into a live group on 2026-08-03 and made that
        # the newest totals message, which is what recover_ledgers() then reads
        # back. The Bot API handles updates on its own schedule and does not
        # wait for the boot sweep, so this really does happen.
        if target not in _ledger and _active_client is not None:
            await recover_one_ledger(_active_client, target)
        if target not in _ledger:
            print(f"⛔ [RETRACT] {chat_name(target)} books are not loaded - refusing "
                  "to subtract from a figure that is only a guess.", flush=True)
            await notify_admin(
                f"⚠️ Could not retract from {chat_name(target)}: its running totals "
                "are not loaded yet, and subtracting from an assumed zero would "
                "wipe the books.\n\nNothing was changed. Try the reaction again in "
                "a minute.")
            continue

        before = ledger_snapshot(target)
        # Refused rather than clamped, which is what /add -N already does with
        # an overshoot. Clamping would silently invent a figure and then delete
        # the evidence; refusing leaves both the books and the message alone
        # and points at the command that CAN set it outright.
        if amount > before[0]:
            print(f"⛔ [RETRACT] {amount:,.2f} is more than {chat_name(target)} has "
                  f"in Total In ({before[0]:,.2f}) - refusing.", flush=True)
            await send_group(
                target,
                f"⛔ Retracting {amount:,.2f}$ would take Total In below zero.\n\n"
                f"➕ Total In : {before[0]:,.2f}$\n"
                f"➖ Total Out: {before[1]:,.2f}$\n\n"
                "Nothing was changed. Use /set in <amount> to correct it outright.")
            continue
        after = (before[0] - amount, before[1])

        try:
            await send_group(target, retract_text(amount, after))
        except Exception as e:
            # Nothing committed and nothing deleted: the copy stays, and so do
            # the books that match it.
            print(f"❌ [RETRACT] correction NOT posted to {chat_name(target)}: {e} "
                  "- leaving the payment as it was.", flush=True)
            continue

        ledger_commit(target, after, f" (retracted {amount:,.2f} by {user_id})")

        if await delete_forwarded_copy(target, target_msg_id, entity):
            print(f"🗑️ [RETRACT] {amount:,.2f} taken back off {chat_name(target)} "
                  "and the forwarded copy deleted", flush=True)
        elif await mark_retracted_copy(target, target_msg_id, entity):
            await notify_admin(
                f"⚠️ Retracted {amount:,.2f}$ from {chat_name(target)}, but the "
                "forwarded message could not be deleted (Telegram stops a bot "
                "deleting after 48 hours).\n\n"
                "The totals are correct, and a note saying the payment was taken "
                "back is now replied under the old message. Delete it by hand if "
                "you want it gone.")
        else:
            await notify_admin(
                f"⚠️ Retracted {amount:,.2f}$ from {chat_name(target)}, but the "
                "forwarded message could not be deleted.\n\n"
                "The totals are correct - the old message is still sitting there "
                "showing the figures from before. Delete it by hand.")
    if not by_bot:
        try:
            await offer_new_client(chat_id, rule_key, message_id)
        except Exception as e:
            print(f"⚠️ [CLIENTS] offer after a retraction failed: {e}", flush=True)
    return True


# Replied under a forwarded copy that could not be deleted. Deliberately free
# of anything the readers of the group recognise: no "received" and no dollar
# figure (the report and the catch-up sweep would count it as a payment), no
# "adjusted by" (the report reads that as a correction), and no totals block
# (recover_ledgers() would adopt it as the books).
RETRACTED_NOTE = ("↩️ Taken back — this payment no longer counts.\n"
                  "The totals on it are out of date; the newest adjustment "
                  "below it has the right figures.")


async def mark_retracted_copy(target, message_id, entity=None):
    """Say so under a copy that stays, because it could not be deleted.

    Routed the way delete_forwarded_copy() is, for the same reason: an id the
    user account FOUND means nothing to the bot in a basic group, so it replies
    through the account that read it - and only if USERBOT_SEND allows that
    account to post at all. Returns True if the note landed."""
    try:
        if entity is None:
            sent = await send_group(target, RETRACTED_NOTE,
                                    reply_to_message_id=message_id)
            return sent is not None
        if not USERBOT_SEND or _active_client is None or chat_paused(target):
            return False
        await _active_client.send_message(entity, RETRACTED_NOTE, reply_to=message_id)
        return True
    except Exception as e:
        print(f"⚠️ [RETRACT] could not reply under {message_id} in "
              f"{chat_name(target)}: {e}", flush=True)
        return False


async def delete_forwarded_copy(target, message_id, entity=None):
    """Remove the copy, by whichever route can actually address it.

    The bot token is tried first: when the id came from our own send it is
    exactly right, and the bot is the message's author. When the id was instead
    FOUND by the userbot, it is only meaningful alongside the entity it was read
    from - so the user account, holding that entity, is the one that can
    reliably address it. Handing that id to the Bot API instead is what produced
    "message to delete not found".

    Telegram also refuses to let a bot delete a group message over 48 hours old,
    which no amount of routing fixes."""
    try:
        await bot.delete_message(target, message_id)
        return True
    except Exception as e:
        print(f"⚠️ [RETRACT] bot could not delete {message_id} in "
              f"{chat_name(target)}: {e}", flush=True)

    if entity is None or _active_client is None:
        return False
    try:
        await _active_client.delete_messages(entity, [message_id])
        print(f"🗑️ [RETRACT] deleted via the user account instead", flush=True)
        return True
    except Exception as e:
        print(f"⚠️ [RETRACT] the user account could not delete it either: {e}",
              flush=True)
        return False


def mention_alert_text(chat_id, who, user_id, when, text):
    """Who, where, when, and what they actually said.

    The message itself is included because the point is to save a trip back
    into a muted group - a notice that says only "you were mentioned" would
    make you open the thing it is standing in for."""
    stamp = (when.astimezone(LOCAL_TZ).strftime('%I:%M %p - %d %b %Y')
             if when else 'time unknown')
    body = ' '.join((text or '').split())
    if len(body) > 400:
        body = body[:400] + '…'
    return ("🔔 YOU WERE MENTIONED\n\n"
            f"Group: {chat_name(chat_id)}\n"
            f"By: {who}\n"
            f"Their id: {user_id}\n"
            f"At: {stamp}\n\n"
            f"{body}")


async def observe_mentions(chat_id, text, message_id, sent_at,
                           user_id=None, username=None, full_name=None):
    """Privately tell Ethan and Larry when somebody @s them in a watched group.

    Telegram never tells a bot whether a chat is muted - that is a per-user
    setting the API does not expose - so this does not try to detect it. These
    four groups are muted as a matter of course, which is the whole reason the
    DM has to exist.

    Skipped: the bot's own posts, since it tags people on every request and
    reminder; and whoever sent the message, who does not need telling about
    their own. Every mention is sent - unlike the cashout escalations, these
    are separate events rather than repeats of one."""
    if _MENTION_RE is None or not text:
        return
    if chat_id not in MENTION_CHATS or chat_paused(chat_id):
        return
    if BOT_ID is not None and user_id == BOT_ID:
        return
    if not _MENTION_RE.search(text):
        return
    if _is_duplicate(('mention', chat_id, message_id)):
        return                          # both input paths see the same message

    author = (username or '').lower()
    targets = [h for h in MENTION_ALERT_HANDLES if h.lower() != author]
    if not targets:
        return

    who = describe_user(username, full_name)
    print(f"🔔 [MENTION] {who} mentioned someone in {chat_name(chat_id)}", flush=True)
    missed = await dm_handles(
        targets, mention_alert_text(chat_id, who, user_id, sent_at, text))
    if missed:
        # Deliberately not warn_unreachable(): that one says "about an overdue
        # cashout", which this is not, and a mention is not worth waking the
        # admin a second time over.
        print(f"❌ [MENTION] could not DM: {', '.join('@' + h for h in missed)}",
              flush=True)


# ---------------------------------------------------------------------------
# Bot API handlers (unchanged behaviour, async syntax)
# ---------------------------------------------------------------------------

@bot.message_handler(commands=['start'])
async def start(message):
    if message.chat.id in LEDGER_ADMINS:
        await bot.reply_to(message, 'Bot is running. Use /help to see all commands.')


@bot.message_handler(commands=['status'])
async def status(message):
    if message.chat.id in LEDGER_ADMINS:
        paused = sorted(t for t in IDLE_ALERT_CHATS if _idle_slot(t)['paused'])
        prompts = ('off in ' + ', '.join(str(t) for t in paused)) if paused else 'on'
        open_requests = sum(len(q) for q in _pending_cashouts.values())
        # First line when it is off, not buried at the bottom. Somebody reading
        # /status during an incident needs to know the flow is out of service
        # before they read anything else - the counts below all look normal
        # while nothing is actually being forwarded.
        heading = ('⏸️ CASHOUT FORWARDING IS STOPPED - /cashout on to start it\n\n'
                   if _cashout_stopped else '')
        # Same reasoning as the line above, and the same trap: with a group out
        # of service every count below still looks perfectly normal while
        # nothing whatsoever is happening in it.
        if PAUSED_CHAT_IDS:
            heading += ('⏸️ OUT OF SERVICE: '
                        + ', '.join(chat_name(c) for c in PAUSED_CHAT_IDS)
                        + ' - /group on to put them back\n\n')
        txt = (f"{heading}Bot Online\nGroups: {len(FORWARD_RULES)}\n"
               f"Forwarded: {forwarded_count}\nUptime: {get_uptime()}\n"
               f"Userbot: {userbot_status}\n"
               f"Payment prompts: {prompts}\n"
               f"Cashout flow: {'STOPPED' if _cashout_stopped else 'running'}\n"
               f"Cashouts awaiting /out: {open_requests}")
        await bot.reply_to(message, txt)


TELEGRAM_MESSAGE_LIMIT = 4096


def split_message(text, limit=TELEGRAM_MESSAGE_LIMIT):
    """Parts no longer than `limit`, broken at blank lines where possible,
    then at line ends, and only as a last resort mid-line."""
    parts, current = [], ''
    for block in text.split('\n\n'):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            parts.append(current)
        current = ''
        for line in block.split('\n'):
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) <= limit:
                current = candidate
                continue
            if current:
                parts.append(current)
            while len(line) > limit:
                parts.append(line[:limit])
                line = line[limit:]
            current = line
    if current:
        parts.append(current)
    return parts


@bot.message_handler(commands=['help'])
async def help_command(message):
    """Private-chat command reference. Values come from the live config so this
    cannot drift out of date when an env var changes."""
    if message.chat.id not in LEDGER_ADMINS:
        return

    groups = ' or '.join(IDLE_NAMES[t] for t in sorted(IDLE_ALERT_CHATS))
    # Telegram refuses anything over 4096 characters outright - the whole
    # reply, not the tail - and the list outgrew that, so it goes in parts.
    for part in split_message(
        "📖 COMMANDS\n"
        "\n"
        f"LEDGER — type these inside {groups}\n"
        "\n"
        "/add 500 — adds 500.00$ to Total In\n"
        "/out 100 — adds 100.00$ to Total Out\n"
        "/add -100 — takes 100.00$ back off Total In\n"
        "/out -50 — takes 50.00$ back off Total Out\n"
        "(the space is optional: /add-100 works too)\n"
        "/set in 800 — sets Total In to 800.00$\n"
        "/set out 300 — sets Total Out to 300.00$\n"
        "\n"
        "TIDYING UP — in a group, reply to the message\n"
        "\n"
        "/del — deletes it, whoever sent it, including\n"
        "another bot. The /del itself goes too.\n"
        "/edit <new text> — rewrites it. This bot's own\n"
        "messages only; Telegram lets no account edit\n"
        "another's.\n"
        "\n"
        "TIDYING UP — here in private, for a group you\n"
        "are not in\n"
        "\n"
        "/del rev — lists the last few messages there,\n"
        "numbered, whoever sent them\n"
        "/del rev 2 — removes number 2 from that list\n"
        "/edit rev 1 <new text> — rewrites number 1\n"
        "The list goes stale after 10 minutes. Needs the\n"
        "user account, which is the only thing that can\n"
        "read a group's history.\n"
        "\n"
        "A message carrying BOTH totals is refused —\n"
        "the books are rebuilt from the newest of those\n"
        "after every deploy. Add force to override.\n"
        "\n"
        "UNDOING A PAYMENT — in Chime Rev, MH X LARRY GROUP 2\n"
        "or MH x LARRY VENMO\n"
        "\n"
        "React to the payment, or reply /undo to it where a\n"
        "reaction will not stick. Its copy is deleted and the\n"
        "amount comes back off Total In.\n"
        "\n"
        "YOUR CLIENTS — here in private\n"
        "\n"
        "/clients — who is hearted automatically and who you\n"
        "are asked about\n"
        "/client auto Ryan T — never forwarded, ❤ placed for you\n"
        "/client ask Jonathan G — forwarded, you are asked\n"
        "/client remove Ryan T — forget a name\n"
        "\n"
        "/tally — each route, source vs their side, counted from\n"
        "the crew's last /clear\n"
        "/tally piccaso — one route\n"
        "\n"
        "Crew commands (/add, /clear… not /out) typed in a\n"
        "source group are reported to you here.\n"
        "\n"
        "PAYMENT PROMPTS — here in private, or silently in a group\n"
        "\n"
        "/pause — stops prompts in both groups\n"
        "/pause gaffer — stops them in CHIME GAFFER only\n"
        "/pause piccaso — stops them in CHIME PICCASO only\n"
        "/resume — starts them again, same three forms\n"
        "\n"
        "TAKING A GROUP OUT OF SERVICE — here in private\n"
        "\n"
        "/group — what is running and what is not\n"
        "/group off piccaso — stops EVERYTHING for that route\n"
        "/group on piccaso — puts it back, working as before\n"
        "\n"
        "Out of service means out of service: nothing is\n"
        "forwarded, chased, booked or answered there, and\n"
        "nothing about it reaches you or the crew. It lasts\n"
        "through a redeploy, and coming back never replays\n"
        "the time it was off. Names: "
        + ', '.join(sorted(set(GROUP_ALIASES))) + "\n"
        "\n"
        "REPORTS\n"
        "\n"
        f"A workbook lands here every day at {REPORT_AT} Nepal\n"
        "time, covering the whole day just finished. If a\n"
        "cashout is still unanswered it waits for the /out,\n"
        f"up to {REPORT_WAIT_MINUTES} min.\n"
        "/report — today so far, as a workbook, privately\n"
        "/report yesterday — the day before\n"
        "/report 2026-08-05 — any past day\n"
        "/report 24h — typed in CHIME PICCASO or CHIME\n"
        "GAFFER, posts THAT group's own figures in the\n"
        "group for everyone there to read. 6h, 3d, any\n"
        "span. It shows that group's money only — never\n"
        "the other group, the crew, or the gap.\n"
        "\n"
        "EMERGENCY STOP — from here, or from any cashout group\n"
        "\n"
        "/cashout off — stops the whole cashout flow: nothing\n"
        "forwarded, nothing chased, no totals moved. Open\n"
        "requests are kept, not cancelled.\n"
        "/cashout on — starts it again\n"
        "/cashout — says which it currently is\n"
        "Nothing is ever posted in a group — the switch is\n"
        "private to you and Larry. It survives a redeploy,\n"
        "and anything real that arrives while stopped is\n"
        "sent to you both.\n"
        "\n"
        "CASHOUTS — automatic, nothing to type\n"
        "\n"
        f"A \"{CASHOUT_KEYWORD}\" in CHIME PICCASO or CHIME GAFFER is\n"
        "posted to its group with the crew tagged.\n"
        f"No /out and the crew are tagged again at\n"
        f"{_ladder_text()} min, with Ethan and Larry getting a\n"
        "private warning on the first one.\n"
        f"Nobody acknowledges it by {CASHOUT_CREW_DM_MINUTES} min and the crew\n"
        "get a private warning too — deleted again as\n"
        "soon as the /out lands. The request stays open.\n"
        "If the CREW react, the group is not chased\n"
        f"again — Larry hears {CASHOUT_SEEN_DM_MINUTES} min later if there is\n"
        "still no /out, and the crew get no DM at all.\n"
        "A /out paying a different figure than the\n"
        "request asked for is DMed to Larry at once.\n"
        "A /out EDITED onto a message counts the same\n"
        f"as one typed fresh; problems wait {CASHOUT_ISSUE_DELAY_SECONDS}s first,\n"
        "in case the edit is on its way.\n"
        "Their /out reply goes back to the chime group, its\n"
        "amount is added to that group's Total Out, and the\n"
        "original request there gets a ❤.\n"
        "A /out with nothing pending is ignored.\n"
        "\n"
        # Only while a handling group really is shared - dormant since
        # 2026-12-18, when venmo became piccaso only.
        + (("MH x LARRY VENMO answers BOTH venmo groups. Each\n"
            "/out goes back only to the group that asked. One\n"
            "that could belong to either is held until it is\n"
            "sent as a reply to its request, and an admin /out\n"
            "there with nothing open is not relayed.\n"
            "\n") if any(shared_handling(h) for h in _CASHOUT_HANDLERS) else "")
        + "INFO\n"
        "\n"
        "/status — bot state, userbot, paused groups, and\n"
        "whether the cashout flow is stopped\n"
        "/ping — quick alive check\n"
        "/test — full check: bot, userbot, every route and\n"
        "when it last took a payment. Posts nothing in any group\n"
        "/help — this list\n"
        "\n"
        "GOOD TO KNOW\n"
        "\n"
        "Only Ethan and Larry can use any of these.\n"
        "Payments add to Total In on their own.\n"
        "A payment also lifts a pause by itself.\n"
        f"Milestones fire every {MILESTONE_IN_STEP:,}$ in "
        f"and every {MILESTONE_OUT_STEP:,}$ out.\n"
        f"Prompts ask the group after {_humanise(IDLE_ALERT_MINUTES)} "
        "without a payment.\n"
        + (f"They stop once it has been quiet {_humanise(IDLE_STOP_MINUTES)}.\n"
           if IDLE_STOP_MINUTES else "") +
        "\n"
        "In a group, /pause and /resume post nothing at all — check /status."
        + (("\n\nOUT OF SERVICE: "
            + ', '.join(chat_name(c) for c in PAUSED_CHAT_IDS)
            + "\nThe bot does nothing at all in those groups —\n"
              "no forwarding, no cashouts, no prompts, no replies.")
           if PAUSED_CHAT_IDS else "")):
        await send_group(message.chat.id, part)


def test_report_text(problems):
    """The /test reply. Reads state only - posts nothing, books nothing."""
    listening = str(userbot_status).startswith('listening')
    lines = ["🧪 TEST", "",
             f"✅ Bot: online (up {get_uptime()})",
             f"{'✅' if listening else '❌'} Userbot: {userbot_status}",
             "", "ROUTES"]
    now = datetime.now(timezone.utc)
    for source, targets in FORWARD_RULES.items():
        for target in targets:
            route = f"{chat_name(source)} → {chat_name(target)}"
            if route_paused(source) or route_paused(target):
                lines.append(f"⏸ {route}: out of service")
                continue
            lines.append(f"✅ {route}")
            last = _last_payment.get(target)
            if last is None:
                seen = f"no payment since the restart {get_uptime()} ago"
            else:
                minutes = (now - last).total_seconds() // 60
                seen = ("last payment just now" if minutes < 1
                        else f"last payment {_humanise(minutes)} ago")
            sent = _idle_slot(target)['sent'] if target in IDLE_ALERT_CHATS else 0
            if sent:
                seen += f" (idle prompt #{sent})"
            lines.append(f"   {seen}")
    lines.append("")
    if problems:
        lines.append("❌ Problems:")
        lines.extend(f"• {p}" for p in problems)
    else:
        lines.append("✅ Admin in all handling groups")
    lines.append(f"Cashout flow: {'⏸ STOPPED' if _cashout_stopped else 'running'}")
    return '\n'.join(lines)


# The filter, not an early return: a /test typed anywhere else must fall through
# to the handlers that saw it before this command existed.
@bot.message_handler(commands=['test'],
                     func=lambda m: m.chat.id in LEDGER_ADMINS)
async def test_command(message):
    """A health report for Ethan and Larry, in private. Checks, never posts."""
    problems = await health_problems() if BOT_ID is not None else []
    await bot.reply_to(message, test_report_text(problems))


@bot.message_handler(commands=['ping'])
async def ping(message):
    if message.chat.id in LEDGER_ADMINS:
        await bot.reply_to(message, 'Pong! Bot is alive.')


@bot.message_handler(commands=['add', 'out'])
async def ledger_command(message):
    """/add <amount> and /out <amount>, target groups only, Ethan and Larry only."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)

    # Nothing at all in a paused group, not even a refusal. A refusal is a
    # reply, and a reply says the bot is still listening in a group it is
    # meant to read as absent from. Every command still works from a DM and
    # from the groups that are in service.
    if chat_paused(chat_id):
        return

    # A /out typed in a handling group may be answering a cashout request, and
    # telebot routes commands here rather than to forward_text. This has to run
    # before the guard below, which would otherwise drop it. It does nothing
    # unless a request we forwarded is actually open in that chat.
    await cashout_from_bot_api(message)

    # Silent in source groups and DMs, so the source side cannot reach the books.
    # LEDGER_CHATS rather than TARGET_CHATS: a group that stopped receiving
    # forwards still keeps its books, and they are still Ethan's and Larry's to
    # correct.
    if chat_id not in LEDGER_CHATS:
        return

    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [LEDGER] {user_id} denied in {chat_id}", flush=True)
        await bot.reply_to(message, "⛔ Not permitted. Only Ethan and Larry can "
                                    "change the totals.")
        return

    name = _CMD_NAME_RE.match(message.text)
    command = name.group(1).lower() if name else ''
    match = _CMD_AMOUNT_RE.match(message.text)
    amount = _to_float(match.group(2)) if match else None
    if amount is None or amount == 0:
        await bot.reply_to(message, f"Usage: /{command} <amount>\n"
                                    f"Example: /{command} 100\n"
                                    f"         /{command} -100  (takes it back off)")
        return
    if match.group(1) == '-':
        amount = -amount

    before = ledger_snapshot(chat_id)
    column = 'Total In' if command == 'add' else 'Total Out'
    if command == 'add':
        after = (before[0] + amount, before[1])
    else:
        after = (before[0], before[1] + amount)

    # A correction that overshoots is a typo, not an instruction. Refuse it
    # rather than publish a negative total, which would then be carried into
    # every forwarded notification by rewrite_totals().
    if after[0] < 0 or after[1] < 0:
        print(f"⛔ [LEDGER] /{command} {amount:,.2f} by {user_id} would take "
              f"{column} below zero in {chat_id}", flush=True)
        await bot.reply_to(message,
                           f"⛔ That would take {column} below zero.\n\n"
                           f"➕ Total In : {before[0]:,.2f}$\n"
                           f"➖ Total Out: {before[1]:,.2f}$\n\n"
                           f"Use /set {'in' if command == 'add' else 'out'} "
                           "<amount> to set it outright.")
        return

    if amount < 0:
        heading = f"✏️ {column} adjusted by {amount:,.2f}$"
    elif command == 'add':
        heading = f"💰 Deposit = +{amount:,.2f}$"
    else:
        heading = f"📤 Out = -{amount:,.2f}$"

    try:
        await send_group(chat_id,
                               f"{heading}\n\n"
                               f"📊 Group Total:\n"
                               f"➕ Total In : {after[0]:,.2f}$\n"
                               f"➖ Total Out: {after[1]:,.2f}$")
    except Exception as e:
        print(f"❌ [LEDGER] /{command} NOT applied, send failed: {e}", flush=True)
        return

    ledger_commit(chat_id, after, f" (/{command} {amount:,.2f} by {user_id})")
    await check_milestones(chat_id, before, after)


@bot.message_handler(func=lambda m: bool(getattr(m, 'text', None))
                     and bool(_JOINED_LEDGER_RE.match(m.text)))
async def ledger_joined_command(message):
    """"/add-100" and "/out-50", written without the space.

    Telegram reads the command as the word right after the slash, so these
    arrive as the commands "add-100" and "out-50" and never reach the handler
    above. Same code, just reached a different way. Registered ahead of the
    catch-all text handler, which telebot would otherwise hand them to."""
    await ledger_command(message)


@bot.message_handler(commands=['pause', 'resume'])
async def idle_pause_command(message):
    """/pause and /resume the payment prompts, per group.

    For when the hold-up is on your side and asking the group whether they have
    a problem would be the wrong message."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)
    command = message.text.lstrip('/').split('@')[0].split()[0].lower()
    pausing = command == 'pause'

    # ---- private chat: name a group or hit both, and get a reply ----
    if chat_id in LEDGER_ADMINS:
        if user_id not in LEDGER_ADMINS:
            return
        parts = message.text.split()
        argument = parts[1].lower() if len(parts) > 1 else ''
        if not argument:
            targets = sorted(IDLE_ALERT_CHATS)
        elif argument in IDLE_ALIASES:
            targets = [IDLE_ALIASES[argument]]
        else:
            await bot.reply_to(message,
                               f"Usage: /{command}          (both groups)\n"
                               f"       /{command} gaffer   (CHIME GAFFER only)\n"
                               f"       /{command} piccaso  (CHIME PICCASO only)")
            return

        # A group that is out of service has no payment prompts to pause or
        # resume. Saying so is better than appearing to act on it - the reply
        # is where somebody would otherwise read a silent no-op as a yes.
        blocked = [t for t in targets if chat_paused(t)]
        targets = [t for t in targets if not chat_paused(t)]
        if blocked:
            await bot.reply_to(message, "⏸️ Out of service: " + ', '.join(
                IDLE_NAMES.get(t, str(t)) for t in blocked)
                + "\n\nPayment prompts there are off with everything else "
                  "until the group is back.")
        if not targets:
            return

        for target in targets:
            set_idle_paused(target, pausing)
        names = ', '.join(IDLE_NAMES.get(t, str(t)) for t in targets)
        print(f"{'🔇' if pausing else '🔔'} [IDLE] {names} "
              f"{'paused' if pausing else 'resumed'} by {user_id} via DM", flush=True)

        if pausing:
            await bot.reply_to(message,
                               f"🔇 Paused: {names}\n\n"
                               "Nothing will be posted in those groups.\n"
                               "Send /resume when you want them back.")
        else:
            await bot.reply_to(message,
                               f"🔔 Resumed: {names}\n\n"
                               f"Next prompt after {_humanise(IDLE_ALERT_MINUTES)} "
                               "of silence.")
        return

    # ---- inside a target group: deliberately SILENT ----
    # Pausing usually means the hold-up is on our side, and announcing it would
    # be exactly the wrong message. Check the state with /status.
    if chat_id not in IDLE_ALERT_CHATS or chat_paused(chat_id):
        return

    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [IDLE] pause/resume by {user_id} denied in {chat_id}", flush=True)
        await bot.reply_to(message, "⛔ Not permitted. Only Ethan and Larry can "
                                    "change this.")
        return

    set_idle_paused(chat_id, pausing)
    print(f"{'🔇' if pausing else '🔔'} [IDLE] {chat_id} "
          f"{'paused' if pausing else 'resumed'} by {user_id}", flush=True)


@bot.message_handler(commands=['cashout'])
async def cashout_switch_command(message):
    """/cashout off - stop the whole cashout flow. /cashout on - start it again.

    Bare /cashout reports the state. Ethan and Larry only, from a DM or from any
    of the cashout groups, because when this is needed it is needed from
    whatever chat is already open."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)

    in_dm = chat_id in LEDGER_ADMINS
    in_cashout_chat = (_canonical(chat_id, CASHOUT_ROUTES) is not None
                       or _canonical(chat_id, _CASHOUT_HANDLERS) is not None)
    if not (in_dm or in_cashout_chat):
        return

    # Silent in a paused group, like every other command there. The switch is
    # still reachable from a DM and from the cashout groups still in service,
    # which is what it was written for.
    if chat_paused(chat_id):
        return

    # Every answer this command gives is private. Typed in a group, replying
    # there would put the switch in front of the crew - which is the one thing
    # it must never do, and the reason a refusal is silent there too rather than
    # announcing that a kill switch exists.
    async def answer(text):
        if in_dm:
            await bot.reply_to(message, text)
        else:
            try:
                await send_group(user_id, text)
            except Exception as e:
                print(f"⚠️ [SWITCH] could not confirm privately to {user_id}: {e}",
                      flush=True)

    if user_id not in LEDGER_ADMINS:
        # Logged, never answered. In a group a refusal would announce that a
        # kill switch exists, to exactly the people it is kept from; and the
        # only private chats this command is accepted in are Ethan's and
        # Larry's, so there is nobody else here to answer.
        print(f"⛔ [SWITCH] /cashout by {user_id} denied in {chat_id}", flush=True)
        return

    parts = (message.text or '').split()
    argument = parts[1].lower() if len(parts) > 1 else ''
    who = f"@{getattr(message.from_user, 'username', None) or user_id}"

    if argument in ('off', 'stop'):
        if _cashout_stopped:
            await answer("⏸️ Already stopped. /cashout on to start it.")
            return
        failed = await set_cashout_stopped(True, who)
        open_now = sum(len(q) for q in _pending_cashouts.values())
        # The private message IS the durable record, so failing to deliver it
        # means the stop will not survive the next deploy. Say so plainly.
        warning = ('\n\n⚠️ Could not reach ' + ', '.join(f'@{h}' for h in failed)
                   + ', so this will NOT survive a redeploy. Check /cashout again '
                     'after the next deploy.') if failed else ''
        await answer(
            "⏸️ Cashout forwarding STOPPED.\n\n"
            "No requests forwarded, nothing chased, no totals moved.\n"
            "Nothing has been posted in any group.\n"
            f"{open_now} request(s) already open are kept, not cancelled.\n\n"
            "Anything real that arrives while stopped is sent to you and Larry "
            "instead of being dropped.\n\n"
            "Send /cashout on to start it again." + warning)
        return

    if argument in ('on', 'start'):
        if not _cashout_stopped:
            await answer("▶️ Already running.")
            return
        failed = await set_cashout_stopped(False, who)
        open_now = sum(len(q) for q in _pending_cashouts.values())
        await answer(
            "▶️ Cashout forwarding RESUMED.\n\n"
            "Nothing was posted in any group.\n\n"
            f"{open_now} request(s) still open; chasing continues from here.\n\n"
            "Anything that arrived while it was stopped was NOT queued - if you "
            "were told about one, it still needs handling by hand.")
        return

    open_now = sum(len(q) for q in _pending_cashouts.values())
    if _cashout_stopped:
        await answer(
            "⏸️ Cashout forwarding is STOPPED"
            f"{f' (by {_cashout_stopped_by})' if _cashout_stopped_by else ''}.\n\n"
            f"{open_now} request(s) held open.\n\n"
            "Send /cashout on to start it again.")
    else:
        await answer(
            "▶️ Cashout forwarding is running normally.\n\n"
            f"{open_now} request(s) open.\n\n"
            "Send /cashout off to stop everything.")


@bot.message_handler(commands=['group', 'groups'])
async def group_switch_command(message):
    """/group off piccaso - take a route out of service. /group on - put it back.

    Bare /group reports what is in service and what is not. Ethan and Larry
    only, from a private chat or from any group still in service.

    Naming either end takes the WHOLE route: the chime group, the handling
    group and the payment direction between them. Half a route running is the
    failure this is meant to prevent, and it would be far too easy to create
    from a phone by naming one group and assuming the other followed.

    A group that is out of service ignores everything, this command included -
    so it is put back from a private chat, which is where it is worked from
    anyway."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)

    in_dm = chat_id in LEDGER_ADMINS
    if not (in_dm or _canonical(chat_id, CASHOUT_ROUTES) is not None
            or _canonical(chat_id, _CASHOUT_HANDLERS) is not None):
        return
    if chat_paused(chat_id):
        return

    # Private, for the same reason the kill switch is: which groups the bot is
    # working is not the crew's business, and a refusal in a group would tell
    # them the switch exists.
    async def answer(text):
        if in_dm:
            await bot.reply_to(message, text)
        else:
            try:
                await send_group(user_id, text)
            except Exception as e:
                print(f"⚠️ [PAUSED] could not confirm privately to {user_id}: {e}",
                      flush=True)

    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [PAUSED] /group by {user_id} denied in {chat_id}", flush=True)
        return

    parts = (message.text or '').split()
    action = parts[1].lower() if len(parts) > 1 else ''
    argument = ' '.join(parts[2:]).strip() if len(parts) > 2 else ''
    who = f"@{getattr(message.from_user, 'username', None) or user_id}"

    if action not in ('off', 'stop', 'on', 'start'):
        await answer(f"{group_switch_state_text()}\n\n"
                     "/group off piccaso — take that route out of service\n"
                     "/group on piccaso — put it back\n"
                     "/group off — everything currently running\n"
                     "/group on — everything currently out of service\n\n"
                     "Names: " + ', '.join(sorted(set(GROUP_ALIASES))) + "\n"
                     "Naming either end takes the whole route with it.")
        return

    pausing = action in ('off', 'stop')

    if argument:
        chats = resolve_group(argument)
        if chats is None:
            await answer(f"❓ I do not know a group called {argument!r}.\n\n"
                         "Try: " + ', '.join(sorted(set(GROUP_ALIASES)))
                         + "\nOr give the chat id.")
            return
    else:
        # No name given: every group on the other side of the switch. Spelled
        # out in the confirmation, because "everything" typed on a phone should
        # never leave somebody guessing which groups just moved.
        chats = {c for c in _known_groups() if chat_paused(c) is not pausing}

    # The whole route moves, not just the end that was named, and only the
    # groups this actually changes are reported as changed.
    changing = {member for c in chats for member in route_members(c)
                if chat_paused(member) is not pausing}
    if not changing:
        await answer("Nothing to do — that is already the state.\n\n"
                     + group_switch_state_text())
        return

    touched = _with_variants(changing)
    open_now = sum(len(queue) for handling, queue in _pending_cashouts.items()
                   if handling in touched)
    failed = await set_groups_paused(changing, pausing, who)
    names = ', '.join(chat_name(c) for c in sorted(changing,
                                                   key=lambda c: chat_name(c)))

    # The private message IS the durable record, exactly as it is for the kill
    # switch, so failing to deliver it means this will not survive a redeploy.
    warning = ('\n\n⚠️ Could not reach ' + ', '.join(f'@{h}' for h in failed)
               + ', so this will NOT survive a redeploy. Send /group again '
                 'after the next deploy to check.') if failed else ''

    if pausing:
        await answer(
            f"⏸️ OUT OF SERVICE: {names}\n\n"
            "Nothing forwarded, no cashout opened, answered or chased, no "
            "totals moved, no prompts, no reply to anything typed there.\n"
            "Nothing was posted in any group, and nobody else was told.\n"
            f"{open_now} request(s) already open there are kept, not "
            "cancelled.\n\n"
            "Anything that happens there while it is out of service reaches "
            "NOBODY — that is what being out of service means.\n\n"
            f"Send /group on {argument or ''}".rstrip() + " to put it back."
            + warning)
    else:
        await answer(
            f"▶️ BACK IN SERVICE: {names}\n\n"
            "Working exactly as before — same routes, same crew, same ladder, "
            "same books.\n"
            "Nothing was posted in any group.\n\n"
            "The time they were out of service is NOT replayed: nothing from "
            "that window will be forwarded or booked, now or on the next "
            "deploy." + warning)


@bot.message_handler(commands=['set'])
async def ledger_set_command(message):
    """/set in <amount> or /set out <amount> - overwrite a column outright.

    This is the correction route: /add and /out can only increase a column, so a
    figure that has gone wrong needs to be set directly."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)

    if chat_paused(chat_id):
        return

    if chat_id not in LEDGER_CHATS:
        return

    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [LEDGER] /set by {user_id} denied in {chat_id}", flush=True)
        await bot.reply_to(message, "⛔ Not permitted. Only Ethan and Larry can "
                                    "change the totals.")
        return

    match = _SET_RE.match(message.text)
    amount = _to_float(match.group(2)) if match else None
    if amount is None or amount < 0:
        await bot.reply_to(message, "Usage: /set in <amount>   or   /set out <amount>\n"
                                    "Example: /set in 800")
        return

    column = match.group(1).lower()
    before = ledger_snapshot(chat_id)
    after = (amount, before[1]) if column == 'in' else (before[0], amount)

    try:
        await send_group(chat_id,
                               f"✏️ Corrected: Total {'In' if column == 'in' else 'Out'} "
                               f"set to {amount:,.2f}$\n\n"
                               f"📊 Group Total:\n"
                               f"➕ Total In : {after[0]:,.2f}$\n"
                               f"➖ Total Out: {after[1]:,.2f}$")
    except Exception as e:
        print(f"❌ [LEDGER] /set NOT applied, send failed: {e}", flush=True)
        return

    ledger_commit(chat_id, after, f" (/set {column} {amount:,.2f} by {user_id})")
    await check_milestones(chat_id, before, after)


async def cashout_from_bot_api(message, is_edit=False):
    """Bot API side of observe_cashout.

    Telethon normally sees these first and the dedup key discards this copy, but
    it keeps the cashout flow alive if the userbot is down.

    Media carries its words in .caption and leaves .text empty, so the fallback
    is what lets a /out written on a screenshot be read at all. Only
    cashout_caption() below reaches here with one, and only when it holds a
    /out - see is_caption_out()."""
    reply = getattr(message, 'reply_to_message', None)
    sent_at = (datetime.fromtimestamp(message.date, tz=timezone.utc)
               if getattr(message, 'date', None) else None)
    text = getattr(message, 'text', None) or getattr(message, 'caption', None)
    sender = getattr(message, 'from_user', None)
    note_person(message.chat.id, sender)
    full_name = ' '.join(part for part in (getattr(sender, 'first_name', None),
                                           getattr(sender, 'last_name', None)) if part)
    await observe_cashout(message.chat.id, text, message.message_id, sent_at,
                          getattr(sender, 'id', None),
                          getattr(sender, 'username', None),
                          getattr(reply, 'message_id', None),
                          full_name or None,
                          has_media=getattr(message, 'content_type', 'text') != 'text',
                          is_edit=is_edit,
                          media_group_id=getattr(message, 'media_group_id', None))

    # Every Bot API handler that can carry a mention already routes through
    # here, so this is the one place it has to be called from. Kept after the
    # cashout work: a mention never changes what a message means, and the
    # money side goes first.
    await observe_mentions(message.chat.id, text, message.message_id, sent_at,
                           getattr(sender, 'id', None),
                           getattr(sender, 'username', None), full_name or None)


# How many recent messages /del lists from a private chat, and how long that
# listing stays good for. Short-lived on purpose: it is a numbered menu, and a
# stale menu is how somebody deletes the wrong thing.
DEL_LIST_LIMIT = int(os.getenv('DEL_LIST_LIMIT', '8'))
DEL_LIST_TTL_SECONDS = int(os.getenv('DEL_LIST_TTL_SECONDS', '600'))

# user id -> what they were last shown. Per user, so the two of them working at
# once cannot pick out of each other's list.
_del_listings = {}


def _one_group(argument):
    """One chat id from a name typed by a person, or None.

    NOT resolve_group(), which deliberately returns the whole route - naming
    either end of a pause takes both, because half a paused route is the shape
    of trouble it exists to prevent. Deleting is the opposite: it must land on
    exactly the group named and nowhere else."""
    argument = (argument or '').strip().lower().lstrip('@')
    if not argument:
        return None
    named = GROUP_ALIASES.get(argument)
    if named is not None:
        return named
    try:
        named = int(argument)
    except ValueError:
        return None
    return named if named in _known_groups() else None


def _preview_of(msg):
    """One line standing in for a message in the menu."""
    text = (getattr(msg, 'raw_text', None) or getattr(msg, 'message', None)
            or getattr(msg, 'caption', None) or '')
    body = ' '.join(text.split())
    if not body:
        return '[media]' if getattr(msg, 'media', None) else '[no text]'
    return body[:58] + ('…' if len(body) > 58 else '')


async def list_recent(chat_id, client):
    """The last few messages in a group, whoever sent them.

    Everyone's, not just the bot's: the crew's messages are exactly what needs
    clearing and the bot cannot see them any other way from a private chat.
    Read through the userbot, because the Bot API cannot fetch history at all -
    which is also why this stops working the moment that session dies."""
    entity = await _resolve_one(client, chat_id)
    if entity is None:
        return None
    items = []
    async for msg in client.iter_messages(entity, limit=DEL_LIST_LIMIT):
        text = (getattr(msg, 'raw_text', None) or getattr(msg, 'message', None) or '')
        items.append({
            'id': msg.id,
            'who': 'the bot' if _report_is_ours(msg) else _report_sender(msg),
            'at': msg.date,
            'preview': _preview_of(msg),
            'ledger': _carries_ledger(text),
        })
    return items


def del_listing_text(chat_id, items):
    lines = [f"Last {len(items)} in {chat_name(chat_id)}:", ""]
    for index, item in enumerate(items, 1):
        stamp = item['at'].astimezone(LOCAL_TZ).strftime('%I:%M %p')
        mark = "  ⚠️ carries the totals" if item['ledger'] else ""
        lines.append(f"{index}. [{item['who']}] {stamp}")
        lines.append(f"   {item['preview']}{mark}")
    lines += ["", f"/del {chat_name(chat_id)} <number> to remove one.",
              "The number is this list's, and it goes stale in "
              f"{DEL_LIST_TTL_SECONDS // 60} minutes."]
    return "\n".join(lines)


def _target_text(message):
    """Whatever the replied-to message says, text or caption."""
    return (getattr(message, 'text', None)
            or getattr(message, 'caption', None) or '')


def _carries_ledger(text):
    """Does this message hold BOTH totals?

    Those are not ordinary messages. recover_ledgers() rebuilds each group's
    books after a deploy by reading back the newest one, so deleting it makes
    recovery fall through to an OLDER message and quietly revert the books, and
    rewriting the figures makes recovery adopt whatever was typed. Neither shows
    up until the next redeploy, which is the worst possible moment to find out."""
    total_in, total_out = parse_totals(text)
    return total_in is not None and total_out is not None


# The bot's own mark on an original it undid for /undo. Sits where the admin's
# reaction would have, so _retraction_mark() - and anyone scrolling - can see it.
UNDO_MARK = '👎'


async def _undo_notice(user_id, text):
    """/undo answers in private: the group sees only the result, never a chat."""
    try:
        await bot.send_message(user_id, text)
    except Exception as e:
        print(f"⚠️ [UNDO] could not DM {user_id}: {e}", flush=True)


@bot.message_handler(commands=['undo'])
async def undo_command(message):
    """Reply /undo to a payment: the same as reacting to it.

    Added 2026-09-27. Larry is an anonymous admin in MH x LARRY VENMO, and
    Telegram rejects a reaction made as the group there - it shows for half a
    second and vanishes, and the bot never hears of it. His MESSAGES do arrive,
    and are his again since anonymous attribution. So a reply names the payment
    where a reaction cannot, and retract_payment() does the rest exactly as for
    a reaction: correction posted, books committed, copy deleted.

    The bot then reacts on the original itself. That is the durable mark the
    catch-up sweep reads (see _retraction_mark), so a redeploy cannot bring the
    payment back - the reaction the admin could not place, placed for them.

    Retract sources only, Ethan and Larry only. The command is removed from the
    group and the outcome DMed, so the group is left with the correction alone.
    Anyone else's /undo is ordinary chatter and is left alone entirely."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)
    if chat_id not in RETRACT_SOURCES or route_paused(chat_id):
        return
    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [UNDO] {user_id} may not /undo in {chat_name(chat_id)}", flush=True)
        return

    try:
        await bot.delete_message(chat_id, message.message_id)
    except Exception as e:
        print(f"⚠️ [UNDO] could not remove the /undo in {chat_name(chat_id)}: {e}",
              flush=True)

    target = getattr(message, 'reply_to_message', None)
    if target is None:
        await _undo_notice(user_id, "↩️ Reply /undo to the payment you want taken "
                                    f"back in {chat_name(chat_id)}.")
        return
    amount = parse_received_amount(getattr(target, 'text', None) or '')
    if amount is None:
        await _undo_notice(user_id, f"↩️ Nothing undone in {chat_name(chat_id)}: "
                                    "that message is not a payment.")
        return

    rule_key = resolve_rule_key(chat_id)
    targets = ', '.join(chat_name(t) for t in FORWARD_RULES.get(rule_key, []))
    if not await retract_payment(chat_id, target.message_id, user_id):
        await _undo_notice(
            user_id,
            f"↩️ Nothing undone in {chat_name(chat_id)}: no forwarded copy of that "
            f"{amount:,.2f}$ payment was found in {targets or 'its target'} - it "
            "was already taken back, or never forwarded.")
        return

    try:
        await bot.set_message_reaction(chat_id, target.message_id,
                                       [ReactionTypeEmoji(UNDO_MARK)])
    except Exception as e:
        # Not cosmetic: without a mark the next deploy's sweep may re-send it.
        print(f"⚠️ [UNDO] could not mark the original in {chat_name(chat_id)}: {e}",
              flush=True)
        await notify_admin(
            f"⚠️ /undo took {amount:,.2f}$ back off {targets}, but the bot could "
            f"not react on the original in {chat_name(chat_id)} ({e}).\n\n"
            "React on it by hand if you can - without a reaction there the next "
            "deploy may send that payment again.")
    await _undo_notice(user_id, f"↩️ Undone: {amount:,.2f}$ taken back off "
                                f"{targets}, and the copy removed.")


@bot.message_handler(commands=['del', 'delete', 'edit'])
async def message_command(message):
    """/del and /edit, on any message in any group. Ethan and Larry only.

    Larry is NOT a Telegram administrator in Chime Rev & out no-7, and may not
    be in groups added later, so he cannot remove a message by hand however
    obviously it needs removing. The bot IS an administrator everywhere, so it
    can do it for him - including messages posted by OTHER bots.

    Reply to the message and send `/del`, or `/edit <new text>`.

    Editing is the bot's own messages only, and that is Telegram's limit rather
    than a rule of ours: no account may edit another's message. Deleting has no
    such restriction while the bot holds can_delete_messages."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)

    # Nothing at all in a paused group, not even a refusal - the same silence
    # every other command keeps there.
    if chat_paused(chat_id):
        return

    match = _CMD_NAME_RE.match(message.text or '')
    command = match.group(1).lower() if match else ''
    deleting = command in ('del', 'delete')

    if user_id not in LEDGER_ADMINS:
        print(f"⛔ [MSG] {user_id} denied /{command} in {chat_id}", flush=True)
        await bot.reply_to(message, "⛔ Not permitted. Only Ethan and Larry can "
                                    "remove or rewrite the bot's messages.")
        return

    # A private chat has no message to reply to, and is the only way to reach a
    # group you are not a member of - which is the whole reason this form
    # exists. A DM's chat id IS the sender's id, so this is the private chat.
    if chat_id in LEDGER_ADMINS:
        await message_command_from_dm(message, user_id, deleting)
        return

    target = getattr(message, 'reply_to_message', None)
    if target is None:
        await bot.reply_to(
            message,
            "Reply to the message you want to act on.\n\n"
            "  /del                 delete it (any message, including another bot's)\n"
            "  /edit <new text>     rewrite it (this bot's own messages only)\n\n"
            "Add `force` to /del to remove a message carrying the running totals.")
        return

    rest = (message.text or '').split(None, 1)
    argument = rest[1].strip() if len(rest) > 1 else ''
    forced = deleting and argument.lower() == 'force'

    # The one thing worth refusing outright. See _carries_ledger().
    if _carries_ledger(_target_text(target)) and not forced:
        totals = parse_totals(_target_text(target))
        await bot.reply_to(
            message,
            "⚠️ That message carries the running totals "
            f"({_money(totals[0])} in, {_money(totals[1])} out).\n\n"
            "The books are rebuilt after every deploy by reading the newest "
            "message that carries both. Removing or rewriting this one changes "
            "what this group's books say the next time the bot restarts — not "
            "now, which is what makes it easy to miss.\n\n"
            + ("Use `/del force` if that is what you want.\n\n" if deleting else
               "Use /set to change the books, which posts the new totals "
               "properly.\n\n")
            + "To correct the figures, use /add, /out or /set.")
        return

    if not deleting and not argument:
        await bot.reply_to(message, "Usage: /edit <new text>")
        return

    who = describe_user(getattr(message.from_user, 'username', None),
                        ' '.join(part for part in
                                 (getattr(message.from_user, 'first_name', None),
                                  getattr(message.from_user, 'last_name', None))
                                 if part) or None)

    if deleting:
        try:
            await bot.delete_message(chat_id, target.message_id)
        except Exception as e:
            await bot.reply_to(
                message, f"❌ Could not delete it: {e}\n\n"
                "A bot can only delete another sender's message while it is an "
                "administrator here with permission to delete messages.")
            return
    else:
        # Telegram refuses this for anyone else's message, bot or human, and
        # the error it gives back says nothing useful - so say it plainly.
        if BOT_ID is not None and getattr(
                getattr(target, 'from_user', None), 'id', None) != BOT_ID:
            await bot.reply_to(
                message, "❌ That message was not sent by this bot, so it cannot "
                "be edited — Telegram allows no account to edit another's "
                "message. It can still be deleted with /del.")
            return
        if not await edit_group(chat_id, target.message_id, argument):
            await bot.reply_to(message, "❌ Could not rewrite it — see the log.")
            return

    print(f"🧹 [MSG] {who} {'deleted' if deleting else 'rewrote'} "
          f"{target.message_id} in {chat_name(chat_id)}"
          f"{' (FORCED, carried totals)' if forced else ''}", flush=True)

    # The command itself goes too: the point of this is a group with less in it,
    # and "/del" left behind is one more thing to read.
    try:
        await bot.delete_message(chat_id, message.message_id)
        spoke = False
    except Exception:
        spoke = True

    done = (f"{'🗑️ Deleted' if deleting else '✏️ Rewrote'} a message in "
            f"{chat_name(chat_id)}."
            + (f"\n\n⚠️ It carried the running totals. This group's books will "
               f"read differently after the next deploy — post them again with "
               f"/set if that was not intended." if forced else ""))
    if spoke:
        await bot.reply_to(message, done)
    else:
        missed = await dm_handles([h for h in CASHOUT_ADMIN_HANDLES
                                   if _user_ids.get(h.lower()) == user_id], done)
        if missed:
            await bot.reply_to(message, done)

    if forced:
        await notify_admin(f"⚠️ {who} used /del force in {chat_name(chat_id)} on a "
                           "message carrying the running totals.\n\n"
                           "recover_ledgers() will read an older message after the "
                           "next deploy. Post the correct totals with /set.")


async def message_command_from_dm(message, user_id, deleting):
    """/del and /edit worked from a private chat, against a named group.

    The in-group form needs you to be IN the group. @ethannxxxx is not in any
    of the three handling groups, so for that account the group form does not
    exist - and the bot is the only thing that can reach in there.

    Two steps on purpose. `/del rev` shows a numbered menu of what is actually
    in the group right now; `/del rev 2` removes one of them. Nothing is
    deleted from a number typed blind, and you see whose message it is and
    whether it carries the totals before it goes.

    Read through the userbot, because the Bot API cannot fetch history at all.
    That is also the one dependency worth knowing about: if the Telethon
    session is dead this form of the command dies with it, and it says so
    rather than looking like an empty group."""
    parts = (message.text or '').split()
    argument = parts[1] if len(parts) > 1 else ''
    chat_id = _one_group(argument)
    if chat_id is None:
        await bot.reply_to(
            message,
            f"Usage: /{'del' if deleting else 'edit'} <group>"
            + ("" if deleting else " <number> <new text>") + "\n"
            + ("       /del <group> <number>\n" if deleting else "")
            + "\nGroups: " + ', '.join(sorted(set(GROUP_ALIASES))))
        return

    if chat_paused(chat_id):
        await bot.reply_to(message, f"⏸️ {chat_name(chat_id)} is out of service.")
        return

    client = _active_client
    if client is None:
        await bot.reply_to(
            message,
            "❌ The user account is not connected, and only it can read a "
            "group's history. Nothing can be listed until it is back — "
            "/status says why.")
        return

    # ---- step one: show what is there --------------------------------------
    index = parts[2] if len(parts) > 2 else ''
    if not index.isdigit():
        try:
            items = await list_recent(chat_id, client)
        except Exception as e:
            await bot.reply_to(message, f"❌ Could not read {chat_name(chat_id)}: {e}")
            return
        if not items:
            await bot.reply_to(message, f"Nothing readable in {chat_name(chat_id)}.")
            return
        _del_listings[user_id] = {'chat': chat_id, 'items': items,
                                  'at': datetime.now(timezone.utc)}
        await bot.reply_to(message, del_listing_text(chat_id, items))
        return

    # ---- step two: act on one of them --------------------------------------
    listing = _del_listings.get(user_id)
    if listing is None or listing['chat'] != chat_id:
        await bot.reply_to(message, f"Run /del {argument} first, to see the list.")
        return
    age = (datetime.now(timezone.utc) - listing['at']).total_seconds()
    if age > DEL_LIST_TTL_SECONDS:
        _del_listings.pop(user_id, None)
        await bot.reply_to(message, f"That list is {int(age // 60)} minutes old. "
                                    f"Run /del {argument} again.")
        return

    position = int(index)
    if not 1 <= position <= len(listing['items']):
        await bot.reply_to(message, f"Pick 1 to {len(listing['items'])}.")
        return
    item = listing['items'][position - 1]

    # The id, never the position. A message arriving between the list and the
    # command must not be able to shift what gets deleted.
    rest = parts[3:] if len(parts) > 3 else []
    forced = deleting and rest and rest[0].lower() == 'force'
    if item['ledger'] and not forced:
        await bot.reply_to(
            message,
            f"⚠️ #{position} carries the running totals.\n\n"
            "The books are rebuilt after every deploy from the newest message "
            "that carries both, so removing it changes what this group's books "
            "say the next time the bot restarts.\n\n"
            + (f"/del {argument} {position} force if that is what you want."
               if deleting else "Use /set to change the books instead."))
        return

    if deleting:
        try:
            await bot.delete_message(chat_id, item['id'])
        except Exception as e:
            await bot.reply_to(message, f"❌ Could not delete #{position}: {e}")
            return
    else:
        text = ' '.join(rest)
        if not text:
            await bot.reply_to(message,
                               f"Usage: /edit {argument} {position} <new text>")
            return
        if item['who'] != 'the bot':
            await bot.reply_to(
                message, f"❌ #{position} was sent by {item['who']}, so it cannot "
                "be edited — Telegram allows no account to edit another's "
                f"message. /del {argument} {position} still works.")
            return
        if not await edit_group(chat_id, item['id'], text):
            await bot.reply_to(message, f"❌ Could not rewrite #{position}.")
            return

    # The menu is now wrong by one. Dropping it is safer than renumbering:
    # a stale list is exactly how somebody deletes the wrong thing next.
    _del_listings.pop(user_id, None)
    print(f"🧹 [MSG] {user_id} {'deleted' if deleting else 'rewrote'} "
          f"{item['id']} in {chat_name(chat_id)} from a private chat"
          f"{' (FORCED, carried totals)' if forced else ''}", flush=True)
    await bot.reply_to(
        message,
        f"{'🗑️ Deleted' if deleting else '✏️ Rewrote'} #{position} in "
        f"{chat_name(chat_id)} — [{item['who']}] {item['preview']}"
        + ("\n\n⚠️ It carried the running totals. Post them again with /set."
           if forced else "")
        + f"\n\nRun /del {argument} again for a fresh list.")

    if forced:
        await notify_admin(f"⚠️ /del force was used in {chat_name(chat_id)} on a "
                           "message carrying the running totals.\n\n"
                           "recover_ledgers() will read an older message after the "
                           "next deploy. Post the correct totals with /set.")


@bot.message_reaction_handler(func=lambda r: True)
async def on_request_reaction(reaction):
    """A reaction on a forwarded cashout request buys another timeout.

    Telegram only delivers these to a bot that is an ADMINISTRATOR in the chat,
    which is why run_bot() has to ask for message_reaction explicitly and why
    the bot needs admin rights in the handling groups. A reaction being removed
    is not an answer, so it is ignored. An anonymous admin's reaction carries
    no user - see on_anonymous_reaction()."""
    if not getattr(reaction, 'new_reaction', None):
        return
    user = getattr(reaction, 'user', None)
    if user is None:
        await on_anonymous_reaction(reaction)
        return
    if route_paused(getattr(reaction.chat, 'id', None)):
        return                      # out of service: not even a ❤ or a retraction
    remember_user(user)
    note_person(getattr(reaction.chat, 'id', None), user)
    full_name = ' '.join(part for part in (getattr(user, 'first_name', None),
                                           getattr(user, 'last_name', None)) if part)
    await note_cashout_seen(reaction.chat.id, reaction.message_id,
                            getattr(user, 'id', None), getattr(user, 'username', None),
                            full_name or None)

    # The two cannot collide even though Chime Rev and MH x LARRY VENMO are
    # both handling groups AND retract sources: note_cashout_seen only matches
    # an open cashout request, and retract_payment only a forwarded payment -
    # a request carries no "You received" amount, so it retracts nothing.
    await retract_payment(reaction.chat.id, reaction.message_id,
                          getattr(user, 'id', None))


# ---------------------------------------------------------------------------
# Anonymous admins
# ---------------------------------------------------------------------------
#
# Telegram hides an anonymous admin behind the group itself: a reaction arrives
# with no user and the group as the actor, a message with the group as its
# sender_chat (and GroupAnonymousBot as from_user on the Bot API side). Larry is
# an anonymous admin in MH x LARRY VENMO, so until 2026-09-27 nothing he did
# there reached the bot as him - a retraction that worked in Chime Rev, where he
# is an ordinary member, silently did nothing in venmo, and his /add, /set,
# /out, /del and /edit there were read as nobody's.
#
# The user's rule: Ethan and Larry get the same access through the bot in every
# group, whatever their Telegram standing there. So an anonymous post or
# reaction is attributed to them - but ONLY when every anonymous admin in that
# chat is one of them. If anybody else is anonymous too, it could be theirs,
# and only those two may move the books, so it is refused rather than guessed.
#
# The bot itself is anonymous in Chime Rev, and its own posts come back through
# the userbot credited to the group. Because the bot is not in LEDGER_ADMINS it
# spoils the "every anonymous admin" test there, which is exactly right: the
# bot's own "/out" relay must never be mistaken for Larry typing one.

# How long one admin list is trusted. Short, because a crew member switching
# anonymity on must not inherit Larry's standing for long; non-zero, because
# the bot's own anonymous posts in Chime Rev would otherwise cost a lookup each.
ANON_ADMIN_CACHE_SECONDS = int(os.getenv('ANON_ADMIN_CACHE_SECONDS', '30'))
_anon_admin_cache = {}          # chat id -> (monotonic time, admin id or None)

# What an attributed post is dressed as, so every handler reads it exactly as
# if the account itself had typed it.
_ADMIN_PROFILES = {LARRY_ID: ('Larry', 'Larryyxx'),
                   ETHAN_ID: ('Ethan', 'ethannxxxx')}


def _same_chat(a, b):
    return a is not None and b is not None and (a == b or a in _id_variants(b))


async def anonymous_ledger_admin(chat_id):
    """Which ledger admin an anonymous post or reaction here must be, or None."""
    now = time.monotonic()
    cached = _anon_admin_cache.get(chat_id)
    if cached and now - cached[0] < ANON_ADMIN_CACHE_SECONDS:
        return cached[1]
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except Exception as e:
        # Not cached: the next attempt should ask again rather than inherit
        # a refusal caused by one failed call.
        print(f"⚠️ [ANON] could not list the admins of {chat_name(chat_id)}: {e}",
              flush=True)
        return None
    hidden = [getattr(getattr(m, 'user', None), 'id', None)
              for m in admins or [] if getattr(m, 'is_anonymous', False)]
    who = None
    if hidden and all(uid in LEDGER_ADMINS for uid in hidden):
        who = hidden[0]
    elif hidden:
        print(f"⛔ [ANON] {chat_name(chat_id)} has an anonymous admin other than "
              "Ethan or Larry - anonymous posts there are not attributed.",
              flush=True)
    _anon_admin_cache[chat_id] = (now, who)
    return who


def _admin_user(user_id):
    """A telebot User standing for Ethan or Larry, as if they had typed it."""
    first, username = _ADMIN_PROFILES.get(user_id, (None, None))
    return User(id=user_id, is_bot=False, first_name=first or str(user_id),
                username=username)


async def attribute_anonymous_message(message):
    """Put Ethan or Larry back on a Bot API message an anonymous admin posted.

    Done once, before any handler runs, so every command and every path reads
    the same sender - /add, /set, /out, /del, /edit, /group and the cashout
    flow alike. Returns True when the message was re-attributed."""
    chat = getattr(message, 'chat', None)
    sender_chat = getattr(message, 'sender_chat', None)
    if chat is None or sender_chat is None:
        return False
    if getattr(chat, 'type', None) not in ('group', 'supergroup'):
        return False            # a channel post is the channel, not a person
    if not _same_chat(getattr(sender_chat, 'id', None), chat.id):
        return False            # posted as some other channel: nobody we know
    who = await anonymous_ledger_admin(chat.id)
    if who is None:
        return False
    message.from_user = _admin_user(who)
    message.sender_chat = None
    return True


async def anonymous_telethon_sender(event):
    """The same, for the userbot: Ethan or Larry behind an anonymous post."""
    if not getattr(event, 'is_group', False):
        return None             # broadcast channel posts are always "the channel"
    sender_id = getattr(getattr(event, 'message', None), 'sender_id', None)
    if not _same_chat(sender_id, getattr(event, 'chat_id', None)):
        return None
    who = await anonymous_ledger_admin(event.chat_id)
    return _admin_user(who) if who is not None else None


_process_new_updates_raw = bot.process_new_updates


async def _process_new_updates_attributed(updates):
    """telebot's dispatch, with anonymous admins named first."""
    for update in updates or []:
        for message in (getattr(update, 'message', None),
                        getattr(update, 'edited_message', None)):
            if message is None:
                continue
            try:
                await attribute_anonymous_message(message)
            except Exception as e:
                print(f"⚠️ [ANON] could not attribute a message: {e}", flush=True)
    await _process_new_updates_raw(updates)


bot.process_new_updates = _process_new_updates_attributed


async def on_anonymous_reaction(reaction):
    """A reaction from an anonymous admin: a retraction, if it can be pinned
    on Ethan or Larry. Nothing else - the crew acknowledgement needs a named
    responder, and Ethan and Larry are not responders anyway."""
    chat_id = getattr(getattr(reaction, 'chat', None), 'id', None)
    actor_id = getattr(getattr(reaction, 'actor_chat', None), 'id', None)
    # The group reacting as itself is an anonymous admin. A channel reacting on
    # somebody's behalf is not, and is nobody we could name.
    if not _same_chat(actor_id, chat_id):
        return
    if chat_id not in RETRACT_SOURCES or route_paused(chat_id):
        return
    who = await anonymous_ledger_admin(chat_id)
    if who is None:
        print(f"↩️ [RETRACT] anonymous reaction on {reaction.message_id} in "
              f"{chat_name(chat_id)} - not attributable to Ethan or Larry, "
              "nothing retracted.", flush=True)
        return
    await retract_payment(chat_id, reaction.message_id, who)


# ══════════════════════════ THE DAILY REPORT ══════════════════════════
#
# One workbook a day, built by READING THE GROUPS BACK - never by accumulating
# rows as events happen. Railway wipes the disk on every deploy and there were
# two deploys inside one hour on 2026-08-10, so anything kept in memory or on
# disk would report a fraction of the day and never say which fraction. The
# messages are the durable record here exactly as they are for the ledger, and
# rebuilding from them means any past day can still be produced on demand.
#
# This half of the file READS. It never posts into a group, never moves a
# ledger and never touches an open request: a reporting bug must not be able to
# cost money.

REPORT_ENABLED = os.getenv('REPORT_ENABLED', '1') not in ('0', 'false', 'False')
# Local time. Midnight, so a report covers one whole calendar day.
REPORT_AT = os.getenv('REPORT_AT', '00:00')
# How long midnight will wait for a cashout that is still unanswered. The day is
# not really finished while one is outstanding - the /out belongs to it - but a
# request nobody ever answers must not hold the report for ever.
REPORT_WAIT_MINUTES = int(os.getenv('REPORT_WAIT_MINUTES', '180'))
REPORT_SCAN_LIMIT = int(os.getenv('REPORT_SCAN_LIMIT', '3000'))

# 📤 Out = -200.00$ - what book_cashout_out() posts when it moves Total Out.
_REPORT_OUT_RE = re.compile(r'Out\s*=\s*-?\s*([\d,]+(?:\.\d+)?)\s*\$', re.I)
# ✏️ Total In adjusted by -5.00$ - a retraction, or /add -N by hand.
_REPORT_ADJ_RE = re.compile(
    r'Total\s+(In|Out)\s+adjusted\s+by\s+(-?[\d,]+(?:\.\d+)?)\s*\$', re.I)
# The payer's name off the notification itself.
_REPORT_FROM_RE = re.compile(
    r'You\s+received\s+\$?\s*[\d,]+(?:\.\d+)?\s+from\s+([^\n]+)', re.I)


def report_pairs():
    """The two ends of each route, as one pair.

    A pair is one handling/source group and the chime group it serves - MH X
    LARRY GROUP 2 with CHIME PICCASO, Chime Rev & out no-7 with CHIME GAFFER.
    Payments travel one way and cashouts the other BETWEEN THE SAME TWO GROUPS,
    which is what makes a gap between them meaningful.

    Derived from the live tables rather than written out, so re-pointing a route
    in Railway cannot leave the report reconciling groups that no longer talk to
    each other."""
    pairs = []
    for chime, route in CASHOUT_ROUTES.items():
        handling = route['handling']
        # A pair that is out of service has nothing to reconcile, and a row of
        # zeroes would read as a quiet day rather than as a group the bot is
        # not working. report_summary_text() names them instead.
        if chat_paused(chime) or chat_paused(handling):
            continue
        source = _canonical(handling, FORWARD_RULES)
        targets = FORWARD_RULES.get(source, []) if source is not None else []
        # 'paired' says the two really are two ends of one route: payments come
        # this way and cashouts go back. Only then does a gap between them mean
        # anything - reconciling groups that do not talk would invent one.
        pairs.append({'chime': chime, 'handling': handling,
                      'paired': _canonical(chime, {t: None for t in targets})
                      is not None})
    return pairs


def _report_window(day):
    """The UTC window covering one LOCAL calendar day.

    Nepal is +05:45, so a 'day' is nothing like a UTC day and the difference is
    a whole evening of payments landing in the wrong report."""
    start_local = datetime(day.year, day.month, day.day, tzinfo=LOCAL_TZ)
    return start_local.astimezone(timezone.utc), \
        (start_local + timedelta(days=1)).astimezone(timezone.utc)


async def _report_scan(client, chat_id, start, end):
    """Every message one group saw inside the window, oldest first.

    None means the group could not be read at all, which the caller reports as
    unknown rather than as an empty day - an empty sheet and a silent failure
    look identical otherwise, and one of them means the books are unwatched."""
    entity = await _resolve_one(client, chat_id)
    if entity is None:
        return None
    rows = []
    try:
        async for msg in client.iter_messages(entity, limit=REPORT_SCAN_LIMIT):
            if msg.date < start:
                break
            if msg.date >= end:
                continue
            rows.append(msg)
    except Exception as e:
        print(f"⚠️ [REPORT] could not read {chat_name(chat_id)}: {e}", flush=True)
        return None
    rows.reverse()
    return rows


def _hhmm(when):
    return when.astimezone(LOCAL_TZ).strftime('%H:%M')


def _report_is_ours(msg):
    """Did the BOT post this, as far as Telegram will say?

    Only what the bot posted moved the books. A human pasting a notification
    into a chime group never moved the ledger - deliver_to_target() books an
    amount only `if from_bot` - so counting it would invent money that was
    never on the books and report a gap that is not there.

    UNKNOWN authorship counts as ours, deliberately. Telegram credits a channel
    post to the channel rather than to the bot that sent it, and an anonymous
    admin's post to the group, so demanding a positive match on BOT_ID can
    exclude the bot's own messages entirely - and a report that silently
    counted nothing would look exactly like a quiet day. Only a different,
    identifiable sender is dropped. Same reasoning as _delivered_signatures()."""
    sender_id = getattr(msg, 'sender_id', None)
    if sender_id is None:
        sender_id = getattr(getattr(msg, 'sender', None), 'id', None)
    return sender_id is None or BOT_ID is None or sender_id == BOT_ID


def _read_chime_side(messages):
    """What the chime group's own books did today."""
    payments, booked_out, adjustments = [], [], []
    closing = None
    for msg in messages:
        text = msg.raw_text or ''
        if not text or not _report_is_ours(msg):
            continue
        amount = parse_received_amount(text)
        if amount is not None and 'received' in text.lower():
            name = _REPORT_FROM_RE.search(text)
            payments.append({'at': msg.date, 'amount': amount,
                             'name': (name.group(1).strip() if name else '?')})
        out = _REPORT_OUT_RE.search(text)
        if out and 'total' not in text.split('\n')[0].lower():
            booked_out.append({'at': msg.date, 'amount': _to_float(out.group(1))})
        adj = _REPORT_ADJ_RE.search(text)
        if adj:
            adjustments.append({'at': msg.date, 'column': adj.group(1).title(),
                                'amount': _to_float(adj.group(2))})
        totals = parse_totals(text)
        if totals[0] is not None and totals[1] is not None:
            closing = totals            # newest wins: the day's closing books
    return {'payments': payments, 'booked_out': booked_out,
            'adjustments': adjustments, 'closing': closing}


def _read_handling_side(messages):
    """What the other end of the pair actually saw.

    The notifications as they arrived, the cashout requests the bot posted, and
    the crew's /out answers. This is the independent side of the reconciliation:
    it is read from a different group than the books it is compared against."""
    received, requests, outs = [], [], []
    for msg in messages:
        text = msg.raw_text or getattr(msg, 'message', '') or ''
        caption = getattr(msg, 'caption', None)
        text = text or caption or ''
        if not text:
            continue
        amount = parse_received_amount(text)
        if amount is not None and 'received' in text.lower():
            received.append({'at': msg.date, 'amount': amount})
        # The same rule the live path applies, applied to history: Ethan or
        # Larry asking the crew about a cashout never opened one, so the report
        # must not count it as a request nobody answered - that would show a
        # phantom unpaid cashout in the day's figures. It stays eligible for
        # the /out branch below, which is a separate question about the same
        # message and not one this rule was asked to answer.
        _sender = getattr(msg, 'sender', None)
        _chatter = is_admin_crew_note(
            text, getattr(msg, 'sender_id', None) or getattr(_sender, 'id', None),
            getattr(_sender, 'username', None))
        if CASHOUT_KEYWORD.lower() in text.lower() and not _chatter:
            requests.append({'at': msg.date, 'id': msg.id,
                             'asked': request_amount(text),
                             'tag': (request_tag(text) or '').lower(),
                             'text': ' '.join(text.split())[:120],
                             'chases': 0, 'paid_at': None, 'paid': None,
                             'by': None})
        elif _OUT_CMD_RE.search(text):
            outs.append({'at': msg.date, 'amount': out_amount(text),
                         'reply_to': getattr(msg, 'reply_to_msg_id', None)
                         or getattr(getattr(msg, 'reply_to', None),
                                    'reply_to_msg_id', None),
                         'by': _report_sender(msg)})
        elif 'OUT REQUEST HAS CROSSED' in text:
            requests_by_id = {r['id']: r for r in requests}
            replied = (getattr(msg, 'reply_to_msg_id', None)
                       or getattr(getattr(msg, 'reply_to', None),
                                  'reply_to_msg_id', None))
            if replied in requests_by_id:
                requests_by_id[replied]['chases'] += 1
    return {'received': received, 'requests': requests, 'outs': outs}


def _report_sender(msg):
    """Who posted it, in whatever form Telegram cached.

    The numeric id is the fallback rather than '?': it is the one thing that is
    always there, and the escalation DMs already carry ids for the same reason -
    a name nobody recognises is worse than a number that can be looked up."""
    sender = getattr(msg, 'sender', None)
    handle = getattr(sender, 'username', None)
    if handle:
        return '@' + handle
    name = ' '.join(part for part in (getattr(sender, 'first_name', None),
                                      getattr(sender, 'last_name', None)) if part)
    if name:
        return name
    sender_id = getattr(msg, 'sender_id', None) or getattr(sender, 'id', None)
    return f"id:{sender_id}" if sender_id else '?'


def _pair_cashouts(requests, outs):
    """Match each /out to the request it paid - the report's version of
    _match_request(), and deliberately the same rule.

    An explicit reply wins outright. Otherwise the figure decides, because a
    /out settles the request it PAID and not the oldest one; taking queue[0]
    blindly is what mis-marked a live cashout on 2026-08-04. The oldest open
    request is still the fallback for a /out with no figure.

    Requests carrying an 'origin' (a shared handling group - see
    attribute_copies()) follow the live strict rule: a /out that is not a reply
    and could pay requests from two groups pays neither, exactly as the live
    path held it. Each /out that does pair records the request in 'paid_id'."""
    for out in sorted(outs, key=lambda o: o['at']):
        open_now = [r for r in requests if r['paid_at'] is None
                    and r['at'] <= out['at']]
        if not open_now:
            continue
        match = next((r for r in open_now if r['id'] == out['reply_to']), None)
        if match is None:
            candidates = []
            if out['amount'] is not None:
                candidates = [r for r in open_now if r['asked'] == out['amount']]
            candidates = candidates or open_now
            if len({r.get('origin') for r in candidates}) > 1:
                continue
            match = candidates[0]
        match['paid_at'] = out['at']
        match['paid'] = out['amount']
        match['by'] = out['by']
        out['paid_id'] = match['id']
    return requests


# How close behind its original a copy is posted. The bot forwards in seconds;
# this is slack for a slow send, not a matching window anyone should rely on.
ATTRIBUTE_WINDOW_SECONDS = 600
AMBIGUOUS = 'ambiguous'


def attribute_copies(copies, originals):
    """Which group asked for each request copy in a SHARED handling group.

    `copies` are (id, date, tag, amount); `originals` maps each asking group to
    its own (id, date, tag, amount) requests. The copy carries no label - the
    user's call, 2026-10-14 - so it is matched the way recovery always matched
    one: the same tag and amount, the original at or shortly before the copy.

    Returns {copy id: group, None or AMBIGUOUS}. None means no original was
    found anywhere (withdrawn, or asked before the window); AMBIGUOUS means a
    matching original in more than one group. Callers must treat both as
    unknown and never pick one, or a cashout ends up in the other group's
    books."""
    used = set()
    result = {}
    for cid, cdate, ctag, camount in sorted(copies, key=lambda c: c[1]):
        best = {}
        for group, rows in originals.items():
            for oid, odate, otag, oamount in rows:
                if (group, oid) in used or (otag, oamount) != (ctag, camount):
                    continue
                lag = (cdate - odate).total_seconds()
                if not 0 <= lag <= ATTRIBUTE_WINDOW_SECONDS:
                    continue
                if group not in best or lag < best[group][0]:
                    best[group] = (lag, oid)
        if len(best) == 1:
            group, (_, oid) = next(iter(best.items()))
            used.add((group, oid))
            result[cid] = group
        else:
            result[cid] = AMBIGUOUS if best else None
    return result


def _original_requests(rows):
    """The requests people typed in a chime or venmo group, as attribute_copies()
    reads them. Never the bot's own posts, never admin chatter."""
    found = []
    for m in rows or []:
        text = m.raw_text or ''
        if _sender_id(m) == BOT_ID or not is_cashout_request(text):
            continue
        if is_admin_crew_note(text, _sender_id(m),
                              getattr(getattr(m, 'sender', None), 'username', None)):
            continue
        found.append((m.id, m.date, (request_tag(text) or '').lower(),
                      request_amount(text)))
    return found


async def build_day_report(client, day):
    """One whole local day. The scheduled report, and /report <date>."""
    start, end = _report_window(day)
    return await build_report(client, start, end, day)


async def build_report(client, start, end, day):
    """Everything both ends of every pair did in the window. Reads only."""
    report = {'day': day, 'pairs': [], 'unreadable': []}
    scans = {}

    async def scan(chat):
        # Once per chat: a shared handling group serves two rows.
        if chat not in scans:
            scans[chat] = await _report_scan(client, chat, start, end)
        return scans[chat]

    for pair in report_pairs():
        chime, handling = pair['chime'], pair['handling']
        chime_msgs = await scan(chime)
        handling_msgs = await scan(handling)
        if chime_msgs is None:
            report['unreadable'].append(chat_name(chime))
        if handling_msgs is None:
            report['unreadable'].append(chat_name(handling))

        books = _read_chime_side(chime_msgs or [])
        floor = _read_handling_side(handling_msgs or [])
        if shared_handling(handling):
            # Two groups ask in this one. Each row keeps only its own requests
            # and the /outs that paid them - see attribute_copies().
            originals = {}
            for group in _CASHOUT_HANDLERS[handling]:
                rows = chime_msgs if group == chime else await scan(group)
                originals[group] = _original_requests(rows)
            owner = attribute_copies(
                [(r['id'], r['at'], r['tag'], r['asked']) for r in floor['requests']],
                originals)
            for r in floor['requests']:
                r['origin'] = owner.get(r['id'])
            _pair_cashouts(floor['requests'], floor['outs'])
            mine = {r['id'] for r in floor['requests'] if r['origin'] == chime}
            cashouts = [r for r in floor['requests'] if r['id'] in mine]
            floor['outs'] = [o for o in floor['outs'] if o.get('paid_id') in mine]
        else:
            cashouts = _pair_cashouts(floor['requests'], floor['outs'])

        booked_in = sum(p['amount'] for p in books['payments'])
        booked_out = sum(o['amount'] for o in books['booked_out'])
        seen_in = sum(r['amount'] for r in floor['received'])
        seen_out = sum(o['amount'] for o in floor['outs']
                       if o['amount'] is not None)

        # THE GAP: what the chime group's books DID, minus what the other end
        # of the pair actually saw. Positive means the books moved more than
        # the money that really arrived - a payment booked twice, or one
        # brought back from the dead by a deploy, which is exactly what
        # happened to CHIME GAFFER on 2026-08-10 (+10.00$). Negative means
        # something the source saw never reached the books at all.
        #
        # Adjustments are deliberately NOT part of this. A retraction is
        # somebody choosing to take money off the books; it is not a
        # disagreement between the two groups, and folding it in here would
        # make every honest retraction read as a hole. They are listed on
        # their own in the Exceptions sheet instead.
        report['pairs'].append({
            'chime': chime, 'handling': handling,
            'payments': books['payments'], 'adjustments': books['adjustments'],
            'cashouts': cashouts, 'closing': books['closing'],
            'booked_in': booked_in, 'booked_out': booked_out,
            'seen_in': seen_in, 'seen_out': seen_out,
            'gap_in': round(booked_in - seen_in, 2),
            'gap_out': round(booked_out - seen_out, 2),
            'readable': chime_msgs is not None and handling_msgs is not None,
        })
    return report


def report_summary_text(report):
    """The same figures as the workbook, for anyone reading on a phone."""
    lines = [f"📊 DAILY REPORT — {report['day']:%d %b %Y}", '']
    for pair in report['pairs']:
        paid = [c for c in pair['cashouts'] if c['paid_at'] is not None]
        open_still = [c for c in pair['cashouts'] if c['paid_at'] is None]
        lines.append(f"{chat_name(pair['chime'])}")
        lines.append(f"  In  {pair['booked_in']:,.2f}$ over {len(pair['payments'])} "
                     f"payment(s)")
        lines.append(f"  Out {pair['booked_out']:,.2f}$ over {len(paid)} cashout(s)")
        if pair['closing']:
            lines.append(f"  Books {pair['closing'][0]:,.2f}$ in / "
                         f"{pair['closing'][1]:,.2f}$ out")
        gap = 'clean' if not (pair['gap_in'] or pair['gap_out']) else (
            f"⚠️ in {pair['gap_in']:+,.2f}$  out {pair['gap_out']:+,.2f}$")
        lines.append(f"  Gap vs {chat_name(pair['handling'])}: {gap}")
        if open_still:
            lines.append(f"  ⏳ {len(open_still)} cashout(s) still unanswered")
        lines.append('')
    if PAUSED_CHAT_IDS:
        lines.append("⏸️ Out of service, not counted here: "
                     + ', '.join(chat_name(c) for c in PAUSED_CHAT_IDS))
    if report['unreadable']:
        lines.append("⚠️ Could not read: " + ', '.join(sorted(set(report['unreadable'])))
                     + " — those figures are missing, not zero.")
    return '\n'.join(lines).strip()


def _report_rows(report):
    """The workbook as plain data, so the sheet layout is testable without a
    spreadsheet library in the room."""
    summary = [('Group', 'Paired with', 'In', 'Out', 'Payments', 'Cashouts paid',
                'Cashouts open', 'Closing In', 'Closing Out', 'Gap In', 'Gap Out')]
    payments = [('Day', 'Time', 'Group', 'From', 'Amount')]
    cashouts = [('Day', 'Asked at', 'Paid at', 'Group', 'Asked', 'Paid',
                 'Waited (min)', 'Chases', 'Paid by', 'Request')]
    exceptions = [('Day', 'Time', 'Group', 'What')]
    stamp = f"{report['day']:%Y-%m-%d}"

    for pair in report['pairs']:
        paid = [c for c in pair['cashouts'] if c['paid_at'] is not None]
        open_still = [c for c in pair['cashouts'] if c['paid_at'] is None]
        closing = pair['closing'] or (None, None)
        summary.append((chat_name(pair['chime']), chat_name(pair['handling']),
                        float(pair['booked_in']), float(pair['booked_out']),
                        len(pair['payments']), len(paid), len(open_still),
                        closing[0], closing[1],
                        float(pair['gap_in']), float(pair['gap_out'])))

        for row in pair['payments']:
            payments.append((stamp, _hhmm(row['at']), chat_name(pair['chime']),
                             row['name'], row['amount']))

        for row in pair['cashouts']:
            waited = (round((row['paid_at'] - row['at']).total_seconds() / 60.0, 1)
                      if row['paid_at'] else None)
            cashouts.append((stamp, _hhmm(row['at']),
                             _hhmm(row['paid_at']) if row['paid_at'] else 'UNPAID',
                             chat_name(pair['handling']), row['asked'], row['paid'],
                             waited, row['chases'], row['by'] or '', row['text']))
            if row['paid_at'] is None:
                asked = (f"{row['asked']:,.2f}$" if row['asked'] is not None
                         else 'an unreadable figure')
                exceptions.append((stamp, _hhmm(row['at']),
                                   chat_name(pair['handling']),
                                   f"Cashout never answered — asked {asked}"))
            elif (row['asked'] is not None and row['paid'] is not None
                    and row['asked'] != row['paid']):
                exceptions.append((stamp, _hhmm(row['paid_at']),
                                   chat_name(pair['handling']),
                                   f"Paid {row['paid']:,.2f} against a request for "
                                   f"{row['asked']:,.2f}"))

        for row in pair['adjustments']:
            exceptions.append((stamp, _hhmm(row['at']), chat_name(pair['chime']),
                               f"{row['column']} adjusted by {row['amount']:,.2f}$ "
                               "(retraction or manual correction)"))

        if pair['gap_in'] or pair['gap_out']:
            exceptions.append((stamp, '', chat_name(pair['chime']),
                               f"GAP against {chat_name(pair['handling'])}: "
                               f"in {pair['gap_in']:+,.2f}$, out {pair['gap_out']:+,.2f}$ "
                               "— the two groups do not agree"))
        if not pair['readable']:
            exceptions.append((stamp, '', chat_name(pair['chime']),
                               "One end of this pair could not be read — these "
                               "figures are incomplete, not zero"))

    # Chronological, not grouped by kind: reading down the sheet should read
    # the day in the order it happened. The header stays put.
    exceptions[1:] = sorted(exceptions[1:], key=lambda row: (row[0], row[1]))
    return {'Summary': summary, 'Payments': payments,
            'Cashouts': cashouts, 'Exceptions': exceptions}


def render_report_file(report):
    """(filename, bytes). A real .xlsx when openpyxl is installed, a CSV when it
    is not - a missing spreadsheet library must not cost the whole report."""
    sheets = _report_rows(report)
    stamp = f"{report['day']:%Y-%m-%d}"
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:
        print("⚠️ [REPORT] openpyxl missing - sending CSV instead", flush=True)
        lines = []
        for name, rows in sheets.items():
            lines.append(f"# {name}")
            for row in rows:
                lines.append(','.join(
                    '' if cell is None else f'"{cell}"' if isinstance(cell, str)
                    else str(cell) for cell in row))
            lines.append('')
        return f"report-{stamp}.csv", '\n'.join(lines).encode('utf-8')

    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(list(row))
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        # Money reads as money. Counts are ints and stay plain, so this needs
        # no column map that could drift as sheets change.
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, float):
                    cell.number_format = '#,##0.00'
        for column in sheet.columns:
            longest = max((len(str(c.value)) for c in column if c.value is not None),
                          default=8)
            sheet.column_dimensions[column[0].column_letter].width = min(longest + 2, 60)
        sheet.freeze_panes = 'A2'

    buffer = io.BytesIO()
    book.save(buffer)
    return f"report-{stamp}.xlsx", buffer.getvalue()


async def send_day_report(client, day, to=None):
    """Build one day and deliver it privately. Never posted in a group."""
    report = await build_day_report(client, day)
    filename, blob = render_report_file(report)
    caption = report_summary_text(report)

    delivered = []
    for chat_id in (to if to is not None else sorted(LEDGER_ADMINS)):
        try:
            await bot.send_document(chat_id, InputFile(io.BytesIO(blob), filename),
                                    caption=caption, visible_file_name=filename)
            delivered.append(chat_id)
        except Exception as e:
            print(f"⚠️ [REPORT] could not send to {chat_id}: {e}", flush=True)
            try:
                await bot.send_message(chat_id, caption)
                delivered.append(chat_id)
            except Exception as inner:
                print(f"❌ [REPORT] {chat_id} got nothing at all: {inner}", flush=True)
    print(f"📊 [REPORT] {day} delivered to {len(delivered)} recipient(s)", flush=True)
    return report, delivered


_REPORT_SPAN_RE = re.compile(r'^(\d+)\s*(h|hr|hrs|hour|hours|d|day|days)$', re.I)


def parse_report_span(argument):
    """'6h', '24h', '3d' -> a timedelta. None when it is not a span at all."""
    match = _REPORT_SPAN_RE.match((argument or '').strip())
    if not match:
        return None
    size = int(match.group(1))
    if size <= 0:
        return None
    unit = match.group(2).lower()
    span = timedelta(days=size) if unit.startswith('d') else timedelta(hours=size)
    # A window nobody can read back is not worth building.
    return span if span <= timedelta(days=31) else None


def group_report_text(books, span_label):
    """Two figures, and nothing else.

    What moved in and what moved out over the window, in the same shape the
    group already sees on every payment. No net, no counts, no list of who
    paid what, no running books - asked for explicitly on 2026-08-10, and the
    reason is sound: this is read at a glance in a busy group, and every extra
    line is something to read past.

    Deliberately NARROW, and narrow by construction rather than by filtering:
    it is handed nothing but this group's own messages, so there is nothing
    else in the room to leak. A chime group is never told who handles its
    cashouts or that a handling group exists at all - that is the oldest rule
    in the flow, and a summary posted in the open is the last place to break
    it. The private workbook is where the routing, the crew and the
    reconciliation live.

    Adjustments are folded into the figures rather than shown on their own
    line. A retraction really did take money back off this group's books, so
    leaving it out would print a Total In the group's own ledger disagrees
    with - and reconciling the two would then need the very detail this shape
    exists to leave out."""
    adjust_in = sum(row['amount'] for row in books['adjustments']
                    if row['column'] == 'In')
    adjust_out = sum(row['amount'] for row in books['adjustments']
                     if row['column'] == 'Out')
    total_in = sum(row['amount'] for row in books['payments']) + adjust_in
    total_out = sum(row['amount'] for row in books['booked_out']) + adjust_out
    return (f"📊 REPORT — last {span_label}\n\n"
            f"➕ Total In : {total_in:,.2f}$\n"
            f"➖ Total Out: {total_out:,.2f}$")


async def send_group_report(client, chime, span, span_label):
    """Post one chime group's own report into that group.

    Only this group is read. Not the handling group, not the other route, not
    the ledger of anywhere else - so what goes out cannot contain them."""
    end = datetime.now(timezone.utc)
    messages = await _report_scan(client, chime, end - span, end)
    if messages is None:
        return None
    books = _read_chime_side(messages)
    await send_group(chime, group_report_text(books, span_label))
    print(f"📊 [REPORT] posted a {span_label} report in {chat_name(chime)}",
          flush=True)
    return books


def _seconds_until_report(now=None):
    """Seconds to the next REPORT_AT in LOCAL time."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(LOCAL_TZ)
    try:
        hour, minute = (int(part) for part in REPORT_AT.split(':'))
    except ValueError:
        hour, minute = 0, 0
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return (target - local).total_seconds()


async def _wait_for_pending_cashouts():
    """Hold the report while a cashout is still unanswered.

    A day is not finished while somebody still owes a /out: the request was
    asked today and the money is today's, even if the answer lands after
    midnight. So midnight waits for it - but a request nobody EVER answers must
    not hold the report for ever, so the wait is capped and what was still open
    goes into the sheet as an exception rather than delaying it further."""
    waited = 0
    while REPORT_WAIT_MINUTES > 0 and waited < REPORT_WAIT_MINUTES:
        # A request in a group that is out of service is never going to be
        # answered, and holding the whole report for it every night would be
        # the pause quietly costing the groups that ARE being worked.
        open_now = sum(len(queue) for handling, queue in _pending_cashouts.items()
                       if not route_paused(handling))
        if not open_now:
            return waited
        if waited == 0:
            print(f"📊 [REPORT] holding: {open_now} cashout(s) still unanswered "
                  f"(up to {REPORT_WAIT_MINUTES}m)", flush=True)
        await asyncio.sleep(60)
        waited += 1
    return waited


# ---------------------------------------------------------------------------
# Midnight: close every open request, and Larry's own money for the day
#
# The user's call, 2026-12-17. A request left open overnight is the raw
# material of every double payment found that week: it sits there long after it
# was paid some other way, the next unrelated /out settles it, and the ❤ that
# follows brings it back. So nothing is carried into a new day - every open
# request is closed at CASHOUT_CLEAR_AT and Larry is told which, so a real one
# is finished by hand rather than by a stale copy.
#
# "My money" is the user's own report, separate from GAFFER's and PICCASO's:
# the payments Larry reacted to (his, taken off their books) and the crew
# cashouts that were never relayed to any group. Rebuilt from the groups like
# the daily workbook, so it reads only and a redeploy loses nothing.
# ---------------------------------------------------------------------------

CASHOUT_CLEAR_AT = os.getenv('CASHOUT_CLEAR_AT', '00:00')      # empty disables
MYMONEY_ENABLED = os.getenv('MYMONEY_ENABLED', '1') not in ('0', 'false', 'False')
# How long after a crew /out its relay may land and still count as relayed,
# and how long after it Larry may book it by hand into a group.
MYMONEY_RELAY_MINUTES = int(os.getenv('MYMONEY_RELAY_MINUTES', '120'))
MYMONEY_HAND_HOURS = int(os.getenv('MYMONEY_HAND_HOURS', '24'))


def _seconds_until_local(at, now=None):
    """Seconds to the next HH:MM in LOCAL time."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(LOCAL_TZ)
    try:
        hour, minute = (int(part) for part in at.split(':'))
    except ValueError:
        hour, minute = 0, 0
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return (target - local).total_seconds()


def cashout_cleared_text(closed):
    lines = ["🌙 MIDNIGHT — OPEN CASHOUT REQUESTS CLOSED", "",
             "These were still pending. They are closed now, so none of them "
             "can be posted to the crew or chased again:", ""]
    by_group = {}
    for handling, request in closed:
        by_group.setdefault(handling, []).append(request)
    for handling, requests in by_group.items():
        lines.append(f"{chat_name(handling)}:")
        for r in requests:
            amount = request_amount(r['text'] or '')
            who = (f"picked up by {r['seen_by']}" if r.get('seen_by')
                   else 'nobody reacted')
            lines.append(f"  • {request_tag(r['text'] or '') or '?'} — "
                         f"{f'{amount:,.2f}$' if amount is not None else 'no amount'}"
                         f" — from {chat_name(r['origin'])}, open since "
                         f"{_local_stamp(r['opened'])} — {who}")
        lines.append("")
    lines.append("If one of them still has to be paid, or was paid without a "
                 "/out, finish it with your own /out in that group. A crew /out "
                 "for these will not be relayed any more.")
    return '\n'.join(lines)


async def clear_open_cashouts():
    """Close every open request, take its live tags back, tell Larry. Returns them."""
    closed = []
    reason = 'A cashout request was closed at midnight'
    tail = "Nothing was booked. Check by hand whether the crew had already sent it."
    for handling, queue in list(_pending_cashouts.items()):
        for request in list(queue):
            queue.remove(request)
            closed.append((handling, request))
            # The reminders and the crew's chase all read "still waiting on a
            # /out" - left behind, they are a live tag on a request that is gone.
            try:
                if request.get('group_notice'):
                    await delete_group_notice(handling, request, reason=reason, tail=tail)
                if request.get('crew_notice'):
                    await delete_crew_notice(request, reason=reason, tail=tail)
            except Exception as e:
                print(f"⚠️ [MIDNIGHT] could not take back the chase for a closed "
                      f"request in {chat_name(handling)}: {e}", flush=True)
    print(f"🌙 [MIDNIGHT] closed {len(closed)} open cashout request(s)", flush=True)
    if closed:
        missed = await dm_handles(CASHOUT_PROGRESS_HANDLES, cashout_cleared_text(closed))
        await warn_unreachable(missed)
    return closed


# Larry's "/out -30" - a booking taken back off a group's Total Out.
_LEDGER_OUT_RE = re.compile(r'📤\s*Out\s*=\s*-\s*([\d,]+(?:\.\d+)?)\$')
_OUT_REVERSAL_RE = re.compile(r'/out(?:@\w+)?\s+-\s*\$?\s*([\d,]+(?:\.\d+)?)', re.I)


def _larry_reacted(msg):
    """Did Larry (or Ethan) react to this payment - is it the user's own money?

    chosen_order is set on a reaction the READING account made, and the user
    account is Larry's, so it sees his reactions even in the channel and where
    Telegram lists nobody. _retraction_mark() adds Ethan's, and the 👎 the bot
    leaves for an /undo, which is how Larry retracts in venmo."""
    reactions = getattr(msg, 'reactions', None)
    for result in (getattr(reactions, 'results', None) or []):
        if getattr(result, 'chosen_order', None) is not None:
            return True
    return _retraction_mark(msg) == 'admin'


def _sender_username(msg):
    return getattr(getattr(msg, 'sender', None), 'username', None)


async def build_my_money(client, day, include_paused=False):
    """The user's own money for one Nepal day. Reads only.

    A cashout is THEIRS, not the user's, if it reached ANY group - relayed by
    the bot or booked by hand by Larry - and that means any of the four, not
    just the group on its own route: Thumper81 was paid in Chime Rev and booked
    by hand into CHIME PICCASO. Matching is one-to-one and global, so one
    booking can never be claimed by two payouts: first every /out takes a relay
    on its own route, then what is left is looked for in every group."""
    start, end = _report_window(day)
    out = {'day': day, 'groups': [], 'unreadable': []}
    live = [(h, asking) for h, asking in _CASHOUT_HANDLERS.items()
            if include_paused or not all(route_paused(a) for a in asking)]

    # Every group money can be booked into, read once.
    relays, by_hand, reversals, ledger_outs = [], [], [], []
    booking_groups = {g for _, asking in live for g in asking}
    if include_paused:
        booking_groups |= set(BOOKING_EXTRA_GROUPS)
    for group in booking_groups:
        t_rows = await _report_scan(client, group, start,
                                    end + timedelta(hours=MYMONEY_HAND_HOURS))
        if t_rows is None:
            out['unreadable'].append(chat_name(group))
            continue
        for m in t_rows:
            text = m.raw_text or ''
            booked = _LEDGER_OUT_RE.search(text) if _sender_id(m) == BOT_ID else None
            if booked:
                ledger_outs.append({'at': m.date, 'amount': _to_float(booked.group(1)),
                                    'group': group, 'tag': None, 'id': (group, m.id)})
                continue
            if not _OUT_CMD_RE.search(text):
                continue
            entry = {'at': m.date, 'amount': out_amount(text), 'group': group,
                     'tag': _out_tag(text), 'id': (group, m.id)}
            taken_back = _OUT_REVERSAL_RE.search(text)
            if _sender_id(m) in LEDGER_ADMINS and taken_back:
                reversals.append({'at': m.date, 'group': group, 'id': (group, m.id),
                                  'amount': _to_float(taken_back.group(1))})
            elif _sender_id(m) == BOT_ID:
                relays.append(entry)
            elif _sender_id(m) in LEDGER_ADMINS:
                by_hand.append(entry)

    # An Out line the bot posted right after a /out (relayed or typed) is that
    # /out's own booking. What is left is money booked some other way - from a
    # screenshot (Krista-Reule $75, 29 Nov) - and can be matched to a payout.
    cmds = [(r['group'], r['amount'], r['at']) for r in relays + by_hand]
    ledger_outs = [o for o in ledger_outs if not any(
        g == o['group'] and a == o['amount'] and 0 <= (o['at'] - at).total_seconds() <= 120
        for g, a, at in cmds)]

    payouts = []
    for handling, asking in live:
        rows = await _report_scan(client, handling, start, end)
        if rows is None:
            out['unreadable'].append(chat_name(handling))
            continue
        deposits = []
        for m in rows:
            text = m.raw_text or ''
            amount = parse_received_amount(text)
            if amount is None or 'received' not in text.lower() or not _larry_reacted(m):
                continue
            payer = _REPORT_FROM_RE.search(text)
            deposits.append({'at': m.date, 'amount': amount,
                             'from': payer.group(1).strip().rstrip('.') if payer else '?'})
        group = {'handling': handling, 'asking': asking, 'deposits': deposits,
                 'unrelayed': []}
        out['groups'].append(group)
        for m in rows:
            text = m.raw_text or ''
            sender = getattr(m, 'sender', None)
            if (not _OUT_CMD_RE.search(text) or _sender_id(m) == BOT_ID
                    or _sender_id(m) in LEDGER_ADMINS or getattr(sender, 'bot', False)):
                continue
            amount = out_amount(text)
            if amount is None or amount <= 0:
                continue
            payouts.append({'at': m.date, 'amount': amount, 'tag': _out_tag(text),
                            'link': _message_link(handling, m.id), 'src': handling,
                            'text': ' '.join(text.split())[:60], 'group': group,
                            'by': _sender_username(m) or str(_sender_id(m)),
                            'reached': None, 'how': None})

    used = set()

    def claim(payout, pool, window, groups=None):
        for r in sorted(pool, key=lambda r: abs((r['at'] - payout['at']).total_seconds())):
            if r['id'] in used or r['amount'] != payout['amount']:
                continue
            if groups is not None and r['group'] not in groups:
                continue
            if payout['tag'] and r['tag'] and _tag_key(payout['tag']) != _tag_key(r['tag']):
                continue
            if not -5 <= (r['at'] - payout['at']).total_seconds() <= window:
                continue
            used.add(r['id'])
            return r
        return None

    payouts.sort(key=lambda p: p['at'])
    for p in payouts:                   # pass 1: its own route's relay
        hit = claim(p, relays, MYMONEY_RELAY_MINUTES * 60, set(p['group']['asking']))
        if hit is not None:
            p['reached'], p['how'], p['booked_at'] = hit['group'], 'relayed', hit['at']
    for p in payouts:                   # pass 2: anywhere else, by the bot or by hand
        if p['reached'] is not None:
            continue
        hit = claim(p, relays, MYMONEY_RELAY_MINUTES * 60)
        if hit is not None:
            p['reached'], p['how'], p['booked_at'] = hit['group'], 'relayed', hit['at']
            continue
        hit = claim(p, by_hand, MYMONEY_HAND_HOURS * 3600)
        if hit is not None:
            p['reached'], p['how'], p['booked_at'] = hit['group'], 'booked by hand', hit['at']
            continue
        hit = claim(p, ledger_outs, MYMONEY_HAND_HOURS * 3600)
        if hit is not None:
            p['reached'], p['how'], p['booked_at'] = hit['group'], 'booked from a screenshot', hit['at']
    for p in payouts:                   # relayed, then taken back by Larry: his
        if p['how'] != 'relayed':
            continue
        back = next((r for r in reversals if r['id'] not in used
                     and r['group'] == p['reached'] and r['amount'] == p['amount']
                     and 0 <= (r['at'] - p['at']).total_seconds()
                     <= MYMONEY_HAND_HOURS * 3600), None)
        if back is not None:
            used.add(back['id'])
            p['reached'], p['how'] = None, 'taken back'
    for p in payouts:
        ordinary = (p['how'] == 'relayed' and p['reached'] in p['group']['asking'])
        if ordinary:
            continue                    # relayed home as normal - not in this report
        p['group']['unrelayed'].append({
            'at': p['at'], 'amount': p['amount'], 'text': p['text'], 'by': p['by'],
            'booked_to': chat_name(p['reached']) if p['reached'] else None,
            'booked_at': p.get('booked_at'), 'tag': p['tag'], 'link': p['link'],
            'src': p['src'], 'how': p['how']})
    for g in out['groups']:
        g['unrelayed'].sort(key=lambda u: u['at'])
        g.pop('asking', None)
    return out


def my_money_text(report, closed=None):
    money = lambda v: f"${v:,.2f}"
    lines = [f"💰 YOUR MONEY — {report['day'].strftime('%d %b %Y')}", ""]
    dep_total = dep_n = mine_total = mine_n = hand_total = hand_n = 0
    lines.append("❤ PAYMENTS YOU REACTED TO (yours, off their books)")
    for g in report['groups']:
        if not g['deposits']:
            continue
        subtotal = sum(d['amount'] for d in g['deposits'])
        lines.append(f"{chat_name(g['handling'])}: {len(g['deposits'])} = {money(subtotal)}")
        for d in g['deposits']:
            lines.append(f"  {_hhmm(d['at'])}  {money(d['amount'])}  {d['from']}")
        dep_total += subtotal
        dep_n += len(g['deposits'])
    if not dep_n:
        lines.append("  none")
    lines += ["", "📤 CASHOUTS NOT RELAYED ON THEIR OWN ROUTE"]
    for g in report['groups']:
        if not g['unrelayed']:
            continue
        lines.append(f"{chat_name(g['handling'])}:")
        for u in g['unrelayed']:
            note = (f"  → {u.get('how') or 'booked by hand'} to {u['booked_to']} (theirs)"
                    if u['booked_to'] else
                    ("  → relayed, then taken back by you" if u.get('how') == 'taken back'
                     else ''))
            lines.append(f"  {_hhmm(u['at'])}  {money(u['amount'])}  "
                         f"{u['text']}  (@{u['by']}){note}")
            if u['booked_to']:
                hand_total += u['amount']; hand_n += 1
            else:
                mine_total += u['amount']; mine_n += 1
    if not (mine_n or hand_n):
        lines.append("  none")
    lines += ["",
              f"Your payments in: {dep_n} = {money(dep_total)}",
              f"Your cashouts out (not booked to any group): {mine_n} = {money(mine_total)}",
              f"Net for you: {money(dep_total - mine_total)}"]
    if hand_n:
        lines.append(f"Reached another group (theirs, not yours): {hand_n} = "
                     f"{money(hand_total)}")
    if closed is not None:
        lines.append(f"Open requests closed at midnight: {len(closed)}")
    if report['unreadable']:
        lines += ["", "⚠️ Could not read: " + ', '.join(report['unreadable'])
                  + " — those figures are missing, not zero."]
    return '\n'.join(lines)


async def send_my_money(client, day, closed=None, to=None):
    report = await build_my_money(client, day)
    text = my_money_text(report, closed)
    if TALLY_SINCE is not None:
        try:
            text += "\n\n" + await build_money_since(client, TALLY_SINCE, summary=True)
        except Exception as e:
            text += f"\n\n⚠️ Total since the /clear could not be built: {e}"
    if to is not None:
        for part in split_message(text):
            await send_group(to, part)
        return report
    for part in split_message(text):
        missed = await dm_handles(CASHOUT_PROGRESS_HANDLES, part)
        await warn_unreachable(missed)
    return report


async def midnight_loop():
    """At CASHOUT_CLEAR_AT: close every open request, then Larry's money report."""
    if not CASHOUT_CLEAR_AT:
        print("🌙 [MIDNIGHT] clearing disabled", flush=True)
        return
    print(f"🌙 [MIDNIGHT] open requests close at {CASHOUT_CLEAR_AT} Nepal time",
          flush=True)
    while True:
        await asyncio.sleep(_seconds_until_local(CASHOUT_CLEAR_AT))
        day = (datetime.now(timezone.utc).astimezone(LOCAL_TZ)
               - timedelta(minutes=5)).date()
        closed = None
        try:
            closed = await clear_open_cashouts()
        except Exception as e:
            print(f"❌ [MIDNIGHT] clearing failed: {e}", flush=True)
            await notify_admin(f"⚠️ Closing the open cashout requests at midnight "
                               f"failed: {e}")
        if MYMONEY_ENABLED:
            try:
                if _active_client is None:
                    await notify_admin("⚠️ Your money report could not be built: the "
                                       "user account is not connected. Use /mymoney "
                                       "once it is back.")
                else:
                    await send_my_money(_active_client, day, closed)
            except Exception as e:
                print(f"❌ [MYMONEY] {day} failed: {e}", flush=True)
                await notify_admin(f"⚠️ Your money report for {day} failed: {e}\n\n"
                                   "Try /mymoney to rebuild it.")
        await asyncio.sleep(90)         # never fire twice for one midnight


@bot.message_handler(commands=['mymoney'])
async def mymoney_command(message):
    """/mymoney, /mymoney yesterday, /mymoney 2026-12-16 - private, Ethan and Larry."""
    user_id = getattr(message.from_user, 'id', None)
    if user_id not in LEDGER_ADMINS or message.chat.id != user_id:
        return
    if _active_client is None:
        await send_group(user_id, "⚠️ The user account is not connected, so the "
                                  "groups cannot be read right now.")
        return
    parts = (message.text or '').split()
    argument = parts[1].lower() if len(parts) > 1 else ''
    today = datetime.now(timezone.utc).astimezone(LOCAL_TZ).date()
    if argument in ('', 'today'):
        day = today
    elif argument in ('yesterday', 'y'):
        day = today - timedelta(days=1)
    else:
        try:
            day = datetime.strptime(argument, '%Y-%m-%d').date()
        except ValueError:
            await send_group(user_id, "Use /mymoney, /mymoney yesterday or "
                                      "/mymoney 2026-12-16.")
            return
    try:
        await send_my_money(_active_client, day, to=user_id)
    except Exception as e:
        await send_group(user_id, f"⚠️ Could not build your money report: {e}")


async def daily_report_loop():
    """One workbook a day, at REPORT_AT local time."""
    if not REPORT_ENABLED:
        print("📊 [REPORT] disabled", flush=True)
        return
    print(f"📊 [REPORT] daily workbook at {REPORT_AT} Nepal time, waiting up to "
          f"{REPORT_WAIT_MINUTES}m for an unanswered /out", flush=True)
    while True:
        await asyncio.sleep(_seconds_until_report())
        # The day that has just ENDED. Read before the wait below, so holding
        # for a late /out cannot roll the report onto the next day.
        day = (datetime.now(timezone.utc).astimezone(LOCAL_TZ) - timedelta(minutes=5)).date()
        try:
            await _wait_for_pending_cashouts()
            if _active_client is None:
                print("⚠️ [REPORT] no user account connected - cannot read the "
                      "groups, skipping today", flush=True)
                await notify_admin("⚠️ The daily report could not be built: the user "
                                   "account is not connected, so the groups cannot "
                                   "be read. Use /report once it is back.")
            else:
                await send_day_report(_active_client, day)
        except Exception as e:
            print(f"❌ [REPORT] {day} failed: {e}", flush=True)
            await notify_admin(f"⚠️ The daily report for {day} failed to build: {e}\n\n"
                               "Nothing else is affected — this half of the bot only "
                               "reads. Try /report to rebuild it by hand.")
        await asyncio.sleep(90)         # never fire twice for one midnight


@bot.message_handler(commands=['report'])
async def report_command(message):
    """Two reports, and WHERE it is typed decides which.

    In CHIME PICCASO or CHIME GAFFER, `/report 24h` posts that group's own
    figures into the group, for everyone there to read. It covers a rolling
    window because that is what a group asks - "what have we done today" - and
    it contains nothing but that group's own money.

    Anywhere else it is private, whole days, and the full workbook: every
    group, the cashout turnarounds, who paid them, and the gap between each
    pair. That version names the handling groups and the crew, so it goes to
    Ethan and Larry and never into a chat anyone else can read.

    Ethan and Larry only, in both shapes - the same rule every command that
    shows figures already keeps."""
    chat_id = message.chat.id
    user_id = getattr(message.from_user, 'id', None)
    if chat_paused(chat_id):
        return
    if user_id not in LEDGER_ADMINS:
        # Silent, like the other refusals: in a group, an explanation would
        # advertise a command to people who cannot use it.
        print(f"⛔ [REPORT] /report by {user_id} in {chat_id} denied", flush=True)
        return

    parts = (message.text or '').split()
    argument = parts[1].lower() if len(parts) > 1 else ''

    if _active_client is None:
        await send_group(user_id, "⚠️ The user account is not connected, so the "
                                  "groups cannot be read right now.")
        return

    # In a chime group: that group's own report, posted right there.
    chime = _canonical(chat_id, CASHOUT_ROUTES)
    if chime is not None:
        span = parse_report_span(argument) or timedelta(hours=24)
        label = argument if parse_report_span(argument) else '24h'
        try:
            if await send_group_report(_active_client, chime, span, label) is None:
                await send_group(user_id, f"⚠️ Could not read "
                                          f"{chat_name(chime)} to build that report.")
        except Exception as e:
            print(f"❌ [REPORT] group report in {chat_id} failed: {e}", flush=True)
            # Privately: a failure notice in the group would tell the room the
            # bot is having trouble, which is Ethan's business and nobody else's.
            await send_group(user_id, f"⚠️ Could not post the report in "
                                      f"{chat_name(chime)}: {e}")
        return

    # Anywhere else: the private workbook.
    today = datetime.now(timezone.utc).astimezone(LOCAL_TZ).date()
    span = parse_report_span(argument)
    if argument in ('yesterday', 'y'):
        day = today - timedelta(days=1)
    elif span is not None:
        day = today          # a span in a DM still reports whole days
    elif argument:
        try:
            day = datetime.strptime(argument, '%Y-%m-%d').date()
        except ValueError:
            await send_group(user_id, "Use /report, /report yesterday, "
                                      "/report 2026-08-05, or /report 24h in a "
                                      "chime group.")
            return
    else:
        day = today

    await send_group(user_id, f"📊 Building the report for {day:%d %b %Y}…")
    try:
        await send_day_report(_active_client, day, to=[user_id])
    except Exception as e:
        print(f"❌ [REPORT] /report {day} failed: {e}", flush=True)
        await send_group(user_id, f"⚠️ Could not build that report: {e}")


# Everything the Bot API can hang a caption on. Kept explicit rather than
# "not text": a caption is only ever read for a /out, so widening this list is a
# deliberate act, not something a new Telegram content type does on its own.
CAPTIONED_TYPES = ['photo', 'document', 'video', 'animation']


def media_concerns_cashout(message):
    """Two reasons the cashout flow needs to see a piece of media.

    A /out written as a caption, anywhere - that answers a request. And
    ANYTHING posted in a handling group, caption or not: a screenshot sent
    instead of the /out is how the crew signal they have hit a problem, and
    that has to reach Ethan and Larry rather than sit there looking like
    silence."""
    if is_caption_out(getattr(message, 'caption', None)):
        return True
    return _canonical(getattr(message.chat, 'id', None), _CASHOUT_HANDLERS) is not None


# ═══════════════════════ REMEMBERED CLIENTS (auto-❤) ═══════════════════════
#
# Some of the people paying into the source groups are Larry's own clients, and
# their money is his, not the client side's. Until 2026-12-19 every one of those
# payments was forwarded and booked, and Larry then reacted to the original by
# hand - which retracted it again and left a "Total In adjusted" note behind.
#
# The user's rules (2026-12-19):
#   * A remembered client in AUTO mode is NOT forwarded at all. The bot puts
#     Larry's ❤ on the original instead, so it is his money on the record
#     (/mymoney reads that ❤) and the client side never sees it - no copy, no
#     booking, and therefore no "adjusted" note either.
#   * A client in ASK mode is forwarded as normal, and Larry is asked in the
#     private chat. "Yes" takes it back off their books, exactly as reacting by
#     hand does today.
#   * When Larry reacts by hand to a payment from somebody who is not on the
#     list, the bot offers to remember that name.
#
# If the ❤ cannot be placed, the payment is forwarded as normal and Larry is
# told - money is never left off BOTH books.
#
# The list survives a redeploy the same way the group switch does: a marker
# message in Larry's private chat with the bot, read back by the userbot.

CLIENTS_ENABLED = os.getenv('CLIENTS_ENABLED', '1') not in ('0', 'false', 'False')
CLIENTS_AUTO_DEFAULT = os.getenv(
    'CLIENTS_AUTO',
    'Ryan T|Gabriel W|Colette M|Reatha B|reatha brito|Natalie Colette Baker')
CLIENTS_ASK_DEFAULT = os.getenv(
    'CLIENTS_ASK',
    'Kenneth W|Cindy G|Jonathan G|Viridiana Flores|Thomas Doherty')

CLIENT_LIST_MARK = '👥 REMEMBERED CLIENTS'
_CLIENT_LINE_RE = {
    'auto': re.compile(r'^AUTO[ \t]*(.*)$', re.M),
    'ask': re.compile(r'^ASK[ \t]*(.*)$', re.M),
    'never': re.compile(r'^NEVER[ \t]*(.*)$', re.M),
}

# key -> (name as written, mode)   mode: 'auto' | 'ask' | 'never'
_clients = {}

# The payer, off the notification. "from Ryan T." / "from Thomas Doherty".
_PAYER_RE = re.compile(
    r'You\s+received\s+\$?\s*[\d,]+(?:\.\d+)?\s+from\s+(.+?)'
    r'(?=\s+\d{1,2}:\d{2}\s*[AaPp][Mm]\b|\s*\n|\s*$)', re.I)


def client_key(name):
    """'Ryan T.' and 'ryan  t' are the same person."""
    return ' '.join(re.sub(r'[.,]', ' ', (name or '').lower()).split())


def payer_name(text):
    m = _PAYER_RE.search(text or '')
    if not m:
        return None
    name = m.group(1).strip().rstrip('.').strip()
    return name or None


def _parse_client_names(raw):
    return [n.strip() for n in (raw or '').split('|') if n.strip()]


def set_client(name, mode):
    key = client_key(name)
    if not key:
        return False
    if mode is None:
        return _clients.pop(key, None) is not None
    _clients[key] = (name.strip().rstrip('.'), mode)
    return True


def load_client_defaults():
    _clients.clear()
    for name in _parse_client_names(CLIENTS_AUTO_DEFAULT):
        set_client(name, 'auto')
    for name in _parse_client_names(CLIENTS_ASK_DEFAULT):
        set_client(name, 'ask')


load_client_defaults()


def client_mode(text):
    """'auto', 'ask', or None for a payer nobody has said anything about."""
    if not CLIENTS_ENABLED:
        return None
    entry = _clients.get(client_key(payer_name(text)))
    if entry is None or entry[1] == 'never':
        return None
    return entry[1]


def _names_in(mode):
    return sorted((n for n, m in _clients.values() if m == mode), key=str.lower)


def client_list_text(note=''):
    auto, ask, never = _names_in('auto'), _names_in('ask'), _names_in('never')
    lines = [CLIENT_LIST_MARK, '']
    if note:
        lines += [note, '']
    lines.append('❤ AUTO — not forwarded, ❤ placed for you')
    lines += [f'  • {n}' for n in auto] or ['  none']
    lines += ['', '❓ ASK — forwarded, and you are asked each time']
    lines += [f'  • {n}' for n in ask] or ['  none']
    if never:
        lines += ['', '🚫 NEVER ASK AGAIN']
        lines += [f'  • {n}' for n in never]
    lines += ['',
              'Change it: /client auto NAME · /client ask NAME · '
              '/client remove NAME',
              f"AUTO {'|'.join(auto)}",
              f"ASK {'|'.join(ask)}",
              f"NEVER {'|'.join(never)}"]
    return '\n'.join(lines)


async def publish_client_list(note=''):
    """Post the list as the new record. The newest marker wins at boot."""
    try:
        await send_group(ADMIN_ID, client_list_text(note))
        return True
    except Exception as e:
        print(f"❌ [CLIENTS] list not published: {e}", flush=True)
        return False


async def recover_clients(client):
    """Read the newest client-list marker back from the private chat.

    No marker leaves the defaults in place. An unreadable chat leaves them too,
    and says so - the defaults are a safe list, the same one the user chose."""
    try:
        entity = await client.get_entity(BOT_ID)
        for message in await _marker_candidates(client, entity, (CLIENT_LIST_MARK,)):
            sender = await message.get_sender()
            if BOT_ID is None or getattr(sender, 'id', None) != BOT_ID:
                continue
            text = message.raw_text or ''
            if CLIENT_LIST_MARK not in text or not _CLIENT_LINE_RE['auto'].search(text):
                continue
            _clients.clear()
            for mode, pattern in _CLIENT_LINE_RE.items():
                found = pattern.search(text)
                for name in _parse_client_names(found.group(1) if found else ''):
                    set_client(name, mode)
            print(f"👥 [CLIENTS] recovered {len(_clients)} name(s) from the private "
                  f"chat (marker from {message.date:%m-%d %H:%M})", flush=True)
            return
        print(f"👥 [CLIENTS] no list marker - using the defaults "
              f"({len(_clients)} names)", flush=True)
    except Exception as e:
        print(f"⚠️ [CLIENTS] could not read the list back: {e} - using the "
              "defaults", flush=True)


# (rule key, source message id) for every ❤ the bot itself put on a payment.
# The reaction comes straight back to the bot as an update from Larry, and
# without this it would be read as Larry asking for a retraction - of a payment
# that was never forwarded, so the history fallback could find an OLDER copy
# with the same name and amount and take that off instead.
_bot_hearted = OrderedDict()
BOT_HEARTED_MEMORY = 2000


def note_bot_hearted(rule_key, message_id):
    _bot_hearted[(rule_key, message_id)] = True
    while len(_bot_hearted) > BOT_HEARTED_MEMORY:
        _bot_hearted.popitem(last=False)


def was_bot_hearted(rule_key, message_id):
    return (rule_key, message_id) in _bot_hearted


async def heart_as_larry(chat_id, message_id):
    """Larry's ❤ on a source payment, from the user account. True on success."""
    client = _active_client
    if client is None:
        return False
    try:
        entity = await _resolve_one(client, chat_id)
        if entity is None:
            return False
        await client(SendReactionRequest(
            peer=entity, msg_id=message_id,
            reaction=[ReactionEmoji(emoticon=CASHOUT_HEART)]))
        return True
    except Exception as e:
        print(f"❌ [CLIENTS] ❤ on {message_id} in {chat_name(chat_id)} failed: {e}",
              flush=True)
        return False


async def auto_heart_payment(chat_id, rule_key, message_id, text):
    """A remembered client paid: ❤ it instead of forwarding it.

    Returns True when the ❤ is on and the payment must NOT be forwarded."""
    if message_id is None:
        return False
    note_bot_hearted(rule_key, message_id)
    if await heart_as_larry(chat_id, message_id):
        amount = parse_received_amount(text) or 0.0
        print(f"❤️ [CLIENTS] {amount:,.2f} from {payer_name(text)} in "
              f"{chat_name(rule_key)} is Larry's - hearted, not forwarded",
              flush=True)
        return True
    _bot_hearted.pop((rule_key, message_id), None)
    await notify_admin(
        f"⚠️ {payer_name(text)} is on your auto-❤ list, but the ❤ could not be "
        f"placed on their {parse_received_amount(text) or 0:,.2f}$ in "
        f"{chat_name(rule_key)}.\n\n"
        "It was forwarded as normal so it is not lost. React to it yourself to "
        "take it off their books.")
    return False


# token -> what a button press refers to. In memory: a press after a redeploy
# is answered with "expired", and the /client command still works.
_client_prompts = OrderedDict()
CLIENT_PROMPTS_MEMORY = 300


def _prompt_token(item):
    token = os.urandom(4).hex()
    _client_prompts[token] = item
    while len(_client_prompts) > CLIENT_PROMPTS_MEMORY:
        _client_prompts.popitem(last=False)
    return token


def _buttons(rows):
    from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.row(*[InlineKeyboardButton(label, callback_data=data)
                     for label, data in row])
    return markup


def _stamp(when=None):
    when = when or datetime.now(timezone.utc)
    return when.astimezone(LOCAL_TZ).strftime('%I:%M %p - %d %b')


async def ask_about_payment(chat_id, rule_key, message_id, text, sent_at=None):
    """An ASK-mode client paid. It has been forwarded; ask whether it is Larry's."""
    if message_id is None:
        return
    name = payer_name(text)
    amount = parse_received_amount(text) or 0.0
    token = _prompt_token({'kind': 'pay', 'chat': chat_id, 'rule': rule_key,
                           'msg': message_id, 'name': name, 'amount': amount})
    try:
        await send_group(
            ADMIN_ID,
            f"❓ IS THIS PAYMENT YOURS?\n\n"
            f"{amount:,.2f}$ from {name}\n"
            f"{chat_name(rule_key)} · {_stamp(sent_at)}\n\n"
            "It has been forwarded as normal. Yes takes it back off their books "
            "and puts your ❤ on it, the same as reacting yourself.",
            reply_markup=_buttons([[('❤ Yes, mine', f'cp:y:{token}'),
                                    ('No, theirs', f'cp:n:{token}')]]))
    except Exception as e:
        print(f"❌ [CLIENTS] could not ask about {name}: {e}", flush=True)


async def offer_new_client(chat_id, rule_key, message_id):
    """Larry reacted by hand to a payment. Offer to remember the payer."""
    if not CLIENTS_ENABLED or _active_client is None:
        return
    text = await _source_message_text(_active_client, rule_key, message_id)
    name = payer_name(text)
    if not name or client_key(name) in _clients:
        return
    token = _prompt_token({'kind': 'learn', 'name': name})
    try:
        await send_group(
            ADMIN_ID,
            f"👥 REMEMBER {name}?\n\n"
            f"You just took their {parse_received_amount(text) or 0:,.2f}$ in "
            f"{chat_name(rule_key)}.\n\n"
            "Always ❤ = their payments are never forwarded, the ❤ is placed for "
            "you.\nAsk me = forwarded, and you are asked each time.",
            reply_markup=_buttons([[('❤ Always', f'cl:a:{token}'),
                                    ('❓ Ask me', f'cl:k:{token}')],
                                   [('No, never ask', f'cl:n:{token}')]]))
    except Exception as e:
        print(f"❌ [CLIENTS] could not offer {name}: {e}", flush=True)


@bot.callback_query_handler(
    func=lambda c: (getattr(c, 'data', '') or '').startswith(('cp:', 'cl:')))
async def on_client_button(call):
    user_id = getattr(call.from_user, 'id', None)
    if user_id not in LEDGER_ADMINS:
        await bot.answer_callback_query(call.id)
        return
    kind, _, rest = call.data.partition(':')
    choice, _, token = rest.partition(':')
    item = _client_prompts.pop(token, None)
    message = getattr(call, 'message', None)

    async def finish(text):
        await bot.answer_callback_query(call.id)
        if message is not None:
            try:
                await bot.edit_message_text(text, message.chat.id, message.message_id)
            except Exception as e:
                print(f"⚠️ [CLIENTS] could not update the prompt: {e}", flush=True)

    if item is None:
        await finish("⌛ That button has expired (the bot restarted since). "
                     "Use /client or react to the payment yourself.")
        return

    if item['kind'] == 'pay':
        if choice != 'y':
            await finish(f"👍 Left on their books: {item['amount']:,.2f}$ from "
                         f"{item['name']}.")
            return
        # Retract FIRST, then ❤: the ❤ comes back as a reaction update, and by
        # then it must find nothing left to do.
        note_bot_hearted(item['rule'], item['msg'])
        done = await retract_payment(item['chat'], item['msg'], LARRY_ID, by_bot=True)
        hearted = await heart_as_larry(item['chat'], item['msg'])
        if done:
            await finish(f"❤ Yours: {item['amount']:,.2f}$ from {item['name']} was "
                         "taken back off their books."
                         + ('' if hearted else "\n\n⚠️ The ❤ itself could not be "
                            "placed - react to it yourself so /mymoney counts it."))
        else:
            await finish(f"⚠️ Could not take {item['amount']:,.2f}$ from "
                         f"{item['name']} off their books - the copy was not "
                         "found. React to the original yourself.")
        return

    if item['kind'] == 'learn':
        mode = {'a': 'auto', 'k': 'ask', 'n': 'never'}.get(choice)
        set_client(item['name'], mode)
        await publish_client_list(f"Updated: {item['name']} → {mode.upper()}")
        await finish({'auto': f"❤ {item['name']} will be hearted automatically "
                              "from now on, and never forwarded.",
                      'ask': f"❓ You will be asked about {item['name']} each time.",
                      'never': f"🚫 Not asking about {item['name']} again."}[mode])


@bot.message_handler(commands=['clients', 'client'])
async def client_command(message):
    """/clients - the list. /client auto|ask|remove NAME - change it.

    Private chat, Ethan and Larry only: who Larry's own clients are is nobody
    else's business, and naming them in a group would break the one rule the
    two sides must never see broken."""
    user_id = getattr(message.from_user, 'id', None)
    if user_id not in LEDGER_ADMINS or message.chat.id != user_id:
        return
    parts = (message.text or '').split(None, 2)
    if len(parts) < 3:
        await send_group(user_id, client_list_text())
        return
    action, name = parts[1].lower(), parts[2].strip()
    mode = {'auto': 'auto', 'add': 'auto', 'ask': 'ask', 'never': 'never',
            'remove': None, 'del': None, 'delete': None}.get(action, 'bad')
    if mode == 'bad':
        await send_group(user_id, "Use /client auto NAME, /client ask NAME or "
                                  "/client remove NAME - the name as the payment "
                                  "shows it, e.g. /client auto Ryan T")
        return
    changed = set_client(name, mode)
    if mode is None and not changed:
        await send_group(user_id, f"{name} is not on the list.")
        return
    await publish_client_list(
        f"Updated: {name} → {mode.upper() if mode else 'REMOVED'}")


# ═══════════════════════ CREW COMMAND ALERTS ═══════════════════════
#
# The user's rule (2026-12-19): when anybody on the crew types a command in a
# SOURCE group - /add, /clear, /set, anything except /out - Larry is told
# privately, with the group, who, and the exact text. /out is left out because
# cashouts happen all day and are already relayed.
#
# Deliberately NOT gated by the group switch: a group out of service still
# gets its crew commands reported, because a /clear there resets the books
# that will matter the moment it is turned back on. Nothing is posted anywhere
# but Larry's private chat.

CMD_ALERTS_ENABLED = os.getenv('CMD_ALERTS', '1') not in ('0', 'false', 'False')
CMD_ALERT_SKIP = {c.strip().lower() for c in
                  os.getenv('CMD_ALERT_SKIP', 'out').split(',') if c.strip()}
_CREW_CMD_RE = re.compile(r'^\s*/([A-Za-z_]+)')
_cmd_alerted = OrderedDict()


async def alert_crew_command(chat_id, message_id, text, sender):
    if not CMD_ALERTS_ENABLED:
        return False
    rule_key = resolve_rule_key(chat_id)
    if rule_key is None:
        return False                    # source groups only
    m = _CREW_CMD_RE.match(text or '')
    if not m or m.group(1).lower() in CMD_ALERT_SKIP:
        return False
    if getattr(sender, 'bot', False):
        return False
    if getattr(sender, 'id', None) in LEDGER_ADMINS:
        return False                    # Ethan or Larry themselves
    key = (rule_key, message_id)
    if key in _cmd_alerted:
        return False
    _cmd_alerted[key] = True
    while len(_cmd_alerted) > 500:
        _cmd_alerted.popitem(last=False)

    username = getattr(sender, 'username', None)
    full = ' '.join(p for p in (getattr(sender, 'first_name', None),
                                getattr(sender, 'last_name', None)) if p)
    who = (f"@{username}" if username else full) or 'an anonymous admin'
    if username and full:
        who = f"{full} (@{username})"
    await notify_admin(
        f"⌨️ CREW COMMAND\n\n"
        f"{chat_name(rule_key)}\n"
        f"{who}: {(text or '').strip()[:800]}\n"
        f"{_stamp()}")
    return True


# ═══════════════════════ /tally — source vs our side ═══════════════════════
#
# Reads both ends of a route from the crew's last /clear in the source group -
# the point where both sets of books start again - and says exactly how far
# apart they are and why. Reading only: it posts nothing into any group, and
# its answer goes to the private chat of whoever asked.
#
#   source change − our-side change  should equal  your ❤ payments.
#
# What does not fit is listed: payments that came in, are not yours, and never
# reached our side; copies on our side with nothing behind them in the source;
# and every hand entry on our side, so a gap can be traced to a line.

TALLY_SCAN_LIMIT = int(os.getenv('TALLY_SCAN_LIMIT', '10000'))
_CLEAR_RE = re.compile(r'^\s*/clear\b', re.I)
_DEPOSIT_RE = re.compile(r'Deposit\s*=\s*\+?\s*([\d,]+(?:\.\d+)?)\s*\$', re.I)


def _in_before(text):
    """Our side's Total In just BEFORE the movement this message records."""
    total_in = parse_totals(text)[0]
    if total_in is None:
        return None
    received = parse_received_amount(text)
    if received is not None:
        return total_in - received
    dep = _DEPOSIT_RE.search(text)
    if dep:
        return total_in - _to_float(dep.group(1))
    adj = _REPORT_ADJ_RE.search(text)
    if adj and adj.group(1).lower() == 'in':
        return total_in - _to_float(adj.group(2))
    return total_in


def _message_link(chat_id, message_id):
    """t.me link to a message in a supergroup - opens for any member."""
    text = str(chat_id)
    if message_id is None or not text.startswith('-100'):
        return None
    return f"https://t.me/c/{text[4:]}/{message_id}"


def _short(text):
    first = ' '.join((text or '').split())
    m = re.search(r'(You received \S+ from [^0-9]+?)\s+\d', first)
    if m:
        return m.group(1)
    return first[:60]


def _total_jumps(rows, deleted_ok):
    """Oldest-first (date, text, id) totals messages -> every place where a
    message's Total In before its own movement is not the previous message's
    Total In after it.

    On our side a retraction deletes the copy and leaves its note, so the note
    rises by exactly its own amount - that is expected and not listed
    (deleted_ok). A drop on our side is a reset and starts the count again."""
    jumps, prev = [], None
    for date, text, _ in rows:
        before, after_in = _in_before(text), parse_totals(text)[0]
        if before is None or after_in is None:
            continue
        if prev is not None:
            jump = before - prev
            if abs(jump) > 0.005:
                adj = _REPORT_ADJ_RE.search(text)
                explained = (deleted_ok and adj and adj.group(1).lower() == 'in'
                             and abs(abs(_to_float(adj.group(2))) - jump) < 0.005)
                if deleted_ok and jump < -0.005 and abs(jump) > 500:
                    jumps.clear()       # our side reset: count from here
                elif not explained:
                    jumps.append((date, jump, _short(text)))
        prev = after_in
    return jumps


def _is_report_msg(text):
    """A period report (the crew's /report, or the bot's daily REPORT) - its
    Total In is that period's, never the running figure."""
    first = (text or '').strip().split('\n', 1)[0].lower()
    return 'report' in first


async def build_tally(client, rule_key):
    """The comparison as text, or an explanation of why it could not be done."""
    target = FORWARD_RULES[rule_key][0]
    source = await _resolve_one(client, rule_key)
    dest = await _resolve_one(client, target)
    if source is None or dest is None:
        return f"⚠️ Could not open {chat_name(rule_key)} or {chat_name(target)}."

    # Every route counts from the SAME moment: the crew's /clear of 28 Nov
    # 11:39 PM (TALLY_SINCE). A /clear found within half an hour of it is used
    # to the second; a route with none there still starts at that moment, and
    # a later /clear in one group never moves its start on its own.
    clear_msg, after, collected = None, [], []
    async for msg in client.iter_messages(source, limit=TALLY_SCAN_LIMIT):
        collected.append(msg)
        if TALLY_SINCE is not None and msg.date < TALLY_SINCE - timedelta(minutes=30):
            break
        if TALLY_SINCE is None and _CLEAR_RE.match(msg.raw_text or ''):
            sender = await msg.get_sender()
            if not getattr(sender, 'bot', False):
                clear_msg = msg
                break
    if TALLY_SINCE is not None:
        near = []
        for msg in collected:
            if (_CLEAR_RE.match(msg.raw_text or '')
                    and abs((msg.date - TALLY_SINCE).total_seconds()) <= 1800):
                sender = await msg.get_sender()
                if not getattr(sender, 'bot', False):
                    near.append(msg)
        if near:
            clear_msg = min(near, key=lambda m: abs((m.date - TALLY_SINCE).total_seconds()))
            since = clear_msg.date
            after = [m for m in collected if m.id > clear_msg.id]
        else:
            since = TALLY_SINCE
            after = [m for m in collected if m.date >= TALLY_SINCE]
    else:
        if clear_msg is None:
            return (f"⚠️ No /clear found in the last {TALLY_SCAN_LIMIT} messages of "
                    f"{chat_name(rule_key)} - nothing to count from.")
        since = clear_msg.date
        after = collected[:-1]
    after.reverse()

    payments, mine, crew_cmds, src_totals = [], [], [], []
    src_start = src_end = None
    for msg in after:
        text = msg.raw_text or ''
        sender = await msg.get_sender()
        if not getattr(sender, 'bot', False):
            m = _CREW_CMD_RE.match(text)
            if m and m.group(1).lower() not in CMD_ALERT_SKIP:
                crew_cmds.append((msg.date, text.strip()[:80]))
            continue
        if _is_report_msg(text):
            continue                # a /report shows a period, not the running total
        total_in = parse_totals(text)[0]
        amount = parse_received_amount(text)
        if total_in is not None:
            src_totals.append((msg.date, text, msg.id))
        if amount is None:
            if total_in is not None:
                src_end = total_in
            continue
        if total_in is not None:
            if src_start is None:
                src_start = total_in - amount
            src_end = total_in
        row = (msg.date, amount, payer_name(text) or '?', _catchup_signature(text),
               msg.id)
        (mine if _larry_reacted(msg) else payments).append(row)

    copies, hand, totals_seen, adjustments = Counter(), [], [], []
    totals_dated, all_copies = [], []
    adj_rows, typed_neg = [], []
    copy_rows = {}
    async for msg in client.iter_messages(dest, limit=TALLY_SCAN_LIMIT):
        if msg.date < since:
            break
        text = msg.raw_text or ''
        sender_id = getattr(msg, 'sender_id', None)
        if BOT_ID is not None and sender_id != BOT_ID:
            if re.match(r'^\s*/(add|set)\b', text, re.I):
                hand.append((msg.date, 'typed', text.strip()[:60]))
                neg = re.match(r'^\s*/add\s+-\s*([\d,]+(?:\.\d+)?)', text, re.I)
                if neg:
                    typed_neg.append((msg.date, _to_float(neg.group(1))))
            continue
        if _is_report_msg(text):
            continue
        if parse_totals(text)[0] is not None:
            totals_seen.append(text)
            totals_dated.append((msg.date, text, msg.id))
        if parse_received_amount(text) is not None:
            all_copies.append((msg.date, parse_received_amount(text),
                               payer_name(text) or '?'))
            sig = _catchup_signature(text)
            copies[sig] += 1
            copy_rows.setdefault(sig, (msg.date, parse_received_amount(text),
                                       payer_name(text) or '?'))
            continue
        dep = _DEPOSIT_RE.search(text)
        if dep:
            hand.append((msg.date, '+', f"{_to_float(dep.group(1)):,.2f}"))
            continue
        adj = _REPORT_ADJ_RE.search(text)
        if adj and adj.group(1).lower() == 'in':
            adjustments.append(abs(_to_float(adj.group(2))))
            adj_rows.append((msg.date, abs(_to_float(adj.group(2))), msg.id))

    # Oldest first. Where the books start: the first movement after the /clear,
    # or later if our side only reset after it - a DROP in Total In that no
    # message accounts for is a reset (a deleted copy shows as a rise, never a
    # drop, because its retraction note stays).
    tgt_start = tgt_end = None
    for text in reversed(totals_seen):
        before, after_in = _in_before(text), parse_totals(text)[0]
        if tgt_start is None or (tgt_end is not None and before < tgt_end - 0.01):
            tgt_start = before
        tgt_end = after_in

    missing = []
    for row in payments:
        if copies[row[3]] > 0:
            copies[row[3]] -= 1
        else:
            missing.append(row)
    leftover = []
    mine_sigs = Counter(r[3] for r in mine)
    for sig, count in copies.items():
        for _ in range(count):
            date, amount, name = copy_rows[sig]
            why = 'yours, still on their books' if mine_sigs[sig] else 'not in the source'
            leftover.append((date, amount, name, why))

    # Every "Total In adjusted down" note, paired with what caused it: a typed
    # /add -N, or ONE ❤ payment of the same figure from before it. A note with
    # neither took money off that no payment explains; a ❤ payment with no
    # note was never taken back (it was never forwarded, or is still on).
    notes = sorted(adj_rows)
    typed_left = sorted(typed_neg)
    hearts = sorted(mine)
    used_hearts, takebacks, orphans = set(), [], []
    for nd, na, nid in notes:
        t = next((x for x in typed_left if abs(x[1] - na) < 0.005
                  and 0 <= (nd - x[0]).total_seconds() <= 120), None)
        if t is not None:
            typed_left.remove(t)
            continue
        h = next((i for i, r in enumerate(hearts) if i not in used_hearts
                  and abs(r[1] - na) < 0.005
                  and -120 <= (nd - r[0]).total_seconds() <= 7 * 86400), None)
        if h is None:
            orphans.append((nd, na, nid))
        else:
            used_hearts.add(h)
            takebacks.append((hearts[h], nd))
    never_back = [r for i, r in enumerate(hearts) if i not in used_hearts]

    src_change = (src_end or 0) - (src_start or 0)
    tgt_change = (tgt_end or 0) - (tgt_start or 0)
    mine_sum = sum(r[1] for r in mine)
    gap = src_change - tgt_change - mine_sum

    def day(d):
        return d.astimezone(LOCAL_TZ).strftime('%d %b %I:%M %p')

    lines = [f"📒 TALLY — {chat_name(rule_key)} → {chat_name(target)}",
             f"From the /clear at {day(since)}", "",
             f"Source Total In change: {src_change:,.2f}$",
             f"  payments {len(payments) + len(mine)}, of which yours ❤ "
             f"{len(mine)} = {mine_sum:,.2f}$",
             f"Their side Total In change: {tgt_change:,.2f}$",
             f"  (now {tgt_end or 0:,.2f}$)", ""]
    if abs(gap) < 0.005:
        lines.append("✅ MATCHES — the difference is exactly your ❤ payments.")
    else:
        lines.append(f"❗ Their side is {abs(gap):,.2f}$ "
                     f"{'LOW' if gap > 0 else 'HIGH'} after your ❤ payments.")
    lines += ["", f"MISSING on their side (came in, not yours, never booked): "
                  f"{len(missing)} = {sum(r[1] for r in missing):,.2f}$"]
    for d, a, n, _, mid in missing:
        lines.append(f"  {day(d)}  {a:,.2f}$  {n}")
        link = _message_link(rule_key, mid)
        if link:
            lines.append(f"     original: {link}")
        near = [c for c in all_copies
                if abs((c[0] - d).total_seconds()) <= 86400
                and (abs(c[1] - a) < 0.005 or client_key(c[2]) == client_key(n))]
        near.sort(key=lambda c: abs((c[0] - d).total_seconds()))
        if near:
            for cd, ca, cn in near[:3]:
                lines.append(f"     nearest on their side: {day(cd)}  {ca:,.2f}$  {cn}")
        else:
            lines.append("     nothing like it on their side within a day")
    if not missing:
        lines.append('  none')
    lines += ["", f"EXTRA on their side: {len(leftover)} = "
                  f"{sum(r[1] for r in leftover):,.2f}$"]
    lines += [f"  {day(d)}  {a:,.2f}$  {n} ({why})"
              for d, a, n, why in sorted(leftover)] or ['  none']
    lines += ["", "TYPED on their side (/add, /set) and the deposits they made:"]
    lines += [f"  {day(d)}  {k} {v}" for d, k, v in sorted(hand)] or ['  none']
    lines += [f"Total In adjusted down {len(adjustments)} time(s) = "
              f"{sum(adjustments):,.2f}$ (your ❤ retractions and any /add -N)"]
    lines += ["", f"❤ TAKE-BACKS: {len(takebacks)} note(s) = "
                  f"{sum(r[0][1] for r in takebacks):,.2f}$ each matched to one ❤ payment"]
    lines += [f"⚠️ TAKE-BACK NOTES WITH NO ❤ PAYMENT BEHIND THEM: {len(orphans)} = "
              f"{sum(o[1] for o in orphans):,.2f}$"]
    for nd, na, nid in orphans:
        prior = [r for r in hearts if abs(r[1] - na) < 0.005 and r[0] <= nd]
        why = (f"  (the ❤ {na:,.2f}$ payments before it are all already taken back: "
               + ', '.join(f"{day(r[0])} {r[2]}" for r in prior[-3:]) + ")") if prior else \
              "  (no ❤ payment of this figure before it)"
        lines.append(f"  {day(nd)}  -{na:,.2f}${why}")
    if not orphans:
        lines.append("  none")
    lines += [f"❤ payments never taken back (never forwarded, or still on their "
              f"books): {len(never_back)} = {sum(r[1] for r in never_back):,.2f}$"]
    lines += [f"  {day(r[0])}  {r[1]:,.2f}$  {r[2]}" for r in never_back]
    crew_net = sum(_to_float(m.group(1)) for _, t in crew_cmds
                   for m in [re.match(r'^\s*/add\s+(-?\s*[\d,]+(?:\.\d+)?)', t, re.I)]
                   if m) if crew_cmds else 0.0
    typed_net = sum((_to_float(v) if k == '+' else 0) for _, k, v in hand) \
        - sum(a for _, a in typed_neg)
    lines += ["", "WHY THE NUMBERS DIFFER:",
              f"  missing on their side       {sum(r[1] for r in missing):+,.2f}$",
              f"  extra on their side         {-sum(r[1] for r in leftover):+,.2f}$",
              f"  crew /add in the source     {crew_net:+,.2f}$",
              f"  typed on their side         {-typed_net:+,.2f}$",
              f"  take-backs with no ❤        {sum(o[1] for o in orphans):+,.2f}$"]
    explained = (sum(r[1] for r in missing) - sum(r[1] for r in leftover) + crew_net
                 - typed_net + sum(o[1] for o in orphans))
    lines += [f"  = explained {explained:+,.2f}$ of the {gap:+,.2f}$ gap; "
              f"left {gap - explained:+,.2f}$"]
    # STEP CHECK. Walk the payments both sides show, in order, and at each one
    # take D = source Total In - their Total In. D may only move by your ❤
    # payments, the crew's /add in the source and what was typed on our side;
    # take those out and what is left (R) must stay flat. Every lasting step in
    # R is money gained or lost on one side, at that spot - the proof.
    def rec(text):
        return parse_received_amount(text), payer_name(text) or '?'
    src_pay = [(d, parse_totals(t)[0], *rec(t)) for d, t, _ in sorted(src_totals)
               if parse_received_amount(t) is not None]
    their_pay = [(d, parse_totals(t)[0], *rec(t)) for d, t, _ in sorted(totals_dated)
                 if parse_received_amount(t) is not None]
    used_their, pairs = set(), []
    j0 = 0
    for d, sin, amt, name in src_pay:
        for j in range(j0, len(their_pay)):
            td, tin, tamt, tname = their_pay[j]
            if (td - d).total_seconds() > 180:
                break
            if j in used_their or (d - td).total_seconds() > 180:
                continue
            if abs(tamt - amt) < 0.005 and client_key(tname) == client_key(name):
                used_their.add(j)
                pairs.append((d, sin, tin, amt, name))
                break
        while j0 < len(their_pay) and (d - their_pay[j0][0]).total_seconds() > 600:
            j0 += 1
    crew_moves = []
    for cd, t in crew_cmds:
        m = re.match(r'^\s*/add\s+(-?\s*[\d,]+(?:\.\d+)?)', t, re.I)
        if m:
            crew_moves.append((cd, _to_float(m.group(1).replace(' ', ''))))
    typed_moves = [(hd, _to_float(v)) for hd, k, v in hand if k == '+'] + \
                  [(td, -a) for td, a in typed_neg]
    steps, prev = [], None
    for d, sin, tin, amt, name in pairs:
        r = ((sin - tin) - sum(r_[1] for r_ in mine if r_[0] <= d)
             - sum(a for cd, a in crew_moves if cd <= d)
             + sum(a for hd, a in typed_moves if hd <= d))
        if prev is not None and abs(r - prev[0]) >= 0.005:
            steps.append((prev[1], d, r - prev[0], prev[2], f"{amt:,.2f}$ {name}"))
        prev = (r, d, f"{amt:,.2f}$ {name}")
    # A ❤ copy shows on our side until its take-back: a step that the
    # opposite step undoes within two days is that, not a loss.
    lasting = list(steps)
    changed = True
    while changed:
        changed = False
        for i, st in enumerate(lasting):
            k = next((k for k in range(i + 1, len(lasting))
                      if abs(lasting[k][2] + st[2]) < 0.005
                      and (lasting[k][1] - st[1]).total_seconds() <= 2 * 86400), None)
            if k is not None:
                del lasting[k]
                del lasting[i]
                changed = True
                break
    lines += ["", f"STEP CHECK ({len(pairs)} payments matched on both sides): "
                  f"{len(lasting)} lasting step(s) = {sum(x[2] for x in lasting):+,.2f}$"
                  "  (+ = their side lost it, - = their side gained it)"]
    for a_, b_, delta, after_what, before_what in lasting:
        lines.append(f"  {delta:+,.2f}$  between {day(a_)} ({after_what}) and "
                     f"{day(b_)} ({before_what})")
    if pairs:
        lines.append(f"  start R {((pairs[0][1] - pairs[0][2]) - sum(r_[1] for r_ in mine if r_[0] <= pairs[0][0])):+,.2f}$")
    src_jumps = _total_jumps(src_totals, deleted_ok=False)
    tgt_jumps = _total_jumps(list(reversed(totals_dated)), deleted_ok=True)
    lines += ["", "UNEXPLAINED JUMPS in Total In (a message's before-figure not "
                  "matching the one above it):"]
    lines += [f"  source  {day(d)}  {j:+,.2f}$  at: {w}" for d, j, w in src_jumps]
    lines += [f"  theirs  {day(d)}  {j:+,.2f}$  at: {w}" for d, j, w in tgt_jumps]
    if not src_jumps and not tgt_jumps:
        lines.append('  none')
    if crew_cmds:
        lines += ["", "Crew commands in the source since the /clear:"]
        lines += [f"  {day(d)}  {t}" for d, t in crew_cmds]
    return '\n'.join(lines)


TALLY_ON_BOOT = os.getenv('TALLY_ON_BOOT', '1') not in ('0', 'false', 'False')
TALLY_BOOT_DELAY = int(os.getenv('TALLY_BOOT_DELAY', '120'))
_tally_since = os.getenv('TALLY_SINCE', '2026-11-28T17:54:00+00:00').strip()
TALLY_SINCE = datetime.fromisoformat(_tally_since) if _tally_since else None
MONEY_ON_BOOT = os.getenv('MONEY_ON_BOOT', '1') not in ('0', 'false', 'False')


# Groups a cashout can have been booked into that are no longer on any route.
# GAFFER VENMO asked for cashouts in MH x LARRY VENMO until 2026-12-18: a
# GAFFER VENMO cashout went back to GAFFER VENMO only, never to PICCASO VENMO,
# so a range report that skipped it called those cashouts Larry's.
BOOKING_EXTRA_GROUPS = [int(x) for x in os.getenv(
    'BOOKING_EXTRA_GROUPS', '-5100231154').split(',') if x.strip()]

# Whose cashouts these are, as the user confirmed on 2026-12-20. A cashout that
# reached none of our groups is only counted as Larry's money out when he has
# said so; one that is neither is shown as "not confirmed", outside the net.
# Tags compare like _same_tag. Untagged ones are SOURCE|YYYY-MM-DD|AMOUNT.
CASHOUT_MINE = os.getenv('CASHOUT_MINE',
    'tdoherty90|Ryan-Torre|Gabereal13|Colette-Malaterre|misty-corner|reatha-brito'
    '|Zack-wambles'
    '|-1004298140797:2026-12-04:90')
CASHOUT_THEIRS = os.getenv('CASHOUT_THEIRS',
    'Johnny-hand-2|Genetta-Williams|Laura-Mingura|Jeanette-Enriquez'
    '|Michelle-surman|thumper81|Krista-Reule'
    '|-1004298140797:2026-12-03:300|-1004298140797:2026-12-05:414')


# Cashouts the user has confirmed are booked on their group, whatever the
# matcher found: TAG@YYYY-MM-DD (the day the crew paid it).
CASHOUT_BOOKED = os.getenv('CASHOUT_BOOKED',
    'thumper81@2026-12-16|Krista-Reule@2026-11-29')


def cashout_confirmed_booked(tag, at):
    key = _tag_key(tag)
    day = at.astimezone(LOCAL_TZ).strftime('%Y-%m-%d')
    for item in CASHOUT_BOOKED.split('|'):
        if '@' not in item:
            continue
        t, d = item.rsplit('@', 1)
        t = _tag_key(t)
        if d.strip() == day and key and (key == t or (min(len(key), len(t)) >= 6
                                         and (key.startswith(t) or t.startswith(key)))):
            return True
    return False


def _payee_rules(raw):
    tags, untagged = [], set()
    for item in raw.split('|'):
        item = item.strip()
        if not item:
            continue
        parts = item.split(':')
        if len(parts) == 3 and parts[0].lstrip('-').isdigit():
            untagged.add((int(parts[0]), parts[1], round(float(parts[2]), 2)))
        else:
            tags.append(_tag_key(item))
    return tags, untagged


def _payee_matches(rules, tag, src, at, amount):
    tags, untagged = rules
    key = _tag_key(tag)
    if key:
        for t in tags:
            if t and (key == t or (min(len(key), len(t)) >= 6
                                   and (key.startswith(t) or t.startswith(key)))):
                return True
        return False
    day = at.astimezone(LOCAL_TZ).strftime('%Y-%m-%d')
    return (src, day, round(amount, 2)) in untagged


def cashout_owner(tag, src, at, amount):
    """'mine', 'theirs' or None (nobody has said)."""
    if _payee_matches(_payee_rules(CASHOUT_THEIRS), tag, src, at, amount):
        return 'theirs'
    if _payee_matches(_payee_rules(CASHOUT_MINE), tag, src, at, amount):
        return 'mine'
    return None


async def find_last_clear(client, rule_key):
    """When the crew last typed /clear in a source group, or None."""
    source = await _resolve_one(client, rule_key)
    if source is None:
        return None
    async for msg in client.iter_messages(source, limit=TALLY_SCAN_LIMIT):
        if _CLEAR_RE.match(msg.raw_text or ''):
            sender = await msg.get_sender()
            if not getattr(sender, 'bot', False):
                return msg.date
    return None


_MONEY_DAY_CACHE = {}


def _money_kind(handling):
    return 'Venmo' if 'venmo' in chat_name(handling).lower() else 'Chime'


async def build_money_since(client, since, summary=False, until=None):
    """Larry's own money from one moment to now, every route - including
    routes out of service, since money is money. Reads only. summary=True
    gives the short Chime / Venmo / total block for the daily report. until,
    {source group: moment}, closes the period: nothing at or after it counts."""
    over = lambda group, at: bool(until) and group in until and at >= until[group]
    money = lambda v: f"${v:,.2f}"
    start_day = since.astimezone(LOCAL_TZ).date()
    today = datetime.now(LOCAL_TZ).date()
    last_day = (max(until.values()).astimezone(LOCAL_TZ).date() if until else today)
    days, payers, cashouts, unreadable = [], {}, [], set()
    theirs_open, unknown, booked = [], [], []
    kinds = {'Chime': [0.0, 0.0, 0, 0], 'Venmo': [0.0, 0.0, 0, 0]}  # in, out, n_in, n_out
    tot_in = tot_out = 0.0
    day = start_day
    while day <= last_day:
        # Days well past are read once and kept: their figures no longer move.
        if day in _MONEY_DAY_CACHE:
            report = _MONEY_DAY_CACHE[day]
        else:
            report = await build_my_money(client, day, include_paused=True)
            if day <= today - timedelta(days=3) and not report['unreadable']:
                _MONEY_DAY_CACHE[day] = report
        unreadable.update(report['unreadable'])
        d_in = d_out = 0.0
        for g in report['groups']:
            for d in g['deposits']:
                if d['at'] < since or over(g['handling'], d['at']):
                    continue
                d_in += d['amount']
                k = kinds[_money_kind(g['handling'])]
                k[0] += d['amount']
                k[2] += 1
                key = (chat_name(g['handling']), d['from'])
                n, v = payers.get(key, (0, 0.0))
                payers[key] = (n + 1, v + d['amount'])
            for u in g['unrelayed']:
                if u['at'] < since or over(g['handling'], u['at']):
                    continue
                row = (u['at'], u['amount'], u['text'], chat_name(g['handling']),
                       u.get('link'), u['booked_to'], u.get('booked_at'))
                if u['booked_to']:
                    booked.append(row)
                    continue
                if cashout_confirmed_booked(u.get('tag'), u['at']):
                    booked.append(row[:5] + ('its group (confirmed by you)', None))
                    continue
                owner = cashout_owner(u.get('tag'), u.get('src'), u['at'], u['amount'])
                if owner == 'theirs':
                    theirs_open.append(row)
                    continue
                if owner is None:
                    # Not relayed and nobody has said whose: Larry's by default
                    # (the user, 2026-12-22) - counted, and marked as assumed.
                    unknown.append(row)
                d_out += u['amount']
                k = kinds[_money_kind(g['handling'])]
                k[1] += u['amount']
                k[3] += 1
                cashouts.append(row)
        days.append((day, d_in, d_out))
        tot_in += d_in
        tot_out += d_out
        day += timedelta(days=1)

    stamp = since.astimezone(LOCAL_TZ).strftime('%d %b %I:%M %p')
    if until:
        stamp += f" to {max(until.values()).astimezone(LOCAL_TZ):%d %b %I:%M %p}"
    if summary:
        out = [f"📊 TOTAL SINCE THE /CLEAR ({stamp})"]
        for name, (k_in, k_out, n_in, n_out) in kinds.items():
            out += [f"{name}:",
                    f"  In ❤ {n_in} = {money(k_in)}",
                    f"  Out {n_out} = {money(k_out)}",
                    f"  Net {money(k_in - k_out)}"]
        out += ["TOTAL:",
                f"  In {money(tot_in)}",
                f"  Out {money(tot_out)}",
                f"  Net for you {money(tot_in - tot_out)}"]
        if unknown:
            out += [f"❓ Counted as yours (not relayed, not confirmed yet): "
                    f"{len(unknown)} = {money(sum(r[1] for r in unknown))}"]
            out += [f"  {r[0].astimezone(LOCAL_TZ):%d %b %I:%M %p}  {money(r[1])}  "
                    f"{r[3]}  {r[2]}" for r in sorted(unknown)]
        if unreadable:
            out.append("⚠️ Could not read: " + ', '.join(sorted(unreadable))
                       + " - those figures are missing, not zero.")
        return '\n'.join(out)
    lines = [f"💰 YOUR MONEY — since {stamp}", "",
             "BY DAY            in          out         net"]
    for day, d_in, d_out in days:
        lines.append(f"  {day:%d %b}   {money(d_in):>10}  {money(d_out):>10}  "
                     f"{money(d_in - d_out):>10}")
    lines += ["", "❤ PAYMENTS YOURS, BY PAYER"]
    for (group, name), (n, v) in sorted(payers.items(), key=lambda kv: -kv[1][1]):
        lines.append(f"  {name} ({group}): {n} = {money(v)}")
    if not payers:
        lines.append("  none")
    when = lambda at: at.astimezone(LOCAL_TZ).strftime('%d %b %I:%M %p')
    lines += ["", f"📤 YOUR CASHOUTS (confirmed yours, booked nowhere): {len(cashouts)}"]
    for at, amount, text, group, link, _, _ in sorted(cashouts):
        lines.append(f"  {when(at)}  {money(amount)}  {group}  {text}")
    if unknown:
        lines += ["", f"❓ COUNTED AS YOURS, NOT CONFIRMED YET (booked nowhere): {len(unknown)} = "
                      f"{money(sum(r[1] for r in unknown))}"]
        for at, amount, text, group, link, _, _ in sorted(unknown):
            lines.append(f"  {when(at)}  {money(amount)}  {group}  {text}  {link or ''}")
    lines += ["", f"🚨 THEIRS BUT BOOKED NOWHERE (not counted): {len(theirs_open)} = "
                  f"{money(sum(r[1] for r in theirs_open))}"]
    for at, amount, text, group, link, _, _ in sorted(theirs_open):
        lines.append(f"  {when(at)}  {money(amount)}  {group}  {text}  {link or ''}")
    if not theirs_open:
        lines.append("  none")
    if booked:
        lines += ["", f"✅ BOOKED ON ANOTHER ROUTE'S GROUP (theirs): {len(booked)} = "
                      f"{money(sum(r[1] for r in booked))}"]
        for at, amount, text, group, link, to, b_at in sorted(booked):
            lines.append(f"  {when(at)}  {money(amount)}  {group}  {text}  → {to}"
                         + (f" {when(b_at)}" if b_at else '') + f"  {link or ''}")
    lines += ["", f"TOTAL IN (yours): {money(tot_in)}",
              f"TOTAL OUT (yours): {money(tot_out)}",
              f"NET FOR YOU: {money(tot_in - tot_out)}"]
    if unreadable:
        lines += ["", "⚠️ Could not read: " + ', '.join(sorted(unreadable))
                  + " — those figures are missing, not zero."]
    return '\n'.join(lines)


# One-off cashout fixes, with the user's go-ahead (2026-12-20).
#
# 1. A plain "/out 200 $thumper81" was posted into CHIME PICCASO by the bot.
#    The bot never sees its own messages, so it booked nothing - and Ethan had
#    already booked that cashout by hand. The stray message is deleted so
#    nobody reads it as a second cashout.
# 2. Krista-Reule-1 $75 (29 Nov 10:24 AM, paid in Chime Rev) never reached
#    CHIME GAFFER. CHIME GAFFER is searched for any sign of it first; only if
#    there is none is it booked, once, through the ledger in the shape /out
#    posts - even though the group is paused, because the user asked for it.
FIX_SINCE = datetime.fromisoformat('2026-12-20T00:00:00+00:00')
STRAY_GROUP, STRAY_TEXT = -5350880041, '/out 200 $thumper81'
LATE_GROUP, LATE_AMOUNT, LATE_TAG = -5580596463, 75.0, 'krista'
LATE_PAID_AT = datetime.fromisoformat('2026-11-29T04:39:00+00:00')   # 10:24 AM NPT
FIX_CASHOUTS = os.getenv('FIX_CASHOUTS', '0') not in ('0', 'false', 'False')
_late_note = 'Late booking: $Krista-Reule-1 cashout of 29 Nov'


def _ledger_line(amount, after):
    return (f"📤 Out = -{amount:,.2f}$\n\n📊 Group Total:\n"
            f"➕ Total In : {after[0]:,.2f}$\n➖ Total Out: {after[1]:,.2f}$")


async def fix_cashouts(client):
    if not FIX_CASHOUTS:
        return
    log = lambda m: print(f"🧾 [FIX] {m}", flush=True)
    # 1. the stray text
    try:
        entity = await _resolve_one(client, STRAY_GROUP)
        async for msg in client.iter_messages(entity, limit=500):
            if msg.date < FIX_SINCE:
                break
            if (getattr(msg, 'sender_id', None) == BOT_ID
                    and ' '.join((msg.raw_text or '').split()) == STRAY_TEXT):
                # A basic group numbers messages per account: the id Larry's
                # account sees is not the bot's, so delete it as Larry.
                await client.delete_messages(entity, [msg.id], revoke=True)
                log(f"deleted the stray '{STRAY_TEXT}' (msg {msg.id}) in "
                    f"{chat_name(STRAY_GROUP)}")
    except Exception as e:
        log(f"could not delete the stray message: {e}")

    # 2a. what both groups said around her cashout, for the record
    try:
        lo, hi = LATE_PAID_AT - timedelta(minutes=40), LATE_PAID_AT + timedelta(minutes=40)
        for group in (-1002335630148, LATE_GROUP):
            ent = await _resolve_one(client, group)
            rows = []
            async for msg in client.iter_messages(ent, offset_date=hi, limit=400):
                if msg.date < lo:
                    break
                sender = await msg.get_sender()
                who = ('BOT' if getattr(msg, 'sender_id', None) == BOT_ID else
                       'bot' if getattr(sender, 'bot', False) else
                       ('@' + (getattr(sender, 'username', None) or str(msg.sender_id))))
                rows.append(f"{msg.date.astimezone(LOCAL_TZ):%d %b %I:%M:%S %p} {who}: "
                            f"{' '.join((msg.raw_text or '[media]').split())[:90]}")
            for r in reversed(rows):
                log(f"[{chat_name(group)}] {r}")
    except Exception as e:
        log(f"context read failed: {e}")

    # 2. Krista's 75 - proof first
    try:
        entity = await _resolve_one(client, LATE_GROUP)
        hits, latest_totals, done = [], None, False
        async for msg in client.iter_messages(entity, limit=TALLY_SCAN_LIMIT):
            if msg.date < LATE_PAID_AT - timedelta(minutes=10):
                break
            text = msg.raw_text or ''
            flat = ' '.join(text.split())
            from_bot = getattr(msg, 'sender_id', None) == BOT_ID
            if from_bot and latest_totals is None:
                ti, to = parse_totals(text)
                if ti is not None and to is not None:
                    latest_totals = (ti, to, msg.date)
            if from_bot and msg.date >= FIX_SINCE and flat.startswith(
                    f"📤 Out = -{LATE_AMOUNT:,.2f}$") and _late_note in flat:
                done = True
            if LATE_TAG in flat.lower() and (_OUT_CMD_RE.search(text)
                                             or 'krista-reule' in flat.lower()):
                hits.append((msg.date, 'names her', flat[:80]))
            elif _OUT_CMD_RE.search(text) and out_amount(text) == LATE_AMOUNT:
                who = 'bot relay' if from_bot else 'typed'
                if from_bot and _out_tag(text):
                    continue        # a relay for somebody else, by its cashtag
                hits.append((msg.date, who, flat[:80]))
        when = lambda d: d.astimezone(LOCAL_TZ).strftime('%d %b %I:%M %p')
        log(f"searched {chat_name(LATE_GROUP)} from {when(LATE_PAID_AT)} for the "
            f"{LATE_AMOUNT:,.2f}$ Krista-Reule cashout")
        if done:
            log("already booked by this fix - nothing to do")
            return
        if hits:
            for d, why, flat in hits:
                log(f"  possible booking: {when(d)}  {why}  {flat}")
            log("NOT booking - check the lines above")
            await notify_admin("🧾 Krista-Reule $75: possible earlier booking in "
                               f"{chat_name(LATE_GROUP)} - not booked again.")
            return
        log("  nothing - no /out 75 and no mention of her anywhere")
        before = ledger_snapshot(LATE_GROUP)
        if latest_totals is None or (round(latest_totals[0], 2), round(latest_totals[1], 2)) \
                != (round(before[0], 2), round(before[1], 2)):
            log(f"NOT booking - the ledger {before} does not match the group's "
                f"last totals {latest_totals}")
            return
        after = (before[0], before[1] + LATE_AMOUNT)
        text = _ledger_line(LATE_AMOUNT, after) + f"\n\n{_late_note}"
        await bot.send_message(LATE_GROUP, text)     # past the pause, on purpose
        ledger_commit(LATE_GROUP, after, f" {_late_note}")
        log(f"BOOKED {LATE_AMOUNT:,.2f}$ out in {chat_name(LATE_GROUP)}: "
            f"Total Out {before[1]:,.2f} -> {after[1]:,.2f}")
        await notify_admin(f"🧾 Booked Krista-Reule $75 in {chat_name(LATE_GROUP)}: "
                           f"Total Out {before[1]:,.2f}$ → {after[1]:,.2f}$")
    except Exception as e:
        log(f"Krista booking failed, nothing booked: {e}")


# One cashout Piccaso asked for while the cashout flow was stopped: the crew paid
# it on 29 Dec 8:25 AM and it was never booked. The user said to book it
# (2026-12-30). Once: any 70.00$ Out line since the request means it is done, the
# read goes ALL the way back to the request, and after a day this never runs.
LATE_OUT_GROUP, LATE_OUT_AMOUNT, LATE_OUT_TAG = -5350880041, 70.0, '$Kimberly-Armes'
LATE_OUT_ASKED = datetime.fromisoformat('2026-12-29T01:39:00+00:00')
LATE_OUT_UNTIL = datetime.fromisoformat('2026-12-31T11:00:00+00:00')


async def book_late_out(client, now=None):
    log = lambda m: print(f"🧾 [LATE-OUT] {m}", flush=True)
    if (now or datetime.now(timezone.utc)) >= LATE_OUT_UNTIL:
        return
    try:
        entity = await _resolve_one(client, LATE_OUT_GROUP)
        latest, reached = None, False
        async for msg in client.iter_messages(entity, limit=None):
            if msg.date < LATE_OUT_ASKED:
                reached = True
                break
            if getattr(msg, 'sender_id', None) != BOT_ID:
                continue
            text = msg.raw_text or ''
            if f"Out = -{LATE_OUT_AMOUNT:,.2f}$" in text:
                log("already booked - nothing to do")
                return
            if latest is None and None not in parse_totals(text):
                latest = tuple(round(v, 2) for v in parse_totals(text))
        if not reached:
            log("could not read far enough back - nothing done")
            return
        before = ledger_snapshot(LATE_OUT_GROUP)
        if latest != (round(before[0], 2), round(before[1], 2)):
            log(f"NOT done - ledger {before} does not match the last totals {latest}")
            return
        after = (before[0], before[1] + LATE_OUT_AMOUNT)
        if not await send_group(LATE_OUT_GROUP, _ledger_line(LATE_OUT_AMOUNT, after)
                                + f"\n\n{LATE_OUT_TAG}"):
            log("NOT posted - books unchanged")
            return
        ledger_commit(LATE_OUT_GROUP, after, " (late cashout booked)")
        log(f"Total Out {before[1]:,.2f} -> {after[1]:,.2f}")
    except Exception as e:
        log(f"failed: {e}")


# Read-only: the days on which the two ends' Total Out moved by different sums,
# logged as [OUT-DAY] so each gap can be traced to a cashout. (2026-12-30)
OUT_DAYS = [(-1002335630148, -5580596463, '2026-12-02', '20'),
            (-1002335630148, -5580596463, '2026-12-07', '130'),
            (-1003894781195, -5350880041, '2026-12-05', '60')]


async def log_out_days(client):
    log = lambda m: print(f"🔎 [OUT-DAY] {m}", flush=True)
    for source, target, day, figure in OUT_DAYS:
        start = datetime.fromisoformat(day).replace(tzinfo=LOCAL_TZ)
        end = start + timedelta(days=1)
        for group in (source, target):
            try:
                entity = await _resolve_one(client, group)
                rows = []
                async for msg in client.iter_messages(
                        entity, offset_date=end, limit=TALLY_SCAN_LIMIT):
                    if msg.date < start:
                        break
                    text = ' '.join((msg.raw_text or '').split())
                    if not (re.search(r'/out|Out = -|Total Out adjusted', text, re.I)
                            or (parse_received_amount(text) is None
                                and re.search(rf'(?<![\d.,]){figure}(?![\d,])', text))):
                        continue
                    who = 'bot' if getattr(msg, 'sender_id', None) == BOT_ID else 'other'
                    rows.append(f"{msg.date.astimezone(LOCAL_TZ):%d %b %I:%M:%S %p} "
                                f"{who} out={parse_totals(msg.raw_text or '')[1]} "
                                f"{text[:110]}")
                log(f"== {chat_name(group)} {day}: {len(rows)} rows")
                for row in reversed(rows):
                    log(row)
            except Exception as e:
                log(f"{chat_name(group)} {day} failed: {e}")


async def probe_14(client):
    """One-off, read-only: every row on both sides that could hold the last
    $14 of the GROUP 2 / CHIME PICCASO gap. Logged as [PROBE]."""
    if os.getenv('PROBE_14', '0') in ('0', 'false', 'False'):
        return
    names = ('cayce p', 'shana b', 'cynthia l')
    windows = [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in (
        ('2026-11-28T17:00:00+00:00', '2026-11-29T02:00:00+00:00'),
        ('2026-12-04T18:15:00+00:00', '2026-12-05T06:15:00+00:00'),
        ('2026-12-12T04:15:00+00:00', '2026-12-12T16:15:00+00:00'),
        ('2026-12-15T20:45:00+00:00', '2026-12-16T08:45:00+00:00'))]
    for group in (-1003894781195, -5350880041):
        try:
            ent = await _resolve_one(client, group)
            rows = []
            async for msg in client.iter_messages(ent, limit=TALLY_SCAN_LIMIT):
                if msg.date < windows[0][0]:
                    break
                if not any(lo <= msg.date <= hi for lo, hi in windows):
                    continue
                text = ' '.join((msg.raw_text or '').split())
                low = text.lower()
                early = msg.date <= windows[0][1]
                if not (early or any(n in low for n in names) or ' 14.0' in text
                        or '14.00$' in text):
                    continue
                ti = parse_totals(msg.raw_text or '')[0]
                rows.append(f"{msg.date.astimezone(LOCAL_TZ):%d %b %I:%M:%S %p} "
                            f"#{msg.id} in={ti} {text[:110]}")
            for r in reversed(rows):
                print(f"🔎 [PROBE] [{chat_name(group)}] {r}", flush=True)
        except Exception as e:
            print(f"🔎 [PROBE] {chat_name(group)} failed: {e}", flush=True)


# Payments the user has said are his, hearted once: (source, message id, name,
# amount). For payments that were NEVER forwarded - the ❤ only makes the money
# reports count them, and no group's books are touched.
CONFIRMED_HEARTS = [(-1002335630148, 24763, 'Cindy G', 5.0)]    # 17 Dec 10:45 PM


async def heart_confirmed(client):
    """Place each CONFIRMED_HEARTS ❤ that is not there yet. Safe on every boot:
    the message is read first, and must carry exactly that name and amount."""
    log = lambda m: print(f"❤️ [CONFIRMED] {m}", flush=True)
    for chat_id, message_id, name, amount in CONFIRMED_HEARTS:
        what = f"{amount:,.2f} from {name} ({chat_name(chat_id)} #{message_id})"
        try:
            entity = await _resolve_one(client, chat_id)
            found = await client.get_messages(entity, ids=[message_id])
            msg = found[0] if found else None
            text = getattr(msg, 'raw_text', None) or ''
            if (client_key(payer_name(text)) != client_key(name)
                    or parse_received_amount(text) != amount):
                log(f"{what}: the message does not match - NOT hearted: "
                    f"{_short(text)!r}")
                continue
            if _larry_reacted(msg):
                log(f"{what}: already hearted - nothing to do")
                continue
            # Noted first, so the ❤ coming back is not read as a retraction.
            note_bot_hearted(resolve_rule_key(chat_id) or chat_id, message_id)
            done = await heart_as_larry(chat_id, message_id)
            log(f"{what}: {'hearted' if done else 'the heart could NOT be placed'}")
        except Exception as e:
            log(f"{what}: failed: {e}")


async def log_missed_clients(client):
    """Read-only: payments since TALLY_SINCE from a remembered client that carry
    no ❤, with whether our side has a copy. Logged as [MISSED]; changes nothing."""
    log = lambda m: print(f"🔍 [MISSED] {m}", flush=True)
    if TALLY_SINCE is None:
        return
    for rule_key, targets in list(FORWARD_RULES.items()):
        try:
            source = await _resolve_one(client, rule_key)
            missed, seen, hearted = [], 0, 0
            async for msg in client.iter_messages(source, limit=TALLY_SCAN_LIMIT):
                if msg.date < TALLY_SINCE:
                    break
                text = msg.raw_text or ''
                entry = _clients.get(client_key(payer_name(text)))
                if entry is None or parse_received_amount(text) is None:
                    continue
                sender = await msg.get_sender()
                if not getattr(sender, 'bot', False) or _is_report_msg(text):
                    continue
                seen += 1
                if _larry_reacted(msg):
                    hearted += 1
                else:
                    missed.append((msg, entry))
            copies = {}
            for target in targets if missed else []:
                dest = await _resolve_one(client, target)
                async for msg in client.iter_messages(dest, limit=TALLY_SCAN_LIMIT):
                    if msg.date < TALLY_SINCE:
                        break
                    if parse_received_amount(msg.raw_text or '') is not None:
                        copies.setdefault(_catchup_signature(msg.raw_text), []).append(
                            (msg.date, target))
            log(f"{chat_name(rule_key)}: {seen} from remembered clients, "
                f"{hearted} hearted, {len(missed)} not")
            for msg, (name, mode) in reversed(missed):
                text = msg.raw_text
                there = sorted({chat_name(t) for d, t in
                                copies.get(_catchup_signature(text), [])
                                if timedelta(minutes=-2) <= d - msg.date
                                <= timedelta(days=1)})
                log(f"  {msg.date.astimezone(LOCAL_TZ):%d %b %I:%M %p}  "
                    f"{parse_received_amount(text):,.2f}$  {name} [{mode}]  "
                    f"{'booked in ' + ', '.join(there) if there else 'no copy on our side'}"
                    f"  {_message_link(rule_key, msg.id) or ''}")
        except Exception as e:
            log(f"{chat_name(rule_key)} failed: {e}")


# The one finished loop: from the crew's /clear of 28 Nov 11:39 PM (TALLY_SINCE)
# to their next one, on 29 Dec 2026. The user asked for it on record (30 Dec).
CYCLE_END_DAY = datetime.fromisoformat('2026-12-29T00:00:00+00:00')
CYCLE_RECORD = os.getenv('CYCLE_RECORD', '1') not in ('0', 'false', 'False')


async def find_cycle_ends(client):
    """{source group: when the crew's 29 Dec /clear was typed there}."""
    ends = {}
    for rule_key in FORWARD_RULES:
        source = await _resolve_one(client, rule_key)
        async for msg in client.iter_messages(source, limit=TALLY_SCAN_LIMIT):
            if msg.date < CYCLE_END_DAY:
                break
            if (msg.date < CYCLE_END_DAY + timedelta(days=1)
                    and _CLEAR_RE.match(msg.raw_text or '')):
                sender = await msg.get_sender()
                if not getattr(sender, 'bot', False):
                    ends[rule_key] = msg.date       # the day's first wins
    return ends


async def log_cycle(client):
    """Read-only: the finished loop's record, logged as [CYCLE] - each group's
    own running totals at the end of every day, then Larry's own money."""
    if not CYCLE_RECORD or TALLY_SINCE is None:
        return
    log = lambda m: print(f"📘 [CYCLE] {m}", flush=True)
    when = lambda d: d.astimezone(LOCAL_TZ).strftime('%d %b %I:%M:%S %p')
    try:
        ends = await find_cycle_ends(client)
        if set(ends) != set(FORWARD_RULES):
            log("no 29 Dec /clear in: " + ', '.join(
                chat_name(k) for k in FORWARD_RULES if k not in ends))
        if not ends:
            return
        groups = []
        for rule_key, end in ends.items():
            groups.append((rule_key, 'crew', end))
            groups += [(t, 'ours', end) for t in FORWARD_RULES[rule_key]]
        groups += [(g, 'ours', max(ends.values())) for g in BOOKING_EXTRA_GROUPS]
        for chat_id, side, end in groups:
            try:
                entity = await _resolve_one(client, chat_id)
                before, by_day, got, n = None, {}, 0.0, 0
                async for msg in client.iter_messages(entity, limit=TALLY_SCAN_LIMIT):
                    if msg.date >= end:
                        continue
                    text = msg.raw_text or ''
                    totals = parse_totals(text)
                    if None in totals or _is_report_msg(text):
                        if msg.date < TALLY_SINCE - timedelta(days=2):
                            break
                        continue
                    if msg.date < TALLY_SINCE:
                        before = (msg.date, totals)
                        break
                    # Newest first, so the first one met is that day's last.
                    by_day.setdefault(msg.date.astimezone(LOCAL_TZ).date(),
                                      (msg.date, totals))
                    amount = parse_received_amount(text)
                    if amount is not None:
                        got, n = got + amount, n + 1
                name = f"{chat_name(chat_id)} ({side})"
                log(f"{name}: to {when(end)}; {n} payments = {got:,.2f}")
                if before:
                    log(f"{name}: BEFORE {when(before[0])} in={before[1][0]:.2f} "
                        f"out={before[1][1]:.2f}")
                for day in sorted(by_day):
                    at, (t_in, t_out) = by_day[day]
                    log(f"{name}: DAY {day:%Y-%m-%d} in={t_in:.2f} out={t_out:.2f} "
                        f"last {when(at)}")
            except Exception as e:
                log(f"{chat_name(chat_id)} failed: {e}")
        for summary in (False, True):
            text = await build_money_since(client, TALLY_SINCE, summary=summary,
                                           until=ends)
            for line in text.splitlines():
                log(f"MINE {line}")
        log("done")
    except Exception as e:
        log(f"failed: {e}")


async def boot_tally(client):
    """After every start: every route's tally to Larry privately, and into the
    log so it can be read without anyone typing /tally. Read-only."""
    await asyncio.sleep(TALLY_BOOT_DELAY)
    await fix_cashouts(client)
    await book_late_out(client)
    await log_out_days(client)
    await probe_14(client)
    await heart_confirmed(client)
    await log_missed_clients(client)
    await log_cycle(client)
    for rule_key in list(FORWARD_RULES):
        # Paused routes too: the money that went through them before the pause
        # still has to tally, and reading changes nothing.
        try:
            text = await build_tally(client, rule_key)
            if route_paused(rule_key):
                text = "(route paused now - counted anyway)\n" + text
        except Exception as e:
            text = f"⚠️ Tally for {chat_name(rule_key)} failed: {e}"
        for line in text.splitlines():
            print(f"📒 [TALLY] {line}", flush=True)
        try:
            for part in split_message(text):
                await send_group(ADMIN_ID, part)
        except Exception as e:
            print(f"⚠️ [TALLY] DM failed: {e}", flush=True)
    if not MONEY_ON_BOOT:
        return
    try:
        # The fixed start first, like the tally and the nightly report: a later
        # /clear by the crew (29 Dec 2026) must not shorten this report.
        since = TALLY_SINCE
        for rule_key in FORWARD_RULES:
            if since:
                break
            since = await find_last_clear(client, rule_key)
        if since is None:
            print("💰 [MONEY] no /clear found - no since-report", flush=True)
            return
        text = await build_money_since(client, since)
    except Exception as e:
        text = f"⚠️ Money report since the /clear failed: {e}"
    for line in text.splitlines():
        print(f"💰 [MONEY] {line}", flush=True)
    try:
        for line in (await build_money_since(client, since, summary=True)).splitlines():
            print(f"💰 [MONEY-SUM] {line}", flush=True)
    except Exception as e:
        print(f"⚠️ [MONEY-SUM] {e}", flush=True)
    try:
        for part in split_message(text):
            await send_group(ADMIN_ID, part)
    except Exception as e:
        print(f"⚠️ [MONEY] DM failed: {e}", flush=True)


@bot.message_handler(commands=['tally'])
async def tally_command(message):
    """/tally - every route. /tally piccaso - one. Private, Ethan and Larry."""
    user_id = getattr(message.from_user, 'id', None)
    if user_id not in LEDGER_ADMINS or message.chat.id != user_id:
        return
    if _active_client is None:
        await send_group(user_id, "⚠️ The user account is not connected, so the "
                                  "groups cannot be read right now.")
        return
    parts = (message.text or '').split()
    if len(parts) > 1:
        members = resolve_group(parts[1]) or []
        rules = sorted({resolve_rule_key(c) for c in members} - {None})
        if not rules:
            await send_group(user_id, f"I do not know a route called '{parts[1]}'. "
                                      "Try /tally piccaso, /tally gaffer or /tally.")
            return
    else:
        rules = list(FORWARD_RULES)
    await send_group(user_id, "📒 Reading the groups back from the last /clear - "
                              "this can take a minute...")
    for rule_key in rules:
        try:
            text = await build_tally(_active_client, rule_key)
        except Exception as e:
            text = f"⚠️ Tally for {chat_name(rule_key)} failed: {e}"
        for part in split_message(text):
            await send_group(user_id, part)



@bot.message_handler(content_types=CAPTIONED_TYPES, func=media_concerns_cashout)
async def cashout_caption(message):
    """Media the cashout flow cares about - see media_concerns_cashout().

    forward_text below is text-only on purpose and never sees this message.
    Only the cashout path runs: process_incoming is deliberately NOT called
    here, so a screenshot can never be booked as a payment notification."""
    await cashout_from_bot_api(message)


# An edit reaches the CASHOUT path and nothing else.
#
# The crew write the message and edit the /out onto it, so without this the
# answer to a cashout is simply never seen: the request stays open, the ❤ never
# lands, the money is never booked and the chase runs on. That was live until
# 2026-08-09 - `edited_message` was not even in allowed_updates.
#
# process_incoming() is deliberately NOT called here, and must never be. A
# payment notification that gets edited would otherwise be forwarded and booked
# a SECOND time, inventing a deposit. Same reasoning as cashout_caption above.
@bot.edited_message_handler(content_types=CAPTIONED_TYPES,
                            func=media_concerns_cashout)
async def cashout_caption_edited(message):
    await cashout_from_bot_api(message, is_edit=True)


@bot.edited_message_handler(content_types=['text'])
async def cashout_text_edited(message):
    await cashout_from_bot_api(message, is_edit=True)


@bot.message_handler(content_types=['text'])
async def forward_text(message):
    sender_is_bot = bool(getattr(message.from_user, 'is_bot', False))
    sent_at = (datetime.fromtimestamp(message.date, tz=timezone.utc)
               if getattr(message, 'date', None) else None)
    sender = getattr(message, 'from_user', None)
    await cashout_from_bot_api(message)
    await process_incoming(message.chat.id, message.text, 'bot-api',
                           from_bot=sender_is_bot, sent_at=sent_at,
                           source_msg_id=message.message_id,
                           user_id=getattr(sender, 'id', None),
                           username=getattr(sender, 'username', None))


# ---------------------------------------------------------------------------
# Telethon listener
# ---------------------------------------------------------------------------

def _parse_source_bots():
    ids, usernames = set(), set()
    for item in SOURCE_BOTS.split(','):
        item = item.strip().lstrip('@')
        if not item:
            continue
        if item.lstrip('-').isdigit():
            ids.add(int(item))
        else:
            usernames.add(item.lower())
    return ids, usernames


def _configured_source_chats():
    if TELETHON_SOURCE_CHATS.strip():
        return [int(c.strip()) for c in TELETHON_SOURCE_CHATS.split(',') if c.strip()]
    # Both ends of a cashout route are watched too: the chime groups because the
    # requests start there, and the handling groups because the /out answering
    # one is a human message the Bot API may never deliver.
    chats = list(FORWARD_RULES.keys())
    for source, route in CASHOUT_ROUTES.items():
        for chat_id in (source, route['handling']):
            if chat_id not in chats:
                chats.append(chat_id)
    return chats


def _is_plain_text(message):
    """Mirrors the Bot API handler's content_types=['text']: text only, no
    photos, videos, documents, stickers or their captions. A message carrying
    only a link preview is still plain text."""
    if message.media is None:
        return True
    return isinstance(message.media, MessageMediaWebPage)


def _is_target_sender(sender, bot_ids, bot_usernames):
    if sender is None:
        return False
    if bot_ids or bot_usernames:
        username = (getattr(sender, 'username', '') or '').lower()
        return sender.id in bot_ids or username in bot_usernames
    # Nothing configured: accept any bot. Humans already arrive via the Bot API.
    return bool(getattr(sender, 'bot', False))


async def _resolve_one(client, chat_id):
    """Try both spellings of a chat id and return whichever resolves."""
    for candidate in [chat_id] + _id_variants(chat_id):
        try:
            return await client.get_entity(candidate)
        except Exception:
            continue
    return None


# Told about once per process, not once per reconnect. The userbot reconnects
# on a loop, and an alert that repeats every few seconds is one nobody reads.
_missing_sources_told = set()


async def warn_missing_sources(missing):
    """A source group in the table that cannot be seen is a silent hole.

    This was a real incident on 2026-08-18: MH x LARRY VENMO was re-created,
    which gives it a NEW id even under the same name, and the old id sat in
    FORWARD_RULES resolving to nothing. Payments went on arriving in the group
    for half an hour and none of them were forwarded. The only trace was one
    console line nobody was watching - the exact silent failure this bot
    exists to remove everywhere else.

    Ethan and Larry, never the crew: there is nothing here they can act on."""
    fresh = [c for c in missing if c not in _missing_sources_told]
    if not fresh:
        return
    _missing_sources_told.update(fresh)
    names = '\n'.join(f"• {chat_name(c)} ({c})" for c in fresh)
    print(f"🚨 [TELETHON] unreachable source chat(s): {fresh}", flush=True)
    await warn_unreachable(await dm_handles(
        CASHOUT_ADMIN_HANDLES,
        "🚨 A group in the forwarding table cannot be seen:\n\n"
        f"{names}\n\n"
        "NOTHING posted there is being forwarded, and no payment from it is "
        "reaching its group or its books.\n\n"
        "Usually one of three things: the group was deleted, the account was "
        "removed from it, or it was RE-CREATED - a new group has a new id even "
        "with the same name and the same people.\n\n"
        "Everything else is still running normally."))


async def _resolve_source_chats(client, wanted):
    """Resolve each configured chat separately so one bad id cannot stop the
    listener from starting on the good ones."""
    resolved, missing = [], []
    for chat_id in wanted:
        entity = await _resolve_one(client, chat_id)
        if entity is None:
            print(f"⚠️ [TELETHON] Could not resolve source chat {chat_id} - skipping it.", flush=True)
            missing.append(chat_id)
            continue
        title = getattr(entity, 'title', None) or getattr(entity, 'username', '')
        print(f"👁️ [TELETHON] Watching {chat_id} ({title})", flush=True)
        resolved.append(entity)

    # Never at the cost of the listener: a failed alert must not stop the good
    # chats being watched, which is the same rule the loop above follows.
    if missing:
        try:
            await warn_missing_sources(missing)
        except Exception as e:
            print(f"⚠️ [TELETHON] could not report the missing source(s): {e}",
                  flush=True)
    return resolved


def _catchup_signature(text):
    """Content key for one notification that survives forwarding.

    TWO things are rewritten on the way out, and neither can be part of the key.
    The timestamp becomes the real send time. The totals become this target's
    own ledger figures, which is the whole point of the ledger - so they match
    the source only until the books first diverge, and from then on every
    delivered copy looks like a different message. That made the sweep re-send
    the entire window on each connect, and it re-runs on every reconnect, not
    just on boot.

    What is left - the name and the amount - is identical in the source and in
    the copy sitting in the target group."""
    stripped = _STAMP_RE.sub('', text or '')
    stripped = _TOTAL_IN_SUB.sub(r'\1', stripped)
    stripped = _TOTAL_OUT_SUB.sub(r'\1', stripped)
    return ' '.join(stripped.split())


def _retraction_mark(msg):
    """Was this payment taken back by a reaction on it?

    retract_payment() DELETES the forwarded copy out of the target group, and
    the copy being absent is the only thing catch_up() has to go on. A retracted
    payment therefore reads exactly like one that was never delivered, so the
    next deploy re-sent it and re-booked the money - undoing the retraction and
    putting a payment the group had taken back into its books a second time.

    Seen live in CHIME GAFFER on 2026-08-10: two retracted $5 payments both back
    on the books within a minute of a restart, +10.00$ against a ledger that was
    correct before the deploy.

    The reaction that retracted it is still sitting on the original, and that is
    the durable record - the same role the ❤ plays for a cashout request.
    Returns 'admin' when somebody who can retract reacted, 'unconfirmed' when
    Telegram will not say who did, and None when this is not a retraction.

    Only Ethan and Larry can retract, so a stranger's reaction is not one and
    must not hold a real payment back. When Telegram gives no peers at all the
    reaction IS treated as a retraction: a payment held back can be sent by hand
    afterwards, and a double-booking cannot be taken back. Same direction as
    _delivered_signatures()."""
    reactions = getattr(msg, 'reactions', None)
    if reactions is None or not getattr(reactions, 'results', None):
        return None
    peers = []
    for recent in (getattr(reactions, 'recent_reactions', None) or []):
        user_id = getattr(getattr(recent, 'peer_id', None), 'user_id', None)
        if user_id is not None:
            peers.append(user_id)
    if not peers:
        return 'unconfirmed'
    # The bot's own reaction is the mark /undo leaves - the bot reacts on a
    # payment in a retract source for no other reason.
    return 'admin' if any(uid in LEDGER_ADMINS or (BOT_ID and uid == BOT_ID)
                          for uid in peers) else None


async def _delivered_signatures(client, target):
    """What is already sitting in a target group, and how far back that is known.

    Returns (counts, reached). `reached` is the oldest moment the scan actually
    accounted for; anything older than it cannot be judged and must not be
    guessed at.

    Sender attribution is deliberately NOT used. Telegram credits a post in a
    channel to the channel itself rather than to the bot that sent it, and a
    post by an anonymous admin to the group - so filtering on the bot's own id
    can match nothing at all and make a fully delivered window look entirely
    missing. Content is the honest test: if the text is already in the group it
    has been delivered, whoever Telegram says put it there. A human pasting the
    same text would count too, which errs towards staying quiet - the right
    direction, because a missed payment can still be backfilled by hand and a
    duplicate cannot be taken back."""
    counts = Counter()
    entity = await _resolve_one(client, target)
    if entity is None:
        return None, None               # unreadable: caller must not guess
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=CATCHUP_LOOKBACK_MINUTES)

    scanned = 0
    last_date = None
    covered_window = False
    async for msg in client.iter_messages(entity, limit=CATCHUP_TARGET_SCAN_LIMIT):
        scanned += 1
        last_date = msg.date
        if msg.date < cutoff:
            covered_window = True       # read right past the far edge
            break
        if msg.raw_text:
            counts[_catchup_signature(msg.raw_text)] += 1

    if covered_window or scanned < CATCHUP_TARGET_SCAN_LIMIT:
        # Either we read past the window, or the group simply has no more
        # history - either way the whole window is accounted for.
        reached = cutoff
    else:
        # The scan hit its limit first. Everything older than the last message
        # we saw is unknown, not absent.
        reached = last_date
        print(f"⚠️ [CATCHUP] {target} history is deeper than {CATCHUP_TARGET_SCAN_LIMIT} "
              f"messages; only judging back to {last_date:%m-%d %H:%M}.", flush=True)
    return counts, reached


async def catch_up(client):
    """Forward notifications that arrived while this listener was not running.

    There is a deaf window on every deploy - the start-up hold alone is ~45s -
    and after an outage it can be hours. A payment landing in it would
    otherwise be lost in silence, which is the failure mode that started all
    this.

    Railway wipes the disk on deploy, so there is no local record of what was
    forwarded. The target group's own history is the record: a notification
    whose text is not already sitting in the target was never delivered.

    Copies are counted rather than tested for membership. Timestamps are
    stripped before comparing, so two identical payments minutes apart look
    alike - counting means it forwards the difference instead of deciding one
    of each was enough."""
    if not CATCHUP_LOOKBACK_MINUTES:
        return

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=CATCHUP_LOOKBACK_MINUTES)
    total = 0

    for rule_key, targets in FORWARD_RULES.items():
        if route_paused(rule_key):
            print(f"⏸️ [CATCHUP] {chat_name(rule_key)} is out of service - "
                  "not sweeping it.", flush=True)
            continue
        source = await _resolve_one(client, rule_key)
        if source is None:
            continue

        # A group that has just come back must not be handed the history it
        # deliberately missed. The paused window is not a deaf window: it is
        # time somebody decided the bot would not act on, and sweeping it now
        # would post and BOOK hours of stale payments the moment the group is
        # turned back on. Self-expiring, so nobody has to remember to undo it.
        since = resumed_at(rule_key)
        window_start = max(cutoff, since) if since else cutoff
        if since and since > cutoff:
            print(f"⏪ [CATCHUP] {chat_name(rule_key)} came back at "
                  f"{since:%H:%M} UTC - sweeping only from there.", flush=True)
        # The live handler keys dedup off event.chat_id, so use the same
        # canonical form here or the two would not recognise each other.
        source_id = utils.get_peer_id(source)

        # A reaction only means "retracted" where a reaction retracts. Elsewhere
        # it is somebody acknowledging a payment, and holding that back would
        # lose a real notification.
        retract_here = (rule_key in RETRACT_SOURCES or source_id in RETRACT_SOURCES)

        pending, retracted, unconfirmed = [], 0, 0
        async for msg in client.iter_messages(source, limit=CATCHUP_SCAN_LIMIT):
            if msg.date < window_start:
                break
            if not _is_plain_text(msg) or not msg.raw_text:
                continue
            if not any(k.lower() in msg.raw_text.lower() for k in KEYWORDS):
                continue
            sender = await msg.get_sender()
            if not bool(getattr(sender, 'bot', False)):
                continue        # the live path forwards bot notifications only
            # Checked BEFORE the copies are counted, not after. With the
            # signature counting, a retracted payment and an identical live one
            # are indistinguishable once both are in the list - whichever came
            # first would consume the single remaining copy and the other would
            # be re-sent. Dropping it at the source keeps the count honest.
            mark = _retraction_mark(msg) if retract_here else None
            if mark:
                retracted += 1
                unconfirmed += (mark == 'unconfirmed')
                continue
            # Missed while the bot was down, and a remembered client's: ❤ it
            # now rather than forward it. If the ❤ fails it is swept as normal.
            if (retract_here and client_mode(msg.raw_text) == 'auto'
                    and await auto_heart_payment(source_id, rule_key, msg.id,
                                                 msg.raw_text)):
                continue
            pending.append(msg)

        if retracted:
            print(f"↩️ [CATCHUP] {retracted} payment(s) in {chat_name(rule_key)} carry "
                  "a reaction - already retracted, not re-sending them", flush=True)
        if unconfirmed:
            # Telegram would not say who reacted, so this was assumed to be a
            # retraction. If it was not, a real payment is sitting unforwarded.
            await notify_admin(
                f"⚠️ Catch-up left {unconfirmed} payment(s) in {chat_name(rule_key)} "
                "alone: they carry a reaction, but Telegram did not say whose.\n\n"
                "Treated as retracted rather than risk booking them twice. If one "
                "of them was NOT retracted it has not been forwarded — backfill.py "
                "can send it.")
        if not pending:
            continue
        pending.reverse()                       # oldest first, so groups read in order

        for target in targets:
            delivered, reached = await _delivered_signatures(client, target)
            if delivered is None:
                print(f"⚠️ [CATCHUP] {target} unreadable - skipping, will not guess.",
                      flush=True)
                continue

            missing = []
            unjudged = 0
            started = FEED_STARTED.get(target)
            for msg in pending:
                if started and msg.date < started:
                    continue                    # from before this group was fed
                if reached is not None and msg.date < reached:
                    # Older than the target scan could see. Unknown, not absent.
                    unjudged += 1
                    continue
                sig = _catchup_signature(msg.raw_text)
                if delivered[sig] > 0:
                    delivered[sig] -= 1         # this copy is already in the group
                else:
                    missing.append(msg)
            if unjudged:
                print(f"⚠️ [CATCHUP] {target}: {unjudged} message(s) older than the "
                      "readable history - left alone rather than risk a duplicate.",
                      flush=True)
            if not missing:
                continue

            if len(missing) > CATCHUP_MAX:
                # Something is off - a wrong id, a cleared group. Deliver the
                # newest and say so rather than flooding the group with hours
                # of history.
                print(f"⚠️ [CATCHUP] {target} looks {len(missing)} behind; sending the "
                      f"newest {CATCHUP_MAX}.", flush=True)
                await notify_admin(
                    f"⚠️ Catch-up found {len(missing)} unforwarded notifications for "
                    f"{target}, more than the {CATCHUP_MAX} cap. Sent the newest "
                    f"{CATCHUP_MAX}. Use backfill.py if the rest are wanted.")
                missing = missing[-CATCHUP_MAX:]

            print(f"⏪ [CATCHUP] {target}: {len(missing)} missed notification(s).",
                  flush=True)
            for msg in missing:
                # Mark before sending: the live handler is already queued behind
                # this and must not send the same message a second time.
                _is_duplicate((source_id, msg.id))
                fixed = correct_timestamp(msg.raw_text, msg.date)
                if await deliver_to_target(target, fixed, msg.raw_text, True,
                                           (source_id, msg.id)):
                    total += 1
                await asyncio.sleep(1.5)        # stay under the send rate limit

    if total:
        print(f"⏪ [CATCHUP] delivered {total} missed notification(s).", flush=True)
        await notify_admin(f"⏪ Caught up {total} notification(s) that arrived while "
                           f"the forwarder was not listening.")
    else:
        print("⏪ [CATCHUP] nothing missed.", flush=True)


async def recover_one_ledger(client, target):
    """Restore one target's books from the last totals this bot published there.

    Split out of recover_ledgers so anything that needs the books BEFORE the
    boot sweep has reached them can ask for them. That is not hypothetical: the
    Bot API starts handling updates on its own schedule, with no dependency on
    the userbot having connected, so a reaction can arrive while _ledger is
    still empty."""
    try:
        entity = await client.get_entity(target)
    except Exception as e:
        print(f"⚠️ [LEDGER] {target} unreachable, will open on first message: {e}",
              flush=True)
        return False

    async for message in client.iter_messages(entity, limit=200):
        sender = await message.get_sender()
        if BOT_ID is None or getattr(sender, 'id', None) != BOT_ID:
            continue
        total_in, total_out = parse_totals(message.raw_text or '')
        if total_in is None or total_out is None:
            continue
        _ledger[target] = {'in': total_in, 'out': total_out}
        print(f"📒 [LEDGER] {target} recovered: in={total_in:,.2f} "
              f"out={total_out:,.2f} (from {message.date:%m-%d %H:%M})", flush=True)
        return True

    print(f"📒 [LEDGER] {target} has no prior totals - opens on first message",
          flush=True)
    return False


# How far back a switch marker is looked for by name, on top of the newest
# messages. The private chat fills with cashout notices - thousands between one
# switch and the next - so reading only the newest 100 lost a /group on from
# 2026-10-14 and the 2026-10-26 deploy booted CHIME PICCASO out of service for
# five hours. Telegram's own search finds a marker however old it is.
MARKER_SEARCH_LIMIT = 100


async def _marker_candidates(client, entity, marks, limit=100):
    """The private chat's newest messages plus every message found by searching
    for each marker, newest first. A failed search is logged and the newest
    messages are still read, exactly as before."""
    found = {}
    async for message in client.iter_messages(entity, limit=limit):
        found[message.id] = message
    for mark in marks:
        words = mark.split(' ', 1)[-1]          # Telegram searches words, not emoji
        try:
            async for message in client.iter_messages(
                    entity, search=words, limit=MARKER_SEARCH_LIMIT):
                found.setdefault(message.id, message)
        except Exception as e:
            print(f"⚠️ [SWITCH] searching the private chat for '{words}' "
                  f"failed: {e}", flush=True)
    return sorted(found.values(), key=lambda m: (m.date, m.id), reverse=True)


async def recover_cashout_switch(client):
    """Restore the emergency stop from the last marker the bot published.

    The same principle as recover_ledgers(): Railway wipes the disk on every
    deploy, so a message is the durable record. Without this, /cashout off would
    quietly undo itself on the next push - and the incident that made somebody
    stop the flow is very often the reason a push is coming.

    The marker is private, so it cannot be read the way the ledger is. A bot
    cannot read its own history at all; only a user account can. This works
    because the userbot IS Ethan's or Larry's account, so the bot's DM to them
    is simply one of the userbot's own conversations - opened here by asking for
    the BOT as an entity, which from the user account's side is that chat.

    Failing to read is NOT treated as "running": it leaves the flag alone and
    says so, because guessing wrong in that direction starts moving real
    money."""
    global _cashout_stopped, _cashout_stopped_by

    newest = None
    reachable = False
    # The WHOLE scan is guarded. This runs inside run_userbot()'s reconnect
    # loop, so anything escaping it is retried forever and the userbot never
    # finishes starting - the boot equivalent of the SIGTERM handler that caused
    # the exact failure it was written to prevent.
    try:
        entity = await client.get_entity(BOT_ID)
        for message in await _marker_candidates(
                client, entity, (CASHOUT_STOP_MARK, CASHOUT_RESUME_MARK)):
            sender = await message.get_sender()
            if BOT_ID is None or getattr(sender, 'id', None) != BOT_ID:
                continue               # our own side of the conversation
            text = message.raw_text or ''
            if CASHOUT_STOP_MARK in text:
                newest = (message.date, True)
            elif CASHOUT_RESUME_MARK in text:
                newest = (message.date, False)
            else:
                continue
            break                      # newest marker wins; history is newest first
        reachable = True
    except Exception as e:
        print(f"⚠️ [SWITCH] could not read the switch back from the private "
              f"chat: {e}", flush=True)

    if not reachable:
        # Neither direction is safe to assume. Guessing "running" could start
        # moving money that was deliberately stopped; guessing "stopped" would
        # take the flow out of service with nobody knowing why. So change
        # nothing and make sure a person is told.
        print("⚠️ [SWITCH] the private chat could not be read - leaving the switch "
              f"as it is ({'STOPPED' if _cashout_stopped else 'running'}).",
              flush=True)
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES,
            "⚠️ On starting up, the bot could not read back whether cashout "
            "forwarding was stopped.\n\n"
            f"It is currently {'STOPPED' if _cashout_stopped else 'RUNNING'}, "
            "which is the default and may not be what you left it as.\n\n"
            "Send /cashout to check, and /cashout off if it should be stopped."))
        return

    if newest is None:
        print("▶️ [SWITCH] no marker found - cashout forwarding is running.",
              flush=True)
        return

    _cashout_stopped = newest[1]
    _cashout_stopped_by = None
    print(f"{'⏸️' if newest[1] else '▶️'} [SWITCH] recovered from the groups: "
          f"cashout forwarding is {'STOPPED' if newest[1] else 'running'} "
          f"(marker from {newest[0]:%m-%d %H:%M})", flush=True)
    if newest[1]:
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES,
            "⏸️ This bot has just restarted and cashout forwarding is still "
            "STOPPED, as it was before the restart.\n\n"
            "Nothing is being forwarded or chased. Send /cashout on when you "
            "want it back."))


async def recover_group_switch(client):
    """Restore which groups are out of service from the last marker.

    Same principle, same mechanism and same failure rule as
    recover_cashout_switch(): the disk is wiped on every deploy, so the record
    is a private message, and only the userbot can read a private chat.

    Without this, a group taken out of service from a phone would quietly come
    back on the next push - and start forwarding and BOOKING again with nobody
    having asked for it. That is the whole reason this is not a variable
    somebody has to remember to edit.

    The marker also carries the resume marks, which is what stops catch_up()
    below replaying a window nobody was working; see _live_resume_marks()."""
    marker = None
    reachable = False
    # Guarded whole, like the switch above: this runs inside run_userbot()'s
    # reconnect loop, so an exception escaping it is retried for ever and the
    # userbot never finishes starting.
    try:
        entity = await client.get_entity(BOT_ID)
        for message in await _marker_candidates(
                client, entity, (GROUP_PAUSE_MARK, GROUP_RESUME_MARK)):
            sender = await message.get_sender()
            if BOT_ID is None or getattr(sender, 'id', None) != BOT_ID:
                continue                       # our own side of the conversation
            text = message.raw_text or ''
            if GROUP_PAUSE_MARK not in text and GROUP_RESUME_MARK not in text:
                continue
            state = _GROUP_STATE_RE.search(text)
            if state is None:
                continue                       # not a marker we can read
            marker = (message.date, state.group(1),
                      (_GROUP_RESUMED_RE.search(text) or None))
            break                              # newest marker wins
        reachable = True
    except Exception as e:
        print(f"⚠️ [PAUSED] could not read the group switch back from the "
              f"private chat: {e}", flush=True)

    if not reachable:
        # Neither direction is safe to guess. Assuming "in service" could start
        # forwarding money into a group somebody deliberately silenced;
        # assuming "out of service" would silently stop a group that should be
        # running. Change nothing, and make sure a person is told.
        current = (', '.join(chat_name(c) for c in PAUSED_CHAT_IDS)
                   or 'nothing')
        print("⚠️ [PAUSED] the private chat could not be read - leaving the "
              f"switch as it is (out of service: {current}).", flush=True)
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES,
            "⚠️ On starting up, the bot could not read back which groups are "
            "out of service.\n\n"
            f"It is currently working everything except: {current}. That is "
            "the default and may not be what you left it as.\n\n"
            "Send /group to check, and /group off to take one out again."))
        return

    if marker is None:
        print("▶️ [PAUSED] no group marker found - keeping the boot state "
              f"({', '.join(chat_name(c) for c in PAUSED_CHAT_IDS) or 'nothing'} "
              "out of service).", flush=True)
        return

    when, state, resumed = marker
    set_paused_chats(_parse_chat_list(state))
    if resumed is not None:
        RESUMED_CHATS.update(_parse_resume_marks(resumed.group(1)))

    out = ', '.join(chat_name(c) for c in PAUSED_CHAT_IDS)
    print(f"{'⏸️' if out else '▶️'} [PAUSED] recovered from the private chat: "
          f"{out or 'nothing'} out of service (marker from {when:%m-%d %H:%M})",
          flush=True)
    if out:
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES,
            f"⏸️ This bot has just restarted and {out} "
            f"{'is' if len(PAUSED_CHAT_IDS) == 1 else 'are'} still out of "
            "service, as before the restart.\n\n"
            "Nothing is being forwarded, chased or booked there, and nothing "
            "from that time will be replayed when it comes back.\n\n"
            "Send /group on when you want it working again."))


async def recover_ledgers(client):
    """Rebuild every target's ledger from the last totals this bot published.

    Railway wipes the filesystem on every deploy, so the books cannot live on
    disk. They live in the messages themselves: the bot's own posts carry the
    figures, so reading the newest one back restores the running totals.

    LEDGER_CHATS, not TARGET_CHATS: a group that no longer receives forwards
    keeps its books, and books that are not read back are books that revert on
    the next deploy."""
    for target in sorted(LEDGER_CHATS):
        await recover_one_ledger(client, target)


# ---------------------------------------------------------------------------
# Open-request recovery
# ---------------------------------------------------------------------------
#
# Open requests live in memory, so every deploy forgot them - and deploys are
# frequent. A crew /out answering a forgotten request then found nothing open
# and was not relayed (since 2026-09-24 not even on a screenshot), leaving the
# group that asked with no /out and its Total Out short until somebody noticed.
#
# The groups are the durable record here exactly as they are for the ledger.
# A request the bot forwarded is still open when:
#   - its copy is still in the handling group (deleting either end settles it),
#   - its original in the chime group carries no ❤, and
#   - no /out in the handling group after it pairs to it (_pair_cashouts, the
#     same rule the report uses) - the ❤ can fail, so it is not the only sign.
#
# Picked back up QUIETLY - the user's call on 2026-09-24. No reminder is
# posted, nobody is re-tagged and the crew are not DMed: the ladder is marked
# as already run. The request is simply there again, so the crew's /out is
# relayed, booked and hearted as normal. Ethan and Larry get one DM listing
# what came back, which is what makes re-opening on the evidence safe.
CASHOUT_RECOVER_HOURS = float(os.getenv('CASHOUT_RECOVER_HOURS', '24'))
# How far before a copy its original may have been sent and still be the same
# request - the copy is posted within seconds, so this is generous.
CASHOUT_RECOVER_SLACK_SECONDS = int(os.getenv('CASHOUT_RECOVER_SLACK_SECONDS', '180'))
CASHOUT_RECOVER_SCAN_LIMIT = int(os.getenv('CASHOUT_RECOVER_SCAN_LIMIT', '400'))


def _sender_id(msg):
    sender_id = getattr(msg, 'sender_id', None)
    if sender_id is None:
        sender_id = getattr(getattr(msg, 'sender', None), 'id', None)
    return sender_id


def _has_heart(msg):
    """Does this message carry the ❤ - placed by the bot, the account or by hand?

    Anyone's counts: CLAUDE.md tells Ethan to place it by hand when the bot
    could not, and that has to settle the request here too."""
    want = CASHOUT_HEART.replace('️', '')
    reactions = getattr(msg, 'reactions', None)
    for result in (getattr(reactions, 'results', None) or []):
        emoticon = getattr(getattr(result, 'reaction', None), 'emoticon', None)
        if emoticon and emoticon.replace('️', '') == want:
            return True
    return False


async def _recover_scan(client, chat_id, since):
    """Messages newer than `since`, oldest first. None when unreadable.

    None is not "nothing there": a group that could not be read recovers
    nothing and is named in the DM, the same rule recover_one_ledger() keeps."""
    entity = await _resolve_one(client, chat_id)
    if entity is None:
        return None
    rows = []
    try:
        async for msg in client.iter_messages(entity,
                                              limit=CASHOUT_RECOVER_SCAN_LIMIT):
            if msg.date < since:
                break
            rows.append(msg)
    except Exception as e:
        print(f"⚠️ [RECOVER] could not read {chat_name(chat_id)}: {e}", flush=True)
        return None
    rows.reverse()
    return rows


def _request_line(text, when):
    tag = request_tag(text) or '?'
    amount = request_amount(text)
    figure = f"{amount:,.2f}$" if amount is not None else 'no amount'
    return f"{tag}, {figure} (asked {_hhmm(when)})"


async def recover_open_requests(client):
    """Pick back up every request a redeploy forgot. Returns how many.

    Safe to run again on a reconnect in the same process: a copy already open
    in _pending_cashouts is skipped."""
    if BOT_ID is None:
        return 0
    since = datetime.now(timezone.utc) - timedelta(hours=CASHOUT_RECOVER_HOURS)
    recovered, unpaired_heart, unreadable, unattributed = [], [], [], []
    scans = {}

    async def scan(chat):
        # Once per chat: a shared handling group is read for two routes.
        if chat not in scans:
            scans[chat] = await _recover_scan(client, chat, since)
        return scans[chat]

    for source, route in CASHOUT_ROUTES.items():
        handling = route['handling']
        if route_paused(source) or chat_paused(handling):
            continue
        handling_rows = await scan(handling)
        source_rows = await scan(source)
        if handling_rows is None or source_rows is None:
            unreadable.append(f"{chat_name(source)} → {chat_name(handling)}")
            continue

        # The copies the bot posted. Strictly the bot's own: the handling groups
        # are supergroups, where Telegram does attribute the bot's posts to it.
        copies = [m for m in handling_rows
                  if _sender_id(m) == BOT_ID and is_cashout_request(m.raw_text or '')]
        # Everything the bot already put in front of the crew, settled or not,
        # so a replay or an edit after this restart cannot post it again - see
        # _posted_requests. Only the copy's own time is known here, and a copy
        # goes up within seconds of its original, hence the wider slack.
        for copy in copies:
            remember_posted(handling, copy.raw_text or '', copy.date, copy.date,
                            slack=CASHOUT_RECOVER_SLACK_SECONDS, copy_time=True)
        if not copies:
            continue

        owner = None
        if shared_handling(handling):
            # More than one group asks here, and the copy does not say which.
            # Every asking group's originals decide it together; a copy that
            # cannot be pinned on one group is never re-opened, because a
            # guessed origin would send its /out to the wrong group.
            originals = {}
            for group in _CASHOUT_HANDLERS[handling]:
                rows = await scan(group)
                if rows is None or route_paused(group):
                    continue
                originals[group] = _original_requests(rows)
            owner = attribute_copies(
                [(c.id, c.date, (request_tag(c.raw_text or '') or '').lower(),
                  request_amount(c.raw_text)) for c in copies], originals)

        # The /outs, from anyone but the bot - the bot's own reminders say
        # "/out" too, and must not read as the answer to themselves.
        outs = []
        for m in handling_rows:
            text = m.raw_text or getattr(m, 'message', '') or ''
            if _sender_id(m) != BOT_ID and _OUT_CMD_RE.search(text):
                outs.append({'at': m.date, 'amount': out_amount(text),
                             'reply_to': getattr(m, 'reply_to_msg_id', None)
                             or getattr(getattr(m, 'reply_to', None),
                                        'reply_to_msg_id', None),
                             'by': None})
        paired = _pair_cashouts(
            [{'at': c.date, 'id': c.id, 'asked': request_amount(c.raw_text),
              'paid_at': None, 'paid': None, 'by': None,
              **({'origin': owner.get(c.id)} if owner is not None else {})}
             for c in copies], outs)
        paid_ids = {r['id'] for r in paired if r['paid_at'] is not None}
        if owner is not None:
            for c in copies:
                if (owner.get(c.id) == AMBIGUOUS and c.id not in paid_ids
                        and source == _CASHOUT_HANDLERS[handling][0]):
                    unattributed.append(f"{chat_name(handling)}: "
                                        f"{_request_line(c.raw_text, c.date)}")
            copies = [c for c in copies if owner.get(c.id) == source]

        # The originals, which is where the ❤ goes and the only id the rest of
        # the flow can mark or match an edit against.
        originals = []
        for m in source_rows:
            text = m.raw_text or ''
            if _sender_id(m) == BOT_ID or not is_cashout_request(text):
                continue
            if is_admin_crew_note(text, _sender_id(m),
                                  getattr(getattr(m, 'sender', None), 'username', None)):
                continue
            originals.append(m)

        used = set()
        for copy in copies:
            text = copy.raw_text or ''
            if any(r['message_id'] == copy.id
                   for r in _pending_cashouts.get(handling, [])):
                continue                    # already open - a reconnect, not a boot
            key = ((request_tag(text) or '').lower(), request_amount(text))
            # The newest original at or before the copy with the same tag and
            # amount. The tag survives redaction on the way over (c87308e), and
            # an edit rewrites both ends, so the two still agree.
            origin = None
            for m in originals:
                if m.id in used or m.date > copy.date:
                    continue
                if ((request_tag(m.raw_text) or '').lower(),
                        request_amount(m.raw_text)) == key:
                    origin = m
            if origin is None:
                # The original was deleted - which withdraws the request, the
                # same as close_deleted_cashouts() treats it live. Logged, not
                # DMed: it is settled, and a DM for every withdrawn request on
                # every deploy would be noise.
                print(f"♻️ [RECOVER] {chat_name(handling)} msg {copy.id} has no "
                      f"original in {chat_name(source)} - withdrawn, left closed",
                      flush=True)
                continue
            used.add(origin.id)

            # CHIME PICCASO's are marked with @staffhelper's button, not a ❤.
            hearted = _has_heart(origin) or _status_completed(origin)
            if hearted:
                continue
            if copy.id in paid_ids:
                # Answered, but the ❤ never landed - or the /out was never
                # relayed because the request had been forgotten. Either way
                # somebody should look; neither is safe to re-open.
                unpaired_heart.append(f"{chat_name(source)}: "
                                      f"{_request_line(origin.raw_text, origin.date)}")
                continue

            request = _request_record(source, origin.raw_text, origin.id,
                                      copy.id, copy.date)
            request.update({
                'recovered': True,
                'origin_via_user': True,
                # The ladder is marked as already run, so the watchdog leaves it
                # alone: nothing posted, nobody tagged, no DMs.
                'nudges': _ladder_rounds(),
                'exhausted': True,
                'crew_told': True,
                'admin_told': True,
                'larry_told': True,
            })
            _pending_cashouts.setdefault(handling, []).append(request)
            recovered.append(f"{chat_name(source)} → {chat_name(handling)}: "
                             f"{_request_line(origin.raw_text, origin.date)}")
            print(f"♻️ [RECOVER] {chat_name(source)} request (msg {origin.id}) is "
                  f"open again in {chat_name(handling)} (msg {copy.id}), quietly",
                  flush=True)

    if recovered or unpaired_heart or unreadable or unattributed:
        await warn_unreachable(await dm_handles(
            CASHOUT_ADMIN_HANDLES,
            recovered_requests_text(recovered, unpaired_heart, unreadable,
                                    unattributed)))
    else:
        print("♻️ [RECOVER] no open cashout requests to pick back up", flush=True)
    return len(recovered)


# ---------------------------------------------------------------------------
# Boot health check
# ---------------------------------------------------------------------------
#
# Two things the code cannot see make features fail silently: Telegram only
# delivers reactions to a bot that is an ADMINISTRATOR in the chat (so a
# crew ❤-acknowledgement and a payment retraction both vanish without one),
# and a RETRACT_SOURCES set in Railway replaces the default in the code
# outright. Checked once per process, after the group switch is known so a
# group out of service is not reported. Silent when everything is fine.
_health_checked = False


async def health_check():
    """Problems found, as lines. Also DMs the admin when there are any."""
    global _health_checked
    if _health_checked or BOT_ID is None:
        return []
    _health_checked = True
    problems = await health_problems()

    if problems:
        print("🩺 [HEALTH] " + ' | '.join(problems), flush=True)
        await notify_admin("🩺 Start-up check found problems:\n\n"
                           + '\n'.join(f"• {p}" for p in problems))
    else:
        print("🩺 [HEALTH] bot is admin where reactions matter; every live "
              "source can undo a payment", flush=True)
    return problems


async def health_problems():
    """What health_check() and /test both look for, as lines. Sends nothing."""
    problems = []

    # Where reactions have to reach the bot: the handling groups (crew
    # acknowledgements) and the retract sources (undoing a payment).
    need_admin = {handling for handling in _CASHOUT_HANDLERS}
    need_admin |= {rule for rule in FORWARD_RULES if rule in RETRACT_SOURCES}
    # Where the bot posts: every live forward target.
    need_member = {t for targets in FORWARD_RULES.values() for t in targets}

    for chat in sorted(need_admin | need_member):
        if route_paused(chat):
            continue
        try:
            member = await bot.get_chat_member(chat, BOT_ID)
            status = getattr(member, 'status', None)
        except Exception as e:
            problems.append(f"{chat_name(chat)}: could not check the bot there ({e})")
            continue
        if status in ('left', 'kicked'):
            problems.append(f"{chat_name(chat)}: the bot is NOT a member")
        elif chat in need_admin and status not in ('administrator', 'creator'):
            what = []
            if chat in _CASHOUT_HANDLERS:
                what.append("crew reactions on cashout requests")
            if chat in RETRACT_SOURCES:
                what.append("reactions that undo a payment")
            problems.append(f"{chat_name(chat)}: the bot is not an admin, so "
                            f"{' and '.join(what)} never reach it")

    # Only the groups the code means to be retractable - every route's source
    # since 2026-10-14.
    missing = [rule for rule in (int(c) for c in RETRACT_SOURCES_DEFAULT.split(','))
               if not route_paused(rule) and rule not in RETRACT_SOURCES]
    if missing:
        problems.append(
            "A reaction does NOT undo a payment in "
            + ', '.join(f"{chat_name(r)} ({r})" for r in missing)
            + ": RETRACT_SOURCES is set in Railway and replaces the default - "
              f"set it to {RETRACT_SOURCES_DEFAULT} or delete it.")
    return problems


def recovered_requests_text(recovered, unpaired_heart, unreadable,
                            unattributed=()):
    """For Ethan and Larry, once per boot, only when there is something to say."""
    parts = []
    if recovered:
        parts.append(
            "♻️ Picked back up after the restart — still waiting on a /out:\n"
            + '\n'.join(f"• {line}" for line in recovered)
            + "\n\nNo reminders were posted and the crew were not tagged again. "
              "Their /out will be relayed, booked and ❤ as normal.")
    if unpaired_heart:
        parts.append(
            f"⚠️ Answered with a /out but never marked {CASHOUT_HEART}:\n"
            + '\n'.join(f"• {line}" for line in unpaired_heart)
            + "\n\nNot picked back up. Check the /out reached the group that asked "
              f"and was booked, then place the {CASHOUT_HEART} by hand.")
    if unreadable:
        parts.append(
            "⚠️ Could not read these groups, so any open request there was NOT "
            "picked back up:\n"
            + '\n'.join(f"• {line}" for line in unreadable))
    if unattributed:
        parts.append(
            "⚠️ Still open, but the bot cannot tell WHICH group asked — more than "
            "one group sent a request with the same tag and amount:\n"
            + '\n'.join(f"• {line}" for line in unattributed)
            + "\n\nNot picked back up, so a /out for it will not be relayed. "
              "Type the /out in the group it belongs to once it is paid.")
    return '\n\n'.join(parts)


async def run_userbot():
    global userbot_status

    if not TELETHON_ENABLED:
        userbot_status = 'disabled (no TELEGRAM_API_ID / TELEGRAM_API_HASH)'
        print("ℹ️ [TELETHON] Disabled - set TELEGRAM_API_ID and TELEGRAM_API_HASH to "
              "receive messages from other bots.", flush=True)
        return

    bot_ids, bot_usernames = _parse_source_bots()
    session = StringSession(TELETHON_SESSION) if TELETHON_SESSION else TELETHON_SESSION_NAME
    warned_unauthorised = False

    if TELETHON_START_DELAY:
        # Only before the first connect. Reconnects inside the loop below are
        # replacing a dropped connection of our own, not racing another
        # container, so they must not be delayed.
        userbot_status = f'waiting {TELETHON_START_DELAY}s for the previous deploy to exit'
        print(f"⏸️ [TELETHON] Holding {TELETHON_START_DELAY}s so the outgoing container "
              "releases the session first (set TELETHON_START_DELAY=0 to disable).",
              flush=True)
        await asyncio.sleep(TELETHON_START_DELAY)

    global _active_client

    while True:
        client = TelegramClient(session, int(API_ID), API_HASH)
        _active_client = client
        try:
            # connect() instead of start() so a missing session fails loudly
            # rather than blocking on an interactive login prompt in production.
            await client.connect()
            if not await client.is_user_authorized():
                userbot_status = 'not authorised'
                print("❌ [TELETHON] Session is not authorised. Regenerate it with: "
                      "python3 telethon_login.py --deploy", flush=True)
                if not warned_unauthorised:
                    warned_unauthorised = True
                    await notify_admin(
                        "⚠️ Telethon session is NOT authorised - messages from bots are "
                        "not being forwarded. Regenerate TELETHON_SESSION with:\n"
                        "python3 telethon_login.py --deploy\n\n"
                        "Note: the deployment needs its own session. Sharing one auth key "
                        "between Railway and your Mac makes Telegram revoke it.")
                await asyncio.sleep(300)
                continue

            me = await client.get_me()
            print(f"🔐 [TELETHON] Logged in as {me.first_name} (@{me.username})", flush=True)
            global _userbot_username, _userbot_id
            _userbot_username = (me.username or '').lower()
            _userbot_id = me.id

            # Warms the entity cache so numeric chat ids resolve reliably.
            await client.get_dialogs()
            # Who is on which side, before the first request can be cleaned -
            # see names_from(). Never allowed to hold up the listener.
            try:
                await learn_sides(client)
            except Exception as e:
                print(f"⚠️ [SIDES] member lists not read: {e}", flush=True)

            chats = await _resolve_source_chats(client, _configured_source_chats())
            if not chats:
                # Retry rather than return: a transient resolve failure must not
                # silently retire the listener for the life of the process.
                userbot_status = 'no source chats resolved'
                print("❌ [TELETHON] No source chats could be resolved - retrying in 60s.", flush=True)
                await asyncio.sleep(60)
                continue

            # Register the handler BEFORE the ledger rebuild and the catch-up
            # sweep, so a payment arriving during them is queued rather than
            # missed. Each event waits on this gate, which opens once the books
            # are straight and the sweep has run - that ordering keeps the
            # groups reading chronologically and lets dedup do its job.
            ready = asyncio.Event()

            @client.on(events.NewMessage(chats=chats))
            async def on_source_message(event):
                await ready.wait()
                sender = await event.get_sender()
                # An anonymous admin posts as the group. Ethan or Larry behind
                # it get their own name back - see anonymous_ledger_admin().
                sender = await anonymous_telethon_sender(event) or sender
                text = event.raw_text or ''
                plain = _is_plain_text(event.message)
                in_handling = _canonical(event.chat_id, _CASHOUT_HANDLERS) is not None

                # Media is dropped as it always was, with two exceptions: a /out
                # written on the payment screenshot answers a request, and
                # anything at all in a handling group may be the crew saying
                # they are stuck. Both reach the cashout path below and stop
                # there - the payment side stays strictly plain text.
                if not plain and not (is_caption_out(text) or in_handling):
                    return
                if not text and plain:
                    return
                remember_user(sender)
                note_person(event.chat_id, sender)

                sender_id = getattr(sender, 'id', None)
                if BOT_ID is not None and sender_id == BOT_ID:
                    # Our own forwards now land in watched chats - the handling
                    # groups are also payment sources. Acting on them would loop.
                    return
                try:
                    await alert_crew_command(event.chat_id, event.id, text, sender)
                except Exception as e:
                    print(f"⚠️ [CMD ALERT] {e}", flush=True)

                # Cashout first, and it accepts humans as well as bots: a request
                # or the /out answering one is as likely to be typed by a person.
                # It never consumes the message - the two keyword filters cannot
                # both match, so the payment path still gets its turn below.
                full_name = ' '.join(
                    part for part in (getattr(sender, 'first_name', None),
                                      getattr(sender, 'last_name', None)) if part)
                await observe_cashout(event.chat_id, text, event.id,
                                      event.message.date, sender_id,
                                      getattr(sender, 'username', None),
                                      getattr(event.message, 'reply_to_msg_id', None),
                                      full_name or None,
                                      has_media=not plain,
                                      media_group_id=getattr(event.message,
                                                             'grouped_id', None),
                                      from_bot=bool(getattr(sender, 'bot', False)))
                await observe_mentions(event.chat_id, text, event.id,
                                       event.message.date, sender_id,
                                       getattr(sender, 'username', None),
                                       full_name or None)

                if not plain:
                    return          # a caption is never a payment notification
                if not _is_target_sender(sender, bot_ids, bot_usernames):
                    return
                if _is_duplicate((event.chat_id, event.id)):
                    return
                # _is_target_sender above already guaranteed a bot sender.
                await process_incoming(event.chat_id, text, 'telethon',
                                       from_bot=True, sent_at=event.message.date,
                                       source_msg_id=event.id,
                                       user_id=sender_id,
                                       username=getattr(sender, 'username', None))

            @client.on(events.MessageEdited(chats=chats))
            async def on_source_edited(event):
                """An edit, on the cashout path ONLY.

                The crew write the message and edit the /out onto it, so this is
                how a great many cashouts are actually answered. The payment path
                is deliberately not run: re-reading an edited "You received"
                would forward and book the same deposit twice."""
                await ready.wait()
                sender = await event.get_sender()
                # An anonymous admin posts as the group. Ethan or Larry behind
                # it get their own name back - see anonymous_ledger_admin().
                sender = await anonymous_telethon_sender(event) or sender
                text = event.raw_text or ''
                plain = _is_plain_text(event.message)
                in_handling = _canonical(event.chat_id, _CASHOUT_HANDLERS) is not None

                if not plain and not (is_caption_out(text) or in_handling):
                    return
                if not text and plain:
                    return
                remember_user(sender)
                note_person(event.chat_id, sender)

                sender_id = getattr(sender, 'id', None)
                if BOT_ID is not None and sender_id == BOT_ID:
                    return
                full_name = ' '.join(
                    part for part in (getattr(sender, 'first_name', None),
                                      getattr(sender, 'last_name', None)) if part)
                await observe_cashout(event.chat_id, text, event.id,
                                      event.message.date, sender_id,
                                      getattr(sender, 'username', None),
                                      getattr(event.message, 'reply_to_msg_id', None),
                                      full_name or None,
                                      has_media=not plain, is_edit=True,
                                      media_group_id=getattr(event.message,
                                                             'grouped_id', None),
                                      from_bot=bool(getattr(sender, 'bot', False)))

            @client.on(events.MessageDeleted)
            async def on_message_deleted(event):
                await ready.wait()
                await close_deleted_cashouts(client, event.chat_id, event.deleted_ids)

            # Before the ledgers: if the flow was stopped, that has to be true
            # again the moment this container starts handling anything.
            await recover_cashout_switch(client)
            # Before the sweep, and for the same reason twice over: a group
            # left out of service must not be swept, and one that came back
            # must not have the window it missed replayed into it.
            await recover_group_switch(client)
            await recover_clients(client)
            if TALLY_ON_BOOT:
                # In the background, a few minutes in: reading whole groups
                # back must never hold up the listener or the catch-up sweep.
                asyncio.create_task(boot_tally(client))
            # Once per process, now that which groups are out of service is
            # known. Never allowed to hold up the listener.
            try:
                await health_check()
            except Exception as e:
                print(f"⚠️ [HEALTH] check failed: {e}", flush=True)
            await recover_ledgers(client)
            try:
                await catch_up(client)
            except Exception as e:
                # A failed sweep must not cost us the live listener - being late
                # on a few messages beats being deaf to all of them.
                print(f"⚠️ [CATCHUP] sweep failed: {e} - continuing to listen.",
                      flush=True)
            # Before the gate opens, so a /out queued behind it finds the
            # request it answers. Guarded for the same reason as the sweep.
            try:
                await recover_open_requests(client)
            except Exception as e:
                print(f"⚠️ [RECOVER] open-request recovery failed: {e} - "
                      "continuing to listen.", flush=True)
                await notify_admin(
                    f"⚠️ Open cashout requests could not be picked back up after "
                    f"the restart: {e}\n\nAny request still waiting from before "
                    "is forgotten - a crew /out on it will not be relayed. Your "
                    "own /out still completes it.")
            ready.set()

            target = SOURCE_BOTS if SOURCE_BOTS.strip() else 'any bot'
            userbot_status = f'listening ({len(chats)} chats, from: {target})'
            print(f"✅ [TELETHON] Listening for messages from: {target}", flush=True)

            await client.run_until_disconnected()
            print("⚠️ [TELETHON] Disconnected - reconnecting in 15s.", flush=True)
        except (AuthKeyDuplicatedError, AuthKeyUnregisteredError,
                SessionRevokedError, UserDeactivatedBanError) as e:
            # Telegram has destroyed the auth key - almost always because the
            # same session ran from two IPs at once (deployment + laptop, or two
            # overlapping Railway containers). Reconnecting can NEVER fix this:
            # only a fresh login can. Retrying silently every 15s is how this
            # went unnoticed for hours, so shout once and stop.
            userbot_status = f'session dead: {type(e).__name__}'
            print(f"💀 [TELETHON DEAD] {type(e).__name__}: {e}\n"
                  "   Forwarding of bot messages is STOPPED until TELETHON_SESSION "
                  "is replaced. Run: python3 telethon_login.py --deploy", flush=True)
            await notify_admin(
                f"🚨 FORWARDING IS DOWN - Telethon session destroyed "
                f"({type(e).__name__}).\n\n"
                "Messages posted by the notification bot are NOT being forwarded "
                "to any group, and this cannot self-heal.\n\n"
                "Fix:\n"
                "1. python3 telethon_login.py --deploy\n"
                "2. Paste the new string into Railway's TELETHON_SESSION\n"
                "3. Redeploy\n\n"
                "Cause: that session key was used from two IPs at once. Never run "
                "local scripts with the deployment's session, and keep Railway at "
                "a single replica.")
            return
        except Exception as e:
            userbot_status = f'error: {e}'
            print(f"❌ [TELETHON ERROR] {e} - retrying in 15s.", flush=True)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

        await asyncio.sleep(15)


# ---------------------------------------------------------------------------
# Entry point - one event loop, both listeners
# ---------------------------------------------------------------------------

async def run_bot():
    # Before the first poll only. Nothing is missed - see BOT_START_DELAY.
    if BOT_START_DELAY:
        print(f"⏸️ [BOT] Holding {BOT_START_DELAY}s before polling so the outgoing "
              "container releases the token first. Updates queue at Telegram and "
              "arrive when polling starts (set BOT_START_DELAY=0 to disable).",
              flush=True)
        await asyncio.sleep(BOT_START_DELAY)

    while True:
        try:
            # message_reaction is NOT included by default and has to be asked
            # for by name, or a crew reaction never reaches on_request_reaction.
            await bot.polling(none_stop=True,
                              allowed_updates=['message', 'edited_message',
                                               'message_reaction',
                                               'callback_query'])
        except Exception as e:
            print(f"Polling Error: {e}", flush=True)
            await asyncio.sleep(5)


def _schedule_disconnect(client):
    """Start releasing the Telethon session, whatever disconnect() hands back.

    Telethon returns a Future here rather than a coroutine, and
    `loop.create_task()` accepts ONLY a coroutine - so the old call raised
    TypeError, took the whole SIGTERM callback down with it, and the session was
    never released. `ensure_future()` takes either. Some versions return None
    when already disconnected, which is not an error.

    Everything is caught: this runs on the way out, and nothing it can fail at
    is worth staying alive for."""
    if client is None:
        return None
    try:
        pending = client.disconnect()
    except Exception as e:
        print(f"⚠️ [SHUTDOWN] disconnect() failed: {e}", flush=True)
        return None
    if pending is None:
        return None                     # already down; nothing to wait on
    try:
        return asyncio.ensure_future(pending)
    except Exception as e:
        print(f"⚠️ [SHUTDOWN] could not await the disconnect: {e}", flush=True)
        return None


def _install_shutdown_handler(loop):
    """Leave promptly and quietly when Railway says we are going away.

    This matters more than it looks. In a container this process is PID 1, and
    PID 1 does not get the kernel's default signal dispositions: an unhandled
    SIGTERM is simply IGNORED. So the outgoing container sat there holding the
    Telethon connection until Railway lost patience and sent SIGKILL, which is
    the overlap that destroyed the session. Handling SIGTERM explicitly is what
    makes the old container actually leave.

    Exit via os._exit rather than loop.stop(): stopping the loop out from under
    asyncio.run() raises RuntimeError and exits non-zero, which Railway reads as
    a crash and restarts - turning a clean shutdown into another instance."""
    def _on_term():
        print("🛑 [SHUTDOWN] SIGTERM - releasing the Telethon session before exit.",
              flush=True)
        _schedule_disconnect(_active_client)
        # Scheduled LAST, and deliberately outside everything that can raise. If
        # releasing the session fails we still have to leave: a SIGTERM callback
        # that dies before reaching this line leaves the container running until
        # Railway loses patience and SIGKILLs it, which IS the overlap this
        # handler exists to prevent. That is exactly what happened on 2026-08-03.
        loop.call_later(2, lambda: os._exit(0))

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_term)
        except (NotImplementedError, RuntimeError):
            pass        # not supported on this platform; default behaviour applies

    return _on_term         # returned so the shutdown path can be tested


async def main():
    print('Bot running...', flush=True)
    _install_shutdown_handler(asyncio.get_running_loop())
    # The log only. Which groups are out of service is not settled yet - the
    # marker in the private chat is, and recover_group_switch() is what reads
    # it back and tells Ethan and Larry. Saying it here as well would announce
    # the boot default, which is exactly the thing that may be out of date.
    out_of_service = ', '.join(chat_name(c) for c in PAUSED_CHAT_IDS)
    if out_of_service:
        print(f'⏸️ [PAUSED] booting with {out_of_service} out of service, '
              'pending the marker', flush=True)
    await notify_admin('Bot is ONLINE. Use /help to see all commands.')
    await asyncio.gather(run_bot(), run_userbot(), idle_watchdog(),
                         cashout_watchdog(), daily_report_loop(),
                         midnight_loop(), return_exceptions=True)


if __name__ == '__main__':
    asyncio.run(main())
