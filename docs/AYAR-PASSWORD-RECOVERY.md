# «رمزم را فراموش کردم» — the contract

Everything about password recovery in «عیار» lives in `gold_shop.py` between
`ident_kind()` and `reset_requests()`, plus the recovery panes in
`public/gold-login.html`. This is what it promises, so that the next change
(a real mail or SMS sender) is one function and not an archaeology project.

## The two clocks

They are separate concepts, separate columns and separate lines on screen.
Conflating them is the bug this design exists to prevent.

| | constant | where it lives | what it means |
|---|---|---|---|
| code life | `_OTP_TTL` = 600s | `gs_otp.expires` | how long the six digits still work |
| resend wait | `_RESEND_COOLDOWN` = 120s | `gs_reset_gate.resend_at` | when another code may be *asked for* |

The screen shows the resend wait as **«زمان باقی‌مانده برای درخواست کد بعدی»**
and the code life as **«اعتبار کد»** underneath. The resend wait is never
labelled «اعتبار کد».

`gs_otp.delivery` is a third, unrelated thing: not a clock at all, but what
the provider answered. See «The sender» below.

## The gate (`gs_reset_gate`)

Server state, absolute deadlines, one row per gate key:

- `i:<hmac>` — the identifier that was typed, canonicalised then hashed. Also
  opened for an identifier that matches **nobody**, with the same ticket and
  the same timings, because a request for an account that does not exist has
  to be indistinguishable from one that does.
- `u:<uid>` — the account, once it resolves. This is what stops a second
  device typing the email instead of the username and getting a fresh two
  minutes.
- `p:<hmac>` — a blunt per-IP hourly cap (`_RESET_PER_IP_HOUR`) so a script
  cannot fill the table. It decides nothing about an account, so it is allowed
  to answer plainly.

`hits` inside a rolling hour also carries `_OTP_PER_HOUR`, and when that cap
bites the gate simply opens later — the client needs no second concept.

The look-up and the claim both happen inside `_DB_LOCK`, so two simultaneous
requests cannot both walk through one open gate.

## The response shape

`_reset_answer()` is the **only** shape `auth/forgot` ever answers with, and it
is identical for: an account that exists, an account that does not, an account
with no address on the channel that was asked for, and a request that arrived
too soon.

```json
{"ok": true, "ticket": "…", "channel": "email", "dest": "",
 "issued": true, "server_now": 1788371225.642,
 "resend_at": 1788371345.642, "resend_in": 120,
 "expires_at": 1788371825.642, "expires_in": 600, "cooldown": 120}
```

- `issued` says whether **this request** was let through the gate. It is not
  «a message was sent», and it says nothing about anybody.
- `dest` is always empty. Even a masked destination («h•••@shop.ir») says the
  account exists and which provider it uses.
- There is deliberately **no `sent` flag**. See below.
- `server_now` is what lets the phone draw an honest countdown without
  trusting its own clock — the client subtracts two absolute numbers and never
  decrements a variable.

The one loud, specific error is the channel/identifier mismatch
(`_CHANNEL_MISMATCH`). It is decided by `ident_kind()` from the string alone,
never from the database, so it cannot leak anything.

## The sender

`deliver_otp(user, channel, dest, code, ticket)` is still the only place a
provider is wired in, and it now has one for **email** and none for **SMS**.

| channel | provider | door | what happens |
|---|---|---|---|
| `email` | **Resend**, REST | open | a real message, from a verified domain |
| `phone` | *none yet* | **closed** | refused at `request_reset`; nothing is minted |

There is deliberately no fallback between them. A code sent down a channel
nobody is watching is worse than no code at all, so «پیامک» on an account with
no phone sends nothing, and never quietly sends an email instead.

### The closed door — and why it is a door, not a `deliver_otp` branch

`_CHANNEL_LIVE` is a tuple of the channels that have a sender. `deliver_otp`
is the seam a gateway plugs *into*; this is the door in front of it, and they
are separate on purpose.

The reason a missing sender has to be refused at the front rather than handled
at the back: `request_reset` mints a code, **claims the two-minute wall** and
tells the screen to go and wait for six digits. Doing all of that for a channel
that cannot deliver leaves the person watching a countdown for a message that
is never coming — and locks them out of the email path they could have used,
because the wall is one per **account**, not one per channel.

So the check is the first thing `request_reset` does, ahead of the empty box
and ahead of the mismatch:

```python
if not channel_live(want):
    raise GoldError(_CHANNEL_DOWN.get(want, "این روش موقتاً در دسترس نیست."))
```

- It is decided from the **channel string alone** and never touches the
  database, so it is not an oracle, it cannot spend anybody's cooldown, and it
  is safe to be specific about — the same licence `_CHANNEL_MISMATCH` has.
- It wins over the mismatch sentence when both apply. Telling somebody to
  «enter a mobile number» for a channel that cannot send is advice that leads
  nowhere.
- `channel_live` deliberately does **not** ask whether a key is configured.
  Email keeps its door open with no `RESEND_API_KEY`, because a failed send
  still leaves the sealed code in `gs_otp.relay` for the admin console to read
  out loud. A delivery problem is not a closed channel.
- Codes already minted on a closed channel still work. `confirm_reset` matches
  on ticket and code and never looks at the channel, so somebody the admin
  already read a code to is not stranded by the door closing.

The login page paints from the same source: `_serve_login_page` substitutes
`window.GOLD_CHANNELS_DOWN` into the HTML (exactly like `GOLD_TRIAL_DAYS`), so
the pill's disabled state is the server's own answer and cannot drift.

**To turn SMS back on**: write the `phone` branch of `deliver_otp`, then add
`"phone"` to `_CHANNEL_LIVE`. That is the whole change — the screen, the page
substitution and the tests all read from it. The machinery behind the door
(channel resolution, «no silent fallback», the shared wall) is kept under test
by opening it on purpose: see `sms_open()` in
`scripts/test-gold-password-recovery.py`.

Two rules that predate having a provider and still hold:

1. **The outcome must not reach the browser.** Whether delivery succeeded is a
   fact about an account that exists. `_reset_answer` has no field for it on
   purpose; keep it that way. Where the outcome *does* go is `gs_otp.delivery`,
   which is server state and is shown only in the admin console.
2. **Do not block the request on the provider.** `request_reset` is called on
   identifiers that match nobody as often as on ones that do, and the two must
   take the same time — the not-minted path already pays a matching PBKDF2
   bill for exactly this reason. It also runs inside `_DB_LOCK`, where one
   blocking network call would freeze every other write in the shop.

Both are satisfied the same way: **one bounded worker thread**
(`ayar-otp-delivery`, one per process, fed by a queue capped at 128). The
request commits the challenge, hands the send over and returns; the worker
writes back what the provider said.

### Email — Resend

Sent from **`عیار <no-reply@auth.ayardevelop.com>`** on `auth.ayardevelop.com`,
a domain verified in the Resend dashboard. No SDK: it is one authenticated
`POST https://api.resend.com/emails` built with `urllib.request`, like every
other outbound call in this repository.

The message carries an HTML body and a plain-text fallback, is right-to-left
Persian, and loads nothing from the network (no image, no link) so it renders
in a client that blocks remote content. Its subject is **«کد بازیابی رمز
عیار»**. The validity sentence is computed from `_OTP_TTL` — never typed in —
so the mail cannot drift away from the policy the server enforces, and it
states the **code's ten-minute life**, never the two-minute resend wait.

**Environment** (`/opt/mohsen-app/.env`, mode 600, untracked, handed to the
container by `deploy/deploy.sh --env-file`):

| variable | meaning |
|---|---|
| `RESEND_API_KEY` | the Resend key. No key ⇒ nothing is sent and a `config-error` line is logged |
| `AYAR_EMAIL_FROM` | sender header; defaults to `عیار <no-reply@auth.ayardevelop.com>` |
| `RESEND_TIMEOUT` | optional, seconds per attempt, clamped to 3–30 (default 10) |

A secret never belongs in `public/`, in a tracked file, or in a log line.

### What happens when the provider fails

`gs_otp` carries a delivery record — `delivery`, `provider`, `provider_ref`,
`provider_error`, `delivered_at` — and it is a state machine, not a guess:

| `delivery` | meaning | is the code still readable by the admin? |
|---|---|---|
| `queued` | minted and handed to the worker; no answer yet | yes |
| `sent` | the provider **accepted** it; `provider_ref` is its message id | **no** — the relay is wiped |
| `failed` | refused, unreachable, or no key configured | yes |
| `skipped` | this channel has no provider (SMS) | yes |

So a send that fails is never dressed up as a success — and it is never lost
either: the sealed `relay` stays, and the admin console goes on reading that
code out loud, which is exactly what this shop did before there was a
provider. `admin_set_password` remains the door for somebody who can receive
nothing at all.

What a failure must **not** do, and does not:

- change the answer on the wire. Success, failure, no account and «too soon»
  are still one shape; anything else is an account directory.
- open the gate. The 120-second wall is claimed before the send is attempted,
  so a provider outage buys nobody an extra request.
- mint a second code. The retry ladder re-sends **one** code under **one**
  idempotency key.

Retries are bounded and sorted by cause: network failure, `429` and `5xx` are
weather and are retried (3 attempts, 1s doubling); `401`/`403` (key) and `422`
(sender domain) are configuration and are retried **never** — that only
multiplies the log line saying so.

### Rotating the key

1. Mint a new key in the Resend dashboard and revoke the old one.
2. Replace `RESEND_API_KEY=` in `/opt/mohsen-app/.env` (mode 600, untracked).
3. Re-run `deploy/deploy.sh`. The value is read from the environment at every
   send, but the *container* only receives `.env` when it is created — so a
   restart is what actually carries a new key in.
4. Confirm with the smoke test below; a stale key answers `http:401`.

### Testing delivery

One real message, straight through the production path, touching no ledger:

```sh
# on the host
RESEND_API_KEY=… python3 scripts/gold-otp-email-smoke.py you@example.com
# or inside the running container, which already holds the key
docker exec mohsen-system python \
  /host/opt/mohsen-app/scripts/gold-otp-email-smoke.py you@example.com
```

`delivered@resend.dev` is Resend's own always-accepted address and is the
right recipient when the question is «does the wiring work», not «did it land
in an inbox».

### Logs

One line per attempt, on stdout, so `docker logs mohsen-system | grep ayar-otp`
is the whole diagnostic surface:

```
[ayar-otp] sent channel=email provider=resend status=200 ref=01a0… dest=d•••@r•••.dev ms=326 attempts=1
[ayar-otp] failed channel=email provider=resend status=422 error=http:422/validation_error dest=z•••@s•••.example ms=91 attempts=1
[ayar-otp] config-error channel=email provider=resend error=RESEND_API_KEY-missing
```

Never in them: the API key, the six digits, the sealed relay, a full
destination address, or a raw provider body — Resend echoes the message back
in some errors, and the message contains the code.

### SMS is still pending

There is no gateway, so the channel is **closed at the door** — see above. The
screen dims «پیامک», says «ارسال پیامک موقتاً در دسترس نیست.» when it is
pressed, and never navigates to the code screen; a hand-written
`channel: "phone"` post gets the same sentence from the server and no ticket.

Behind the door nothing was removed. `deliver_otp` still logs `no-provider` and
still marks the row `skipped` with the sealed relay kept, which is what the
admin console reads out loud — that path is exercised by the tests that open
the door on purpose, so it will still work on the day a gateway arrives.

## What the tests pin

`scripts/test-gold-password-recovery.py` (100 checks: module, HTTP, browser)
covers the channel default, the mismatch refusals on both sides, Persian
usernames, the 120s deadline, cross-device and cross-identifier enforcement,
background/resume recomputation, reload survival, expiry, replay and cancel.
It runs with **no** provider configured, which is the production case for SMS
and for a missing key.

`scripts/test-gold-otp-email.py` (85 checks) pins the provider itself against
a stand-in for Resend's HTTP client: the message that is actually built, the
retry ladder and what is *not* retried, the one idempotency key, the four
delivery states, the relay that is wiped on success and kept on failure, the
request that never waits for the provider, and the absence of the key and of
the six digits from every log line.
`scripts/test-gold-shop.py` carries a canary for the deadline contract, and
`scripts/test-gold-accounts-browser.py` walks the screen end to end.
