-- crew_sms_inbox — Supabase table for Iron Mind crew SMS channel
-- Run once in Supabase SQL editor:
-- https://supabase.com/dashboard/project/ilbrtyoeqrbkbbotoopu/sql

CREATE TABLE IF NOT EXISTS crew_sms_inbox (
  id          uuid         DEFAULT gen_random_uuid() PRIMARY KEY,
  from_number text         NOT NULL,                -- crew member's number (+E.164)
  to_number   text,                                 -- Iron Mind number (+15625536759)
  body        text         NOT NULL,                -- raw SMS body from crew
  status      text         DEFAULT 'pending'
              CHECK (status IN ('pending', 'replied', 'sms_failed', 'error')),
  reply_body  text,                                 -- what Iron Mind sent back
  twilio_sid  text,                                 -- Twilio message SID for delivery tracking
  replied_at  timestamptz,
  created_at  timestamptz  DEFAULT now()
);

-- Index for Iron Mind's poll query (status=pending, ordered by created_at ASC)
CREATE INDEX IF NOT EXISTS idx_crew_sms_inbox_pending
  ON crew_sms_inbox (status, created_at ASC)
  WHERE status = 'pending';

-- Enable Row Level Security (service role bypasses RLS automatically)
ALTER TABLE crew_sms_inbox ENABLE ROW LEVEL SECURITY;
