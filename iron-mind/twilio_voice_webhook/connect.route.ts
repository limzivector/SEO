/**
 * Twilio VOICE — press-1 gate result handler.
 *
 * Deploy location: pipeline-management/app/api/twilio/voice-screen/connect/route.ts
 *
 * Reached from the entry webhook's <Gather>. If the caller pressed 1 they're a human
 * → bridge to Alex's cell. Anything else (wrong key, or the ?noinput=1 redirect when
 * the Gather timed out) → voicemail, transcribed into the CRM. A no-input event is the
 * robodialer signature; it's logged so the Python learner can auto-block repeat callers.
 */

export const dynamic = "force-dynamic";

import { NextRequest, NextResponse } from "next/server";

const SUPABASE_URL          = process.env.NEXT_PUBLIC_SUPABASE_URL!;
const SUPABASE_SERVICE_ROLE = process.env.SUPABASE_SERVICE_ROLE!;
const ALEX_CELL             = process.env.ALEX_CELL_E164 || "+17146317451";

function xml(body: string): NextResponse {
  return new NextResponse(`<?xml version="1.0" encoding="UTF-8"?>${body}`, {
    status: 200,
    headers: { "Content-Type": "text/xml" },
  });
}

async function logDisposition(row: object): Promise<void> {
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
    console.error("[voice-connect] log failed:", e);
  }
}

export async function POST(req: NextRequest) {
  const formData = await req.formData();
  const params: Record<string, string> = {};
  formData.forEach((v, k) => { params[k] = v.toString(); });

  const digits  = params["Digits"] ?? "";
  const from    = params["From"] ?? "";
  const to      = params["To"]   ?? "";
  const callSid = params["CallSid"] ?? "";
  const brand   = req.nextUrl.searchParams.get("brand") ?? "vector";
  const noInput = req.nextUrl.searchParams.get("noinput") === "1";

  // Passed the gate → bridge to the cell.
  if (digits === "1") {
    await logDisposition({ call_sid: callSid, from_number: from, to_number: to,
      brand, disposition: "passed_gate" });
    return xml(
      `<Response><Dial callerId="${from}" timeout="25" answerOnBridge="true">` +
      `<Number>${ALEX_CELL}</Number></Dial></Response>`
    );
  }

  // Failed / no input → voicemail. Log no_input separately (the learner's spam signal).
  await logDisposition({ call_sid: callSid, from_number: from, to_number: to,
    brand, disposition: noInput ? "no_input" : "voicemail" });

  return xml(
    `<Response>` +
      `<Say voice="Polly.Joanna">Please leave a message after the tone, ` +
      `and we'll call you right back.</Say>` +
      `<Record maxLength="120" playBeep="true" timeout="5" ` +
        `transcribe="true" ` +
        `transcribeCallback="/api/twilio/voice-screen/voicemail?brand=${brand}" ` +
        `action="/api/twilio/voice-screen/voicemail?brand=${brand}"/>` +
      `<Say voice="Polly.Joanna">We didn't get a message. Goodbye.</Say>` +
      `<Hangup/>` +
    `</Response>`
  );
}
