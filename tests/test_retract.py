"""Reacting to a payment in the source group undoes it in the target.

A payment is forwarded and booked within seconds of landing, so by the time
anyone can see it should not count, the money is on the books and the copy is
in the group. A reaction on the ORIGINAL undoes both.

The ledger rule still applies and is the fiddly part: the correction has to
POST both totals before anything is committed, because the message being
deleted was itself one of the messages recover_ledgers() reads back.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace as NS

os.environ['TELEGRAM_BOT_TOKEN'] = '111222:FAKE'
os.environ.setdefault('PAUSED_CHATS', '')      # both routes live here - see run.py
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import forwarder as f

CHIMEREV, GAFFER = -1002335630148, -5580596463      # the retractable route
MHLARRY, PICCASO = -1003894781195, -5350880041      # the one that is not
LVENMO, GVENMO = -1004298140797, -5306739731        # retractable since 2026-09-24
ETHAN, LARRY = f.ETHAN_ID, f.LARRY_ID
STRANGER = 999

sent, deleted, user_deleted, dms, failures = [], [], [], [], []
replies, user_sent = [], []
_next_id = [4000]


class FakeMsg:
    def __init__(self, mid):
        self.message_id = mid


class FakeBot:
    fail_send = False
    fail_delete = False

    async def send_message(self, chat_id, text, reply_to_message_id=None):
        if self.fail_send:
            raise RuntimeError('send refused')
        if reply_to_message_id is not None:
            replies.append((chat_id, reply_to_message_id, text))
        _next_id[0] += 1
        (dms if chat_id > 0 else sent).append((chat_id, text, _next_id[0]))
        return FakeMsg(_next_id[0])

    async def delete_message(self, chat_id, message_id):
        if self.fail_delete:
            raise RuntimeError("message can't be deleted for everyone")
        deleted.append((chat_id, message_id))
        return True

    async def set_message_reaction(self, *a, **k):
        return True

    admins = []

    async def get_chat_administrators(self, chat_id):
        if isinstance(self.admins, Exception):
            raise self.admins
        return self.admins


f.bot = FakeBot()
f.USERBOT_SEND = False
f._active_client = None

NOW = datetime(2026, 8, 3, 3, 47, tzinfo=timezone.utc)
PAYMENT = 'You received $15.00 from Gabriel W.\n03:35 AM - 03 Aug 2026'


def check(label, cond, detail=''):
    print(('  ok   ' if cond else '  FAIL ') + label + (f'  <- {detail}' if detail and not cond else ''))
    if not cond:
        failures.append(label)


def reset(opening=(100.0, 20.0)):
    sent.clear(); deleted.clear(); user_deleted.clear(); dms.clear()
    replies.clear(); user_sent.clear()
    f._ledger.clear(); f._delivered.clear(); f._seen_messages.clear(); f._posted_requests.clear()
    f._anon_admin_cache.clear()
    f.bot.fail_send = f.bot.fail_delete = False
    if opening:
        f.ledger_commit(GAFFER, opening)
        f.ledger_commit(PICCASO, opening)


async def forward(source=CHIMEREV, mid=500, text=PAYMENT):
    await f.process_incoming(source, text, 'test', from_bot=True, sent_at=NOW,
                             source_msg_id=mid)


def totals_posts(chat):
    return [t for c, t, _ in sent
            if c == chat and 'Total In' in t and 'Total Out' in t]


class FakeEntity:
    def __init__(self, cid):
        self.id, self.title, self.username = cid, str(cid), None


class Sender:
    def __init__(self, uid):
        self.id = uid


class TeleMsg:
    """Defaults to being FROM the bot, since that is what recover_one_ledger
    accepts - only the bot's own posts carry trustworthy totals."""

    def __init__(self, mid, text, sender_id=111222):
        self.id, self.raw_text = mid, text
        self.date = NOW
        self._sender = Sender(sender_id)

    async def get_sender(self):
        return self._sender


class FakeClient:
    """Stands in for the userbot when the in-memory record is gone."""

    def __init__(self, source=None, history=None, resolvable=True,
                 can_delete=True):
        self.source = source or {}
        self.history = history or {}
        self.resolvable = resolvable
        self.can_delete = can_delete

    async def get_entity(self, cid):
        if not self.resolvable:
            raise ValueError('no entity')
        return FakeEntity(cid)

    async def get_messages(self, entity, ids=None):
        return [self.source.get(ids[0])]

    def iter_messages(self, entity, limit=None):
        async def gen():
            for m in self.history.get(entity.id, [])[:limit]:
                yield m
        return gen()

    async def delete_messages(self, entity, ids):
        if not self.can_delete:
            raise RuntimeError('not an admin here')
        user_deleted.append((entity.id, ids[0]))
        return True

    async def send_message(self, entity, text, reply_to=None):
        user_sent.append((entity.id, reply_to, text))
        return FakeMsg(1)


async def main():
    # -- 1. the ordinary retraction ------------------------------------------
    reset()
    await forward()
    check('the payment is forwarded', any(c == GAFFER for c, _, _ in sent), str(sent))
    check('and booked', f.ledger_snapshot(GAFFER)[0] == 115.0,
          str(f.ledger_snapshot(GAFFER)))
    copy_id = [i for c, _, i in sent if c == GAFFER][0]

    sent.clear()
    did = await f.retract_payment(CHIMEREV, 500, ETHAN)
    check('the reaction retracts it', did is True)
    check('Total In is back where it started', f.ledger_snapshot(GAFFER)[0] == 100.0,
          str(f.ledger_snapshot(GAFFER)))
    check('Total Out is untouched', f.ledger_snapshot(GAFFER)[1] == 20.0,
          str(f.ledger_snapshot(GAFFER)))
    check('the forwarded copy is deleted', deleted == [(GAFFER, copy_id)], str(deleted))
    check('a correction carrying BOTH totals is posted',
          len(totals_posts(GAFFER)) == 1, str(sent))
    check('the correction names the amount',
          any('15.00' in t for t in totals_posts(GAFFER)), str(totals_posts(GAFFER)))
    check('and reads exactly like /add -15',
          any(t.startswith('✏️ Total In adjusted by -15.00$')
              for t in totals_posts(GAFFER)), str(totals_posts(GAFFER)))

    # -- 2. reacting twice must not deduct twice -----------------------------
    again = await f.retract_payment(CHIMEREV, 500, ETHAN)
    check('a second reaction does nothing', again is False)
    check('and the books do not move again', f.ledger_snapshot(GAFFER)[0] == 100.0,
          str(f.ledger_snapshot(GAFFER)))

    # -- 3. only Ethan and Larry ---------------------------------------------
    reset()
    await forward(mid=501)
    sent.clear()
    did = await f.retract_payment(CHIMEREV, 501, STRANGER)
    check('a stranger cannot retract', did is False)
    check('nothing was deducted', f.ledger_snapshot(GAFFER)[0] == 115.0,
          str(f.ledger_snapshot(GAFFER)))
    check('and nothing was deleted', deleted == [], str(deleted))
    check('Larry can retract', await f.retract_payment(CHIMEREV, 501, LARRY) is True)

    # -- 4. MH X LARRY GROUP 2 retracts exactly like Chime Rev ---------------
    # Out of scope until 2026-10-14, when the route was made to match Chime
    # Rev's in every respect.
    reset()
    await forward(source=MHLARRY, mid=502)
    check('it still forwards normally', any(c == PICCASO for c, _, _ in sent), str(sent))
    sent.clear()
    did = await f.retract_payment(MHLARRY, 502, ETHAN)
    check('reacting in MH X LARRY retracts', did is True)
    check('PICCASO loses the payment', f.ledger_snapshot(PICCASO)[0] == 100.0,
          str(f.ledger_snapshot(PICCASO)))
    check('and its copy is deleted there',
          any(c == PICCASO for c, _ in deleted), str(deleted))

    # A source outside RETRACT_SOURCES still retracts nothing.
    reset()
    await forward(source=MHLARRY, mid=503)
    saved_sources = set(f.RETRACT_SOURCES)
    f.RETRACT_SOURCES -= f._with_variants([MHLARRY])
    try:
        did = await f.retract_payment(MHLARRY, 503, ETHAN)
    finally:
        f.RETRACT_SOURCES.clear(); f.RETRACT_SOURCES.update(saved_sources)
    check('outside RETRACT_SOURCES a reaction retracts nothing', did is False)
    check('and nothing is deleted', deleted == [], str(deleted))

    # -- 4b. the venmo route retracts exactly like the chime one -------------
    # Added 2026-09-24: reacting in MH x LARRY VENMO takes the copy out of
    # PICCASO VENMO and the amount back off its Total In.
    reset()
    f.ledger_commit(GVENMO, (100.0, 20.0))
    await forward(source=LVENMO, mid=503)
    check('the venmo payment is forwarded', any(c == GVENMO for c, _, _ in sent),
          str(sent))
    check('and booked on PICCASO VENMO', f.ledger_snapshot(GVENMO)[0] == 115.0,
          str(f.ledger_snapshot(GVENMO)))
    vcopy = [i for c, _, i in sent if c == GVENMO][0]
    sent.clear()
    did = await f.retract_payment(LVENMO, 503, ETHAN)
    check('reacting in MH x LARRY VENMO retracts it', did is True)
    check('PICCASO VENMO Total In is back', f.ledger_snapshot(GVENMO)[0] == 100.0,
          str(f.ledger_snapshot(GVENMO)))
    check('PICCASO VENMO Total Out is untouched', f.ledger_snapshot(GVENMO)[1] == 20.0,
          str(f.ledger_snapshot(GVENMO)))
    check('the venmo copy is deleted', deleted == [(GVENMO, vcopy)], str(deleted))
    check('the correction reads like /add -15 there',
          any(t.startswith('✏️ Total In adjusted by -15.00$')
              for t in totals_posts(GVENMO)), str(sent))
    check('CHIME GAFFER is not touched', f.ledger_snapshot(GAFFER)[0] == 100.0,
          str(f.ledger_snapshot(GAFFER)))
    check('a second venmo reaction does nothing',
          await f.retract_payment(LVENMO, 503, ETHAN) is False)
    reset()
    await forward(source=LVENMO, mid=504)
    check('a stranger cannot retract on venmo either',
          await f.retract_payment(LVENMO, 504, STRANGER) is False)

    # -- 4c. Larry reacting as an ANONYMOUS admin ----------------------------
    # 2026-09-27: Larry is an anonymous admin in MH x LARRY VENMO, so Telegram
    # sends his reaction with no user and the group as the actor. It used to be
    # dropped silently. The live admin list there: the bot, Larry (anonymous),
    # and @Maynuddin23 as owner (not anonymous).
    def admin(uid, anonymous):
        return NS(user=NS(id=uid), is_anonymous=anonymous)

    def anon_reaction(chat, mid, actor=None):
        return NS(chat=NS(id=chat), message_id=mid, user=None,
                  actor_chat=NS(id=chat if actor is None else actor),
                  new_reaction=[NS(type='emoji', emoji='👍')])

    VENMO_ADMINS = [admin(8614082158, False), admin(LARRY, True),
                    admin(6030387329, False)]

    reset()
    f.ledger_commit(GVENMO, (100.0, 20.0))
    f.bot.admins = VENMO_ADMINS
    await forward(source=LVENMO, mid=505)
    vcopy = [i for c, _, i in sent if c == GVENMO][0]
    sent.clear()
    await f.on_request_reaction(anon_reaction(LVENMO, 505))
    check('an anonymous Larry reaction retracts in venmo',
          deleted == [(GVENMO, vcopy)], str(deleted))
    check('and takes it back off PICCASO VENMO Total In',
          f.ledger_snapshot(GVENMO)[0] == 100.0, str(f.ledger_snapshot(GVENMO)))

    # A crew member who is ALSO anonymous could be the one who reacted.
    reset()
    f.ledger_commit(GVENMO, (100.0, 20.0))
    f.bot.admins = VENMO_ADMINS + [admin(77, True)]
    await forward(source=LVENMO, mid=506)
    await f.on_request_reaction(anon_reaction(LVENMO, 506))
    check('not when somebody else is anonymous there too', deleted == [], str(deleted))
    check('and the books are left alone', f.ledger_snapshot(GVENMO)[0] == 115.0,
          str(f.ledger_snapshot(GVENMO)))

    # Nobody anonymous at all: nothing to attribute it to.
    reset()
    f.ledger_commit(GVENMO, (100.0, 20.0))
    f.bot.admins = [admin(LARRY, False), admin(6030387329, False)]
    await forward(source=LVENMO, mid=507)
    await f.on_request_reaction(anon_reaction(LVENMO, 507))
    check('not when no admin is anonymous', deleted == [], str(deleted))

    # A channel reacting on somebody's behalf is not an anonymous admin.
    reset()
    f.ledger_commit(GVENMO, (100.0, 20.0))
    f.bot.admins = VENMO_ADMINS
    await forward(source=LVENMO, mid=508)
    await f.on_request_reaction(anon_reaction(LVENMO, 508, actor=-1009999999))
    check('not when a different chat is the actor', deleted == [], str(deleted))

    # The admin list cannot be read: refuse, never guess.
    reset()
    f.ledger_commit(GVENMO, (100.0, 20.0))
    f.bot.admins = RuntimeError('chat not found')
    await forward(source=LVENMO, mid=509)
    await f.on_request_reaction(anon_reaction(LVENMO, 509))
    check('not when the admin list cannot be read', deleted == [], str(deleted))

    # Outside the retract sources an anonymous reaction does nothing at all.
    reset()
    f.bot.admins = [admin(LARRY, True)]
    await forward(source=MHLARRY, mid=510)
    saved_sources = set(f.RETRACT_SOURCES)
    f.RETRACT_SOURCES -= f._with_variants([MHLARRY])
    try:
        await f.on_request_reaction(anon_reaction(MHLARRY, 510))
    finally:
        f.RETRACT_SOURCES.clear(); f.RETRACT_SOURCES.update(saved_sources)
    check('not on a route that does not retract', deleted == [], str(deleted))
    f.bot.admins = []

    # -- 5. a message we never forwarded -------------------------------------
    reset()
    did = await f.retract_payment(CHIMEREV, 777, ETHAN)
    check('an unknown message retracts nothing', did is False)
    check('and moves no books', f.ledger_snapshot(GAFFER) == (100.0, 20.0),
          str(f.ledger_snapshot(GAFFER)))

    # -- 6. a failed correction must not move the books ----------------------
    reset()
    await forward(mid=503)
    booked = f.ledger_snapshot(GAFFER)
    f.bot.fail_send = True
    await f.retract_payment(CHIMEREV, 503, ETHAN)
    f.bot.fail_send = False
    check('a correction that cannot be posted commits nothing',
          f.ledger_snapshot(GAFFER) == booked, str(f.ledger_snapshot(GAFFER)))
    check('and leaves the copy in place', deleted == [], str(deleted))

    # -- 7. a failed delete still leaves the books right ---------------------
    reset()
    await forward(mid=504)
    sent.clear(); dms.clear()
    f.bot.fail_delete = True
    did = await f.retract_payment(CHIMEREV, 504, ETHAN)
    f.bot.fail_delete = False
    check('a delete that fails still retracts the money', did is True)
    check('the books are corrected anyway', f.ledger_snapshot(GAFFER)[0] == 100.0,
          str(f.ledger_snapshot(GAFFER)))
    check('the corrected totals are still published',
          len(totals_posts(GAFFER)) == 1, str(sent))
    check('and Ethan is told to delete it by hand',
          any('could not be deleted' in t for _, t, _ in dms), str(dms))
    # -- 7b. ...and the copy that stays says it was taken back ---------------
    # Past 48 hours Telegram will not let the bot delete it, so the group would
    # otherwise go on looking at a payment that still seems to count.
    note = [(c, m, t) for c, m, t in replies if c == GAFFER]
    check('a note is replied under the copy that could not be deleted',
          len(note) == 1, str(replies))
    check('and it says the payment was taken back',
          note and 'Taken back' in note[0][2], str(note))
    check('Ethan is told the note is there',
          any('note saying the payment was taken back' in t for _, t, _ in dms), str(dms))
    text = f.RETRACTED_NOTE
    check('the note is not a payment to the report or the sweep',
          f.parse_received_amount(text) is None and 'received' not in text.lower())
    check('the note carries no totals, so recover_ledgers() ignores it',
          f.parse_totals(text) == (None, None), str(f.parse_totals(text)))
    check('and reads as no correction to the report',
          not f._REPORT_ADJ_RE.search(text) and not f._REPORT_OUT_RE.search(text))

    # -- 8. an overshoot is REFUSED, exactly as /add -N refuses one ----------
    # Clamping would invent a figure and then delete the evidence for it.
    reset(opening=(5.0, 0.0))
    await forward(mid=505)                       # +15 on a Total In of 5
    check('booked on top', f.ledger_snapshot(GAFFER)[0] == 20.0,
          str(f.ledger_snapshot(GAFFER)))
    f.ledger_commit(GAFFER, (2.0, 0.0))          # something else took it down
    sent.clear(); deleted.clear()
    await f.retract_payment(CHIMEREV, 505, ETHAN)
    check('a deduction bigger than the balance is refused',
          f.ledger_snapshot(GAFFER) == (2.0, 0.0), str(f.ledger_snapshot(GAFFER)))
    check('it says so in the group',
          any('below zero' in t for c, t, _ in sent if c == GAFFER), str(sent))
    check('it points at /set',
          any('/set in' in t for c, t, _ in sent if c == GAFFER), str(sent))
    check('the copy is left in place', deleted == [], str(deleted))
    check('and no negative is ever published',
          not any('-' in t.split('Total In')[1][:14] for t in totals_posts(GAFFER)),
          str(totals_posts(GAFFER)))

    # -- 9. both id spellings of the source reach it -------------------------
    reset()
    await forward(mid=506)
    check('the -100 spelling is recognised',
          await f.retract_payment(-2335630148, 506, ETHAN) is True)

    # -- 10. after a redeploy: recovered from the group history -------------
    # The in-memory record is gone, which is what a deploy does. The messages
    # in the groups are the durable record, so read them instead.
    reset()
    forwarded_body = ('You received $10.00 from Gabriel W.\n'
                      '02:54 PM - 03 Aug 2026\n'
                      'Total In : 110.00$\nTotal Out: 20.00$')
    source_body = ('You received $10.00 from Gabriel W.\n'
                   '03:08 PM - 03 Aug 2026\n'
                   'Total In : 999.00$\nTotal Out: 999.00$')
    f._delivered.clear()                          # exactly what a restart leaves
    f._active_client = FakeClient(
        source={600: TeleMsg(600, source_body)},
        history={GAFFER: [TeleMsg(7788, forwarded_body),
                          TeleMsg(7700, 'something else entirely')]})
    did = await f.retract_payment(CHIMEREV, 600, ETHAN)
    check('a payment forwarded before the restart is still retractable', did is True)
    check('the copy is found by content, not by id',
          deleted == [(GAFFER, 7788)], str(deleted))
    check('the amount comes off Total In', f.ledger_snapshot(GAFFER)[0] == 90.0,
          str(f.ledger_snapshot(GAFFER)))
    check('and both totals are republished', len(totals_posts(GAFFER)) == 1, str(sent))

    # -- 11. history fallback: the cases that must NOT act -------------------
    reset()
    f._delivered.clear()
    f._active_client = FakeClient(
        source={601: TeleMsg(601, 'just chatting, no payment here')},
        history={GAFFER: [TeleMsg(7789, forwarded_body)]})
    check('a message with no amount retracts nothing',
          await f.retract_payment(CHIMEREV, 601, ETHAN) is False)
    check('and moves no books', f.ledger_snapshot(GAFFER) == (100.0, 20.0),
          str(f.ledger_snapshot(GAFFER)))

    reset()
    f._delivered.clear()
    f._active_client = FakeClient(
        source={602: TeleMsg(602, source_body)},
        history={GAFFER: [TeleMsg(7790, 'You received $99.00 from Someone Else')]})
    check('no matching copy in the target retracts nothing',
          await f.retract_payment(CHIMEREV, 602, ETHAN) is False)
    check('and deletes nothing', deleted == [], str(deleted))

    reset()
    f._delivered.clear()
    f._active_client = None
    check('with no userbot it fails quietly',
          await f.retract_payment(CHIMEREV, 603, ETHAN) is False)

    reset()
    f._delivered.clear()
    f._active_client = FakeClient(source={604: TeleMsg(604, source_body)},
                                  history={}, resolvable=False)
    check('an unreadable group retracts nothing',
          await f.retract_payment(CHIMEREV, 604, ETHAN) is False)
    f._active_client = None

    # -- 12. the books must never be subtracted from a guess ----------------
    # An empty ledger means "not loaded yet", not "zero". Getting this wrong
    # wrote 0.00/0.00 into a live group and made that the newest totals message.
    reset(opening=None)                     # exactly what a fresh boot looks like
    f._delivered.clear()
    f._active_client = FakeClient(
        source={700: TeleMsg(700, source_body)},
        history={GAFFER: [TeleMsg(7799, forwarded_body)]})
    did = await f.retract_payment(CHIMEREV, 700, ETHAN)
    check('an unloaded ledger is recovered before subtracting',
          f.ledger_snapshot(GAFFER) == (100.0, 20.0), str(f.ledger_snapshot(GAFFER)))
    check('and the retraction then goes through', did is True)

    reset(opening=None)
    f._delivered.clear()
    # The copy is there and matches by content, but it is not FROM the bot, so
    # recover_one_ledger will not trust its totals - leaving the books unknown.
    f._active_client = FakeClient(
        source={701: TeleMsg(701, source_body)},
        history={GAFFER: [TeleMsg(7801, forwarded_body, sender_id=999)]})
    sent.clear()
    did = await f.retract_payment(CHIMEREV, 701, ETHAN)
    check('with no recoverable totals it refuses outright', did is True)
    check('and never publishes a zeroed ledger',
          not any('Total In : 0.00' in t for t in totals_posts(GAFFER)), str(sent))
    check('nothing is deleted when it refuses', deleted == [], str(deleted))
    check('and Ethan is told why',
          any('not loaded yet' in t for _, t, _ in dms), str(dms))

    # -- 13. deleting a copy the userbot found -------------------------------
    # Its id is only meaningful alongside the entity it was read from, so when
    # the bot token cannot address it the user account must.
    reset()
    f._delivered.clear()
    f.bot.fail_delete = True                # "message to delete not found"
    f._active_client = FakeClient(
        source={702: TeleMsg(702, source_body)},
        history={GAFFER: [TeleMsg(7802, forwarded_body)]})
    did = await f.retract_payment(CHIMEREV, 702, ETHAN)
    f.bot.fail_delete = False
    check('the user account deletes what the bot could not', did is True)
    check('and it used the entity the message came from',
          user_deleted == [(GAFFER, 7802)], str(user_deleted))
    check('so no by-hand warning is sent',
          not any('could not be deleted' in t for _, t, _ in dms), str(dms))

    reset()
    f._delivered.clear()
    f.bot.fail_delete = True
    f._active_client = FakeClient(
        source={703: TeleMsg(703, source_body)},
        history={GAFFER: [TeleMsg(7803, forwarded_body)]}, can_delete=False)
    await f.retract_payment(CHIMEREV, 703, ETHAN)
    f.bot.fail_delete = False
    check('when neither can delete, the books are still right',
          f.ledger_snapshot(GAFFER)[0] == 90.0, str(f.ledger_snapshot(GAFFER)))
    check('and Ethan is asked to remove it by hand',
          any('could not be deleted' in t for _, t, _ in dms), str(dms))
    check('with USERBOT_SEND off, no note is posted by the account',
          user_sent == [] and replies == [], str((user_sent, replies)))

    # A copy the ACCOUNT found gets its note from the account, replying by the
    # id it read - the bot would be replying to some other message.
    reset()
    f._delivered.clear()
    f.bot.fail_delete = True
    f.USERBOT_SEND = True
    f._active_client = FakeClient(
        source={704: TeleMsg(704, source_body)},
        history={GAFFER: [TeleMsg(7804, forwarded_body)]}, can_delete=False)
    await f.retract_payment(CHIMEREV, 704, ETHAN)
    f.bot.fail_delete = False
    f.USERBOT_SEND = False
    check('the account replies the note under the copy it found',
          user_sent == [(GAFFER, 7804, f.RETRACTED_NOTE)], str(user_sent))
    check('and the bot does not reply with the account\'s id',
          replies == [], str(replies))
    f._active_client = None

    print()
    if failures:
        print(f"{len(failures)} FAILED: " + '; '.join(failures))
        sys.exit(1)
    print("all checks passed")


asyncio.run(main())
