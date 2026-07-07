-- voice_screen.sql — Iron Mind inbound-call SPAM FILTER (2026-07-01)
--
-- Apply with:  python iron_mind_apply_migration.py twilio_voice_webhook/voice_screen.sql \
--                 --verify "spam_blocklist,call_screen_log"
-- (or paste into https://supabase.com/dashboard/project/ilbrtyoeqrbkbbotoopu/sql)
--
-- What this backs: the Vector (949) 998-3652 and BMG (949) 444-0211 Twilio lines
-- both forward EVERY caller to Alex's cell with zero screening. This adds the gate:
--   • known contacts (CRM) ring straight through — no friction
--   • blocked numbers get a busy signal — never reach the cell
--   • unknown callers hit a "press 1 to connect" whisper — robodialers can't
--   • everyone else goes to voicemail, transcribed into the CRM (no lost leads)
--
-- Idempotent: CREATE … IF NOT EXISTS / CREATE OR REPLACE only. Never drops.

-- ── blocklist ─────────────────────────────────────────────────────────────────
-- One row per blocked number. `source` distinguishes a human block ('manual', e.g.
-- Alex said "block that number") from the auto-learner ('auto'). hit_count/last_seen
-- let the learner escalate and let Alex see how noisy a number was.
CREATE TABLE IF NOT EXISTS spam_blocklist (
  phone       text PRIMARY KEY,                         -- E.164 normalized (+1XXXXXXXXXX)
  reason      text,
  source      text DEFAULT 'manual'
              CHECK (source IN ('manual', 'auto')),
  hit_count   int  DEFAULT 0,
  created_at  timestamptz DEFAULT now(),
  last_seen   timestamptz DEFAULT now()
);

-- ── every screening decision, for the learner + Alex's visibility ─────────────
CREATE TABLE IF NOT EXISTS call_screen_log (
  id           uuid DEFAULT gen_random_uuid() PRIMARY KEY,
  call_sid     text,
  from_number  text NOT NULL,
  to_number    text,
  brand        text,                                    -- 'vector' | 'bmg'
  disposition  text NOT NULL
               CHECK (disposition IN
                 ('allowed','blocked','screened','passed_gate','voicemail','no_input')),
  created_at   timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_call_screen_log_from
  ON call_screen_log (from_number, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_call_screen_log_recent
  ON call_screen_log (created_at DESC);

-- Fast normalized-phone lookup on contacts for the allowlist check (last 10 digits,
-- separator-agnostic). Immutable expression so it can be indexed.
CREATE INDEX IF NOT EXISTS idx_contacts_phone_last10
  ON contacts (right(regexp_replace(coalesce(phone,''), '\D', '', 'g'), 10));

ALTER TABLE spam_blocklist  ENABLE ROW LEVEL SECURITY;  -- service role bypasses RLS
ALTER TABLE call_screen_log ENABLE ROW LEVEL SECURITY;

-- ── helpers the webhook calls via PostgREST RPC ───────────────────────────────
-- Normalize any phone string to its last 10 US digits.
CREATE OR REPLACE FUNCTION im_norm_phone(p text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT right(regexp_replace(coalesce(p,''), '\D', '', 'g'), 10)
$$;

-- Is this caller on the blocklist? Matches on normalized last-10 so format never
-- lets a blocked number slip through. Bumps hit_count/last_seen as a side effect.
CREATE OR REPLACE FUNCTION im_is_blocked(p_phone text)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE hit boolean;
BEGIN
  SELECT true INTO hit FROM spam_blocklist
   WHERE im_norm_phone(phone) = im_norm_phone(p_phone)
   LIMIT 1;
  IF hit THEN
    UPDATE spam_blocklist
       SET hit_count = hit_count + 1, last_seen = now()
     WHERE im_norm_phone(phone) = im_norm_phone(p_phone);
    RETURN true;
  END IF;
  RETURN false;
END $$;

-- Is this caller a known CRM contact (any workspace)? Known → ring straight through.
CREATE OR REPLACE FUNCTION im_is_known_caller(p_phone text)
RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (
    SELECT 1 FROM contacts
     WHERE length(im_norm_phone(p_phone)) = 10
       AND im_norm_phone(phone) = im_norm_phone(p_phone)
  )
$$;
