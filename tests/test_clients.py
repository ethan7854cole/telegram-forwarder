"""Remembered clients, crew command alerts and /tally.

A remembered client's payment is Larry's money. In AUTO mode it is hearted on
the original and never forwarded - no copy, no booking, no "adjusted" note. In
ASK mode it goes as normal and Larry is asked. The bot's own ❤ must never be
read back as Larry asking for a retraction.

Crew commands typed in a source group reach Larry privately, /out excepted.
/tally compares a route's two ends from the crew's last /clear.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

os.environ['TELEGRAM_BOT_TOKEN'] = '111222:FAKE'
os.environ.setdefault('PAUSED_CHATS', '')
os.environ['CLIENTS_AUTO'] = 'Ryan T|reatha brito'
os.environ['CLIENTS_ASK'] = 'Jonathan G'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import forwarder as f

MHLARRY, PICCASO = -1003894781195, -5350880041
LVENMO, PVENMO = -1004298140797, -5306739731
LARRY, ETHAN = f.LARRY_ID, f.ETHAN_ID
BOT = 111222

sent, dms, deleted, failures, reactions = [], [], [], [], []
_next = [9000]
NOW = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)


def check(label, cond, detail=''):
    print(('  ok   ' if cond else '  FAIL ') + label
          + (f'  <- {detail}' if detail and not cond else ''))
    if not cond:
        failures.append(label)


class FakeMsg:
    def __init__(self, mid):
        self.message_id = mid


class FakeBot:
    async def send_message(self, chat_id, text, **kwargs):
        _next[0] += 1
        (dms if chat_id > 0 else sent).append((chat_id, text, _next[0], kwargs))
        return FakeMsg(_next[0])

    async def delete_message(self, chat_id, message_id):
        deleted.append((chat_id, message_id))
        return True

    async def set_message_reaction(self, *a, **k):
        return True

    async def get_chat_administrators(self, chat_id):
        return []


class Entity:
    def __init__(self, cid):
        self.id, self.title, self.username = cid, str(cid), None


class Who:
    def __init__(self, uid, bot=False, username=None, first=None):
        self.id, self.bot, self.username = uid, bot, username
        self.first_name, self.last_name = first, None


class Msg:
    def __init__(self, mid, text, date, sender, reacted=False):
        self.id, self.raw_text, self.date = mid, text, date
        self._sender = sender
        self.sender_id = sender.id
        self.reactions = None
        if reacted:
            from types import SimpleNamespace as NS
            self.reactions = NS(results=[NS(chosen_order=0)])

    async def get_sender(self):
        return self._sender


class Client:
    def __init__(self, history=None, fail_react=False):
        self.history = history or {}
        self.fail_react = fail_react

    async def get_entity(self, cid):
        return Entity(cid)

    async def get_messages(self, entity, ids=None):
        for m in self.history.get(entity.id, []):
            if m.id == ids[0]:
                return [m]
        return [None]

    def iter_messages(self, entity, limit=None, search=None):
        async def gen():
            for m in self.history.get(entity.id, [])[:limit]:
                yield m
        return gen()

    async def __call__(self, request):
        if self.fail_react:
            raise RuntimeError('reactions restricted')
        reactions.append((request.peer.id, request.msg_id))
        return True


f.bot = FakeBot()
f.USERBOT_SEND = False


def pay(name, amount, total=None, stamp='10:25 PM - 19 Dec 2026'):
    text = f"🟢 Hi $Madeline-Wallace-7,\n\nYou received ${amount} from {name}\n\n{stamp}"
    if total is not None:
        text += f"\n➕ Total In : {total}$\n➖ Total Out: 0$"
    return text


def reset(client=None):
    sent.clear(); dms.clear(); deleted.clear(); reactions.clear()
    f._ledger.clear(); f._delivered.clear(); f._seen_messages.clear()
    f._bot_hearted.clear(); f._client_prompts.clear(); f._cmd_alerted.clear()
    f.load_client_defaults()
    f._active_client = client
    f.ledger_commit(PICCASO, (100.0, 0.0))
    f.ledger_commit(PVENMO, (100.0, 0.0))


async def main():
    # -- names off the notification -----------------------------------------
    check('chime name', f.payer_name(pay('Ryan T.', '25.0')) == 'Ryan T',
          f.payer_name(pay('Ryan T.', '25.0')))
    check('venmo name on the same line',
          f.payer_name('You received $20.0 from Thomas Doherty 11:28 PM - 18 Dec 2026')
          == 'Thomas Doherty')
    check('case and dots do not matter', f.client_key('RYAN  t.') == 'ryan t')
    from datetime import datetime as _dt, timezone as _tz
    _at = lambda d: _dt.fromisoformat(d + 'T06:00:00+00:00')
    VEN = -1004298140797
    check('a confirmed-theirs tag is theirs',
          f.cashout_owner('$Johnny-hand-2', VEN, _at('2026-12-05'), 50) == 'theirs')
    check('the tag matches without its suffix',
          f.cashout_owner('$Laura-Mingura', VEN, _at('2026-11-29'), 150) == 'theirs')
    check('a confirmed-mine tag is mine',
          f.cashout_owner('$tdoherty90', VEN, _at('2026-12-11'), 500) == 'mine')
    check('an untagged cashout by its day and figure',
          f.cashout_owner(None, VEN, _at('2026-12-04'), 90) == 'mine'
          and f.cashout_owner(None, VEN, _at('2026-12-05'), 414) == 'theirs')
    check('a cashout you confirmed booked is booked',
          f.cashout_confirmed_booked('$thumper81', _at('2026-12-16'))
          and f.cashout_confirmed_booked('$Krista-Reule-1', _at('2026-11-29'))
          and not f.cashout_confirmed_booked('$thumper81', _at('2026-12-06')))
    check('a screenshot booking line is read',
          f._LEDGER_OUT_RE.search('📤 Out = -75.00$\n\n📊 Group Total:').group(1) == '75.00')
    check('nobody said: not confirmed',
          f.cashout_owner('$Somebody-New-1', VEN, _at('2026-12-19'), 20) is None
          and f.cashout_owner(None, VEN, _at('2026-12-19'), 90) is None)
    check('defaults come from the environment',
          f.client_mode(pay('Ryan T.', '5')) == 'auto'
          and f.client_mode(pay('Jonathan G.', '5')) == 'ask'
          and f.client_mode(pay('Amanda M.', '5')) is None)

    # -- AUTO: hearted, never forwarded -------------------------------------
    reset(Client())
    await f.process_incoming(MHLARRY, pay('Ryan T.', '25.0'), 'test', from_bot=True,
                             sent_at=NOW, source_msg_id=701)
    check('an auto client is not forwarded', not sent, str(sent))
    check('nothing is booked', f.ledger_snapshot(PICCASO)[0] == 100.0,
          str(f.ledger_snapshot(PICCASO)))
    check('Larry\'s ❤ goes on the original', reactions == [(MHLARRY, 701)],
          str(reactions))
    check('no "adjusted" note anywhere',
          not any('adjusted' in t for _, t, _, _ in sent + dms))

    # The ❤ comes straight back as Larry's reaction - it must do nothing.
    did = await f.retract_payment(MHLARRY, 701, LARRY)
    check('the bot\'s own ❤ is not a retraction', did is False)
    check('and still nothing posted', not sent, str(sent))

    # -- AUTO, but the ❤ will not stick: forwarded so it is not lost ----------
    reset(Client(fail_react=True))
    await f.process_incoming(MHLARRY, pay('Ryan T.', '25.0'), 'test', from_bot=True,
                             sent_at=NOW, source_msg_id=702)
    check('a failed ❤ falls back to forwarding',
          any(c == PICCASO for c, _, _, _ in sent), str(sent))
    check('and Larry is told', any('could not be placed' in t for _, t, _, _ in dms),
          str(dms))
    check('the failed one is not remembered as hearted',
          not f.was_bot_hearted(MHLARRY, 702))

    # -- ASK: forwarded and asked --------------------------------------------
    reset(Client())
    await f.process_incoming(MHLARRY, pay('Jonathan G.', '15.0'), 'test',
                             from_bot=True, sent_at=NOW, source_msg_id=703)
    check('an ask client is forwarded', any(c == PICCASO for c, _, _, _ in sent))
    asks = [d for d in dms if 'IS THIS PAYMENT YOURS' in d[1]]
    check('Larry is asked, with buttons', len(asks) == 1 and 'reply_markup' in asks[0][3],
          str(dms))
    check('the question names nobody but the payer and the group',
          'Jonathan G' in asks[0][1] if asks else False)

    # Yes: taken back off their books, ❤ placed, and the echo ignored.
    token = next(iter(f._client_prompts))
    from types import SimpleNamespace as NS
    answered = []

    async def answer(*a, **k):
        answered.append(a)

    async def edit(text, chat_id, message_id):
        answered.append(text)
    f.bot.answer_callback_query = answer
    f.bot.edit_message_text = edit
    sent.clear()
    await f.on_client_button(NS(id='q1', data=f'cp:y:{token}', from_user=Who(LARRY),
                                message=NS(chat=NS(id=LARRY), message_id=5)))
    check('Yes retracts it', f.ledger_snapshot(PICCASO)[0] == 100.0,
          str(f.ledger_snapshot(PICCASO)))
    check('and hearts the original', (MHLARRY, 703) in reactions, str(reactions))
    check('the copy is deleted', any(c == PICCASO for c, _ in deleted), str(deleted))
    echo = await f.retract_payment(MHLARRY, 703, LARRY)
    check('the ❤ echo does nothing more', echo is False)
    check('the prompt is updated', any('Yours' in str(a) for a in answered), str(answered))

    # A stranger pressing a button does nothing.
    reset(Client())
    await f.process_incoming(MHLARRY, pay('Jonathan G.', '15.0'), 'test',
                             from_bot=True, sent_at=NOW, source_msg_id=704)
    token = next(iter(f._client_prompts))
    await f.on_client_button(NS(id='q2', data=f'cp:y:{token}', from_user=Who(555),
                                message=None))
    check('a stranger cannot answer', f.ledger_snapshot(PICCASO)[0] == 115.0,
          str(f.ledger_snapshot(PICCASO)))

    # -- learning a new name after a hand reaction ---------------------------
    src = Msg(705, pay('Kenneth W.', '10.0'), NOW, Who(BOT, bot=True))
    reset(Client({MHLARRY: [src]}))
    await f.process_incoming(MHLARRY, src.raw_text, 'test', from_bot=True,
                             sent_at=NOW, source_msg_id=705)
    dms.clear()
    await f.retract_payment(MHLARRY, 705, LARRY)
    offers = [d for d in dms if 'REMEMBER Kenneth W' in d[1]]
    check('a hand ❤ on a new name offers to remember it', len(offers) == 1, str(dms))
    token = next(iter(f._client_prompts))
    dms.clear()
    await f.on_client_button(NS(id='q3', data=f'cl:a:{token}', from_user=Who(LARRY),
                                message=None))
    check('Always puts them on the auto list',
          f.client_mode(pay('Kenneth W.', '1')) == 'auto')
    check('and the list is republished as the record',
          any(f.CLIENT_LIST_MARK in t and 'AUTO ' in t for _, t, _, _ in dms), str(dms))

    # A known name is not offered again.
    src2 = Msg(706, pay('Amanda M.', '9.0'), NOW, Who(BOT, bot=True))
    reset(Client({MHLARRY: [src2]}))
    f.set_client('Amanda M', 'never')
    await f.process_incoming(MHLARRY, src2.raw_text, 'test', from_bot=True,
                             sent_at=NOW, source_msg_id=706)
    dms.clear()
    await f.retract_payment(MHLARRY, 706, LARRY)
    check('a "never" name is not offered', not any('REMEMBER' in t for _, t, _, _ in dms))

    # -- the list survives a redeploy -----------------------------------------
    reset()
    f.set_client('Gabriel W', 'auto')
    marker = Msg(1, f.client_list_text(), NOW, Who(BOT, bot=True))
    f._clients.clear()
    await f.recover_clients(Client({BOT: [marker]}))
    check('recovered from the private chat',
          f.client_mode(pay('Gabriel W.', '1')) == 'auto'
          and f.client_mode(pay('Jonathan G.', '1')) == 'ask', str(f._clients))

    # -- the history fallback never takes an OLDER copy -----------------------
    old_copy = Msg(50, pay('Cindy G.', '10.0', 110), NOW - timedelta(hours=5),
                   Who(BOT, bot=True))
    original = Msg(800, pay('Cindy G.', '10.0'), NOW, Who(BOT, bot=True))
    reset(Client({MHLARRY: [original], PICCASO: [old_copy]}))
    did = await f.retract_payment(MHLARRY, 800, LARRY)
    check('an older copy of the same name and amount is left alone', did is False)
    check('and the books do not move', f.ledger_snapshot(PICCASO)[0] == 100.0,
          str(f.ledger_snapshot(PICCASO)))

    # -- crew command alerts ---------------------------------------------------
    reset()
    crew = Who(42, username='maynuddin233', first='May')
    check('a crew /clear in a source group is reported',
          await f.alert_crew_command(MHLARRY, 1, '/clear', crew))
    check('with the group and who', any('CREW COMMAND' in t and 'maynuddin233' in t
                                        and '/clear' in t for _, t, _, _ in dms), str(dms))
    check('the same message is reported once',
          not await f.alert_crew_command(MHLARRY, 1, '/clear', crew))
    check('/add is reported', await f.alert_crew_command(MHLARRY, 2, '/add 10', crew))
    check('/add-10 is reported', await f.alert_crew_command(MHLARRY, 3, '/add-10', crew))
    check('/out is not', not await f.alert_crew_command(MHLARRY, 4, '/out 50 x', crew))
    check('Larry himself is not', not await f.alert_crew_command(
        MHLARRY, 5, '/clear', Who(LARRY)))
    check('a bot is not', not await f.alert_crew_command(
        MHLARRY, 6, '/clear', Who(77, bot=True)))
    check('our own groups are not watched', not await f.alert_crew_command(
        PICCASO, 7, '/clear', crew))
    check('plain chatter is not', not await f.alert_crew_command(
        MHLARRY, 8, 'ok done', crew))
    check('nothing went into any group', not sent, str(sent))

    # -- /tally ----------------------------------------------------------------
    t0 = NOW - timedelta(days=2)
    mins = lambda n: t0 + timedelta(minutes=n)
    mbot = Who(5000, bot=True)
    source = [  # newest first, as Telegram returns it
        Msg(15, pay('Jennifer O.', '10.0', 75), mins(50), mbot),
        Msg(14, pay('Ryan T.', '30.0', 65), mins(40), mbot, reacted=True),
        Msg(13, pay('Amanda M.', '20.0', 35), mins(30), mbot),
        Msg(12, pay('Janet P.', '15.0', 15), mins(20), mbot),
        Msg(11, '/clear', mins(10), Who(42, username='crew')),
        Msg(10, pay('Old P.', '99.0', 9999), mins(5), mbot),
    ]
    us = Who(BOT, bot=True)
    target = [
        Msg(103, pay('Amanda M.', '20.0', 35), mins(31), us),
        Msg(102, pay('Janet P.', '15.0', 15), mins(21), us),
        Msg(101, pay('Old P.', '99.0', 5000), mins(6), us),
    ]
    reset()
    report = await f.build_tally(Client({MHLARRY: source, PICCASO: target}), MHLARRY)
    check('the tally counts from the /clear', 'From the /clear' in report, report)
    check('the gap is found', '10.00$ LOW' in report, report)
    check('the missing payment is named', 'Jennifer O' in report.split('EXTRA')[0],
          report)
    check('your ❤ is not counted as missing', 'Ryan T' not in report.split('EXTRA')[0]
          .split('MISSING')[1], report)
    check('the old cycle is not counted', 'Old P' not in report, report)
    check('the missing payment links to its original',
          'https://t.me/c/3894781195/15' in report, report)
    check('and says nothing like it reached their side',
          'nothing like it on their side' in report, report)
    check('no unexplained jumps in clean books',
          report.split('UNEXPLAINED JUMPS')[1].split('Crew')[0].strip().endswith('none'),
          report)

    target.insert(0, Msg(104, pay('Jennifer O.', '10.0', 45), mins(51), us))
    report = await f.build_tally(Client({MHLARRY: source, PICCASO: target}), MHLARRY)
    check('with it booked, the tally matches', 'MATCHES' in report, report)

    # -- a payment the user confirmed: hearted once, nothing else ------------
    REV, GAFFER = -1002335630148, -5580596463
    at = lambda d: datetime.fromisoformat(d + '+00:00')
    cindy = lambda **k: Msg(24763, pay('Cindy G.', '5.0'), at('2026-12-17T17:00:00'),
                            us, **k)
    reset(Client({REV: [cindy()]}))
    before_books = dict(f._ledger)
    await f.heart_confirmed(f._active_client)
    check('the confirmed payment is hearted', reactions == [(REV, 24763)], str(reactions))
    check('nothing posted, no books moved', not sent and not dms and not deleted
          and dict(f._ledger) == before_books, str(sent + dms))
    check('its own heart is not a retraction',
          await f.retract_payment(REV, 24763, LARRY) is False and not sent)
    reset(Client({REV: [cindy(reacted=True)]}))
    await f.heart_confirmed(f._active_client)
    check('already hearted: left alone', not reactions, str(reactions))
    for other in (pay('Cindy G.', '50.0'), pay('Amanda F.', '5.0'), 'hello'):
        reset(Client({REV: [Msg(24763, other, NOW, us)]}))
        await f.heart_confirmed(f._active_client)
        check('a message that does not match is never hearted', not reactions, other)

    # -- the missed list and the finished loop: read-only --------------------
    import contextlib, io
    async def logged(job, client):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await job(client)
        return out.getvalue()
    crew = Who(555, bot=False)
    hist = {
        REV: [Msg(9, pay('Ryan T.', '7.0', 7), at('2026-12-29T09:00:00'), us),
              Msg(8, '/clear', at('2026-12-29T04:39:04'), crew),
              Msg(7, pay('Ryan T.', '5.0', 45), at('2026-12-10T06:00:00'), us, reacted=True),
              Msg(6, pay('Jonathan G.', '15.0', 40), at('2026-12-05T06:00:00'), us),
              Msg(5, pay('Amanda M.', '25.0', 25), at('2026-12-04T06:00:00'), us),
              Msg(4, '/clear', at('2026-11-28T17:54:00'), crew),
              Msg(3, pay('Ryan T.', '99.0', 900), at('2026-11-27T06:00:00'), us)],
        GAFFER: [Msg(6, pay('Jonathan G.', '15.0', 40), at('2026-12-05T06:00:05'), us),
                 Msg(5, pay('Amanda M.', '25.0', 25), at('2026-12-04T06:00:05'), us)]}
    kept_since, f.TALLY_SINCE = f.TALLY_SINCE, at('2026-11-28T17:54:00')
    client = Client(hist)
    reset(client)
    out = await logged(f.log_missed_clients, client)
    check('the unhearted client is listed with where it is booked',
          any('Jonathan G' in l and 'booked in' in l for l in out.splitlines()), out)
    check('one with no copy says so', any('7.00$' in l and 'no copy' in l
                                         for l in out.splitlines()), out)
    check('hearted, strangers and the old loop are not listed',
          'Amanda' not in out and '99.00' not in out and ' 5.00$' not in out, out)
    kept = f.build_my_money
    async def fake_day(client, day, include_paused=False):
        rows = [dict(at=m.date, amount=f.parse_received_amount(m.raw_text), **{'from': 'Ryan T'})
                for m in hist[REV] if f._larry_reacted(m) or m.id == 9]
        rows = [r for r in rows if r['at'].astimezone(f.LOCAL_TZ).date() == day]
        return {'groups': [{'handling': REV, 'deposits': rows, 'unrelayed': []}],
                'unreadable': []}
    f.build_my_money = fake_day
    f._MONEY_DAY_CACHE.clear()
    out = await logged(f.log_cycle, client)
    f.build_my_money = kept
    f._MONEY_DAY_CACHE.clear()
    check('the loop ends at the crew /clear', 'in=45.00' in out and 'in=7.00' not in out, out)
    check('what came after the /clear is not in my money',
          'TOTAL IN (yours): $5.00' in out, out)
    check('the loop is labelled with both ends', '28 Nov 11:39 PM to 29 Dec' in out, out)
    check('reading changes nothing', not sent and not dms and not reactions and not deleted)

    # -- the late cashout: booked once, whatever happened since --------------
    class Deep(Client):
        def iter_messages(self, entity, limit=None, search=None, offset_date=None):
            return Client.iter_messages(self, entity, limit)
    old = Msg(1, f._ledger_line(60.0, (900.0, 430.0)), at('2026-12-18T04:38:00'), us)
    busy = [Msg(1000 - i, "✏️ x\n➕ Total In : 1,400.00$\n➖ Total Out: 500.00$",
                at('2026-12-30T11:15:00'), us) for i in range(400)]
    day = at('2026-12-30T11:25:00')
    async def book(msgs, books, now=day):
        client = Deep({PICCASO: msgs})
        reset(client)
        f.ledger_commit(PICCASO, books)
        await f.book_late_out(client, now)
        return tuple(round(v, 2) for v in f.ledger_snapshot(PICCASO))
    got = await book(busy + [old], (1400.0, 500.0))
    check('the late cashout is booked on Total Out only', got == (1400.0, 560.0), str(got))
    check('one post, both totals, the tag and nobody else',
          len(sent) == 1 and '560.00$' in sent[0][1] and '1,400.00$' in sent[0][1]
          and '$UnbotheredB' in sent[0][1] and '@' not in sent[0][1], str(sent))
    posted = Msg(2000, sent[0][1], at('2026-12-30T11:26:00'), us)
    got = await book(busy + [posted] + busy + [old], (1400.0, 560.0))
    check('a restart does not book it again, past 300 messages',
          got == (1400.0, 560.0) and not sent)
    got = await book(busy + [old], (1400.0, 499.0))
    check('books that disagree are left alone', got == (1400.0, 499.0) and not sent)
    got = await book(busy, (1400.0, 500.0))
    check('nothing is booked if the read stops short', got == (1400.0, 500.0) and not sent)
    got = await book(busy + [old], (1400.0, 500.0), at('2027-01-02T00:00:00'))
    check('and never after its day', got == (1400.0, 500.0) and not sent)
    G2 = MHLARRY
    check('the 29 Dec 100 is his, the 70 is booked, and only those',
          f.cashout_owner(None, G2, at('2026-12-29T02:39:00'), 100) == 'mine'
          and f.cashout_confirmed_booked(None, at('2026-12-29T02:40:00'), G2, 70)
          and not f.cashout_confirmed_booked(None, at('2026-12-28T02:40:00'), G2, 70)
          and not f.cashout_confirmed_booked(None, at('2026-12-29T02:40:00'), G2, 100))
    check('Dalton-Beard on 26 Dec is booked, not his',
          f.cashout_confirmed_booked('Dalton-Beard-1', at('2026-12-26T11:22:00'), G2, 24))

    # -- the restart report keeps its fixed start ----------------------------
    seen = []
    async def fake_since(client, since, summary=False, until=None):
        seen.append(since)
        return 'x'
    async def quiet(*a, **k):
        return 'x'
    names = ('build_money_since', 'build_tally', 'fix_cashouts', 'book_late_out', 
             'probe_14', 'heart_confirmed', 'log_missed_clients', 'log_cycle')
    old = {n: getattr(f, n) for n in names}
    for n in names[1:]:
        setattr(f, n, quiet)
    f.build_money_since, delay, f.TALLY_BOOT_DELAY = fake_since, f.TALLY_BOOT_DELAY, 0
    reset(client)
    await f.boot_tally(client)
    for n, v in old.items():
        setattr(f, n, v)
    f.TALLY_BOOT_DELAY = delay
    check('a later /clear does not move the restart report',
          seen and all(x == f.TALLY_SINCE for x in seen), str(seen))
    f.TALLY_SINCE = kept_since

    print()
    print('ALL PASSED' if not failures else f'{len(failures)} FAILED')
    sys.exit(1 if failures else 0)


asyncio.run(main())
