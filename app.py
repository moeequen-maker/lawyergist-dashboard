from __future__ import annotations

import csv
import io
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from twilio.rest import Client as TwilioClient
from twilio.twiml.messaging_response import MessagingResponse
from twilio.twiml.voice_response import Gather, VoiceResponse

try:
    from openai import OpenAI
except Exception:
    OpenAI = None

load_dotenv()


def env(name: str, default: Optional[str] = None) -> str:
    value = os.getenv(name, default)
    return value or ""


APP_BASE_URL = env("APP_BASE_URL", "http://localhost:8000")
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN")
TWILIO_FROM_NUMBER = env("TWILIO_FROM_NUMBER")
TWILIO_STATUS_CALLBACK_URL = env("TWILIO_STATUS_CALLBACK_URL", f"{APP_BASE_URL}/twilio/status")
OPENAI_API_KEY = env("OPENAI_API_KEY")
OPENAI_MODEL = env("OPENAI_MODEL", "gpt-5-mini")
CLAIM_URL = env("CLAIM_URL", "https://lawyergist.com/claim")
PREMIUM_URL = env("PREMIUM_URL", "https://lawyergist.com/get-verified")
AUDIT_URL = env("AUDIT_URL", "https://lawyergist.com/book-audit")
COMPANY_NAME = env("COMPANY_NAME", "LawyerGist")
AGENT_NAME = env("AGENT_NAME", "Hishaam")
DATABASE_PATH = env("DATABASE_PATH", "./lawyergist_bot.db")
ADMIN_TOKEN = env("ADMIN_TOKEN")

app = FastAPI(title="LawyerGist Pro Dashboard", version="3.0.0")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


class ConsentStatus(str, Enum):
    unknown = "unknown"
    opted_in = "opted_in"
    opted_out = "opted_out"
    manual_ok = "manual_ok"


class LeadCreate(BaseModel):
    first_name: str = ""
    last_name: str = ""
    firm_name: str = ""
    practice_area: str = ""
    city: str = ""
    state: str = ""
    phone: str
    email: str = ""
    profile_url: str = ""
    claim_url: str = ""
    source: str = "manual"
    consent_status: ConsentStatus = ConsentStatus.unknown
    dnc: bool = False
    claimed: bool = False
    premium_interest: bool = False
    notes: str = ""


class SmsRequest(BaseModel):
    lead_id: int
    body: Optional[str] = None
    personalize_with_ai: bool = True
    mode: str = "claim"


class CallRequest(BaseModel):
    lead_id: int


class OutreachRequest(BaseModel):
    lead_ids: list[int] = Field(default_factory=list)
    personalize_with_ai: bool = True
    mode: str = "claim"


STOP_WORDS = {"stop", "unsubscribe", "cancel", "end", "quit"}
YES_WORDS = {"yes", "y", "ok", "okay", "sure", "send", "link"}
NO_WORDS = {"no", "n", "not interested", "remove"}


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()



def maybe_require_admin(admin_token: Optional[str] = None, x_admin_token: Optional[str] = None) -> None:
    if not ADMIN_TOKEN:
        return
    supplied = admin_token or x_admin_token or ""
    if supplied != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid admin token")



def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if phone.startswith("+"):
        return phone
    return "+" + digits if digits else phone



def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn



def init_db() -> None:
    with closing(get_db()) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                first_name TEXT,
                last_name TEXT,
                firm_name TEXT,
                practice_area TEXT,
                city TEXT,
                state TEXT,
                phone TEXT UNIQUE,
                email TEXT,
                profile_url TEXT,
                claim_url TEXT,
                source TEXT,
                consent_status TEXT DEFAULT 'unknown',
                dnc INTEGER DEFAULT 0,
                claimed INTEGER DEFAULT 0,
                premium_interest INTEGER DEFAULT 0,
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS message_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                channel TEXT NOT NULL,
                direction TEXT NOT NULL,
                body TEXT,
                provider_sid TEXT,
                status TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id)
            );

            CREATE TABLE IF NOT EXISTS call_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                provider_sid TEXT,
                status TEXT,
                disposition TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (lead_id) REFERENCES leads(id)
            );
            """
        )
        conn.commit()


@app.on_event("startup")
def startup() -> None:
    init_db()



def twilio_client() -> TwilioClient:
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER):
        raise HTTPException(status_code=500, detail="Twilio environment variables not configured")
    return TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)



def openai_client() -> Optional[OpenAI]:
    if not OPENAI_API_KEY or OpenAI is None:
        return None
    return OpenAI(api_key=OPENAI_API_KEY)



def fetchone(query: str, params: tuple = ()):
    with closing(get_db()) as conn:
        return conn.execute(query, params).fetchone()



def fetchall(query: str, params: tuple = ()):
    with closing(get_db()) as conn:
        return conn.execute(query, params).fetchall()



def execute(query: str, params: tuple = ()) -> int:
    with closing(get_db()) as conn:
        cur = conn.execute(query, params)
        conn.commit()
        return cur.lastrowid



def get_lead(lead_id: int):
    row = fetchone("SELECT * FROM leads WHERE id = ?", (lead_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Lead not found")
    return row



def get_lead_by_phone(phone: str):
    return fetchone("SELECT * FROM leads WHERE phone = ?", (normalize_phone(phone),))



def log_message(lead_id: Optional[int], channel: str, direction: str, body: str, provider_sid: str = "", status: str = "") -> None:
    execute(
        "INSERT INTO message_logs (lead_id, channel, direction, body, provider_sid, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (lead_id, channel, direction, body, provider_sid, status, utcnow_iso()),
    )



def log_call(lead_id: Optional[int], provider_sid: str, status: str, disposition: str = "") -> None:
    now = utcnow_iso()
    existing = fetchone("SELECT id FROM call_logs WHERE provider_sid = ?", (provider_sid,))
    if existing:
        execute(
            "UPDATE call_logs SET status = ?, disposition = ?, updated_at = ? WHERE provider_sid = ?",
            (status, disposition, now, provider_sid),
        )
    else:
        execute(
            "INSERT INTO call_logs (lead_id, provider_sid, status, disposition, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (lead_id, provider_sid, status, disposition, now, now),
        )



def claim_link_for(lead) -> str:
    return (lead["claim_url"] or "").strip() or CLAIM_URL



def compose_claim_sms(lead) -> str:
    first_name = lead["first_name"] or "there"
    return (
        f"Hi {first_name}, this is {AGENT_NAME} from {COMPANY_NAME}. "
        f"Your lawyer profile is already listed in our directory — you just need to claim it. "
        f"Takes about 30 seconds: {claim_link_for(lead)} Reply STOP to opt out."
    )



def compose_premium_sms(lead) -> str:
    first_name = lead["first_name"] or "there"
    return (
        f"Hi {first_name}, {AGENT_NAME} from {COMPANY_NAME}. Verified Premium profiles appear first and usually get more inquiries. "
        f"Upgrade here: {PREMIUM_URL} Reply STOP to opt out."
    )



def compose_audit_sms(lead) -> str:
    first_name = lead["first_name"] or "there"
    return (
        f"Hi {first_name}, {AGENT_NAME} from {COMPANY_NAME}. We help firms generate qualified inbound clients via Google Ads + SEO. "
        f"Open to a quick audit? {AUDIT_URL} Reply STOP to opt out."
    )



def ai_personalize_message(lead, mode: str, default_body: str) -> str:
    client = openai_client()
    if client is None:
        return default_body

    prompt = f"""
Write one SMS for LawyerGist.
Keep it under 320 characters.
Tone: concise, professional, permission-based.
Do not make legal-service guarantees.
Always include: Reply STOP to opt out.

Lead:
First name: {lead['first_name']}
Firm: {lead['firm_name']}
Practice area: {lead['practice_area']}
City: {lead['city']}
State: {lead['state']}
Mode: {mode}
Claim link: {claim_link_for(lead)}
Base draft: {default_body}

Return only the final SMS.
""".strip()

    try:
        resp = client.responses.create(model=OPENAI_MODEL, input=prompt, max_output_tokens=180)
        text = getattr(resp, "output_text", "").strip()
        return text or default_body
    except Exception:
        return default_body



def sms_body_for_mode(lead, mode: str, personalize: bool = True) -> str:
    body = {
        "claim": compose_claim_sms,
        "premium": compose_premium_sms,
        "audit": compose_audit_sms,
    }.get(mode, compose_claim_sms)(lead)
    return ai_personalize_message(lead, mode, body) if personalize else body



def send_sms_to_lead(lead, body: str) -> dict[str, Any]:
    client = twilio_client()
    message = client.messages.create(
        to=lead["phone"],
        from_=TWILIO_FROM_NUMBER,
        body=body,
        status_callback=TWILIO_STATUS_CALLBACK_URL,
    )
    log_message(lead["id"], "sms", "outbound", body, provider_sid=message.sid, status=getattr(message, "status", "queued"))
    return {"sid": message.sid, "status": getattr(message, "status", "queued")}



def send_claim_link_sms(lead) -> dict[str, Any]:
    return send_sms_to_lead(lead, f"Here’s your LawyerGist claim link: {claim_link_for(lead)} — {AGENT_NAME}")



def start_outbound_call(lead) -> dict[str, Any]:
    client = twilio_client()
    url = f"{APP_BASE_URL}/twilio/voice/outbound?lead_id={lead['id']}"
    call = client.calls.create(
        to=lead["phone"],
        from_=TWILIO_FROM_NUMBER,
        url=url,
        method="POST",
        status_callback=TWILIO_STATUS_CALLBACK_URL,
        status_callback_method="POST",
    )
    log_call(lead["id"], call.sid, getattr(call, "status", "queued"))
    return {"sid": call.sid, "status": getattr(call, "status", "queued")}



def dashboard_summary() -> dict[str, Any]:
    total = fetchone("SELECT COUNT(*) AS c FROM leads")["c"]
    claimed = fetchone("SELECT COUNT(*) AS c FROM leads WHERE claimed = 1")["c"]
    premium = fetchone("SELECT COUNT(*) AS c FROM leads WHERE premium_interest = 1")["c"]
    opted_out = fetchone("SELECT COUNT(*) AS c FROM leads WHERE dnc = 1 OR consent_status = 'opted_out'")["c"]
    sms_sent = fetchone("SELECT COUNT(*) AS c FROM message_logs WHERE channel = 'sms' AND direction = 'outbound'")["c"]
    sms_replies = fetchone("SELECT COUNT(*) AS c FROM message_logs WHERE channel = 'sms' AND direction = 'inbound'")["c"]
    calls = fetchone("SELECT COUNT(*) AS c FROM call_logs")["c"]
    claim_rate = round((claimed / total) * 100, 1) if total else 0
    return {
        "total": total,
        "claimed": claimed,
        "claim_rate": claim_rate,
        "premium": premium,
        "opted_out": opted_out,
        "sms_sent": sms_sent,
        "sms_replies": sms_replies,
        "calls": calls,
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request, admin_token: Optional[str] = Query(default=None), q: str = "", status: str = "all"):
    maybe_require_admin(admin_token)
    summary = dashboard_summary()
    where = []
    params: list[Any] = []

    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(first_name LIKE ? OR last_name LIKE ? OR firm_name LIKE ? OR practice_area LIKE ? OR city LIKE ? OR phone LIKE ?)")
        params.extend([like, like, like, like, like, like])

    if status == "claimed":
        where.append("claimed = 1")
    elif status == "unclaimed":
        where.append("claimed = 0")
    elif status == "dnc":
        where.append("dnc = 1 OR consent_status = 'opted_out'")
    elif status == "premium":
        where.append("premium_interest = 1")

    query = "SELECT * FROM leads"
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY id DESC LIMIT 300"
    leads = fetchall(query, tuple(params))
    messages = fetchall("SELECT * FROM message_logs ORDER BY id DESC LIMIT 20")
    calls = fetchall("SELECT * FROM call_logs ORDER BY id DESC LIMIT 20")
    scripts = {
        "claim": f"Hi [First Name], this is {AGENT_NAME} from {COMPANY_NAME}. Your lawyer profile is already listed in our directory — you just need to claim it. Takes about 30 seconds: {CLAIM_URL} Reply STOP to opt out.",
        "premium": f"Hi [First Name], {AGENT_NAME} from {COMPANY_NAME}. Verified Premium profiles appear first and usually get more inquiries. Upgrade here: {PREMIUM_URL} Reply STOP to opt out.",
        "audit": f"Hi [First Name], {AGENT_NAME} from {COMPANY_NAME}. We help firms generate qualified inbound clients via Google Ads + SEO. Open to a quick audit? {AUDIT_URL} Reply STOP to opt out.",
    }
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "admin_token": admin_token or "",
            "summary": summary,
            "leads": leads,
            "messages": messages,
            "calls": calls,
            "q": q,
            "status": status,
            "scripts": scripts,
            "company_name": COMPANY_NAME,
            "agent_name": AGENT_NAME,
            "claim_url": CLAIM_URL,
            "premium_url": PREMIUM_URL,
            "audit_url": AUDIT_URL,
        },
    )


@app.get("/api/summary")
def api_summary(admin_token: Optional[str] = Query(default=None), x_admin_token: Optional[str] = Header(default=None)):
    maybe_require_admin(admin_token, x_admin_token)
    return dashboard_summary()


@app.post("/api/leads")
def api_create_lead(payload: LeadCreate, admin_token: Optional[str] = Query(default=None), x_admin_token: Optional[str] = Header(default=None)):
    maybe_require_admin(admin_token, x_admin_token)
    phone = normalize_phone(payload.phone)
    now = utcnow_iso()
    try:
        lead_id = execute(
            """
            INSERT INTO leads (
                first_name, last_name, firm_name, practice_area, city, state,
                phone, email, profile_url, claim_url, source, consent_status,
                dnc, claimed, premium_interest, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.first_name, payload.last_name, payload.firm_name, payload.practice_area,
                payload.city, payload.state, phone, payload.email, payload.profile_url,
                payload.claim_url, payload.source, payload.consent_status.value, int(payload.dnc),
                int(payload.claimed), int(payload.premium_interest), payload.notes, now, now,
            ),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Lead with this phone already exists")
    return {"ok": True, "lead_id": lead_id}


@app.post("/leads/create")
def form_create_lead(
    admin_token: str = Form(default=""),
    first_name: str = Form(default=""),
    last_name: str = Form(default=""),
    firm_name: str = Form(default=""),
    practice_area: str = Form(default=""),
    city: str = Form(default=""),
    state: str = Form(default=""),
    phone: str = Form(...),
    email: str = Form(default=""),
    claim_url: str = Form(default=""),
    notes: str = Form(default=""),
):
    maybe_require_admin(admin_token)
    api_create_lead(
        LeadCreate(
            first_name=first_name,
            last_name=last_name,
            firm_name=firm_name,
            practice_area=practice_area,
            city=city,
            state=state,
            phone=phone,
            email=email,
            claim_url=claim_url,
            notes=notes,
        ),
        admin_token=admin_token,
    )
    return RedirectResponse(url=f"/?admin_token={admin_token}", status_code=303)


@app.post("/leads/import-csv")
async def import_csv(file: UploadFile = File(...), admin_token: str = Form(default="")):
    maybe_require_admin(admin_token)
    raw = await file.read()
    text = raw.decode("utf-8")
    reader = csv.DictReader(io.StringIO(text))
    created = 0
    skipped = 0
    for row in reader:
        phone = normalize_phone(row.get("phone", ""))
        if not phone:
            skipped += 1
            continue
        try:
            execute(
                """
                INSERT INTO leads (
                    first_name, last_name, firm_name, practice_area, city, state,
                    phone, email, profile_url, claim_url, source, consent_status,
                    dnc, claimed, premium_interest, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row.get("first_name", ""), row.get("last_name", ""), row.get("firm_name", ""),
                    row.get("practice_area", ""), row.get("city", ""), row.get("state", ""),
                    phone, row.get("email", ""), row.get("profile_url", ""), row.get("claim_url", ""),
                    row.get("source", "csv"), row.get("consent_status", "unknown"),
                    int(str(row.get("dnc", "0")).strip().lower() in {"1", "true", "yes"}),
                    int(str(row.get("claimed", "0")).strip().lower() in {"1", "true", "yes"}),
                    int(str(row.get("premium_interest", "0")).strip().lower() in {"1", "true", "yes"}),
                    row.get("notes", ""), utcnow_iso(), utcnow_iso(),
                ),
            )
            created += 1
        except sqlite3.IntegrityError:
            skipped += 1
    return RedirectResponse(url=f"/?admin_token={admin_token}&imported={created}&skipped={skipped}", status_code=303)


@app.post("/api/sms/send")
def api_send_sms(payload: SmsRequest, admin_token: Optional[str] = Query(default=None), x_admin_token: Optional[str] = Header(default=None)):
    maybe_require_admin(admin_token, x_admin_token)
    lead = get_lead(payload.lead_id)
    if lead["dnc"] or lead["consent_status"] == ConsentStatus.opted_out.value:
        raise HTTPException(status_code=400, detail="Lead is opted out / DNC")
    body = payload.body or sms_body_for_mode(lead, payload.mode, payload.personalize_with_ai)
    result = send_sms_to_lead(lead, body)
    return {"ok": True, **result, "body": body}


@app.post("/campaign/send")
def form_campaign_send(
    admin_token: str = Form(default=""),
    lead_ids: str = Form(default=""),
    mode: str = Form(default="claim"),
    personalize_with_ai: str = Form(default="false"),
):
    maybe_require_admin(admin_token)
    ids = [int(x.strip()) for x in lead_ids.split(",") if x.strip().isdigit()]
    for lead_id in ids:
        lead = get_lead(lead_id)
        if lead["dnc"] or lead["consent_status"] == ConsentStatus.opted_out.value:
            continue
        body = sms_body_for_mode(lead, mode, personalize_with_ai.lower() == "true")
        send_sms_to_lead(lead, body)
    return RedirectResponse(url=f"/?admin_token={admin_token}", status_code=303)


@app.post("/api/calls/start")
def api_call_start(payload: CallRequest, admin_token: Optional[str] = Query(default=None), x_admin_token: Optional[str] = Header(default=None)):
    maybe_require_admin(admin_token, x_admin_token)
    lead = get_lead(payload.lead_id)
    if lead["dnc"]:
        raise HTTPException(status_code=400, detail="Lead is DNC")
    result = start_outbound_call(lead)
    return {"ok": True, **result}


@app.post("/leads/{lead_id}/mark-claimed")
def mark_claimed(lead_id: int, admin_token: str = Form(default="")):
    maybe_require_admin(admin_token)
    get_lead(lead_id)
    execute("UPDATE leads SET claimed = 1, updated_at = ? WHERE id = ?", (utcnow_iso(), lead_id))
    return RedirectResponse(url=f"/?admin_token={admin_token}", status_code=303)


@app.post("/leads/{lead_id}/toggle-dnc")
def toggle_dnc(lead_id: int, admin_token: str = Form(default="")):
    maybe_require_admin(admin_token)
    lead = get_lead(lead_id)
    new_dnc = 0 if lead["dnc"] else 1
    consent = ConsentStatus.opted_out.value if new_dnc else ConsentStatus.manual_ok.value
    execute("UPDATE leads SET dnc = ?, consent_status = ?, updated_at = ? WHERE id = ?", (new_dnc, consent, utcnow_iso(), lead_id))
    return RedirectResponse(url=f"/?admin_token={admin_token}", status_code=303)


@app.post("/leads/{lead_id}/send-sms")
def form_send_sms(lead_id: int, admin_token: str = Form(default=""), mode: str = Form(default="claim")):
    maybe_require_admin(admin_token)
    api_send_sms(SmsRequest(lead_id=lead_id, mode=mode, personalize_with_ai=False), admin_token=admin_token)
    return RedirectResponse(url=f"/?admin_token={admin_token}", status_code=303)


@app.post("/leads/{lead_id}/call")
def form_call_lead(lead_id: int, admin_token: str = Form(default="")):
    maybe_require_admin(admin_token)
    api_call_start(CallRequest(lead_id=lead_id), admin_token=admin_token)
    return RedirectResponse(url=f"/?admin_token={admin_token}", status_code=303)


@app.post("/twilio/voice/outbound")
def twilio_voice_outbound(lead_id: int):
    lead = get_lead(lead_id)
    vr = VoiceResponse()
    gather = Gather(
        input="speech dtmf",
        timeout=4,
        num_digits=1,
        action=f"/twilio/voice/gather?lead_id={lead['id']}",
        method="POST",
        speech_timeout="auto",
    )
    gather.say(
        f"Hi {lead['first_name'] or ''}, this is {AGENT_NAME} with {COMPANY_NAME}. "
        f"Quick question — did you already claim your {COMPANY_NAME} profile, or not yet?"
    )
    gather.say("Press 1 if not yet. Press 2 if already claimed. Or just say yes, no, or send link.")
    vr.append(gather)
    vr.say("I’ll text you the link now. Thank you.")
    vr.hangup()
    return Response(content=str(vr), media_type="application/xml")


@app.post("/twilio/voice/gather")
def twilio_voice_gather(lead_id: int, Digits: str = Form(default=""), SpeechResult: str = Form(default="")):
    lead = get_lead(lead_id)
    answer = (SpeechResult or Digits or "").strip().lower()
    vr = VoiceResponse()

    if Digits == "1" or any(word in answer for word in ["not yet", "no", "send link", "link"]):
        try:
            send_claim_link_sms(lead)
        except Exception:
            pass
        vr.say("Perfect. I just texted your claim link. It takes about thirty seconds. Have a great day.")
        vr.hangup()
        return Response(content=str(vr), media_type="application/xml")

    if Digits == "2" or "already" in answer or "claimed" in answer:
        execute("UPDATE leads SET claimed = 1, updated_at = ? WHERE id = ?", (utcnow_iso(), lead_id))
        vr.say("Perfect. If you want, reply to the text message and I can send verified premium options. Thank you.")
        vr.hangup()
        return Response(content=str(vr), media_type="application/xml")

    try:
        send_claim_link_sms(lead)
    except Exception:
        pass
    vr.say("No problem. I just texted your link. Thank you.")
    vr.hangup()
    return Response(content=str(vr), media_type="application/xml")


@app.post("/twilio/voice/incoming")
def twilio_voice_incoming():
    vr = VoiceResponse()
    vr.say(f"Thank you for calling {COMPANY_NAME}. Please text this number with the word LINK, and we will send your lawyer profile claim link.")
    vr.hangup()
    return Response(content=str(vr), media_type="application/xml")


@app.post("/twilio/sms/incoming")
def twilio_sms_incoming(From: str = Form(default=""), Body: str = Form(default=""), MessageSid: str = Form(default="")):
    from_phone = normalize_phone(From)
    body = (Body or "").strip()
    lowered = body.lower()
    lead = get_lead_by_phone(from_phone)
    lead_id = lead["id"] if lead else None
    log_message(lead_id, "sms", "inbound", body, provider_sid=MessageSid, status="received")

    mr = MessagingResponse()

    if lowered in STOP_WORDS:
        if lead:
            execute("UPDATE leads SET dnc = 1, consent_status = ?, updated_at = ? WHERE id = ?", (ConsentStatus.opted_out.value, utcnow_iso(), lead["id"]))
        mr.message("You’ve been opted out and will receive no further messages. Reply START to opt back in.")
        return Response(content=str(mr), media_type="application/xml")

    if lowered == "start":
        if lead:
            execute("UPDATE leads SET dnc = 0, consent_status = ?, updated_at = ? WHERE id = ?", (ConsentStatus.opted_in.value, utcnow_iso(), lead["id"]))
        mr.message(f"You’re opted back in. Reply LINK for your {COMPANY_NAME} claim link.")
        return Response(content=str(mr), media_type="application/xml")

    if lead is None:
        mr.message("Thanks for your message. Please reply with your full name and firm name, and we’ll help you.")
        return Response(content=str(mr), media_type="application/xml")

    if lowered in YES_WORDS or "link" in lowered or "claim" in lowered:
        mr.message(f"Here’s your {COMPANY_NAME} claim link: {claim_link_for(lead)}")
        return Response(content=str(mr), media_type="application/xml")

    if lowered in NO_WORDS:
        mr.message("Understood. We’ll pause here. Reply LINK any time if you want your claim link.")
        return Response(content=str(mr), media_type="application/xml")

    if "premium" in lowered or "verified" in lowered or "upgrade" in lowered:
        execute("UPDATE leads SET premium_interest = 1, updated_at = ? WHERE id = ?", (utcnow_iso(), lead["id"]))
        mr.message(f"Upgrade options: {PREMIUM_URL}")
        return Response(content=str(mr), media_type="application/xml")

    mr.message(f"Thanks — reply LINK for your claim link, PREMIUM for upgrade info, or STOP to opt out.")
    return Response(content=str(mr), media_type="application/xml")


@app.post("/twilio/status")
async def twilio_status(request: Request):
    form = await request.form()
    sid = str(form.get("MessageSid") or form.get("CallSid") or "")
    status = str(form.get("MessageStatus") or form.get("CallStatus") or "")
    direction = "sms" if form.get("MessageSid") else "call"

    if direction == "sms":
        existing = fetchone("SELECT id, lead_id, body FROM message_logs WHERE provider_sid = ? ORDER BY id DESC LIMIT 1", (sid,))
        if existing:
            execute("UPDATE message_logs SET status = ? WHERE id = ?", (status, existing["id"]))
        else:
            log_message(None, "sms", "outbound", "", provider_sid=sid, status=status)
    else:
        existing = fetchone("SELECT lead_id FROM call_logs WHERE provider_sid = ?", (sid,))
        log_call(existing["lead_id"] if existing else None, sid, status)
    return JSONResponse({"ok": True})
