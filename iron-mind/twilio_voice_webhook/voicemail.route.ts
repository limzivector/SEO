/**
 * Twilio VOICE — voicemail + transcription callback.
 *
 * Deploy location: pipeline-management/app/api/twilio/voice-screen/voicemail/route.ts
 *
 * Twilio hits this URL twice:
 *   • action callback (recording finished) → we just hang up.
 *   • transcribeCallback (transcript ready) → we write an inbound "call" row into
 *     communication_logs so the Iron Mind lead-watcher pings Alex with the caller +
 *     what they said. A screened caller who actually leaves a message is a real lead,
 *     surfaced in the Operations chat exactly like a normal missed call — never lost.
 */

export const dynamic = "force-dynamic";

import { NextRequest, NextResponse } from "next/server";

const SUPABASE_URL          = process.env.NEXT_PUBLIC_SUPABASE_URL!;
const SUPABASE_SERVICE_ROLE = process.env.SUPABASE_SERVICE_ROLE!;

// Brand → ops workspace (matches iron_mind_ops_tenant.py workspace_ids.ops).
const OPS_WORKSPACE: Record<string, string> = {
  vector: "11111111-1111-4111-8111-111111111111",
  bmg:    "33333333-3333-4333-8333-333333333333",
};

function xml(body: string): NextResponse {
  return new NextResponse(`<?xml version="1.0" encoding="UTF-8"?>${body}`, {
    status: 200,
    headers: { "Content-Type": "text/xml" },
  });
}

export async function POST(req: NextRequest) {
  const formData = await req.formData();
  const params: Record<string, string> = {};
  formData.forEach((v, k) => { params[k] = v.toString(); });

  const brand         = req.nextUrl.searchParams.get("brand") ?? "vector";
  const transcription = params["TranscriptionText"] ?? "";
  const transStatus   = params["TranscriptionStatus"] ?? "";
  const recordingUrl  = params["RecordingUrl"] ?? "";
  const from          = params["From"] ?? "";
  const to            = params["To"]   ?? "";

  // The action callback (recording just ended, no transcript yet) → hang up cleanly.
  if (!transStatus) {
    return xml(`<Response><Hangup/></Response>`);
  }

  // The transcribe callback → log the voicemail as an inbound call for the lead-watcher.
  const text = transcription.trim() ||
    (transStatus === "failed" ? "(voicemail left — transcription unavailable)" : "");
  const body = recordingUrl
    ? `📞 Voicemail: ${text}\nRecording: ${recordingUrl}`
    : `📞 Voicemail: ${text}`;

  try {
    await fetch(`${SUPABASE_URL}/rest/v1/communication_logs`, {
      method: "POST",
      headers: {
        apikey: SUPABASE_SERVICE_ROLE,
        Authorization: `Bearer ${SUPABASE_SERVICE_ROLE}`,
        "Content-Type": "application/json",
        Prefer: "return=minimal",
      },
      body: JSON.stringify({
        direction:    "inbound",
        channel:      "call",
        content:      body,
        from_address: from,
        to_address:   to,
        workspace_id: OPS_WORKSPACE[brand] ?? OPS_WORKSPACE.vector,
        sent_at:      new Date().toISOString(),
      }),
    });
  } catch (e) {
    console.error("[voice-voicemail] communication_logs insert failed:", e);
  }

  return xml(`<Response/>`);
}
