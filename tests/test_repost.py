"""A request is posted to the crew ONCE, never again (the user's rule, 2026-12-17).

Each case below is a real loss, replayed:

- alexisgodsby $120, 24 Nov. A request left open after being paid by venmo was
  settled by an unrelated crew /out; the bot's own ❤ came back as an edit, the
  bot had forgotten the message, and it posted the 3-day-old request afresh.
  The crew paid it again.
- William-Castillo-62 $130, 11 Dec. The same chain, through an edit the
  requester made to a 4-day-old message.
- him144 $55, 14 Dec. @staffhelper marked a 2-week-old request CANCELLED; the
  bot posted it ("Status : CANCELLED" and all) and the crew paid it.

Plus a restart replaying a request already posted, a stale open request being
edited, the midnight clear, and Larry's own money report.

Nothing here touches Telegram or the network.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

os.environ['TELEGRAM_BOT_TOKEN'] = '111222:FAKE'
os.environ['PAUSED_CHATS'] = ''
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import forwarder as f

PICCASO, GAFFER = -5350880041, -5580596463
MHLARRY, CHIMEREV = -1003894781195, -1002335630148
GVENMO, LVENMO = -5100231154, -1004298140797
ETHAN, LARRY = f.ETHAN_ID, f.LARRY_ID
MAY, ASKER, BOTID = 77, 4242, 111222
NOW = datetime.now(timezone.utc)

sent, dms, edits, deleted = [], [], [], []
_ids = [9000]
failures = []


class FakeMsg:
    def __init__(self, mid):
        self.message_id = mid


class FakeBot:
    async def send_message(self, chat_id, text, reply_to_message_id=None):
        _ids[0] += 1
        (dms if chat_id > 0 else sent).append((chat_id, text, reply_to_message_id))
        return FakeMsg(_ids[0])

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        edits.append((chat_id, message_id, text))
        return FakeMsg(message_id)

    async def copy_message(self, chat_id, from_chat_id, message_id, caption=None, **kw):
        sent.append((chat_id, caption, None))
        return FakeMsg(9500)

    async def set_message_reaction(self, *a, **k):
        return True

    async def delete_message(self, chat_id, message_id):
        deleted.append((chat_id, message_id))
        return True


f.bot = FakeBot()
f.USERBOT_SEND = False
f._active_client = None
f.BOT_ID = BOTID


def check(label, cond, detail=''):
    print(('  ok   ' if cond else '  FAIL ') + label
          + (f'  <- {detail}' if detail and not cond else ''))
    if not cond:
        failures.append(label)


def reset():
    sent.clear(); dms.clear(); edits.clear(); deleted.clear()
    f._ledger.clear(); f._seen_messages.clear(); f._pending_cashouts.clear()
    f._posted_requests.clear(); f._refusals_told.clear()
    f._cashout_stopped = False
    f._user_ids.update({'ethannxxxx': ETHAN, 'larryyxx': LARRY, 'maynuddin23': MAY})
    for chime in (PICCASO, GAFFER, GVENMO, f.CASHOUT_ROUTES.get(PICCASO, {}).get('out_to')):
        if chime:
            f._ledger[chime] = {'in': 1000.0, 'out': 0.0}


def requests_posted(chat):
    return [t for c, t, _ in sent if c == chat and t and 'Cashout Request' in t
            and 'CROSSED' not in t]


def dm_to(uid):
    return [t for c, t, _ in dms if c == uid]


def req(tag, amount, status=None):
    text = f'!! Cashout Request !!\nTag name : ${tag}\nAmount : {amount}'
    return text + (f'\nStatus : {status}' if status else '')


async def ask(origin, text, mid, sent_at, is_edit=False):
    await f.observe_cashout(origin, text, mid, sent_at, user_id=ASKER,
                            username='asker', is_edit=is_edit)


async def crew_out(handling, text, mid):
    await f.observe_cashout(handling, text, mid, datetime.now(timezone.utc),
                            user_id=MAY, username='Maynuddin23')


# --------------------------------------------------------------------------
async def test_the_24_nov_chain():
    reset()
    asked = NOW - timedelta(days=3)
    await ask(GAFFER, req('alexisgodsby', 120), 78919, asked)
    check('the request is posted once', len(requests_posted(CHIMEREV)) == 1,
          str(requests_posted(CHIMEREV)))

    # A /out for a DIFFERENT customer no longer settles it (2026-12-17).
    dms.clear()
    await crew_out(CHIMEREV, '/out 30 Wanda-Campbell-19', 22459)
    check('a /out naming another customer does NOT settle the request',
          len(f._pending_cashouts.get(CHIMEREV, [])) == 1, str(f._pending_cashouts))
    check('it is not relayed or booked to GAFFER',
          not any(c == GAFFER for c, _, _ in sent) and f._ledger[GAFFER]['out'] == 0.0,
          str(sent))
    check('and the admins are told why',
          any('names $Wanda-Campbell-19' in t for t in dm_to(LARRY)), str(dm_to(LARRY)))

    # Settled some other way at last - the ❤ then comes back as an edit with
    # the same text, which is what re-posted it on 24 Nov.
    await crew_out(CHIMEREV, '/out 120 alexisgodsby', 22465)
    check('its own /out settles it', not f._pending_cashouts.get(CHIMEREV))
    f._seen_messages.clear()            # the 500-key memory has long forgotten it
    sent.clear(); dms.clear()
    await ask(GAFFER, req('alexisgodsby', 120), 78919, asked, is_edit=True)
    check('the ❤ coming back as an edit posts NOTHING to the crew',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))
    check('no request is re-opened', not f._pending_cashouts.get(CHIMEREV))
    check('and Larry is not pestered over our own ❤ (nothing is pending)',
          not any('NOT POSTED AGAIN' in t for t in dm_to(LARRY)), str(dms))

    # Through the OTHER input path the id differs (basic groups number
    # messages per account) - the send time still identifies it.
    await ask(GAFFER, req('alexisgodsby', 120), 55555, asked, is_edit=True)
    check('nor through the other path, under a different id',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))


async def test_the_11_dec_edit():
    reset()
    asked = NOW - timedelta(days=4)
    await ask(GAFFER, req('William-Castillo-62', 130), 83535, asked)
    await crew_out(CHIMEREV, '/out 50 Katie-Berg-11', 24249)
    check('Katie\'s /out does not close William\'s request any more',
          len(f._pending_cashouts.get(CHIMEREV, [])) == 1, str(f._pending_cashouts))
    await crew_out(CHIMEREV, '/out 130 William-Castillo-62', 24254)
    f._seen_messages.clear()
    sent.clear(); dms.clear()
    # The requester edits the 4-day-old message.
    await ask(GAFFER, req('William-Castillo-62', 130) + '\nstill waiting', 83535,
              asked, is_edit=True)
    check('an edit to a 4-day-old request posts nothing',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))

    # Same again, but with another request for this customer still pending:
    # that one IS Larry's business.
    reset()
    await ask(GAFFER, req('William-Castillo-62', 130), 83535, asked)
    await crew_out(CHIMEREV, '/out 130 William-Castillo-62', 23769)
    await ask(GAFFER, req('William-Castillo-62', 40), 83824, NOW - timedelta(minutes=2))
    f._seen_messages.clear()
    sent.clear(); dms.clear()
    await ask(GAFFER, req('William-Castillo-62', 130), 83535, asked, is_edit=True)
    check('with one pending for that tag, still nothing to the crew',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))
    told = [t for t in dm_to(LARRY) if 'NOT POSTED AGAIN' in t]
    check('and Larry is told, with what is pending',
          told and 'PENDING in Chime Rev' in told[0], str(dm_to(LARRY)))
    check('only Larry - Ethan and the crew hear nothing of it',
          not any('NOT POSTED AGAIN' in t for t in dm_to(ETHAN) + dm_to(MAY)))


async def test_the_14_dec_cancelled():
    reset()
    asked = NOW - timedelta(days=14)
    # A restart since: nothing in memory at all.
    await ask(PICCASO, req('him144', '$55.00', 'CANCELLED'), 81362, asked, is_edit=True)
    check('a CANCELLED request is never posted', requests_posted(MHLARRY) == [],
          str(requests_posted(MHLARRY)))
    told = [t for t in dm_to(LARRY) if 'NOT POSTED AGAIN' in t]
    check('Larry is told it now says CANCELLED',
          told and 'CANCELLED' in told[0], str(dm_to(LARRY)))
    sent.clear(); dms.clear()
    await ask(PICCASO, req('him144', '$55.00', 'CANCELLED'), 81362, asked, is_edit=True)
    check('and told once, not once per path', dm_to(LARRY) == [], str(dm_to(LARRY)))

    # @staffhelper marking a request COMPLETED is the bot's own button press.
    reset()
    await ask(PICCASO, req('him144', '$55.00', 'COMPLETED'), 81400,
              NOW - timedelta(days=2), is_edit=True)
    check('a COMPLETED edit is silent and posts nothing',
          requests_posted(MHLARRY) == [] and dm_to(LARRY) == [], str(dms))


async def test_restart_replay():
    reset()
    asked = NOW - timedelta(minutes=3)
    copy_at = asked + timedelta(seconds=4)
    # What recover_open_requests() seeds from the handling group's history.
    f.remember_posted(CHIMEREV, req('jenny-buhr', 200) + '\n\n@Maynuddin23',
                      copy_at, copy_at, slack=f.CASHOUT_RECOVER_SLACK_SECONDS,
                      copy_time=True)
    await ask(GAFFER, req('jenny-buhr', 200), 700, asked)
    check('a request already posted before the restart is not posted again',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))
    check('Larry is told it came in again',
          any('came in AGAIN' in t for t in dm_to(LARRY)), str(dm_to(LARRY)))

    # A genuine new request for the same customer and amount is a later message.
    sent.clear()
    # Two minutes after that copy went up - well inside the matching slack.
    await ask(GAFFER, req('jenny-buhr', 200), 701, copy_at + timedelta(minutes=2))
    check('a genuinely new request for the same figure still posts',
          len(requests_posted(CHIMEREV)) == 1, str(requests_posted(CHIMEREV)))


async def test_fresh_edit_still_works():
    reset()
    await ask(GAFFER, req('jenny-buhr', 200), 710, NOW)
    copy_id = f._pending_cashouts[CHIMEREV][0]['message_id']
    sent.clear()
    await ask(GAFFER, req('jenny-buhr', 350), 710, NOW, is_edit=True)
    check('a request edited minutes after it was posted is rewritten in place',
          any(e[1] == copy_id and 'Amount : 350' in e[2] for e in edits), str(edits))
    check('and the crew are told it changed',
          any('HAS BEEN EDITED' in t for c, t, _ in sent if c == CHIMEREV), str(sent))
    check('without the request being posted a second time',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))


async def test_stale_open_edit():
    reset()
    await ask(GAFFER, req('jenny-buhr', 200), 720, NOW - timedelta(hours=2))
    request = f._pending_cashouts[CHIMEREV][0]
    request['opened'] = NOW - timedelta(hours=2)
    sent.clear(); dms.clear()
    await ask(GAFFER, req('jenny-buhr', 250), 720, NOW - timedelta(hours=2),
              is_edit=True)
    check('a request pending 2 hours does not tag the crew when edited',
          not any(c == CHIMEREV for c, _, _ in sent), str(sent))
    check('Larry is told instead',
          any('CREW NOT TAGGED' in t for t in dm_to(LARRY)), str(dm_to(LARRY)))
    check('the copy still shows the figure as it now stands',
          any('Amount : 250' in e[2] for e in edits), str(edits))


async def test_midnight_clear():
    reset()
    await ask(GAFFER, req('jenny-buhr', 200), 730, NOW)
    await ask(PICCASO, req('Janet-Prado', 50), 731, NOW)
    gaffer_req = f._pending_cashouts[CHIMEREV][0]
    gaffer_req['group_notice'].append(4444)       # a reminder still standing
    sent.clear(); dms.clear()
    closed = await f.clear_open_cashouts()
    check('every open request is closed', len(closed) == 2
          and not any(f._pending_cashouts.values()), str(f._pending_cashouts))
    check('the reminders still tagging the crew are taken back',
          (CHIMEREV, 4444) in deleted, str(deleted))
    told = [t for t in dm_to(LARRY) if 'MIDNIGHT' in t]
    check('Larry gets the list of what was pending',
          told and 'jenny-buhr' in told[0] and 'Janet-Prado' in told[0], str(told))
    check('nothing is posted in any group', not sent, str(sent))

    sent.clear(); dms.clear()
    await ask(GAFFER, req('jenny-buhr', 200), 730, NOW, is_edit=True)
    check('a closed request coming back is not posted again',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))
    await crew_out(CHIMEREV, '/out 200 jenny-buhr', 732)
    check('and a late crew /out for it is not relayed',
          not any(c == GAFFER for c, _, _ in sent), str(sent))

    reset()
    dms.clear()
    await f.clear_open_cashouts()
    check('with nothing open, Larry is not messaged', dm_to(LARRY) == [], str(dms))


# -- the money report ---------------------------------------------------------

class Sender:
    def __init__(self, uid, username=None, bot=False):
        self.id, self.username, self.bot = uid, username, bot


class Result:
    def __init__(self, mine):
        self.chosen_order = 0 if mine else None
        self.count = 1


class Reactions:
    def __init__(self, mine):
        self.results = [Result(mine)]
        self.recent_reactions = []


class Msg:
    def __init__(self, mid, text, at, sender_id, username=None, mine=None, bot=False):
        self.id, self.raw_text, self.message = mid, text, text
        self.date = at
        self.sender_id = sender_id
        self.sender = Sender(sender_id, username, bot)
        self.reply_to_msg_id = None
        self.reactions = Reactions(mine) if mine is not None else None


class Entity:
    def __init__(self, cid):
        self.id = cid


class FakeClient:
    def __init__(self, history):
        self.history = history

    async def get_entity(self, cid):
        for chat in self.history:
            if cid == chat or cid in f._id_variants(chat):
                return Entity(chat)
        return Entity(cid)

    def iter_messages(self, entity, limit=None):
        async def gen():
            rows = sorted(self.history.get(entity.id, []), key=lambda m: m.date,
                          reverse=True)
            for m in rows[:limit]:
                yield m
        return gen()


async def test_my_money():
    reset()
    day = datetime(2026, 12, 16).date()
    start, _ = f._report_window(day)
    at = lambda h, m=0: start + timedelta(hours=h, minutes=m)
    SOURCE_BOT = 8093296593
    received = lambda amt, who: (f'🟢 Hi $Ashley-Shafer-7,\n\nYou received ${amt} from {who}.'
                                 '\n\n➕ Total In : 1$\n➖ Total Out: 1$')
    history = {
        CHIMEREV: [
            Msg(1, received('40.0', 'Ryan T'), at(9), SOURCE_BOT, mine=True),
            Msg(2, received('12.0', 'Gabriel W'), at(10), SOURCE_BOT, mine=True),
            Msg(3, received('99.0', 'Bobby F'), at(11), SOURCE_BOT),           # theirs
            Msg(4, '/out 186 Ryan-Torre-1', at(12), MAY, 'MHSUPPORTZONE'),       # ours, unrelayed
            Msg(5, '/out 70 bobbyforschen', at(13), MAY, 'MHSUPPORTZONE'),       # relayed
            Msg(6, '/out 40 bobbyforschen', at(14), MAY, 'MHSUPPORTZONE'),       # by hand
            Msg(7, '🚫 Only bot admin/staff can use /out.', at(14, 1), 555, 'Hasan', bot=True),
        ],
        GAFFER: [
            Msg(50, '/out 70 bobbyforschen', at(13, 0), BOTID),
            Msg(51, '/out 40', at(14, 5), LARRY, 'Larryyxx'),
        ],
    }
    report = await f.build_my_money(FakeClient(history), day)
    text = f.my_money_text(report, closed=[])
    check('the payments Larry reacted to are counted as his',
          'Ryan T' in text and 'Gabriel W' in text and '$52.00' in text, text)
    check('a payment nobody reacted to is not',
          'Bobby F' not in text, text)
    check('a cashout never relayed is his',
          '/out 186 Ryan-Torre-1' in text
          and 'Your cashouts out (not booked to any group): 1 = $186.00' in text, text)
    check('a relayed cashout is not in it', '/out 70' not in text, text)
    check('one booked by hand into a group is shown as theirs',
          'booked by hand to CHIME GAFFER (theirs)' in text, text)
    check('another bot\'s refusal is never a cashout', 'Only bot admin' not in text, text)
    check('and the net is his money in minus his money out',
          'Net for you: $-134.00' in text, text)
    check('the report moved no books', f._ledger[GAFFER] == {'in': 1000.0, 'out': 0.0},
          str(f._ledger[GAFFER]))


async def test_restart_reads_history():
    """The real boot path: recover_open_requests() fills the record from the
    handling group, so a replay straight after a restart posts nothing."""
    reset()
    asked = NOW - timedelta(hours=1)
    history = {
        GAFFER: [Msg(800, req('jenny-buhr', 175), asked, ASKER, 'asker')],
        CHIMEREV: [Msg(801, req('jenny-buhr', 175) + '\n\n@Maynuddin23 @MHSUPPORTZONE',
                       asked + timedelta(seconds=3), BOTID)],
    }
    client = FakeClient(history)
    f._active_client = client
    await f.recover_open_requests(client)
    f._active_client = None
    sent.clear(); dms.clear()
    await ask(GAFFER, req('jenny-buhr', 175), 800, asked)
    check('after a restart, a replay of a request already posted posts nothing',
          requests_posted(CHIMEREV) == [], str(requests_posted(CHIMEREV)))
    await ask(GAFFER, req('jenny-buhr', 175), 800, asked, is_edit=True)
    check('nor does an edit of it', requests_posted(CHIMEREV) == [],
          str(requests_posted(CHIMEREV)))


async def test_tag_reading():
    reset()
    check('a cashtag after the figure is a tag', f._out_tag('/out 30 Wanda-Campbell-19') == '$Wanda-Campbell-19')
    check('so is a $tag, and an @tag shaped like one',
          f._out_tag('/out 50 $Amanda-Mauricio-2') == '$Amanda-Mauricio-2'
          and f._out_tag('/out 90 @Jennifer-Hand05-19') == '$Jennifer-Hand05-19')
    check('a bare @name is a person, not a customer',
          f._out_tag('/out 25 @somebrandnewguy handled it') is None
          and f._out_tag('/out 120 @alexisgodsby') is None)
    check('a plain word is not', f._out_tag('/out 50 done') is None
          and f._out_tag('/out 103 Gabriel Walton') is None)
    check('nor is the crew signing their own /out',
          f._out_tag('/out 25 @Maynuddin23 sending now') is None
          and f._out_tag('/out 25 maynuddin233 sent it') is None)
    check('a missing -1 still matches the request',
          f._same_tag({'text': req('Krista-Reule-1', 425)}, '$Krista-Reule'))
    check('case does not matter',
          f._same_tag({'text': req('CelsoValero88', 100)}, '$celsovalero88'))
    # A reply still decides outright, whatever the /out says.
    await ask(GAFFER, req('jenny-buhr', 200), 900, NOW)
    copy_id = f._pending_cashouts[CHIMEREV][0]['message_id']
    await f.observe_cashout(CHIMEREV, '/out 200 jennyb-typo', 901, NOW, user_id=MAY,
                            username='Maynuddin23', reply_to=copy_id)
    check('a reply to the request settles it even with a mistyped tag',
          not f._pending_cashouts.get(CHIMEREV), str(f._pending_cashouts))


async def test_my_money_other_groups():
    """'if it is relayed to other groups then it is not mine' - the user, 2026-12-17."""
    reset()
    day = datetime(2026, 11, 18).date()
    start, _ = f._report_window(day)
    at = lambda h, m=0: start + timedelta(hours=h, minutes=m)
    history = {
        CHIMEREV: [
            # Thumper81 is PICCASO's customer, paid in Chime Rev...
            Msg(1, '/out 100 $Thumper81', at(21, 9), MAY, 'NPR_CA'),
            Msg(2, '/out 50 $Thumper81', at(21, 17), MAY, 'NPR_CA'),
            # ...and ours, the same figure, never booked anywhere.
            Msg(3, '/out 50 Misty-Corner', at(6, 32), MAY, 'MHSUPPORTZONE'),
        ],
        MHLARRY: [
            # A PICCASO cashout relayed home as normal, the same 50.
            Msg(10, '/out 50 Janet-Prado', at(21, 16), MAY, 'MHSUPPORTZONE'),
        ],
        PICCASO: [
            Msg(20, '/out 100', at(21, 10), LARRY, 'Larryyxx'),          # by hand
            Msg(21, '/out 50 Janet-Prado', at(21, 16, ), BOTID),         # the relay
            Msg(22, '/out 50', at(21, 18), LARRY, 'Larryyxx'),          # by hand
        ],
    }
    report = await f.build_my_money(FakeClient(history), day)
    text = f.my_money_text(report)
    check('a cashout booked by hand into ANOTHER route\'s group is theirs',
          text.count('booked by hand to CHIME PICCASO (theirs)') == 2, text)
    check('the ordinary relay on the other route is not stolen for it',
          'Janet-Prado' not in text, text)
    check('only the one that reached no group at all is yours',
          'Your cashouts out (not booked to any group): 1 = $50.00' in text
          and 'Misty-Corner' in text, text)
    check('and the two of theirs are counted apart from yours',
          'Reached another group (theirs, not yours): 2 = $150.00' in text, text)

    # 24 Nov: relayed to GAFFER by the old bug, then taken back with /out -30.
    reset()
    day = datetime(2026, 11, 24).date()
    start, _ = f._report_window(day)
    at = lambda h, m=0: start + timedelta(hours=h, minutes=m)
    history = {
        CHIMEREV: [Msg(1, '/out 30 Wanda-Campbell-19', at(13, 27), MAY, 'MHSUPPORTZONE')],
        GAFFER: [Msg(2, '/out 30 Wanda-Campbell-19', at(13, 27), BOTID),
                 Msg(3, '/out -30', at(25, 13), LARRY, 'Larryyxx')],
    }
    text = f.my_money_text(await f.build_my_money(FakeClient(history), day))
    check('a relay Larry took back off their books is yours',
          'relayed, then taken back by you' in text
          and 'Your cashouts out (not booked to any group): 1 = $30.00' in text, text)


async def main():
    for test in (test_my_money_other_groups, test_tag_reading, test_restart_reads_history, test_the_24_nov_chain, test_the_11_dec_edit, test_the_14_dec_cancelled,
                 test_restart_replay, test_fresh_edit_still_works, test_stale_open_edit,
                 test_midnight_clear, test_my_money):
        print(f'\n{test.__name__}')
        await test()
    print()
    if failures:
        print(f'{len(failures)} FAILED: ' + '; '.join(failures))
        sys.exit(1)
    print('all checks passed')


asyncio.run(main())
