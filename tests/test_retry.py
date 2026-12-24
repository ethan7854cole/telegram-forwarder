"""A send that fails: tried again only when nothing can have been posted.

The error objects come from telebot itself, against a real closed port and a
real server that hangs up after reading the request, so a telebot upgrade that
changes how failures are reported fails here rather than in a live group.
Nothing here touches Telegram.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone

os.environ['TELEGRAM_BOT_TOKEN'] = '111222:FAKE'
os.environ.setdefault('PAUSED_CHATS', '')
for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
    os.environ.pop(name, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import telebot.asyncio_helper as helper

import forwarder as f

PICCASO, MHLARRY = -5350880041, -1003894781195
NOW = datetime.now(timezone.utc)
failures, posts, copies, dms = [], [], [], []
plan = []           # an error to raise per group send, or None to succeed
during = []         # run inside the next retry wait
waits = []


def check(label, cond, detail=''):
    print(('  ok   ' if cond else '  FAIL ') + label
          + (f'  <- {detail}' if detail and not cond else ''))
    if not cond:
        failures.append(label)


class Msg:
    message_id = 1

    def __init__(self):
        Msg.message_id += 1
        self.message_id = Msg.message_id


class FakeBot:
    async def send_message(self, chat_id, text, reply_to_message_id=None):
        if chat_id > 0:
            dms.append(text)
            return Msg()
        error = plan.pop(0) if plan else None
        if error:
            raise error
        posts.append((chat_id, text))
        return Msg()

    async def copy_message(self, to, source, message_id, caption=None):
        error = plan.pop(0) if plan else None
        if error:
            raise error
        copies.append((to, caption))
        return Msg()

    async def set_message_reaction(self, *a, **k):
        return True


async def fake_sleep(seconds):
    waits.append(seconds)
    if during:
        await during.pop(0)()


def reset():
    for x in (posts, copies, dms, plan, during, waits):
        x.clear()
    for x in (f._pending_cashouts, f._seen_messages, f._posted_requests,
              f._cashout_claims, f._ledger):
        x.clear()
    f._cashout_stopped = False
    f._ledger[PICCASO] = {'in': 1000.0, 'out': 200.0}


REQUEST = '!! Cashout Request !!\nTag name : $jenny-buhr\nAmount : 62'
PAYMENT = ('Ryan T: You received $20.00\n\n📊 Group Total:\n'
           '➕ Total In : 0.00$\n➖ Total Out: 0.00$')


async def ask(mid, text=REQUEST, at=NOW):
    await f.observe_cashout(PICCASO, text, mid, at, user_id=42)


async def answer(mid, text='/out 62', **k):
    await f.observe_cashout(MHLARRY, text, mid, NOW, user_id=77,
                            username='Maynuddin23', **k)


async def real_errors():
    """(never connected, connection cut after the request was read)"""
    got = []

    async def cut(reader, writer):
        await reader.read(100)
        writer.close()

    server = await asyncio.start_server(cut, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    closed = await asyncio.start_server(cut, '127.0.0.1', 0)
    dead = closed.sockets[0].getsockname()[1]
    closed.close()
    await closed.wait_closed()
    old = helper.API_URL
    for p in (dead, port):
        helper.API_URL = f'http://127.0.0.1:{p}/bot{{0}}/{{1}}'
        try:
            await helper.send_message('1:x', 'hi', chat_id=1)
        except Exception as e:
            got.append(e)
    helper.API_URL = old
    await helper.session_manager.session.close()
    server.close()
    return got


async def main():
    never, maybe = await real_errors()
    check('a refused connection is known never to have been sent',
          f.never_sent(never) and not f.maybe_sent(never), repr(never.__cause__))
    check('a connection cut mid-request may have been sent',
          f.maybe_sent(maybe) and not f.never_sent(maybe), repr(maybe.__cause__))

    f.bot = FakeBot()
    f.USERBOT_SEND = False
    f._active_client = None
    real_sleep, asyncio.sleep = asyncio.sleep, fake_sleep
    try:
        # -- the cashout request ---------------------------------------------
        reset(); plan[:] = [never, never]
        await ask(1)
        check('a request is posted once after two failed connections',
              len(posts) == 1 and waits == [2, 5], f'{posts} {waits}')
        check('and is being tracked', len(f._pending_cashouts[MHLARRY]) == 1)

        reset(); plan[:] = [never]; during[:] = [lambda: ask(3)]
        await ask(2)
        check('a second copy arriving during the wait is not posted',
              len(posts) == 1, str(posts))

        reset(); plan[:] = [maybe]
        await ask(4)
        check('a request that may have landed is not sent again',
              not posts and not waits)
        check('and the alert says to check the group first',
              any('CHECK THE GROUP FIRST' in d and '62' in d for d in dms), str(dms))
        await ask(5)
        check('nor by another copy of the same message', not posts, str(posts))

        reset(); plan[:] = [never] * 5
        await ask(6)
        check('it gives up after five attempts', not posts and waits == [2, 5, 10, 20])
        check('and says it was NOT posted', any('was NOT posted' in d for d in dms))

        async def stop():
            f._cashout_stopped = True
        reset(); plan[:] = [never]; during[:] = [stop]
        await ask(7)
        check('the emergency stop ends the retrying', not posts)

        reset(); plan[:] = [RuntimeError('Forbidden')]
        await ask(8)
        check('a refusal by Telegram is not retried', not waits and not posts)

        # -- the /out ---------------------------------------------------------
        def out_state():
            return f.ledger_snapshot(PICCASO)[1]

        reset(); await ask(10); plan[:] = [never]
        await answer(11, has_media=True)
        check('a screenshot is relayed once after a failed connection',
              len(copies) == 1 and out_state() == 262.0, f'{copies} {out_state()}')

        reset(); await ask(12); posts.clear(); plan[:] = [maybe]
        await answer(13, has_media=True)
        relays = [t for _, t in posts if t.startswith('/out')]
        check('a screenshot that may have landed is not followed by a text copy',
              not copies and not relays, str(posts))
        check('it is booked once and the request closed',
              out_state() == 262.0 and not f._pending_cashouts.get(MHLARRY))
        check('and the admin is told to check', any('CHECK' in d for d in dms))

        reset(); await ask(14); posts.clear(); plan[:] = [never]
        during[:] = [lambda: answer(16)]
        await answer(15)
        relays = [t for _, t in posts if t.startswith('/out')]
        check('a repeated /out during the wait is relayed and booked ONCE',
              len(relays) == 1 and out_state() == 262.0, f'{posts} {out_state()}')

        reset(); await ask(17)
        await ask(18, REQUEST.replace('jenny-buhr', 'other-one').replace('62', '100'))
        posts.clear(); plan[:] = [never]; during[:] = [lambda: answer(20)]
        await answer(19)
        left = f._pending_cashouts.get(MHLARRY, [])
        check("nor does the repeat settle somebody else's request",
              len(left) == 1 and 'other-one' in left[0]['text'] and out_state() == 262.0,
              f'{left} {out_state()}')

        reset(); await ask(21)
        await ask(22, REQUEST.replace('jenny-buhr', 'other-one').replace('62', '100'))
        plan[:] = [never]; during[:] = [lambda: answer(24, '/out 100')]
        await answer(23)
        check('a different /out during the wait still goes through',
              not f._pending_cashouts.get(MHLARRY) and out_state() == 362.0,
              str(out_state()))

        reset(); await ask(25); plan[:] = [never] * 5
        await answer(26)
        check('a /out that never got through leaves the request open, unbooked',
              len(f._pending_cashouts[MHLARRY]) == 1 and out_state() == 200.0)
        await answer(27)
        check('and can be answered again', out_state() == 262.0)

        # -- payments and the books -------------------------------------------
        reset(); plan[:] = [never]
        during[:] = [lambda: f.deliver_to_target(PICCASO, PAYMENT, PAYMENT, True)]
        await f.deliver_to_target(PICCASO, PAYMENT, PAYMENT, True)
        check('two payments, one delayed: both are counted',
              f.ledger_snapshot(PICCASO)[0] == 1040.0, str(f.ledger_snapshot(PICCASO)))
        check('each is posted once and the last shows the right total',
              len(posts) == 2 and '1040' in posts[-1][1].replace(',', ''), str(posts))

        reset(); plan[:] = [maybe]
        await f.deliver_to_target(PICCASO, PAYMENT, PAYMENT, True)
        check('a payment that may have landed is not sent again or booked',
              not posts and f.ledger_snapshot(PICCASO)[0] == 1000.0)
        check('and the admin is told', any('A PAYMENT' in d for d in dms))
    finally:
        asyncio.sleep = real_sleep


asyncio.run(main())
print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(1 if failures else 0)
