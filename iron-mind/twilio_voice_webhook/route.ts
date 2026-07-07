/**
 * Twilio Inbound VOICE Webhook — Iron Mind spam-call filter (entry point)
 *
 * Deploy location: pipeline-management/app/api/twilio/voice-screen/route.ts
 * Webhook URL (set in Twilio console, "A CALL COMES IN" on BOTH numbers):
 *   https://myinstantbook.com/api/twilio/voice-screen
 *
 * The gate, in order:
 *   1. Blocklist  → <Reject> (busy). Never rings Alex.
 *   2. Known CRM contact → <Dial> straight to the cell. Zero friction for real clients.
 *   3. Unknown    → "press 1 to connect" whisper. Robodialers can't press 1; they drop.
 *                   No press → voicemail, transcribed into the CRM (no lost leads).
 *
 * Every decision is logged to call_screen_log so the Python learner can auto-block
 * repeat robodialers and Alex can see the traffic.
 *
 * REQUIRED Vercel env vars (same account as crew-sms):
 *   NEXT_PUBLIC_SUPABASE_URL, SUPABASE_SERVICE_ROLE, TWILIO_AUTH_TOKEN
 * Optional: ALEX_CELL_E164 (defaults to +17146317451)
 */

export const dynamic = "force-dynamic";

import { NextRequest, NextResponse } from "next/server";
import crypto from "crypto";

const SUPABASE_URL          = process.env.NEXT_PUBLIC_SUPABASE_URL!;
const SUPABASE_SERVICE_ROLE = process.env.SUPABASE_SERVICE_ROLE!;
const TWILIO_AUTH_TOKEN     = process.env.TWILIO_AUTH_TOKEN || "";
const ALEX_CELL             = process.env.ALEX_CELL_E164 || "+17146317451";

// To-number → brand + spoken name. Both lines forward to the same cell.
const BRAND_BY_NUMBER: Record<string, { brand: string; name: string }> = {
  "+19499983652": { brand: "vector", name: "Vector Installation Services" },
  "+19494440211": { brand: "bmg",    name: "Business Moving Group" },
};

function xml(body: string): NextResponse {
  return new NextResponse(`<?xml version="1.0" encoding="UTF-8"?>${body}`, {
    status: 200,
    headers: { "Content-Type": "text/xml" },
  });
}

// Twilio signature validation (identical scheme to the crew-sms webhook).
function validateTwilioSignature(
  url: string,
  params: Record<string, string>,
  signature: string,
  authToken: string
): boolean {
  if (!authToken || !signature) return false;
  const sortedKeys = Object.keys(params).sort();
  const str = url + sortedKeys.map((k) => k + params[k]).join("");
  const expected = crypto.createHmac("sha1", authToken).update(str).digest("base64");
  try {
    return crypto.timingSafeEqual(Buffer.from(expected), Buffer.from(signature));
  } catch {
    return false;
  }
}

async function supaRpc(fn: string, args: object): Promise<any> {
  const res = await fetch(`${SUPABASE_URL}/rest/v1/rpc/${fn}`, {
    method: "POST",
    headers: {
      apikey: SUPABASE_SERVICE_ROLE,
      Authorization: `Bearer ${SUPABASE_SERVICE_ROLE}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(args),
  });
  if (!res.ok) throw new Error(`rpc ${fn} → ${res.status}`);
  return res.json();
}

async function logDisposition(row: {
  call_sid: string; from_number: string; to_number: string;
  brand: string; disposition: string;
}): Promise<void> {
  try {
    await fetch(`${SUPABASE_URL}/rest/v1/call_screen_log`, {
      method: "POST",
      headers: {
        apikey: SUPABASE_SERVICE_ROLE,
        Authorization: `Bearer ${SUPABASE_SERVICE_ROLE}`,
        "Content-Type": "application/json",
        Prefer: "return=minimal",
      },
      body: JSON.stringify(row),
    });
  } catch (e) {
    console.error("[voice-screen] log failed:", e);
  }
}

export async function POST(req: NextRequest) {
  const formData = await req.formData();
  const params: Record<string, string> = {};
  formData.forEach((v, k) => { params[k] = v.toString(); });

  const from    = params["From"] ?? "";
  const to      = params["To"]   ?? "";
  const callSid = params["CallSid"] ?? "";

  // Validate signature in production; fail closed only when a token is configured.
  if (TWILIO_AUTH_TOKEN) {
    const url = `${req.nextUrl.protocol}//${req.nextUrl.host}${req.nextUrl.pathname}`;
    const sig = req.headers.get("x-twilio-signature") ?? "";
    if (!validateTwilioSignature(url, params, sig, TWILIO_AUTH_TOKEN)) {
      console.warn("[voice-screen] invalid Twilio signature — rejected");
      return new NextResponse("Forbidden", { status: 403 });
    }
  }

  const meta = BRAND_BY_NUMBER[to] ?? { brand: "vector", name: "our office" };

  // 1) BLOCKLIST — busy signal, never rings the cell.
  try {
    if (await supaRpc("im_is_blocked", { p_phone: from })) {
      await logDisposition({ call_sid: callSid, from_number: from, to_number: to,
        brand: meta.brand, disposition: "blocked" });
      return xml(`<Response><Reject reason="rejected"/></Response>`);
    }
  } catch (e) {
    console.error("[voice-screen] blocklist check failed (failing open):", e);
  }

  // 2) KNOWN CONTACT — straight through, no friction. Alex sees the real caller ID.
  try {
    if (await supaRpc("im_is_known_caller", { p_phone: from })) {
      await logDisposition({ call_sid: callSid, from_number: from, to_number: to,
        brand: meta.brand, disposition: "allowed" });
      return xml(
        `<Response><Dial callerId="${from}" timeout="25" answerOnBridge="true">` +
        `<Number>${ALEX_CELL}</Number></Dial></Response>`
      );
    }
  } catch (e) {
    console.error("[voice-screen] allowlist check failed (falling through to screen):", e);
  }

  // 3) UNKNOWN — human challenge. Robodialers can't press 1.
  await logDisposition({ call_sid: callSid, from_number: from, to_number: to,
    brand: meta.brand, disposition: "screened" });
  return xml(
    `<Response>` +
      `<Gather numDigits="1" timeout="7" ` +
        `action="/api/twilio/voice-screen/connect?brand=${meta.brand}" method="POST">` +
        `<Say voice="Polly.Joanna">Thank you for calling ${meta.name}. ` +
        `To reach us, press 1.</Say>` +
        `<Pause length="1"/>` +
        `<Say voice="Polly.Joanna">To reach us, press 1.</Say>` +
      `</Gather>` +
      // No key pressed within the Gather → treat as no-input → voicemail.
      `<Redirect method="POST">/api/twilio/voice-screen/connect?brand=${meta.brand}&amp;noinput=1</Redirect>` +
    `</Response>`
  );
}
