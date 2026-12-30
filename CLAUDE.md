# telegram-forwarder

A Telegram bot that moves payment notifications and cashout requests between
private groups, and keeps a running ledger for each one. It handles real money
figures for real people.

## Read this first

**Pushing to `main` is a production release.** Railway deploys from `main` with
no staging step. A bad forward posts wrong money figures into live groups, and
a duplicate cannot be taken back.

**Run the tests before every push:**

```bash
tests/test.sh                   # all suites
tests/test.sh cashout           # only matching suites
```

`tests/test.sh` picks an interpreter that has the packages (see the note on
`python3` under Gotchas) and builds `.venv` only if none does.

1992 checks across 45 suites, all stubbed — nothing touches Telegram, the
network, or the live groups. They cover the pre-existing behaviour as well as
the new, so they are the guard against a change quietly altering something that
already worked.

**Testing the unit is not enough.** Both real bugs found on 2026-08-03 came
from *interactions*: a sweep that was correct in isolation but compared against
text another function had rewritten, and a rename that left one call site
pointing at a name that no longer existed. Reasoning that a code path is
"untouched" is not evidence. Exercise it.

## The two directions

Payments travel outward. Cashout requests travel back.

```
MH X LARRY GROUP 2   --"You received"------>  CHIME PICCASO      (Total In  ↑)
Chime Rev & out no-7 --"You received"------>  CHIME GAFFER       (Total In  ↑)
MH x LARRY VENMO     --"You received"------>  PICCASO VENMO      (Total In  ↑)

CHIME PICCASO  --"CASHOUT REQUEST"-------->  MH X LARRY GROUP 2
CHIME GAFFER   --"CASHOUT REQUEST"-------->  Chime Rev & out no-7
PICCASO VENMO  --"CASHOUT REQUEST"-------->  MH x LARRY VENMO   (GAFFER VENMO off - see below)
        ^                                            |
        +--------------- /out --------------------- +   (Total Out ↑, ❤ on the request)
```

**MH X LARRY GROUP 2 and CHIME PICCASO ship out of service** (`PAUSED_CHATS`),
but were turned back on with `/group on piccaso` on 2026-10-14 and the marker
keeps them on across deploys; see "Taking a group out of service" below. Since
the same day that route runs exactly as Chime Rev's: bot-only payments, and a
reaction or `/undo` retracts.

**The venmo pair now runs the full flow** (2026-08-18): payments out, cashout
requests back, crew tagged and chased, `/out` relayed and booked, a ❤ on the
request, a mention watch on both groups and its own row in the daily report —
the same shape as the chime pair. The standing three are its crew;
`@NPR_CA` is not, being Chime Rev and MH X LARRY GROUP 2 only. Deliberately NOT the same: no idle
"no payments here" prompts, because venmo is for payment notifications and
nothing else. `MH x LARRY VENMO` joined `BOT_ONLY_SOURCES` with the route —
the moment a group also handles cashouts, people talk in it, and a pasted
notification must never be booked as a fresh deposit.

**Venmo is PICCASO VENMO only** (2026-12-18, the user's call). MH x LARRY
VENMO feeds PICCASO VENMO alone, and PICCASO VENMO is the only group asking for
cashouts there. **GAFFER VENMO is off entirely** — out of `FORWARD_RULES` and
`CASHOUT_ROUTES`, and in `FORMER_TARGETS`, so its books stay readable and
recoverable and anything posted there is still redacted. History: both groups
until 2026-08-18, GAFFER VENMO only until 2026-10-14, both until 2026-12-18.
Putting GAFFER VENMO back means re-adding it to both tables **and** a
`FEED_STARTED` stamp, or the boot sweep back-fills (and books) what it missed.
`/group` cannot do this: naming either venmo group takes the whole shared route.

### One handling group, two groups asking — DORMANT since 2026-12-18

Nothing is shared while venmo is piccaso only; the code below stays for when
GAFFER VENMO returns, and `test_shared.py` wires it back in for itself to keep
it working. `/help` only mentions it while a handling group is shared.

**PICCASO VENMO asked for cashouts in MH x LARRY VENMO alongside GAFFER VENMO**
— the first handling group serving two. `_CASHOUT_HANDLERS` maps a handling group to a LIST of
asking groups; `shared_handling()` says when there is more than one. The user's
rule: a request is remembered with the group that asked, and its `/out` goes
back to THAT group, **never the other one**.

- **A reply decides** — to the request, or (everywhere, since this change) to
  one of its reminders.
- **No reply**: the candidates are the open requests for the `/out`'s figure, or
  every open one. If they all come from ONE group, the oldest of them is paid,
  as before. If they span two, `_match_request(strict=True)` returns None and
  `hold_unclear_out()` relays nothing, books nothing, asks in the handling
  group (naming no group) for the `/out` to be sent as a reply, and DMs Ethan
  and Larry. The chime routes keep the old loose fallback.
- **An admin `/out` with nothing open there is not force-completed** — there
  is no request to say which group it pays. Both admins are DMed; they can type
  the `/out` in the right venmo group directly.
- **The copy carries no label** (the user's call). So the report and the boot
  recovery tell the groups' requests apart with `attribute_copies()`: the same
  tag and amount, the original at or up to `ATTRIBUTE_WINDOW_SECONDS` (600)
  before the copy. Matching originals in BOTH groups is `AMBIGUOUS` and never
  guessed: the report counts it in neither row, and recovery does not re-open
  it but lists it in the admin DM.
- **The duplicate guard is per asking group** — identical text from the two
  groups is two cashouts.
- **Pausing:** a shared handling group is out of service only when every group
  asking in it is.

Pinned by `tests/test_shared.py`.

`FORWARD_RULES` drives the first. `CASHOUT_ROUTES` drives the second, and is
deliberately a **separate table** — putting the pairs in `FORWARD_RULES` would
drag the chime groups into `TARGET_CHATS` and fire the ledger, the milestones
and the idle watchdog on the wrong side of the flow.

## Two input paths

The Bot API cannot see messages posted by *other* bots, so a Telethon userbot
reads the source chats as a user account. Everything outbound still goes
through the bot token. Both paths funnel into `process_incoming()` and
`observe_cashout()` so the filtering and routing exist in one place.

The user account is allowed to **send** in exactly one case: an escalation DM
the bot cannot deliver, because a bot cannot open a chat with someone who has
never pressed Start and cannot address an `@username` at all. `USERBOT_SEND=0`
disables that.

Both paths take **plain text only** for payments, and always will:
`process_incoming()` is never reached from media, or a screenshot of a
notification would be read as the notification and invent a deposit.

Media reaches the **cashout flow** in two cases, and no others:

- **A `/out` written as a caption**, anywhere — `is_caption_out()`. The crew
  answer with the Cash App screenshot proving they sent the money and put the
  `/out` on it. The caption is relayed verbatim to the chime group that asked
  and books that group's Total Out, exactly as a typed `/out` does. **The
  screenshot travels with it** — see "Relaying the screenshot" below.
- **Anything at all posted in a handling group** — `media_concerns_cashout()`
  on the Bot API side, the `in_handling` gate on the Telethon side. A
  screenshot sent *instead* of the `/out` is the crew signalling they are
  stuck, and it must not look like silence. See `flag_cashout_issue()`.

A captioned `CASHOUT REQUEST` still opens nothing, and a captioned `/add` does
nothing.

## Invariants — do not break these without being asked

- **A `/out` is acted on only while a request the bot forwarded is still open in
  that chat** — with **one** exception, below. Otherwise it is ordinary traffic
  and must be left completely alone, including the `/add`/`/out`/`/set` ledger
  commands.
- **The exception: a `/out` from Ethan or Larry in a handling group always
  completes a cashout**, open request or not — `force_complete_cashout()` —
  **except in a handling group shared by two asking groups** (MH x LARRY
  VENMO), where there is no telling which group it pays.
  Open requests live in memory, so a redeploy wipes them, and a redeploy is
  exactly when somebody needs to finish a cashout the bot has forgotten. Before
  this their `/out` did nothing at all: it sat in the group looking actioned to
  everyone reading it while the group that asked was told nothing and its books
  never moved. It relays, books and tells both admins what it did; there is no
  ❤, because the request it answers is not in memory and neither is its message
  id. **The crew's `/out` with nothing open is never relayed** — with or
  without a screenshot, on chime and venmo alike (the user's call,
  2026-09-24; a screenshot let it through from 2026-08-27). Nothing reaches
  CHIME GAFFER or GAFFER VENMO and nothing is booked; both admins are DM'd
  "A /out WAS NOT RELAYED" so a real one can be finished with their own `/out`.
- **Only `ETHAN_ID` (7418675217, @ethannxxxx) and `LARRY_ID` (7578145913,
  @Larryyxx) may move ledger figures** — two accounts, one person. Those
  numbers were labelled **the wrong way round** everywhere until they were
  checked against `getChat` on 2026-08-25. Never re-inline them.
- **Anything that changes the ledger must post a message containing BOTH total
  lines.** `recover_ledgers()` rebuilds each group's books after a deploy by
  reading its own newest such message back. Booking silently means the next
  redeploy reverts it. See `book_cashout_out()` for the pattern.
- **Never commit the ledger before the message carrying it has been sent.** The
  books must not run ahead of what the group can see.
- **The ledger commands and `recover_ledgers()` must cover the same groups** —
  both read `LEDGER_CHATS`. A group where `/add` works but recovery does not
  would show figures the next redeploy silently reverts, which is the failure
  every other rule here exists to prevent. Pinned by `test_regress2.py`.
- **The ledger follows wherever the `/out` was posted**, never the source —
  otherwise one group's books move while another group displays the figures,
  and both end up wrong.
- **Nothing the bot posts into MH X LARRY or Chime Rev is signed `-ETHAN`.** The
  milestone and idle messages keep the sign-off; those only go to chime groups.
- **The crew's escalation DM names no group.** Routing between groups is for
  Ethan and Larry only.
- **Never act on the bot's own messages.** The handling groups are also payment
  sources, so without that guard a forward would loop.
- **The crew are never told about anything that has gone wrong with the bot.**
  They get exactly one message — the chase, "this is still waiting on a /out" —
  and nothing else. A failed ❤, a failed send, a request ignored because the
  flow is stopped, an unreachable DM: all of it goes to Ethan, or Ethan and
  Larry. The crew cannot act on any of it, and telling them turns a chase they
  respond to into noise they learn to ignore. Pinned by `test_redaction.py`.
- **A private DM is a one-off, never a recurring chase.** `crew_told` and
  `admin_told` gate each to once per request. The repeating part is the group
  post, and it runs whether or not anybody has acknowledged it.
- **The crew get no timer DM until the group ladder has run out** (17 min).
  Ethan and Larry still get theirs on the first rung.
- **A paused chat is silent in both directions.** Nothing is posted into it and
  nothing about it is reported to anyone — see "Taking a group out of service".
  It is the one deliberate exception to "never a silent hole", and the reason
  `/status` leads with which groups are out of service.
- **Crew count only in the group they work.** `_is_responder()` takes the
  handling group for exactly this reason; see "Who the crew are".
- **Ethan or Larry naming the crew is chatter, never traffic** — see
  "Chatter is not traffic". It opens no request and forwards no payment.
- **An edited request updates the one in flight; it never opens a second.**
  See "A request that changes after it was sent".
- **A request is posted to the crew ONCE, never again** — not on an edit, a
  replay, a restart, or our own ❤ coming back as an edit. Larry is told
  instead. See "Posted once, never again".

## The escalation ladder

The group post is the loud, repeating part; a DM is the quiet, one-off part.
There is **one** ladder, and it runs on absolute minutes since the request was
posted — `chase_cashout()`, off `request['opened']`.

| Time | What happens |
|---|---|
| 5 min | group reminder #1, **plus** one DM to Ethan + Larry |
| 8 min | group reminder #2 |
| 10 min | one DM to the crew — **only** for a request nobody has acknowledged |
| 12 min | group reminder #3 |

The crew's DM is for **silence**, not for lateness: reacting stops it firing at
all. It deliberately sits *between* two group rungs, which is why chasing ends
only once **both** channels have run out — `ladder_done and crew_done`. Firing
one must never cancel the other.

**Both the crew's DM and every group reminder are deleted the moment the `/out`
lands** — see below.

**Acknowledging it takes the chase out of the group** — `chase_acknowledged()`.
A reaction, or any of the crew speaking in the handling group, stops the group
reminders dead. Larry gets **one** DM instead, `CASHOUT_SEEN_DM_MINUTES` (6)
after the acknowledgement rather than at the moment of it: "still not processed"
is not worth saying the instant somebody reacts, and six minutes later it is.

| Acknowledged | What happens |
|---|---|
| at any time | group reminders **stop**; Larry told it was picked up |
| +6 min | one DM to Larry: acknowledged, still not processed → chasing **stops** |
| 10 min | **no** crew DM — that one is only ever for silence |

- **Only the crew count** — `_is_responder()`. Ethan and Larry used to
  (`user_id in LEDGER_ADMINS`) and no longer do: acknowledgement now stops the
  group chase outright, so an admin reacting would silence the very reminders
  meant to reach the crew.
- **Only the first acknowledgement counts** (`_mark_acknowledged()`).
  Re-stamping on every later reaction would keep pushing Larry's notice out,
  which is the recurring chase this shape exists to avoid.
- **An acknowledgement reopens a chase that had already run out.** It is new
  information: somebody has just picked up a request everything had given up on,
  and it is still not paid. `chase_acknowledged()` fires once and stops it
  again, so there is no loop.
- The six minutes run from the **acknowledgement**, so reacting late does not
  shorten them.

Rungs are **absolute marks, not gaps**, so replaying a pass cannot double-post
and nothing that happens in between can push the ladder out. A request that
comes back from a `/cashout off` pause already past several rungs catches up
with **one** post, never one per missed rung.

`CASHOUT_NUDGE_MINUTES` (`5,8,12`), `CASHOUT_CREW_DM_MINUTES` (`10`) and
`CASHOUT_SEEN_DM_MINUTES` (`6`) are the knobs; `CASHOUT_MAX_NUDGES` still caps group rounds on top of the ladder, and
`CASHOUT_TIMEOUT_MINUTES=0` still disables chasing altogether.

**They answer with something that is not a `/out`** — `flag_cashout_issue()`.
Not a rung on either ladder, and on its own short clock: a crew member who has
already acknowledged a request and then sends a message or a screenshot with no
`/out` is engaged but stuck, which is a different problem from silence and needs
a person, not another timer.

| Trigger | What happens |
|---|---|
| acknowledged, then any non-`/out` message or media from a responder | **held 60s**, then one DM to Ethan + Larry, naming the crew member and their numeric id |

**The alert is held, not sent.** The crew routinely post the message and *edit*
the `/out` onto it seconds later, so firing on the first version makes an alert
out of the ordinary way they work. `flag_cashout_issue()` arms it;
`flush_pending_issue()` sends it once `CASHOUT_ISSUE_DELAY_SECONDS` (60) is up.
An edit carrying a `/out` settles the request, which drops it from the queue —
so the alert is never sent at all, rather than being cancelled.

- **Armed once.** A second message during the hold does *not* push the deadline
  out, or somebody typing steadily would defer it forever.
- **Flushed before the `exhausted` guard** in the watchdog: a problem raised
  while the chase was running must still be reported after chasing stops.
- `CASHOUT_ISSUE_DELAY_SECONDS=0` restores the old immediate behaviour.

The crew are **not** told — they are the ones being asked about. Nothing is
posted in the group. Once per request (`issue_told`), and the ladder it was
already on carries on underneath. The *first* thing anyone says is an
acknowledgement, not a problem, so the alert needs a prior acknowledgement.

## Who the crew are

Three handles are crew on **every** route — `CASHOUT_MENTIONS`,
`CASHOUT_RESPONDERS`, `CASHOUT_CREW_HANDLES`, all pointing at the same people:
`@Maynuddin23`, `@MHSUPPORTZONE`, `@maynuddin233`.

**`CASHOUT_GROUP_CREW` adds crew to ONE handling group.** Keyed by the handling
group, because that is the side crew work on: the group a request is posted
into and the group the `/out` comes back from.

| Who | Where | Config |
|---|---|---|
| the standing three | all three routes | `CASHOUT_MENTIONS` and friends |
| `@NPR_CA` (prutok sha) | Chime Rev & out no-7 **and MH X LARRY GROUP 2** (since 2026-12-17) | `CASHOUT_GROUP_CREW=-1002335630148=NPR_CA,-1003894781195=NPR_CA` |

Everything that treats crew reads one of three lookups, so there is no second
list to forget: `crew_mentions(handling)` for the tag line, `crew_handles(
handling)` for the last-resort DM, and `_is_responder(user_id, username,
handling)` for whether an acknowledgement counts.

- **A group with nobody of its own reads byte for byte as it always did.**
  `crew_mentions()` falls back to exactly `CASHOUT_MENTIONS`, and pinning that
  is what `test_crew.py` does for MH x LARRY VENMO.
- **They count only where they work.** Their reaction in the other handling
  group acknowledges nothing — that would stop the chase for people who never
  saw the request — and they are never DMed about it either.
- **Redaction knows every group's crew, not one group's.** `strip_identities()`
  reads `CASHOUT_GROUP_CREW` alongside the rest, because a `/out` written in a
  handling group is relayed into a chime group: a name is a name wherever it
  was typed. Bare names go too, so `NPR_CA` without the `@` is also stripped.
- Everything else about them is identical: tagged on the request and on every
  reminder, named in the admin notice as tagged, their `/out` relayed, booked
  and hearted.

## Edited messages

**A `/out` edited onto a message the crew already sent is how a great deal of
real traffic answers a cashout.** Until 2026-08-09 the bot could not see it:
`edited_message` was not in `allowed_updates` and neither listener registered an
edit handler. The request stayed open, the ❤ never landed, the money was never
booked, and the chase ran on against a cashout that had actually been paid —
silently, every time.

- **Edits reach the cashout path ONLY.** `process_incoming()` is never called
  from an edit handler and must never be: an edited `You received` would be
  forwarded and booked a **second** time, inventing a deposit. Same reasoning as
  `cashout_caption()`.
- **An edit needs its own dedup key.** The original message already registered
  `('cashout-reply', handling, id)`, so reusing it drops every edit as a replay
  — which is exactly the bug. The edited **text** is part of the key, so one
  edit arriving down both input paths is still one event, while a second,
  different edit (fixing the figure) gets its turn.
- **A `/out` is acted on once per message** (`('out-done', handling, id)`),
  however often it is edited afterwards. Without this, editing the cashtag on an
  already-paid `/out` books it twice — and with the request settled and gone,
  Ethan's or Larry's edit reaches `force_complete_cashout()`, which takes a
  `/out` at face value. Reproduced by `tests/test_edits.py`.
- **Editing a `CASHOUT REQUEST` opens nothing.** The request-opening branch
  keeps its original key, so edits there are ignored rather than posting a
  second request.

A `/out` at any point completes it. Stopping is not giving up — the request
stays **open**, so a late `/out` is still forwarded, booked and hearted, and
deleting either copy still settles it.

**A late `/out` takes back the crew's 10-minute chase** — `delete_crew_notice()`.
That DM says the request is "still waiting on a `/out`". The moment one arrives
it is untrue, and a chase left sitting in their inbox reads as work still
outstanding — which on this flow means somebody paying a second time. Telegram
has no edit that unsends a delivered notification, so it is deleted outright.
`dm_handles(..., receipts=…)` is what records where each copy landed; the client
that sent it travels with the id, because an id only means anything alongside
the chat it went through. **Only the crew's copy** — Ethan's and Larry's notices
are a record rather than an instruction and stay put. A delete that fails is not
cosmetic (the stale instruction is still live), so Ethan is told, and told the
money is already booked so nobody pays it again.

**And it takes back the group reminders** — `delete_group_notice()`. Same
reasoning, in the open: every rung reads "this cashout request is still waiting
on a `/out`" and ends in `CASHOUT_MENTIONS`, so one left behind is not a stale
note but a **live tag on the crew** for a cashout that has already been paid.
`post_group_nudge()` records each rung's message id on the request
(`group_notice`), and they all go once the `/out` has landed and been booked.

- **Per request, not per group.** Two cashouts open in one handling group each
  carry their own ids; paying one must not clear the reminders still chasing the
  other. Tested with both open at once.
- **Only the reminders.** The forwarded request, the `/out` under it and the ❤
  in the chime group are the record and are never touched.
- **A reminder already deleted by hand is not a failure** — `_looks_deleted()`
  covers `message to delete not found`. Anything else is, so Ethan is told,
  again with "already booked". Nothing is ever posted in the group about it, and
  the crew are not told: they are the ones being chased.
- Bounded by Telegram's 48-hour limit on a bot deleting a group message, which
  a ladder measured in minutes never reaches.

## Paying the wrong figure

**A `/out` that does not pay what was asked for DMs Larry immediately** —
`flag_amount_mismatch()`. A request for `$200` answered with `/out 150` settles
and hearts exactly like any other: the money really did move, and pretending
otherwise would strand a real payment. But nothing else in the flow would ever
mention the gap.

- **Immediate, not on a timer.** An underpayment is only cheap to fix while
  somebody still remembers the cashout.
- **Larry only, once** (`mismatch_told`). The crew are not told — see the
  invariant above; they are the ones being asked about.
- **The books follow what was actually sent**, never what was asked for. The
  alert says so explicitly, so nobody "corrects" the ledger to the request.
- **Both figures must be readable or nothing fires.** `request_amount()` and
  `out_amount()` both return `None` rather than guessing, and a `None` on either
  side is silence — never a comparison against a default. Same rule as
  [the empty ledger](#): a missing figure is "unknown", not zero.
- Overpayment is flagged the same way, worded `OVER BY`.

**This compares the `/out` against the REQUEST, not against the screenshot.**
Reading a figure off the Cash App image would need OCR or a vision model; the
bot never downloads media and has no such capability. It catches the same error
one step earlier, from text it already parses.

## The emergency stop

`/cashout off` takes the whole cashout flow out of service; `/cashout on` puts
it back; bare `/cashout` says which it is. Ethan and Larry only, from a DM or
from any of the six cashout groups — when this is needed it is needed from
whatever chat is already open.

Stopped means **stopped**: no request forwarded, nothing chased, no ledger
moved, no `/out` booked. One check at the top of `observe_cashout()` covers
every branch, and `cashout_watchdog()` skips its whole round.

- **Nothing about it is ever posted in a group.** Not the stop, not the
  resume, not a refusal — a refusal in a group would announce that a kill switch
  exists, to exactly the people it is kept from. Typed in a group, even the
  confirmation comes back as a DM to whoever ran it.
- **The marker is found however old it is** — `_marker_candidates()`. The
  private chat fills with cashout notices, and reading only the newest 100
  lost the 2026-10-14 `/group on piccaso`: the 2026-10-26 deploy booted CHIME
  PICCASO and MH X LARRY GROUP 2 out of service for five hours. Telegram's
  search now looks for each marker on top of the newest 100. Same for
  `/group` below.
- **It survives a redeploy.** Railway wipes the disk on every push, and the
  incident that made somebody stop the flow is very often the reason a push is
  coming — a switch held only in memory would turn itself back on at the worst
  possible moment. The state lives in the DM to Ethan and Larry, which is both
  the notification and the durable record.
- **Recovery reads a private chat, which only the userbot can do.** A bot cannot
  read its own history at all. `recover_cashout_switch()` asks the userbot for
  the BOT as an entity — from a user account's side that is simply the DM with
  it — and reads the newest marker back. This works because the userbot **is**
  Ethan's or Larry's account. If that ever stops being true the switch stops
  being durable, and the boot warning is what says so.
- **Open requests are kept, not cancelled.** Stopping is a pause. Dropping them
  would strand cashouts that were already in flight.
- **It is not a silent hole.** A `CASHOUT REQUEST` or a `/out` arriving while
  stopped is DMed to Ethan and Larry with its text, saying plainly that it was
  not forwarded, booked or chased. Ordinary chatter is not reported.
- **`/help` documents it and `/status` leads with it.** When the flow is
  stopped `/status` says so on its first line, before the counts — which all
  look perfectly normal while nothing is being forwarded. Both are rendered from
  the live code and covered by tests, so the entry cannot quietly drift out.
- **Failing to read it back changes nothing.** Guessing "running" could start
  moving money that was deliberately stopped; guessing "stopped" would take the
  flow out of service with nobody knowing why. The flag is left alone and a
  person is told.
- **Reading it back can never take the userbot down.** It runs inside
  `run_userbot()`'s reconnect loop, so an exception escaping it is retried
  forever and the userbot never finishes starting. The whole scan is guarded.
  This was a real bug, caught by `test_caption` hanging.

## Taking a group out of service

**`/group off piccaso` from a private chat, `/group on piccaso` to put it back.**
Bare `/group` reports what is running and what is not. Ethan and Larry only,
from a DM or from any group still in service. **MH X LARRY GROUP 2
(`-1003894781195`) and CHIME PICCASO (`-5350880041`) ship out of service.**

It is worked from a phone, so three things follow that would not otherwise:

- **Naming either end takes the whole route** — `route_members()`. The chime
  group, the handling group and the payment direction between them go together.
  Half a route running is the failure `route_paused()` exists to prevent, and
  it would be far too easy to create by naming one group and assuming the other
  followed.
- **The state survives a redeploy**, the same way the emergency stop does: it
  lives in the bot's own DM to Ethan and Larry, and `recover_group_switch()`
  reads the newest marker back on boot. Without that, a group silenced from a
  phone would start forwarding real money again on the next push with nobody
  having asked. The marker carries `STATE <ids>` and `RESUMED <id@when>` lines
  so a bot that cannot remember what it wrote can still read it.
- **`PAUSED_CHATS` is only the boot state** — what is true while the private
  chat is being read back, and deliberately the silent one. Once the switch has
  been worked, the marker is the authority. Worth clearing the env default
  eventually if a group is back for good, or every deploy re-pauses it for the
  few seconds before recovery runs.

A **pause, not an unwiring**. Deleting the pair from `FORWARD_RULES` and
`CASHOUT_ROUTES` would stop it too, but putting it back means rebuilding those
tables by hand and hoping the rebuild is exact — and they are what the report,
the mention watch, the idle watchdog and the ledger all derive themselves from.
The routes stay written down exactly as they are. One gate makes the bot deaf
and mute there, and taking an id back out of the list is the whole of turning
it on again.

**Paused means paused.** Nothing forwarded, no cashout opened, answered,
hearted or chased, no ledger moved, no milestone, no idle prompt, no mention
DM, no retraction, no daily-report row, and no reply to a command typed there —
not even a refusal, because a refusal is a reply and a reply says the bot is
still listening in a group it is meant to read as absent from.

- **It is silent to everyone, and that is the one place it differs from the
  emergency stop.** `/cashout off` reports what it swallowed, because that is
  an incident and somebody has to pick the money up by hand. A pause is a
  decision that those groups are not the bot's business for now, so nothing
  goes to the groups, the crew, or Ethan and Larry. What *is* said: the boot
  log, the `Bot is ONLINE` DM, the first line of `/status`, and a line in the
  daily report naming what it is not counting.
- **Guarded at the door as well as at each feature.** `send_group()` refuses a
  paused chat outright, the same way it redacts crew names, so the silence
  holds for code that does not exist yet.
- **Pausing either end pauses the route** — `route_paused()`. Half a route
  running is worse than none of it: a request forwarded into a group nobody is
  reading is a cashout nobody will pay.
- **Open requests are kept, not cancelled**, exactly as the emergency stop
  keeps them.
- **Reading is not stopped.** The userbot still watches those chats and
  `recover_ledgers()` still reads their books back on boot, so a resume is
  instant and the figures are already right. Nothing is written and nothing is
  posted.

### Resuming

**The dangerous part of a resume is the boot sweep, not the switch.**
`catch_up()` reads the source group's history and forwards whatever is missing
from the target — which, after a pause, is everything that happened during it.
Turning a group back on without a guard posts and **books** hours of stale
payments. (This is not hypothetical: an unrelated push on 2026-08-10 resurrected
two retracted payments the same way.)

`/group on` handles it, and nobody has to remember: the moment a group comes
back is stamped into `RESUMED_CHATS`, written into the marker, and read back on
the next boot. `catch_up()` will not look past it, so the window nobody was
working is never swept. It is **self-expiring** — once the resume is further
back than `CATCHUP_LOOKBACK_MINUTES` (180) it stops mattering and drops out of
the marker on its own.

The order of operations differs by direction and both directions fail safe,
exactly as `set_cashout_stopped()` does it:

| Direction | Order | Why |
|---|---|---|
| `/group off` | state first, then the marker | a marker that fails to post must not leave a group being worked after somebody said stop |
| `/group on` | marker first, then the state | a group must never be live without a record saying it should be |

If the marker cannot be delivered the reply says so plainly — it is the durable
record, so an undelivered one means the change will not survive a redeploy.

Pinned by `test_paused.py` (the shipped default, and every feature going quiet)
and `test_groupswitch.py` (the command, the marker, recovery, and the sweep not
replaying the window).

## Guarding against a duplicate request

One cashout must produce one post, one ladder and one thing to answer. Three
guards stack, and they catch different things:

| Guard | Catches |
|---|---|
| `_is_duplicate(('cashout', source, id))` | The **same message** reaching both input paths. Keys off the message id. |
| `_cashout_claims` | The same request **still being posted** — the window between deciding to post and having posted. |
| `_pending_cashouts` fingerprint scan | The same request text arriving again while the first is **open**, within `CASHOUT_DEDUP_SECONDS` (120). |

The middle one is the fix for the 2026-08-04 duplicate, and it is worth
understanding why the other two could not catch it. The fingerprint scan
compares against `_pending_cashouts`, but that entry is only written **after**
`bot.send_message()` returns — and that is an `await` on a network call. asyncio
runs the next ready task inside it, so a second copy arriving in the window
compared itself against a list that was still empty, passed, and posted. Both
then appended, so the group got two posts, two ladders and two DMs. **This needs
no second container** — one process racing itself is enough, which is why it
survived every fix aimed at the deploy changeover.

- **Claim before the send, with no `await` in between.** The look and the claim
  have to be one indivisible step, or it is the same race one level down.
- **Hand over on success.** The claim is released the moment the request is on
  `_pending_cashouts`, which then answers the question. Two windows that can
  disagree is how the guard would start refusing a *genuine* second cashout —
  the one that legitimately arrives right after the first is paid.
- **Release on failure.** A claim held for a post that never happened would
  swallow the retry, and the group would then be told nothing at all. A silent
  miss is worse than the duplicate this guards against.
- Reproduced by `tests/test_race.py`, which drives the copies through
  `asyncio.gather`. The sequential version of the same case (`test_cashout.py`
  7b) passed throughout — **awaiting two calls one after the other cannot
  reproduce a race**, because the first completes before the second starts.

## Trying a failed send again

telebot reports every network failure as "Request timeout". `send_with_retry()`
separates the two things behind it (2026-12-24, after a cashout request was lost
to a single `ClientConnectorError`):

- **Never connected** (`never_sent()`): Telegram cannot have it. Tried again
  after 2, 5, 10 and 20 seconds.
- **Broke afterwards** (`maybe_sent()`): it may be in the group. **Never sent
  again, by any route** - no plain-text fallback for a screenshot either. The
  admin is told to check the group.
- Work totals out INSIDE the function being retried. Another payment can move
  the books during the wait, and an older figure would overwrite it.
- A /out that may have landed counts as landed: the crew have paid, and leaving
  the request open would ask them for the money again.
- `request['settling']` marks a /out still being sent, so a repeat of it is
  ignored rather than relayed twice.

## Relaying the screenshot

The `/out` answering a request is usually written as the caption on the Cash App
screenshot proving the money went. Both travel to the chime group that asked, as
**one message**: the picture, with the `/out` as its caption.

- **`copy_message`, never `forward_message`.** A forward carries a "Forwarded
  from" header naming the account it came from and links back to the handling
  group. The chime groups are never told who handles their cashouts, or that the
  handling group exists at all. A copy arrives as an ordinary message from the
  bot with no sender, no username and no back-link.
- **The `/out` outranks the picture.** If the copy fails for any reason the
  instruction is still sent on its own, because losing the screenshot is a
  nuisance and losing the `/out` strands a real cashout.
- **Only when the `/out` is on it.** A screenshot posted *instead* of the `/out`
  is the crew signalling they are stuck — it raises the alarm through
  `flag_cashout_issue()` and is not relayed anywhere.

**Every picture in the album travels, not just the captioned one.** The crew
routinely send several screenshots at once — the payment and the history behind
it. Telegram sends an album as **separate messages that merely share a
`media_group_id`**, and only one of them carries the caption, so copying "the
message the `/out` was on" relayed one picture and silently dropped the rest.
Seen live in `Chime Rev & out no-7` on 2026-08-09: two screenshots sent, one
arrived in `CHIME GAFFER`.

- **Both orderings have to work.** The caption normally sits on the *first* of
  the album, so the siblings arrive *after* the `/out` has already been dealt
  with — `note_album_part()` copies those on sight. Parts seen *before* the
  caption are buffered and flushed by `relay_album_siblings()`.
- **The siblings go after the `/out` has landed**, never before, so an extra
  screenshot failing can never cost the instruction itself. Same reasoning as
  the plain-text fallback above.
- **Each sibling is copied with `caption=''`.** Telegram allows one caption per
  album so a sibling normally has none, but `copy_message` keeps whatever *is*
  there, and anything a crew member typed could carry a name into a group that
  must never see one. The captioned copy is still redacted by
  `clean_out_for_relay()` as before.
- **`copyMessages` (plural) is deliberately not used.** It would preserve the
  album as an album, but it cannot replace the caption — only keep or drop it —
  and keeping it would put an unredacted crew name in a chime group.
- Bounded by `ALBUM_MEMORY` (40 albums) and `ALBUM_RELAY_SECONDS` (180).
  Reproduced by `tests/test_album.py`.

## Neither side ever learns the other's people

`copy_message` strips what *Telegram* attaches. It cannot strip what a person
typed, and the crew do write "sent by @Maynuddin23" on their own screenshots.
The chime and VENMO groups are told figures, never who moved them.

- **Guarded at the door, not at each caller.** `send_group()` is the single
  outbound function; it redacts whenever the destination is in `REDACTED_CHATS`
  — every target, **plus** `FORMER_TARGETS`, groups nothing is routed to any
  more. Redaction is about who is reading, not about which table an id is in
  today: PICCASO VENMO went unfed from 2026-08-18 to 2026-10-14 and stayed
  redacted throughout. A group put back into `FORWARD_RULES` is covered again
  on its own, so `FORMER_TARGETS` never needs undoing.
  That is what makes "never" true for messages that do not exist yet — a new
  milestone, a new correction, anything added later.
- **`strip_identities()` takes out ANY `@mention`**, not only the configured
  ones, because somebody new on the crew is exactly what a fixed list misses.
  Bare names go too: a handle written without its `@` is still a name. The
  known set is read from `CASHOUT_CREW_HANDLES`, `CASHOUT_RESPONDERS` and
  `CASHOUT_MENTIONS`, so there is no second list to forget.
- **A named `/out` is rebuilt, not patched.** Subtracting words leaves
  `/out 25 - sent by`, which reads like a bug and still hints a name was
  removed. `clean_out_for_relay()` rebuilds it as the figure and the cashtag —
  `/out 25` and `$jenny-buhr` — and the screenshot still travels. A `/out` with
  nothing to hide is relayed **verbatim**, exactly as before.
- **The ledger reads the original.** `book_cashout_out()` is passed the
  untouched text, so redaction can never change the figure that reaches the
  books.
- **The mirror matters just as much**, and is the easier thing to break: the
  handling groups are tagged with those exact handles on every request, and the
  DM naming who is stuck would be worthless redacted. Both are pass-throughs
  and both are tested.

**Names too, not just handles — "by any cost"** (2026-09-24). The bot files
everyone it sees under the side their group belongs to (`note_person()`,
`_side_people`): every group's member list is read at boot (`learn_sides()`)
and topped up by whoever speaks or reacts. `names_from(side)` is then stripped
— first, last and full name and the bare handle, whole words only — from
everything crossing: `strip_foreign_handles()` (chime → crew: the request, the
chase DM, the edit notice) and `strip_identities(crew_names=True)` from
`clean_out_for_relay()` (crew → chime: any crew member named in a `/out`, not
only its sender).

- **Never filed:** Ethan, Larry, the bot, the user account, bots, anyone found
  on BOTH sides (nothing to hide), names under three letters and words a
  request is made of (`_NAME_STOPWORDS`).
- **Every `$cashtag` and `@tag` is masked first** (`_strip_names()`), so a
  person called "Jenny" cannot carve up `$jenny-buhr`.
- **NOT at the `send_group()` door.** The door also carries forwarded payments,
  whose payer names are customers — and the catch-up sweep matches copies by
  name + amount, so rewriting a name there would re-send and re-book it.
- **No fallback to the original.** `strip_foreign_handles()` used to hand back
  the untouched text when cleaning emptied it, handles and all.
- **Screenshots cannot be cleaned** — the bot has no OCR. A name inside an
  image travels with it.

Pinned by `tests/test_sides.py`.

**The rule runs BOTH ways** (2026-08-18). Everything above keeps crew names out
of the chime groups; `strip_foreign_handles()` keeps chime names away from the
crew. That half had no guard at all: a `CASHOUT REQUEST` is written on the chime
side and forwarded **verbatim**, so `asked by @gaffer_boss` typed there landed
in front of the crew, and again in their 10-minute chase DM.

- **Cleaned on the way IN, not at the door.** `open_cashout_request()` and
  `cashout_crew_dm_text()`. It cannot live at `send_group()` like the other
  direction, because the crew tag line the bot adds itself is made of the very
  @handles that must survive.
- **Only `@handles` go on this side.** The figure, the cashtag and the
  customer's name are the whole of what the crew are being asked to act on — a
  request stripped of those is a cashout nobody can pay.
- **Ethan and Larry are the exception in both directions.** Their notices keep
  every name and all the routing, which is what makes them the ones who can
  chase anything.
- Any new path carrying text between the two sides needs this considered again:
  the door only guards what leaves, never what arrives.

## The shape of a cashout request

Since 2026-08-25 a request must carry **all three parts**, and nothing else
opens one — `is_cashout_request()`:

```
!! Cashout Request !!
Tag name : $CelsoValero88
Amount : 150
```

The keyword on its own is **not** a request. That is the whole point: a message
merely *talking about* a cashout used to open a real one, forward it to the
other group and tag the crew.

- **Tolerant about punctuation and case, strict about the three parts.** Lower
  case, `tag name:` with no space, `-` or `=` instead of `:`, a tag written
  without its `$`, and a header without the `!!` all still count. That balance
  is deliberate: too loose and chatter opens cashouts, too tight and a real
  request typed slightly differently is dropped **in silence** — which is money
  nobody is being asked for, and far worse.
- **A near miss is reported, never dropped quietly.** A message carrying the
  keyword without the tag or amount lines DMs both admin accounts with the text
  and the shape that works — `cashout_malformed_text()`. This closes the "a
  near-miss keyword is silent" gap that used to be under Known gaps.
- **The chatter rule runs first**, so their own message tagging the crew raises
  no malformed alert either.
- `request_tag()` reads the `Tag name` line first and falls back to a bare
  cashtag; `request_amount()` reads the `Amount` line. Both feed the edit
  notice and the paid-the-wrong-figure check.

Pinned by `tests/test_chatter.py`. Every suite's request fixture uses the real
shape now — if you add one, copy the block above.

## Chatter is not traffic

Ethan and Larry work *inside* the groups the bot reads, and two of the words
they use are the two words it routes on. Until 2026-08-25 a message of theirs
was indistinguishable from the thing it was talking about:

- `@Maynuddin23 what happened to that CASHOUT REQUEST?` in a chime group opened
  a **second** request for money already asked for, tagged the crew again and
  ran the whole escalation ladder over a question. Once posted, the duplicate
  is indistinguishable from a real one.
- `@Maynuddin23 he says he never got the 200 you received` in MH X LARRY GROUP
  2 was forwarded into CHIME PICCASO looking like a fresh deposit.

`is_admin_crew_note()` settles it, and it takes **two** conditions:

1. **Ethan or Larry wrote it** — by numeric id (`LEDGER_ADMINS`), falling back
   to the handle only when Telegram gave no id at all. A real request is
   therefore untouched however it is worded.
2. **It names the crew** — `mentions_crew()`, `@handle` or the bare name, the
   same word-boundary rule the redaction uses. Their own `/out`, `/add` and
   ordinary posts keep working exactly as they did.

The second condition is not arbitrary, and it is why this is safe: the two
sides never learn each other's people (the section above), so a crew handle in
a chime group cannot have come from a customer — it can only be one of ours
talking about the job.

Three places apply it, and they are the three places the words mean something:

| Where | What it stops |
|---|---|
| `observe_cashout()`, source branch | opening a duplicate request |
| `process_incoming()`, after the keyword | forwarding a phantom payment |
| `_read_handling_side()` | counting a phantom in the daily report |

- **`process_incoming()` also requires `not from_bot`.** That makes the safe
  half structural: a genuine notification comes from the notification bot, so
  this rule can never hold one back however it is worded.
- **Identification is positive only.** An unattributed post — Telegram credits
  a channel's messages to the channel, an anonymous admin's to the group — is
  *not* treated as theirs, because guessing the other way would let this
  swallow a real notification. In MH X LARRY GROUP 2, which is a channel, an
  anonymous admin post is still read as ordinary traffic.
- **It never touches the answer.** A `/out` from anyone, crew or admin, tagged
  or not, still settles the request, relays, books and hearts.
- **`BOT_ONLY_SOURCES` overlaps it and does not replace it.** Every source is
  on it now — Chime Rev, MH x LARRY VENMO, and since 2026-10-14 MH X LARRY
  GROUP 2, which until then forwarded (unbooked) a notification a human pasted
  and is where the payment case actually bit. This check stays as the second
  guard for any source added later without it.

Pinned by `tests/test_chatter.py`, on all three routes and in both directions.

## A request that changes after it was sent

Editing a `CASHOUT REQUEST` in a chime group used to do nothing at all: the
dedup key is the message id, so the edit was dropped as a replay and the crew
went on looking at the figure that no longer stood.

`update_cashout_request()` now rewrites the forwarded copy **and** posts a
tagged notice under it — `✏️ THE REQUEST ABOVE HAS BEEN EDITED`, followed by
whatever `_request_changes()` could actually read:

```
Amount: 200.00$ -> 350.00$
Tag: $jenny-buhr -> $hawkins-floral
```

The rewrite alone is not enough and is the more dangerous half on its own: the
crew read a request once, and a copy that changes silently is one they pay from
memory.

**The figure is not the only thing that matters, and not the worst to get
wrong.** A cashout goes to a TAG, and the right amount to the wrong tag is money
that is gone and not coming back. A tag that has been *removed* is called out
too (`-> no longer given`), so nobody falls back on the one they remember.
`request_tag()` reads it with `_CASHTAG_RE` — the same rule
`clean_out_for_relay()` uses to decide what survives redaction, deliberately, so
what the crew are told changed is what they can actually see. Nothing readable
on both sides is reported: a guessed figure or tag on a message telling somebody
what to pay is worse than saying nothing.

- **Checked before the keyword.** Editing `CASHOUT REQUEST` *out* of a message
  still has to reach the crew — a request that quietly stops being one is
  exactly what they must not miss. The request stays open for a person to
  settle; the bot does not decide that a rewording is a cancellation.
- **It falls through when nothing is open**, which lets a message edited
  *into* a request open one — but only a message written in the last
  `CASHOUT_EDIT_OPEN_MINUTES` (15) that was never posted. Anything else is
  refused; see "Posted once, never again".
- **The ladder is not restarted and an acknowledgement is not taken back.** The
  ladder runs on absolute minutes from `opened`, and the money has been waiting
  since then however often the wording moved. Replaying rungs already past would
  post a burst of reminders at once, and the tagged notice is louder anyway.
- **`request['text']` and `fingerprint` follow the edit**, so the figure the
  `/out` is checked against, Larry's completion notice and the report all read
  the request as it now stands.
- **The notice joins `group_notice`**, so it is taken back with the reminders
  when the `/out` lands — a live tag on the crew that outlives its cashout is
  how somebody pays twice.
- **If the copy cannot be rewritten** (deleted, too old) the request is **not**
  reposted (2026-12-17) — Larry is DMed `CREW NOT TAGGED` instead.
- **A request pending longer than `CASHOUT_EDIT_RETAG_MINUTES` (30)** is not
  re-tagged when edited: the copy is rewritten silently and Larry is DMed. A
  request still waiting after half an hour has very often been paid some other
  way, and a fresh tag reads as "pay this now".
- **Ethan AND Larry are DMed**, on `CASHOUT_ADMIN_HANDLES` rather than the
  progress list. Submitted / picked up / completed are a cashout going normally,
  where Ethan has nothing to do; a request rewritten while the crew are holding
  it is money changing shape mid-flight, and it is the two of them who decide
  whether it still stands.
- **The chime group that made the change is asked to confirm on Signal** —
  `cashout_edited_origin_text()`, posted back as a reply to the request itself.
  The ask goes to the side that EDITED it, not to the crew: the crew read the
  request in their own group and send the money, and Signal has nothing to do
  with them. Signed `-ETHAN`, tagging nobody, and configured by
  `CASHOUT_SIGNAL_NOTE` — set it empty to drop the line from both that message
  and the admin DM.
- **That message must never contain the words `CASHOUT REQUEST`.** It is the
  only thing the bot posts INTO a route source, so the keyword would make it a
  request the bot had asked itself for the moment anything went wrong with the
  own-message guard. Hence "THIS REQUEST HAS BEEN EDITED". Pinned.
- Same identity rules as the original: `strip_foreign_handles()` on the way in,
  unsigned, and no chime group named.

`edit_group()` is the counterpart to `send_group()` — same paused gate, same
redaction, and it treats Telegram's "message is not modified" as success.

Pinned by `tests/test_reqedit.py`, on all three routes.

## A request withdrawn by the side that asked

Deleting either end has always settled a request — see `close_deleted_cashouts()`.
Since 2026-08-25 a deletion **in the chime group** does more than settle it, via
`withdraw_request()`: the copy standing in front of the crew is an instruction
to send money nobody is asking for any more.

- **The forwarded copy is deleted**, and so is everything else the request put
  in that group — the reminders (`group_notice`) and the crew's chase DM
  (`crew_notice`). All of those read "still waiting on a /out"; a live tag
  about a request nobody can see is how somebody pays for something called off.
- **Ethan and Larry are DMed** with what was removed and, if anything could not
  be, what is still visible. A bot cannot delete a group message older than 48
  hours. The notice points them at `/del` rather than at deleting by hand —
  Larry is not a Telegram administrator in Chime Rev, so in the group where it
  matters most, by hand is not open to him.
- **The DM's last line is the point of it.** Nothing was booked — nothing is,
  until a `/out` — but the crew may have *sent* the money and simply not typed
  one, and once both messages are gone there is no record left in either group
  that it was ever asked for. Nobody but those two can check that.
- **One direction only.** A copy deleted in the *handling* group means the
  opposite — the crew tidying up after themselves — and the original belongs to
  the group that wrote it. The bot does not delete a chime group's own message
  on their behalf, and does not report it as a withdrawal.
- `delete_crew_notice()` and `delete_group_notice()` take `reason`/`tail` so
  their failure alerts do not say "a cashout was completed" about a deletion.
  The defaults reproduce the completion wording byte for byte.

Pinned by `tests/test_deleted.py`, both chime groups.

## /del and /edit — acting on messages through the bot

**Larry is NOT a Telegram administrator in Chime Rev & out no-7**, and may not
be in groups added later. He therefore cannot remove a message by hand however
obviously it needs removing — including the bot's own. The bot *is* an
administrator everywhere, so `message_command()` does it for him.

Reply to the message and send `/del`, or `/edit <new text>`. Ethan and Larry
only (`LEDGER_ADMINS`), silent in a paused group like every other command.

- **`/del` works on anything, including another bot's message.** That was the
  point of "and also apply for other's bot too" — the notification bot's posts
  are exactly what cannot otherwise be cleared.
- **`/edit` is this bot's own messages only.** That is Telegram's limit, not
  ours: no account may edit another's message. The refusal says so and points
  at `/del`, rather than passing back an unhelpful API error.
- **The `/del` command message is deleted too**, and the confirmation goes as a
  DM to whoever ran it. The point of the feature is a group with *less* in it,
  so it must not leave two messages where there was one. If the DM cannot be
  delivered it replies in the group instead.
- **A message carrying BOTH totals is refused.** `recover_ledgers()` rebuilds a
  group's books from the newest of those, so deleting one makes recovery fall
  through to an older message and quietly revert the books, and rewriting the
  figures makes recovery adopt whatever was typed. Neither shows up until the
  next redeploy. The refusal names the figures and offers `/del force`; a forced
  deletion warns in the confirmation and calls `notify_admin()`, because it is
  the other admin's books too. One total alone is not a ledger message.
- To change the books, use `/add`, `/out` or `/set` — those post the new totals
  properly, which is the whole invariant.

### From a private chat, for a group you are not in

`@ethannxxxx` is in **none** of the three handling groups, so the in-group form
does not exist for that account — there is nothing to reply to and no way to
type there. `message_command_from_dm()` is the way in, and the bot is the only
thing that can reach.

Two steps, deliberately:

```
/del rev          → a numbered menu of what is in the group right now
/del rev 2        → removes that one
/edit rev 1 <text>
```

- **Everyone's messages are listed, not just the bot's.** The crew's are
  exactly what needs clearing, and from a private chat there is no other way to
  see them. Each row shows who sent it, the time, a preview, and a `⚠️` if it
  carries the totals.
- **The delete keys off the message id the menu showed**, never the position, so
  a message arriving between the two commands cannot shift what goes.
- **The menu expires** (`DEL_LIST_TTL_SECONDS`, 10 min) and is dropped after any
  action — a stale menu is how somebody deletes the wrong thing next. It is
  stored per user, so the two accounts cannot pick out of each other's list.
- **It needs the userbot.** The Bot API cannot fetch history at all. If the
  Telethon session is dead this form says so rather than reporting an empty
  group — that distinction matters, because "nothing there" would read as
  "already tidy".
- The same ledger refusal applies, with `force` on the end to override.

Pinned by `tests/test_msgcmd.py`.

## Marking a cashout done

The ❤ on the original request is the **only durable record** that a cashout was
actioned: the open requests live in memory and a redeploy wipes them (they are
read back at boot from exactly this mark — see "Recovering open requests"). A request
that was paid but never marked reads as still outstanding to anyone scrolling.

**A `/out` settles the request it PAID, not the oldest one.** With two
requests open in a handling group, taking `queue[0]` blindly hearted the wrong
one: the person who asked was left with an unmarked request still being chased,
and somebody else's — for a different figure — was marked done without being
paid. Seen live in `Chime Rev & out no-7` on 2026-08-04. `_match_request()` now
reads the figure out of the `/out` and matches it against what each open request
asked for. An explicit reply still wins outright; the oldest is still the
fallback for a `/out` with no figure, or one matching nothing, because settling
the wrong request can be undone and dropping a real `/out` strands a cashout.

**Nothing in the code looks at who sent the request.** `open_cashout_request()`
takes any sender, both dispatchers explicitly accept humans and bots, and
`heart_request()` is called unconditionally. A ❤ that lands for some requests
and not others is Telegram refusing the reaction at runtime, never routing.

`heart_request()` tries the bot token first and falls back to the user account,
which can react where the bot often cannot. **That fallback has its own switch,
`USERBOT_REACT` (default on), deliberately separate from `USERBOT_SEND`.**
Reacting is not sending: `USERBOT_SEND=0` exists to stop the account posting
messages on your behalf, and while the two shared a switch, turning off userbot
messaging silently turned off the ❤ as well — leaving it dependent on the bot
token alone, which frequently cannot react on somebody else's message. A paid
cashout then reads as still outstanding. **When both fail, Ethan is DMed with
the error** — it is not a cosmetic miss, and the alert says plainly that the
money side is already done so nobody pays twice. A request that has simply been
deleted is not a failure and raises nothing.

The usual causes are the bot not being an administrator in that group, or the
group restricting which reactions may be used. Neither is visible from the code,
which is why the error text is carried into the DM.

### CHIME PICCASO: marking @staffhelper's request COMPLETED

CHIME PICCASO's requests are posted by `@staffhelper`, reading `Status :
PENDING` with a **Status** button. Pressing Status offers the choices;
pressing **Completed** rewrites the request to `Status : COMPLETED` and the
buttons go. `press_status_button()` does both presses when a `/out` completes
the request in `handle_cashout_reply()` — in place of the ❤ — then re-reads
the message until it shows COMPLETED. `STATUS_BUTTON_CHATS` is CHIME PICCASO
only.

- **The button replaces the ❤** (the user's call, 2026-10-26): a request
  marked COMPLETED gets no reaction. The ❤ is only the fallback — a request
  with no @staffhelper message (typed by a person), or a press that failed,
  is ❤'d as before, so a paid request never looks unpaid.
- **Restart recovery reads `Status : COMPLETED` as settled**, the way it reads
  a ❤ (`recover_open_requests()`).

- **Through the user account.** The Bot API cannot press a button on another
  bot's message.
- **Never the wrong request.** CHIME PICCASO is a basic group, so the stored
  `origin_msg_id` may be the bot's numbering. It is trusted only if that message
  is `@staffhelper`'s, carries the request's tag and figure and is not already
  COMPLETED; otherwise the last `STATUS_SEARCH_LIMIT` (200) messages are
  searched. Requests already COMPLETED are passed over — the same customer and
  figure again is ordinary — and two still-open matches are never guessed.
- **A request typed by a person** (no `@staffhelper` message matches) is left
  alone, silently. One already COMPLETED by hand is left alone too.
- **Anything else DMs the admin account** — no Status button, no Completed
  choice, two matches, user account down, the press erroring, or the request
  never showing COMPLETED. The money side is never affected and the completed
  DM still goes. `@staffhelper` not answering a press
  (`BotResponseTimeoutError`) is not a failure.
- Not on `force_complete_cashout()`: with nothing open there is no request to
  find.

Pinned by `tests/test_status.py`.

## Other bots in a handling group are never the crew

**MAYAN'S BOT** answers a `/out` it will not take with "🚫 Only bot
admin/staff can use /out. Your ID: … /addadmin …". That contains `/out`, so
with a request open it was read as the crew's answer: it settled and hearted
the request and was relayed — an admin's numeric id included — into the group
that asked. `observe_cashout(from_bot=True)` (passed by both Telethon
listeners from `sender.bot`) now returns at the top of the handling-group
branch: not a `/out`, not an acknowledgement, not an issue, no DM. The request
stays open for the real one. **Handling side only** — on the source side
`@staffhelper`, a bot, *is* the request. The payment path is unaffected.
Anonymous admins are not bots on this path (Telethon gives the group), so
they are untouched. Pinned by `tests/test_botout.py` on all four routes.

## Retracting a payment

A payment is forwarded and booked within seconds of landing, so by the time
anyone can see it should not count, the money is on the target's books and the
copy is in the group. **Reacting to the original** in `Chime Rev & out no-7`
undoes both: `retract_payment()` deletes the forwarded copy in `CHIME GAFFER`
and takes the amount back off that group's Total In. The venmo route works the
same way (since 2026-09-24): react in `MH x LARRY VENMO` and the copy comes out
of `GAFFER VENMO`. So does MH X LARRY GROUP 2 → CHIME PICCASO since
2026-10-14, when the user asked for that route to run exactly as Chime Rev's.
A Railway `RETRACT_SOURCES` override predating that will not include it —
the start-up health check says so.

- **ANY reaction retracts** — the user's explicit choice, with no confirmation
  step. A stray tap on a payment in that group really does move the books.
- **Only Ethan and Larry**, like every other ledger movement.
- **An anonymous admin's reaction names nobody** — Telegram sends the group as
  the actor. `on_anonymous_reaction()` retracts only when it can be pinned on
  Ethan or Larry; see "Anonymous admins".
- **Reply `/undo` where a reaction will not stick** — `undo_command()`
  (2026-09-27). Telegram REJECTS a reaction Larry makes as the group in
  `MH x LARRY VENMO`: it shows for half a second and vanishes, and the bot is
  never told (seen on a screen recording). His messages do arrive, so `/undo`
  as a reply to the payment runs the same `retract_payment()`. The bot then
  reacts `UNDO_MARK` (👎) on the original itself — that is the mark
  `_retraction_mark()` reads, so the bot's own reaction counts as a retraction
  there (it reacts on a payment in a retract source for no other reason). If
  the mark cannot be placed the admin is warned, because the next deploy could
  re-send the payment. The `/undo` is deleted and the outcome DMed; anyone
  else's `/undo` is left alone. Pinned by `tests/test_undo.py`.
- **Every route's source** (`RETRACT_SOURCES`) since 2026-10-14. If Railway
  sets `RETRACT_SOURCES` itself, that value replaces the default in the code
  and has to list all three. An undo in MH x LARRY VENMO comes off PICCASO
  VENMO (only, since 2026-12-18).
- **Post, commit, delete — in that order.** The message being deleted is itself
  one of the messages `recover_ledgers()` reads back, so the correction has to
  publish both totals *first*. A delete that fails then still leaves the
  corrected figures as the newest ones, and Ethan is told to remove the stray
  copy by hand.
- **Once.** The delivery record is popped, so a second reaction does nothing.
- **The catch-up sweep must not bring it back** — `_retraction_mark()`. This is
  the sharp edge of the whole feature. Retracting DELETES the copy out of the
  target, and a missing copy is the only evidence `catch_up()` has, so a
  retracted payment looks exactly like one that was never delivered: the next
  deploy re-sent it and re-booked it. **This happened live in CHIME GAFFER on
  2026-08-10** — two retracted `$5` payments both back on the books within a
  minute of a restart, `+10.00$` against a ledger that had been correct.
  The reaction is still sitting on the original, and that is what the sweep now
  reads — the same role the ❤ plays for a cashout. Reproduced by
  `tests/test_catchup.py`.
  - **Only in `RETRACT_SOURCES`.** Elsewhere a reaction is somebody
    acknowledging a payment, and holding that back would lose a real one.
  - **Only Ethan's and Larry's reactions**, matching who may actually retract.
    A stranger's reaction does not hold a payment back.
  - **Checked at the source scan, before the copies are counted.** Two
    identical payments — one retracted, one live — are indistinguishable once
    both are in the list: whichever came first would consume the single
    remaining copy and the other would be re-sent.
  - **Telegram not saying who reacted counts as a retraction**, and Ethan is
    told so it can be backfilled. A payment held back can be sent by hand; a
    double-booking cannot be taken back. Same direction as
    `_delivered_signatures()`.
- **Memory first, then the groups.** The delivery record is in memory, so a
  redeploy wipes it — which made the feature work only for payments forwarded
  since the last restart, and deploys are frequent. `retract_from_history()` is
  the fallback: read the original back through the userbot, take the amount
  from its own `You received` line, and find the copy in the target by
  `_catchup_signature()`. The timestamp and the totals are both rewritten on
  the way out, so the name and the amount are all that survive forwarding —
  the same basis the catch-up sweep already uses.
- **It posts what `/add -N` posts**, word for word — `✏️ Total In adjusted by
  -10.00$` and the totals block. Same event, same familiar shape, and an
  overshoot is **refused** exactly as `/add -N` refuses one rather than being
  clamped: clamping would invent a figure and then delete the evidence for it.
- **An empty `_ledger` means "not loaded yet", NEVER "zero".** Subtracting from
  the assumed zero wrote `0.00/0.00` into a live group on 2026-08-03 and made
  that the newest totals message — which is exactly what `recover_ledgers()`
  reads back, so the wipe would have survived a redeploy. The Bot API handles
  updates on its own schedule and does **not** wait for the boot sweep, so a
  reaction really can arrive before the books exist. `retract_payment()` calls
  `recover_one_ledger()` first and refuses outright if that fails.
- **A found message id travels with its entity.** An id only means anything
  alongside the chat it was read from. Handing the Bot API an id the userbot
  found produced `message to delete not found`; `delete_forwarded_copy()` tries
  the bot token first, then the user account holding that entity.
- **Still bounded by Telegram**, which refuses to let a bot delete a group
  message more than 48 hours old, and by `RETRACT_SCAN_LIMIT` (300 messages).
- **A copy that cannot be deleted gets a note** (since 2026-09-24):
  `mark_retracted_copy()` replies `RETRACTED_NOTE` ("↩️ Taken back — this
  payment no longer counts") under it, routed like the delete — the bot for its
  own id, the user account (only if `USERBOT_SEND`) for an id it found. The
  note must never contain "received", a dollar figure, "adjusted by" or a
  totals block: the report, the catch-up sweep and `recover_ledgers()` would
  each read it as something it is not. Pinned in `tests/test_retract.py`.

## Anonymous admins

**Larry is an anonymous admin in `MH x LARRY VENMO`** (an ordinary member in
Chime Rev). Telegram hides an anonymous admin behind the group: a message comes
with the group as `sender_chat` and `GroupAnonymousBot` as `from_user`, a
reaction with no user and the group as `actor_chat`, and the userbot sees the
group as the sender. Until 2026-09-27 nothing he did there reached the bot as
him — the same retraction that worked in Chime Rev silently did nothing.

The user's rule: **Ethan and Larry get the same access through the bot in every
group, and only they.** So an anonymous post or reaction is attributed to them
when — and only when — **every** anonymous admin in that chat is Ethan or Larry
(`anonymous_ledger_admin()`).

- **One place per input path, before anything reads the sender.** Bot API:
  `bot.process_new_updates` is wrapped, so `from_user` is already Larry by the
  time any handler — `/add`, `/out`, `/set`, `/del`, `/edit`, `/group`, the
  cashout flow — looks. Userbot: `anonymous_telethon_sender()` at the top of
  both listeners, so the two paths agree and dedup cannot keep the wrong one.
  Reactions: `on_anonymous_reaction()`.
- **Anybody else anonymous there too, and nothing is attributed** — the post
  could be theirs, and only those two may move the books. Same if the admin
  list cannot be read. Refused, never guessed.
- **The bot is anonymous in Chime Rev.** Its own posts come back through the
  userbot credited to the group, and because the bot is not in `LEDGER_ADMINS`
  it spoils the "every anonymous admin" test there. That is deliberate: its
  `/out` relay must never read as Larry typing one.
- **Channel posts are never a person** — the Bot API side only looks at groups,
  the userbot side requires `event.is_group`.
- The admin list is cached `ANON_ADMIN_CACHE_SECONDS` (30): long enough that the
  bot's own anonymous posts do not cost a lookup each, short enough that a crew
  member switching anonymity on does not inherit Larry's standing for long.

Pinned by `tests/test_anonymous.py` (including an anonymous `/out` going all the
way to PICCASO VENMO's books) and `tests/test_retract.py` 4c.

## Recovering open requests

Open requests live in memory, so every deploy forgot them, and since
2026-09-24 a crew `/out` with nothing open is never relayed. So at boot, after
the ledgers and the catch-up sweep and before the listener's gate opens,
`recover_open_requests()` reads the last `CASHOUT_RECOVER_HOURS` (24) of each
live route back. A request is re-opened when **all** hold:

- the bot's copy is still in the handling group (a deleted copy — or a deleted
  original — means withdrawn, as it does live),
- its original in the chime group carries no ❤ (anyone's ❤ counts, since the
  admin is told to place it by hand when the bot cannot), and
- no `/out` from anyone but the bot in the handling group pairs to it under
  `_pair_cashouts()` — the ❤ can fail, so it is not the only sign. The bot's
  own reminders say "/out" too and must never count.

The copy and the original are matched by tag and amount. **Recovered requests
wait quietly** (the user's call): the ladder is marked as already run, so
nothing is posted and nobody is tagged or DMed. Ethan and Larry get one DM
listing what came back, what was answered but never ❤'d, and any group that
could not be read — unreadable recovers nothing, never "empty".

**The original's id was read by the user account**, and both chime groups are
basic groups, where each account numbers messages its own way. Handing that id
to the bot would ❤ or reply to some other message. So a recovered request has
`origin_via_user`: `heart_request(user_only=True)` skips the bot, and
`update_cashout_request()` does not reply by that id. An edit arriving down
the bot's path (with the bot's id) is matched to it by tag —
`_recovered_by_tag()` — or it would open a second request. Idempotent across
reconnects. Pinned by `tests/test_recover.py`.

## Start-up health check

`health_check()` runs once per process, after the group switch is known, and
DMs the admin only when something is wrong: the bot not an **admin** in a
handling group or retract source (reactions never reach it otherwise), not a
member of a forward target, a chat that could not be checked, or a Railway
`RETRACT_SOURCES` missing a group from `RETRACT_SOURCES_DEFAULT`. Paused groups
are skipped. Never allowed to hold up boot. Pinned by `tests/test_health.py`.

**`/test` runs the same check on demand**, from a private chat, Ethan and
Larry only — `test_command()`, sharing `health_problems()` with the boot check.
It replies with the bot, the userbot, every route and when each last booked a
payment (`_last_payment`, this process only), idle prompts, paused routes and
the cashout switch. It **posts nothing in any group and books nothing**, and it
does not use up the once-per-boot DM. The handler is registered with a `func`
filter rather than an early return, so a `/test` typed in a group still falls
through to the handlers that saw it before. Pinned by `tests/test_testcmd.py`.

**`/help` goes in parts** — `split_message()`, at blank lines, each under
Telegram's 4096 characters. It outgrew the limit and Telegram refuses an
over-long message whole, so until 2026-09-29 `/help` answered nothing at all.

## Mention watch

The six cashout groups are **muted**, so an `@Larryyxx` or `@ethannxxxx` in one
of them reaches nobody until somebody happens to scroll back. `observe_mentions()`
turns it into a DM carrying the group, who sent it, their numeric id, the time
and the message itself — enough not to have to open the group at all.

Watched in `MENTION_CHATS`, which defaults to the six `CASHOUT_ROUTES`
endpoints (both chime groups, both handling groups). The VENMO targets are
deliberately out. Both id spellings are matched.

- **Telegram never tells a bot whether a chat is muted.** That is a per-user
  notification setting the API does not expose, so this does not try to detect
  it — the groups are simply watched.
- **Every mention is sent.** Unlike the cashout escalations, these are separate
  events rather than repeats of one, so the once-per-request rule does not apply.
- **Skipped:** the bot's own posts, since it tags people on every request and
  reminder; and whoever sent the message, who does not need telling about their
  own.
- Only real `@handle` mentions count. `bob@larryyxx` and `@larryyxxx` do not.
- Reaches only messages the input paths already see, so a mention inside a media
  caption in a chime group is missed. Mentions are plain text in practice, and
  widening the media gates for this would put the payment path at risk.

## The daily report

A workbook every day at `REPORT_AT` (00:00 Nepal), covering the whole day just
finished, DMed to Ethan and Larry. `/report` rebuilds any day on demand.

**Rebuilt from the groups, never accumulated.** Railway wipes the disk on every
deploy and there were two deploys inside one hour on 2026-08-10, so rows kept in
memory or on disk would report a fraction of the day and never say which
fraction. The messages are the durable record here exactly as they are for the
ledger — which also means any past day can still be produced.

**This half of the file only reads.** It never posts into a group except the one
in-group report below, never moves a ledger, never touches an open request. A
reporting bug must not be able to cost money, and `test_report.py` pins that the
ledger is untouched by a build.

### The gap — the point of the whole thing

Each route is **two groups**: `Chime Rev & out no-7` with `CHIME GAFFER`, and
`MH X LARRY GROUP 2` with `CHIME PICCASO`. Payments travel one way and cashouts
the other **between the same two groups**, so both ends should account for the
same money.

```
gap in  = what the chime group BOOKED  −  what the other end SAW
gap out = what the chime group BOOKED OUT  −  the /out figures posted there
```

- **Positive** — the books moved more than the money that really arrived: a
  payment booked twice, or resurrected by a deploy. Today's incident reads
  `+10.00$`.
- **Negative** — something the source saw never reached the books at all.
- **Adjustments are deliberately not in it.** A retraction is somebody choosing
  to take money off the books, not a disagreement between two groups; folding it
  in would make every honest retraction read as a hole. They get their own line
  in Exceptions.
- Both pairs are reconciled, and both should read `0.00`.

### Two reports, and where you type it decides which

| Typed in | What happens |
|---|---|
| A DM | The full workbook: every group, cashout turnarounds, who paid them, the gap |
| `CHIME PICCASO` / `CHIME GAFFER` | **That group's own figures, posted in the group** — `/report 24h`, `6h`, `3d` |
| A handling group | Still private. The crew are in there |

The in-group report is **two figures and nothing else** — what moved in and what
moved out over the window, in the same shape the group already sees on every
payment. No net, no counts, no list of who paid what, no running books: it is
read at a glance in a busy group, and every extra line is something to read
past. A retraction is folded into the figures rather than given its own line,
because it really did take money off this group's books and the number has to
agree with the group's own ledger.

It is also **narrow by construction, not by filtering**:
`send_group_report()` is handed nothing but that one group's own messages, so
there is nothing else in the room to leak. No gap, no other group named, nobody
named — a chime group is never told who handles its cashouts or that a handling
group exists, and a summary posted in the open is the last place to break it.
It also goes out through `send_group()`, so the identity stripping applies as it
does to everything else.

Ethan and Larry only, in both shapes. A refusal is silent, like the others.

### Waiting for a late /out

**Midnight waits for an unanswered cashout** — `_wait_for_pending_cashouts()`.
The day is not finished while somebody still owes a `/out`: the request was asked
today and the money is today's, even if the answer lands after midnight. The day
being reported is read *before* the wait, so holding cannot roll the report onto
the next day. Capped at `REPORT_WAIT_MINUTES` (180) — a request nobody ever
answers must not hold the report for ever, and what was still open goes into
Exceptions instead.

### Reading the groups back

- **A day is a NEPAL day.** `LOCAL_TZ` is +05:45, so a UTC day would put a whole
  evening of payments in the wrong report.
- **Only what the bot posted counts as booked** — `_report_is_ours()`.
  `deliver_to_target()` books an amount only `if from_bot`, so counting a human
  paste would invent money and report a gap that is not there. **Unknown
  authorship counts as ours**: Telegram credits a channel post to the channel and
  an anonymous admin's to the group, so demanding a positive `BOT_ID` match can
  exclude the bot's own messages entirely — and a report that silently counted
  nothing looks exactly like a quiet day. Only a different, identifiable sender
  is dropped. Same reasoning as `_delivered_signatures()`.
- **An unreadable group is unknown, never zero.** It is named in the summary and
  in Exceptions, because an empty sheet and a silent failure look identical.
- **A `/out` is matched to the request it PAID** — `_pair_cashouts()`, the same
  rule as `_match_request()`: explicit reply wins, then the figure, then oldest.
- `openpyxl` is the only new dependency, and a **missing** one degrades to CSV
  rather than losing the report.

## Posted once, never again

**The user's rule, 2026-12-17: a request goes in front of the crew ONCE.** Until
then the only thing standing between an old request and a second post was
`_is_duplicate()` — 500 keys shared with every payment, so it forgot a request
within hours and forgot everything on a restart. An edit then fell through the
source branch and opened the request afresh. It cost money three times, each
paid a second time by the crew:

| When | Request | How it came back |
|---|---|---|
| 24 Nov | alexisgodsby $120 | paid by venmo, chime request left open; Wanda's `/out 30` settled it, our ❤ came back as an edit |
| 11 Dec | William-Castillo-62 $130 | paid with "130 Tag" (no `/out`), booked by hand; Katie's `/out 50` settled it, the requester's edit re-opened it |
| 14 Dec | him144 $55 | never paid; @staffhelper marked the 2-week-old request CANCELLED |

`_posted_requests` records every request posted, keyed by **when it was
written** — (handling, tag, amount, send second) — because the send time is
the one thing every arrival of a message agrees on: both input paths, an edit
(Telegram keeps the original date), a replay, our own ❤. Message ids do not —
both chime groups are basic groups. A genuine new request is a later message,
so it still posts. Per asking group, like the other guards.

- **Seeded at boot** from the handling groups' history in
  `recover_open_requests()`, with `copy_time=True`: only the copy's posting
  time is known, and the original was written at or before it, never after.
- **Refused before opening:** already posted; says `Status : CANCELLED`; or an
  edit to a message older than `CASHOUT_EDIT_OPEN_MINUTES` (15).
- **Larry is DMed** `OLD CASHOUT REQUEST — NOT POSTED AGAIN` with what is
  pending for that tag — **except** when it is plainly our own echo: an edit of
  a request we posted, unchanged status, nothing pending for the tag; or
  `Status : COMPLETED` (our own button press). Once per arrival.
- The open-request edit path is covered above ("A request that changes").

## A /out naming a customer pays that customer

**Since 2026-12-17 a `/out` whose tag matches no open request settles
nothing** — `_out_tag()`, `_same_tag()` in `handle_cashout_reply()`. Before,
the figure decided and then the oldest request: on 24 Nov Wanda's `/out 30`
(paid on Larry's own order) settled GAFFER's stale alexisgodsby request, was
booked to GAFFER, and set off the chain that paid alexisgodsby twice. It is
now not relayed, not booked, and both admins get `A /out WAS NOT RELAYED …
It names $X, but no open request there is for that customer`.

- **A reply to the request (or one of its reminders) still decides outright.**
- **A tag is a `$cashtag`, or a word shaped like one** (hyphen, digit or
  underscore — `Ryan-Torre-1`, `CelsoValero88`, `@Jennifer-Hand05-19`). A plain
  word or a bare `@name` is not: on the chime side an `@` is a person, and the
  crew sign their own `/out`. A crew or admin handle is never a tag. An
  untagged `/out` matches by figure exactly as before.
- **Tolerant matching:** case, `$`/`@`, and a missing `-1` suffix (prefix match
  from 6 characters) — holding a real `/out` over spelling strands a cashout.
- Among several open for the tag, the figure picks; in the shared venmo group
  a tag open in both groups is held as before (`hold_unclear_out()`).

## Midnight: every open request is closed

**`clear_open_cashouts()` at `CASHOUT_CLEAR_AT` (00:00 Nepal; empty disables)**
— the user's call, 2026-12-17. A request left open overnight is the raw
material of every double payment above, so nothing is carried into a new day.
Each open request is removed, its reminders and the crew's chase DM taken back,
and Larry gets one DM listing what was pending. Nothing is posted in any group.
A crew `/out` for one of them afterwards is not relayed (the usual `WAS NOT
RELAYED` DM); Larry finishes it with his own `/out`. The daily report's
wait-for-pending finds the queue empty and goes straight out.

## Your money (Larry's own report)

**`midnight_loop()` DMs Larry `💰 YOUR MONEY` for the day just ended**, and
`/mymoney [yesterday|YYYY-MM-DD]` rebuilds any day in a private chat. Separate
from GAFFER's and PICCASO's books: the payments Larry reacted to in the
handling groups (`_larry_reacted()`: his own reaction via `chosen_order` — the
user account is his — plus Ethan's and the bot's `/undo` mark), and the crew
cashouts that did not go home on their own route. The user's rule: **if it
reached ANY group it is theirs** — relayed by the bot, or booked by hand by
Larry within `MYMONEY_HAND_HOURS` (24), into any of the four groups (Thumper81
was paid in Chime Rev and booked by hand into CHIME PICCASO). Matching is
global and one-to-one: every `/out` first takes a relay on its own route, then
what is left is looked for everywhere, with tags compared when both carry one.
A relay Larry took back with `/out -N` counts as his (Wanda $30, 24 Nov).
Rebuilt from the groups, reads only. `MYMONEY_ENABLED=0` turns it off.

## The deploy changeover

Railway boots the replacement container before the outgoing one has gone, so
for a few seconds two of everything is live. Three separate things keep that
from doing damage, and all three are needed:

| | What it protects |
|---|---|
| `_schedule_disconnect()` | The outgoing container actually **leaves** on SIGTERM. It is PID 1, so an unhandled signal is ignored; and until 2026-08-03 the handler itself crashed and never reached `os._exit`. |
| `TELETHON_START_DELAY` | Two user sessions on one auth key from two IPs makes Telegram **destroy the key**, stopping all forwarding. Both sessions also receive every message, which is what **duplicates** posts. |
| `BOT_START_DELAY` | Two pollers **split** the updates — Telegram gives each to exactly one. The container holding the open cashout requests may not be the one that gets the `/out`, and it is then dropped as ordinary traffic. |

The two holds are not equivalent in cost. Deferring the Bot API poll loses
**nothing**: Telegram queues updates server-side for 24 hours and delivers the
backlog on the first poll. The userbot hold is genuinely deaf, which is what
`catch_up()` exists to repair afterwards — and it repairs payments only, not
cashout requests.

## Remembered clients, crew command alerts, /tally (2026-12-19)

**Remembered clients.** Some payers in the source groups are Larry's own
clients, so their money is his. The list is kept in `_clients`: each name is
`auto`, `ask` or `never`.
- `auto`: the payment is NOT forwarded. The bot puts Larry's ❤ on the original
  from the user account, so `/mymoney` counts it. Nothing reaches the target,
  so there is no copy, no booking and no "adjusted" note. If the ❤ fails, the
  payment is forwarded as normal and Larry is told, so money is never left off
  both books.
- `ask`: forwarded as normal, then Larry gets "Is this payment yours?" with
  buttons. Yes calls `retract_payment(by_bot=True)` first and hearts the
  original after it.
- When Larry reacts by hand to a payment from a name not on the list, he is
  offered "❤ Always / ❓ Ask me / No, never ask".

Every ❤ the bot places is recorded in `_bot_hearted`. The reaction update that
comes back from Larry's own account is ignored, so it can never retract an
older copy that has the same name and amount. `retract_from_history` now only
matches copies posted after the original, minus 2 minutes, for the same reason.
`catch_up` hearts an auto client that was missed while the bot was down,
instead of forwarding it.

The list survives a deploy as a `👥 REMEMBERED CLIENTS` marker in Larry's
private chat with the bot, written in the same way as the group switch.
`recover_clients()` reads it at boot. The defaults are `CLIENTS_AUTO` and
`CLIENTS_ASK` (names separated by `|`). Commands: `/clients`, and
`/client auto|ask|never|remove NAME`. Buttons need `callback_query` in
`allowed_updates`.

**Crew command alerts.** Any command a non-bot, non-admin types in a SOURCE
group is DMed to Larry, with the group, who sent it and the exact text.
`/out` is skipped (`CMD_ALERT_SKIP`). This deliberately ignores the group
switch, because a `/clear` in a group that is out of service still matters.

**/tally [route].** Private and read-only. It counts from the crew's last
`/clear` in the source group: the source's Total In change minus the target's
should equal Larry's ❤ payments. It lists payments missing on our side, extra
copies, and what was typed by hand. If our side reset after the `/clear`, the
reset is detected as an unexplained drop in Total In.

**At boot, read-only except one ❤ (2026-12-30).** `heart_confirmed()` places
Larry's ❤ on payments he confirmed as his (`CONFIRMED_HEARTS`) that were never
forwarded, after checking name and amount. `log_missed_clients()` logs
`[MISSED]`: remembered clients' payments with no ❤. `log_cycle()` logs
`[CYCLE]`: the record of the finished loop, 28 Nov 11:39 PM to the crew's
29 Dec `/clear` (`CYCLE_RECORD=0` turns it off). The restart money report
counts from `TALLY_SINCE`, not from the crew's latest `/clear`.

## Gotchas

- **"Ethan" and "Larry" are two accounts belonging to the SAME person.**
  `@Larryyxx` (`LARRY_ID`) is the bot-owner account and the one that is
  actually *in* the handling groups; `@ethannxxxx` (`ETHAN_ID`) is the personal
  account, and it is **not a member of any handling group**. `ADMIN_ID` is the
  Larry one, deliberately — comments saying "Ethan is told" are loose shorthand
  for "the admin account" and are not the authority; `ADMIN_ID` is.
- **The two ids were swapped for the life of the project.** `_user_ids` seeded
  `@larryyxx` with Ethan's id and vice versa, so on every fresh boot — Railway
  wipes memory on every deploy — a DM addressed to one landed on the other
  account. Nothing reached a stranger, but the "send the screenshot" notices
  were arriving on the account that cannot see the group they are about. It
  self-healed once either account spoke in a watched chat (`remember_user()`),
  which is exactly the post-deploy window. Fixed 2026-08-25 with named
  constants. The lesson generalises: **nothing had ever verified a hardcoded id
  against Telegram.** If you add one, check it with `getChat` first.
- A stale `~/forwarder.py` (unrelated, 1.5 KB) sits in the home directory, and
  shells often start there. Always use the absolute path when compiling or
  grepping, or you will silently check the wrong file.
- **`python3` on this Mac is no longer the interpreter with the dependencies.**
  Homebrew's 3.14 is first on `PATH` and has neither `telebot` nor `telethon`;
  `/usr/bin/python3` has both. `tests/run.py` launches each suite with
  `sys.executable`, so the whole suite fails to import and every line reads
  `ModuleNotFoundError` — which looks like a broken bot and is a broken shell.
  Run `tests/test.sh`, which finds one that works (or builds `.venv`).
- Reaction updates only reach a bot that is an **administrator** in the chat,
  and `message_reaction` must be listed in `allowed_updates` explicitly.
- Telegram only says which chat a deletion happened in when it was a channel.
  With no chat, look the message up before acting — dropping the wrong pending
  request silently strands a real cashout.
- Telegram credits a channel post to the channel, not the bot that sent it, so
  filtering history on the bot's own id can match nothing.
- Railway wipes the disk on deploy: no state can live on it. The messages in the
  groups are the durable record.
- **The SIGTERM callback must reach `os._exit` no matter what.** This process is
  PID 1, so an unhandled SIGTERM is ignored and the container lingers until
  SIGKILL — which is the deploy overlap. On 2026-08-03 the callback itself
  raised (`create_task()` on the Future that Telethon's `disconnect()` returns)
  and never scheduled the exit, so the handler caused the exact failure it was
  written to prevent. Schedule the exit last and outside anything that can
  raise. See `_schedule_disconnect()`.

## Known gaps

- **Open requests are picked back up at boot, but quietly and only for 24h**
  — see "Recovering open requests". The chase does not resume after a
  redeploy; that is deliberate. An edit that changes a recovered request's TAG
  and arrives down the bot's path cannot be matched and opens a second one.
- **A duplicate payment is not detected.** When the catch-up sweep re-sent a
  window in Aug 2026, it re-booked every amount and nothing noticed. Cashout
  *requests* are guarded (`CASHOUT_DEDUP_SECONDS`); payments are not.
- **Two containers still cannot be prevented from in-process.** The duplicate
  guard is per-request state held in memory, so two overlapping Railway
  containers each see a clean slate. The logs from 2026-08-03 show `[CONFLICT]
  Another process is polling this token` and two independent `reminder #1`
  rounds for one request. Three things narrow the window — the SIGTERM fix
  above, `TELETHON_START_DELAY`, and `BOT_START_DELAY` — but a genuine second
  *service* would defeat all of them. That is a Railway-side fix.

  **This is no longer the only way to get a duplicate, and was not the cause of
  the one on 2026-08-04.** See below.
- **The idle watchdog covers only the two CHIME groups**, not the VENMO targets.

## Layout

| Path | What it is |
|---|---|
| `forwarder.py` | The whole bot. Sectioned with comments explaining *why*, not what |
| `tests/run.py` | Test runner; exits non-zero on any failure |
| `tests/test_regress*.py` | Guard the pre-existing behaviour |
| `tests/test_parity.py` | Both cashout routes must behave identically |
| `tests/test_shared.py` | Two venmo groups sharing MH x LARRY VENMO: each `/out` goes home, never to the other |
| `tests/test_idlestop.py` | The no-payment prompts stop after 4 hours of quiet |
| `tests/test_caption.py` | A `/out` captioning a screenshot, through both real dispatchers |
| `tests/test_shutdown.py` | SIGTERM always reaches the exit, however the disconnect goes |
| `tests/test_startup.py` | Polling waits out the changeover; the conflict watcher |
| `tests/test_mentions.py` | An `@` in a muted group arrives as a DM |
| `tests/test_retract.py` | Reacting to a payment undoes it in the target |
| `tests/test_undo.py` | Reply /undo to a payment: the same as reacting, where a reaction will not stick |
| `tests/test_anonymous.py` | Ethan and Larry keep their access when posting as an anonymous admin |
| `tests/test_sides.py` | Neither side sees the other's names or handles |
| `tests/test_recover.py` | Open requests come back quietly after a redeploy |
| `tests/test_health.py` | The start-up check names silent failures |
| `tests/test_testcmd.py` | `/test` reports without posting; `/help` fits Telegram |
| `tests/test_catchup.py` | The sweep re-sends nothing — including a retracted payment |
| `tests/test_race.py` | Two copies of one request arriving at the same moment |
| `tests/test_screenshot.py` | The screenshot travels with the `/out`, carrying no identity |
| `tests/test_status.py` | CHIME PICCASO: a completed cashout is set COMPLETED on @staffhelper |
| `tests/test_botout.py` | Another bot's message in a handling group is never a /out |
| `tests/test_heart.py` | A cashout that cannot be marked done is not silent |
| `tests/test_switch.py` | `/cashout off` stops everything, and survives a redeploy |
| `tests/test_redaction.py` | No crew name reaches a target group; every other route keeps them |
| `tests/test_matching.py` | A `/out` settles the request it paid, not the oldest |
| `tests/test_manual.py` | Ethan and Larry can finish a cashout with nothing open |
| `tests/test_amounts.py` | A /out paying the wrong figure; taking back the chase, DM and group |
| `tests/test_edits.py` | A /out edited onto a message, and the double-book guard |
| `tests/test_album.py` | Every screenshot in an album reaches the group that asked |
| `tests/test_report.py` | The daily workbook, the gap, and the narrow in-group report |
| `tests/test_paused.py` | A group out of service: silent everywhere, and a resume that does not replay the pause |
| `tests/test_groupswitch.py` | `/group off` and `/group on`: the whole route, durable across a redeploy |
| `tests/test_crew.py` | Crew who work one handling group and count for nothing in the other |
| `tests/test_chatter.py` | Ethan or Larry tagging the crew opens nothing and forwards nothing |
| `tests/test_reqedit.py` | An edited request updates the copy in flight and re-tags the crew |
| `tests/test_repost.py` | Posted once, never again — the three real losses replayed; a /out pays only its own customer; midnight clear; your money report |
| `tests/test_msgcmd.py` | `/del` and `/edit`: who may, what is refused, and the ledger guard |
| `backfill.py` | Manual one-off backfill, separate from the boot sweep |
| `telethon_login.py` | Generates a `TELETHON_SESSION`; `--deploy` for Railway |

Config is environment variables with working defaults — see the top of
`forwarder.py` and each section header.
