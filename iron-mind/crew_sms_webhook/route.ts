/**
 * Twilio Inbound SMS Webhook
 *
 * Deploy location: pipeline-management/app/api/twilio/crew-sms/route.ts
 * Webhook URL (set in Twilio console): https://myinstantbook.com/api/twilio/crew-sms
 *
 * Flow: Crew texts +15625536759 → Twilio POSTs here → writes to crew_sms_inbox
 * → Iron Mind polls every 60s → processes with agent → replies via Twilio REST API.
 *
 * REQUIRED Vercel env vars:
 *   NEXT_PUBLIC_SUPABASE_URL   — already set (Supabase project URL)
 *   SUPABASE_SERVICE_ROLE      — already set (service role key)
 *   TWILIO_AUTH_TOKEN          — add from console.twilio.com → Account Info
 *   TWILIO_ACCOUNT_SID         — add from console.twilio.com → Account Info
 */

export const dynamic = "force-dynamic";

import { NextRequest, NextResponse } from "next/server";
import { createClient } from "@supabase/supabase-js";
import crypto from "crypto";

const SUPABASE_URL          = process.env.NEXT_PUBLIC_SUPABASE_URL!;
const SUPABASE_SERVICE_ROLE = process.env.SUPABASE_SERVICE_ROLE!;
const TWILIO_AUTH_TOKEN     = process.env.TWILIO_AUTH_TOKEN || "";

// ── Twilio signature validation ───────────────────────────────────────────────
// Prevents spoofed POST requests. Uses TWILIO_AUTH_TOKEN to verify the
// X-Twilio-Signature header against the full URL + sorted form params.
function validateTwilioSignature(
  url: string,
  params: Record<string, string>,
  signature: string,
  authToken: string
): boolean {
  if (!authToken || !signature) return false;
  const sortedKeys = Object.keys(params).sort();
  const str = url + sortedKeys.map((k) => k + params[k]).join("");
  const expected = crypto
    .createHmac("sha1", authToken)
    .update(str)
    .digest("base64");
  return crypto.timingSafeEqual(
    Buffer.from(expected),
    Buffer.from(signature)
  );
}

// ── Handler ───────────────────────────────────────────────────────────────────
export async function POST(req: NextRequest) {
  // Parse Twilio's application/x-www-form-urlencoded body
  const formData = await req.formData();
  const params: Record<string, string> = {};
  formData.forEach((value, key) => {
    params[key] = value.toString();
  });

  const from = params["From"] ?? "";
  const body = params["Body"] ?? "";
  const to   = params["To"]   ?? "";

  // Empty TwiML — Iron Mind replies asynchronously via Twilio REST API
  const emptyTwiml = new NextResponse(
    '<?xml version="1.0" encoding="UTF-8"?><Response/>',
    { status: 200, headers: { "Content-Type": "text/xml" } }
  );

  if (!from || !body.trim()) {
    return emptyTwiml;
  }

  // Validate Twilio signature in production
  if (TWILIO_AUTH_TOKEN) {
    const url = `${req.nextUrl.protocol}//${req.nextUrl.host}${req.nextUrl.pathname}`;
    const sig = req.headers.get("x-twilio-signature") ?? "";
    if (!validateTwilioSignature(url, params, sig, TWILIO_AUTH_TOKEN)) {
      console.warn("[crew-sms] Invalid Twilio signature — request rejected");
      return new NextResponse("Forbidden", { status: 403 });
    }
  }

  // Write to Supabase crew_sms_inbox
  try {
    const supabase = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE);
    const { error } = await supabase.from("crew_sms_inbox").insert({
      from_number: from,
      to_number:   to,
      body:        body.trim(),
      status:      "pending",
    });
    if (error) {
      console.error("[crew-sms] Supabase insert error:", error.message);
    } else {
      console.log(`[crew-sms] Queued from ${from}: "${body.slice(0, 80)}"`);
    }
  } catch (err) {
    console.error("[crew-sms] Unexpected error:", err);
  }

  return emptyTwiml;
}
