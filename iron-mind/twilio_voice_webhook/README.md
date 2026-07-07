# Inbound-call spam filter (Vector + BMG lines)

Screens every call to the Vector **(949) 998-3652** and BMG **(949) 444-0211** Twilio
lines *before* it forwards to Alex's cell. Known clients ring straight through; blocked
numbers get a busy signal; unknown callers must press 1 (robodialers can't); everyone
else lands in a transcribed voicemail that shows up in the Operations chat.

## What's already done (backend — live)

- ✅ Supabase tables + RPCs applied (`voice_screen.sql`): `spam_blocklist`,
  `call_screen_log`, `im_is_blocked`, `im_is_known_caller`, `im_norm_phone`.
- ✅ Python control + learner (`iron_mind_spam_filter.py`) wired into the agent:
  tools `block_number`, `unblock_number`, `list_blocklist`, `spam_report`,
  `spam_filter_learn` — the last runs automatically every 12h to auto-block repeat
  robodialers.

## What's left (Alex — two steps)

### 1. Deploy the three routes to the pipeline-management app

Copy each staged file to its Next.js route folder (same app that serves the crew-sms
webhook), then push/deploy to Vercel:

| Staged file            | Deploy to                                                        |
|------------------------|-----------------------------------------------------------------|
| `route.ts`             | `app/api/twilio/voice-screen/route.ts`                          |
| `connect.route.ts`     | `app/api/twilio/voice-screen/connect/route.ts`                  |
| `voicemail.route.ts`   | `app/api/twilio/voice-screen/voicemail/route.ts`                |

Env vars are already present from the crew-sms webhook (`NEXT_PUBLIC_SUPABASE_URL`,
`SUPABASE_SERVICE_ROLE`, `TWILIO_AUTH_TOKEN`). Optional: `ALEX_CELL_E164` (defaults to
`+17146317451`).

### 2. Point both Twilio numbers at the screener

In console.twilio.com → Phone Numbers → each number → **Voice · A CALL COMES IN**:

```
Webhook:  https://myinstantbook.com/api/twilio/voice-screen   (HTTP POST)
```

Set this on **both** (949) 998-3652 and (949) 444-0211. That replaces the current
"forward straight to cell" config — the screener now does the forwarding itself, only
for callers that pass.

## Behavior / tuning

- **Fail-open:** if the Supabase check ever errors, the call is screened (press-1), never
  dropped. A real client never gets a dead line because of a DB blip.
- **No friction for clients:** anyone in the CRM `contacts` table rings straight through.
  Add a number as a contact and it's whitelisted automatically.
- **Learner is conservative:** only auto-blocks a number with ≥3 gate hits and zero
  human signal (never pressed 1, never left a voicemail) in 14 days. Reverse any block
  in chat: "unblock 949-555-1234".
- Say **"spam report"** in the Operations chat any time for the screening stats.
