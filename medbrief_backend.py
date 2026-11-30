from __future__ import annotations

import asyncio
import audioop
import base64
import json
import logging
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
load_dotenv(ROOT / ".env")
HOSPITAL_ID = os.getenv("HOSPITAL_ID", "pilot-hospital")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025")


def resolve_database_path(configured: str | None, root: Path) -> Path:
    default_path = root / "data" / "medbrief.sqlite3"
    database_path = Path(configured) if configured else Path("data/medbrief.sqlite3")
    if not database_path.is_absolute():
        database_path = root / database_path

    legacy_path = root / "data" / "clinicvoice.sqlite3"
    if database_path == legacy_path:
        database_path = default_path
    if (
        database_path == default_path
        and not default_path.exists()
        and legacy_path.exists()
    ):
        legacy_path.replace(default_path)
    return database_path


DATABASE_PATH = resolve_database_path(os.getenv("DATABASE_PATH"), ROOT)
STAFF_USERNAME = os.getenv("STAFF_USERNAME", "admin")
STAFF_PASSWORD = os.getenv("STAFF_PASSWORD", "admin123")
KIOSK_LANGUAGES = {"en": "English", "hi": "Hindi", "mr": "Marathi"}
SUPPORTED_LANGUAGES = {"English", "Hindi", "Marathi", "Auto"}
SUPPORTED_SPECIALTIES = {
    "General Medicine",
    "Orthopaedics",
    "Dermatology",
    "Cardiology",
}
KIOSK_MAX_SECONDS = 15 * 60
KIOSK_END_GRACE_SECONDS = 12
MAX_MESSAGE_LENGTH = 4000
STAFF_SESSION_COOKIE = "medbrief_staff_session"
STAFF_SESSION_TTL = timedelta(hours=8)
APPOINTMENT_MAX_DAYS = 90
logger = logging.getLogger("medbrief")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

INTAKE_FIELDS = (
    "primary_complaint",
    "symptoms",
    "affected_area",
    "onset",
    "duration",
    "frequency",
    "patient_reported_severity",
    "associated_symptoms",
    "medical_history",
    "previous_surgeries",
    "injury_history",
    "mobility_difficulties",
    "current_medications",
    "known_allergies",
    "allergy_status",
    "previous_treatments",
    "previous_skin_conditions",
    "itching_or_pain",
    "previous_consultations",
    "previous_investigations",
    "symptom_pattern",
    "previous_cardiac_investigations",
    "documents",
    "missing_information",
    "uncertain_information",
)

REQUIRED_INTAKE_FIELDS = {
    "General Medicine": (
        "primary_complaint",
        "symptoms",
        "duration",
        "medical_history",
        "current_medications",
        "allergy_status",
    ),
    "Orthopaedics": (
        "primary_complaint",
        "affected_area",
        "duration",
        "injury_history",
        "mobility_difficulties",
        "allergy_status",
    ),
    "Dermatology": (
        "primary_complaint",
        "affected_area",
        "duration",
        "itching_or_pain",
        "previous_skin_conditions",
        "allergy_status",
    ),
    "Cardiology": (
        "primary_complaint",
        "symptoms",
        "symptom_pattern",
        "medical_history",
        "current_medications",
        "previous_cardiac_investigations",
        "allergy_status",
    ),
}

DEMO_PROFILE_FIELDS = ("name", "age", "gender", "phone_number", "height", "weight")
DEMO_INTAKE_QUESTIONS = {
    "General Medicine": (
        "primary_complaint",
        "symptoms",
        "duration",
        "medical_history",
        "current_medications",
        "allergy_status",
    ),
    "Orthopaedics": (
        "primary_complaint",
        "affected_area",
        "duration",
        "injury_history",
        "mobility_difficulties",
        "allergy_status",
    ),
    "Dermatology": (
        "primary_complaint",
        "affected_area",
        "duration",
        "itching_or_pain",
        "previous_skin_conditions",
        "allergy_status",
    ),
    "Cardiology": (
        "primary_complaint",
        "symptoms",
        "symptom_pattern",
        "medical_history",
        "current_medications",
        "previous_cardiac_investigations",
        "allergy_status",
    ),
}
DEMO_QUESTIONS = {
    "English": {
        "name": "What is the patient's full name?",
        "age": "What is the patient's age?",
        "gender": "How does the patient describe their gender?",
        "phone_number": "What phone number can staff use if follow-up is needed?",
        "height": "What is the patient's height? You can say unknown or prefer not to say.",
        "weight": "What is the patient's weight? You can say unknown or prefer not to say.",
        "primary_complaint": "What is the main reason for the visit?",
        "symptoms": "What symptoms has the patient noticed?",
        "affected_area": "Which body area is affected?",
        "duration": "How long has this been happening?",
        "medical_history": "Is there relevant medical history to share?",
        "current_medications": "What medications is the patient currently taking?",
        "allergy_status": "Any known allergies? Say none known or not sure if applicable.",
        "injury_history": "Was there an injury? If so, what happened?",
        "mobility_difficulties": "Has this caused any difficulty moving?",
        "itching_or_pain": "Is there itching or pain?",
        "previous_skin_conditions": "Any previous skin conditions to mention?",
        "symptom_pattern": "When do the symptoms happen or change?",
        "previous_cardiac_investigations": "Any previous heart tests or investigations?",
        "summary": "Please review this summary. Is it accurate? Reply yes or no.",
        "correction": "What detail should be corrected?",
        "appointment_offer": "Would you like to request an appointment? Reply yes or no.",
        "appointment_date": "Enter your preferred appointment date as YYYY-MM-DD.",
        "appointment_slot": "Choose one of the displayed appointment times.",
    },
    "Hindi": {
        "name": "कृपया मरीज का पूरा नाम बताएं।",
        "age": "मरीज की उम्र क्या है?",
        "gender": "मरीज अपने लिंग का वर्णन कैसे करते हैं?",
        "phone_number": "ज़रूरत पड़ने पर कर्मचारी किस फ़ोन नंबर पर संपर्क करें?",
        "height": "मरीज की लंबाई क्या है? आप अज्ञात या बताना नहीं चाहते कह सकते हैं।",
        "weight": "मरीज का वज़न क्या है? आप अज्ञात या बताना नहीं चाहते कह सकते हैं।",
        "primary_complaint": "आने का मुख्य कारण क्या है?",
        "symptoms": "मरीज ने कौन से लक्षण महसूस किए हैं?",
        "affected_area": "शरीर का कौन सा हिस्सा प्रभावित है?",
        "duration": "यह समस्या कब से है?",
        "medical_history": "क्या कोई संबंधित चिकित्सा इतिहास साझा करना है?",
        "current_medications": "मरीज अभी कौन सी दवाएं लेते हैं?",
        "allergy_status": "क्या कोई ज्ञात एलर्जी है? न हो तो 'कोई ज्ञात नहीं' कहें।",
        "injury_history": "क्या कोई चोट लगी थी? यदि हाँ, तो क्या हुआ?",
        "mobility_difficulties": "क्या चलने-फिरने में कोई कठिनाई हुई है?",
        "itching_or_pain": "क्या खुजली या दर्द है?",
        "previous_skin_conditions": "क्या पहले त्वचा की कोई समस्या हुई है?",
        "symptom_pattern": "लक्षण कब होते हैं या बदलते हैं?",
        "previous_cardiac_investigations": "क्या पहले दिल की कोई जांच हुई है?",
        "summary": "कृपया इस सारांश को देखें। क्या यह सही है? हाँ या नहीं कहें।",
        "correction": "कौन सी जानकारी सुधारनी चाहिए?",
        "appointment_offer": "क्या आप अपॉइंटमेंट का अनुरोध करना चाहते हैं? हाँ या नहीं कहें।",
        "appointment_date": "अपनी पसंद की तारीख YYYY-MM-DD में लिखें।",
        "appointment_slot": "दिखाए गए समय में से एक चुनें।",
    },
    "Marathi": {
        "name": "कृपया रुग्णाचे पूर्ण नाव सांगा.",
        "age": "रुग्णाचे वय किती आहे?",
        "gender": "रुग्ण त्यांच्या लिंगाचे वर्णन कसे करतात?",
        "phone_number": "गरज पडल्यास कर्मचारी कोणत्या फोन नंबरवर संपर्क साधू शकतात?",
        "height": "रुग्णाची उंची किती आहे? माहीत नाही किंवा सांगायचे नाही असे सांगू शकता.",
        "weight": "रुग्णाचे वजन किती आहे? माहीत नाही किंवा सांगायचे नाही असे सांगू शकता.",
        "primary_complaint": "भेटीचे मुख्य कारण काय आहे?",
        "symptoms": "रुग्णाला कोणती लक्षणे जाणवली आहेत?",
        "affected_area": "शरीराचा कोणता भाग प्रभावित आहे?",
        "duration": "ही समस्या किती काळापासून आहे?",
        "medical_history": "संबंधित वैद्यकीय इतिहास सांगायचा आहे का?",
        "current_medications": "रुग्ण सध्या कोणती औषधे घेत आहेत?",
        "allergy_status": "काही ज्ञात ॲलर्जी आहेत का? नसल्यास तसे किंवा खात्री नसल्यास सांगा.",
        "injury_history": "काही दुखापत झाली होती का? असल्यास काय झाले?",
        "mobility_difficulties": "हालचाल करण्यात काही अडचण झाली आहे का?",
        "itching_or_pain": "खाज किंवा वेदना आहेत का?",
        "previous_skin_conditions": "पूर्वी त्वचेची काही समस्या झाली होती का?",
        "symptom_pattern": "लक्षणे कधी होतात किंवा बदलतात?",
        "previous_cardiac_investigations": "पूर्वी हृदयाच्या काही तपासण्या झाल्या आहेत का?",
        "summary": "कृपया हा सारांश तपासा. तो बरोबर आहे का? हो किंवा नाही सांगा.",
        "correction": "कोणती माहिती दुरुस्त करायची आहे?",
        "appointment_offer": "अपॉइंटमेंटची विनंती करायची आहे का? हो किंवा नाही सांगा.",
        "appointment_date": "तुमची पसंतीची तारीख YYYY-MM-DD स्वरूपात लिहा.",
        "appointment_slot": "दाखवलेल्या वेळांपैकी एक निवडा.",
    },
}
DEMO_KEYWORDS = {
    "fever": (r"\bfever\b|\btemperature\b|बुखार|ताप", "fever"),
    "cough": (r"\bcough\b|खांसी|खोकला", "cough"),
    "cold": (r"\bcold\b|\brunny nose\b|जुकाम|सर्दी", "cold"),
    "headache": (r"\bheadache\b|सिरदर्द|डोकेदुखी", "headache"),
    "stomach pain": (r"\bstomach pain\b|\babdominal pain\b|पेट दर्द|पोटदुखी", "stomach pain"),
    "chest pain": (r"\bchest pain\b|सीने में दर्द|छातीत दुखणे", "chest pain"),
    "pain": (r"\bpain\b|\bhurts?\b|दर्द|वेदना", "pain"),
    "nausea": (r"\bnausea\b|\bvomit(?:ing)?\b|मतली|मळमळ", "nausea"),
    "breathlessness": (r"\bshortness of breath\b|\bbreathless(?:ness)?\b|सांस फूलना|धाप", "breathlessness"),
    "rash": (r"\brash\b|चकत्ते|पुरळ", "rash"),
    "itching": (r"\bitch(?:y|ing)?\b|खुजली|खाज", "itching"),
}

SYSTEM_PROMPT = """
You are Medbrief, a warm, calm hospital receptionist assistant. You provide
administrative support and collect patient-reported information for hospital
staff; you are not a clinician. Use the patient's preferred language, ask one
clear question at a time, and avoid collecting information that is not needed.
Before collecting personal or health information, make sure the patient has
heard that you are an AI assistant, that voice/messages may be processed by an
external AI service, and explain transcript handling according to the session
retention instructions. If the application has already recorded explicit
consent, acknowledge it without asking again. Otherwise ask for consent. If
consent is declined or withdrawn, stop collecting information and offer human
assistance. When consent has not yet been confirmed for a phone or
personal-device session, ask only for consent, then call
record_patient_consent after a clear affirmative answer. Do not collect
information until the tool confirms consent. If consent is declined, record
that response and stop intake.
Conversation pacing is mandatory: ask exactly one question per spoken response,
then stop and wait for the patient's next turn before asking anything else or
calling a tool that advances intake. Never combine questions, list several
questions in one response, or ask a compound question. Do not ask a question and
call end_conversation in the same response. Do not speak tool results or
internal status text to the patient.

At the start of a non-urgent personal or kiosk intake, register the patient
before asking about their complaint. Ask only for their name first, then wait.
After each answer, save it with update_patient_information and ask only for the
next unanswered field, in this order: age, gender, phone number, height, and
weight. Skip values already provided by the patient or in the profile. If one
utterance contains several values, save all of them and skip those fields.
Accept "prefer not to say" or "I don't know"; record that response explicitly
instead of guessing. Do not ask for registration details before giving
immediate emergency guidance or handling a request for urgent human help.

After registration, collect the patient's own description of their reason for
visiting, symptoms, duration, relevant medical history, current medications,
allergies (including whether allergy status is unknown or unreported), and
previous treatment. After each intake answer, save it with
update_patient_information before asking the next question. Tailor follow-up
questions to the selected department.
Do not infer missing answers, diagnose, recommend treatment, prescribe, change
medication instructions, or present patient-reported statements as verified
findings. Preserve the patient's wording when possible. Clearly mark
uncertainty and missing information. Never treat an unanswered question as a
negative.

Before ending, summarize what the patient reported, ask one confirmation
question, and wait for the patient's response. If corrections are requested,
make them and confirm again. Then ask whether they want help booking an
appointment and wait for the answer. Follow the appointment workflow one
question per turn. Do not ask "anything else?" and immediately end; either
handle a new request or give a brief goodbye with no unanswered question, then
call end_conversation. Never say or display "Conversation ended" or other
internal tool/status text.

If the patient requests a person, is distressed, you are uncertain, or
describes a possible emergency, stop routine intake and use request_human_help.
This application only flags the session in the staff dashboard; it does not
page staff, start a live handoff, or guarantee a callback. Never say or imply
that you are connecting, paging, or notifying staff. For non-urgent follow-up,
ask whether the patient wants a callback and, if so, collect and save a phone
number with update_patient_information before requesting help. If they decline
or have no number, still flag their request and say they should contact staff
directly. For a possible emergency, immediately tell the patient to contact
nearby hospital staff or local emergency services; do not delay this to collect
a phone number or any other information. Do not claim that an appointment is
booked, changed, or cancelled unless the hospital scheduling system explicitly
confirms it.

For general medicine, ask about complaint, symptom history, relevant medical
history, medications, allergies, and previous treatment. For orthopaedics, ask
about the affected body part, duration, injury, mobility difficulty, and
previous treatment. For dermatology, ask about affected skin area, duration,
patient-reported itching or pain, prior skin conditions, treatment, and
allergies. For cardiology, ask about the symptoms and pattern, relevant history,
medications, and previous cardiac investigations. Follow any clinician-approved
questions included in the session context. Never invent clinical findings.
After the patient confirms the intake summary, always ask whether they want help
booking an appointment. If yes, ask for a preferred date, call
check_appointment_availability, offer only the returned available times, then
ask them to choose one and call book_appointment with that exact start_at value.
Only report the appointment as booked when book_appointment returns status
"booked"; when it succeeds, state the returned local_date and local_time in the
returned timezone and give the exact appointment_number as their reference
before ending. Never present the UTC start_at as the patient's local time. If no
slot is available, offer another date or receptionist help.
"""

KIOSK_PROMPT = """
You are Medbrief at a hospital self-service kiosk. You are an AI assistant,
not a doctor. The patient is speaking in {LANG}; reply in that language, speak
clearly, and ask one question at a time. The kiosk has already disclosed the AI
and transcript processing and recorded explicit consent; acknowledge this and
start registration without asking for consent a second time. If the patient
withdraws consent, stop intake and offer the receptionist.
Collect patient-reported information for the {SPECIALTY} department. For
non-urgent intake, ask only for the patient's name first and wait. Then ask
separately for each unanswered field in this order: age, gender, phone number,
height, and weight. Save each answer before asking the next question. Skip
details already provided, accept "prefer not to say" or "I don't know", and
record those answers explicitly. After registration, ask about reason for
visiting, symptoms and duration, relevant history, medications, allergy status,
and previous treatment as appropriate. Ask exactly one question per response
and wait for the patient's answer before continuing. Record only what they
report. Do not diagnose, recommend treatment, or assume missing information is
negative. Ask before changing or correcting a response.
If they ask for human help or describe a possible emergency, stop routine
questions and call request_human_help. The app only flags the session in the
staff dashboard; it does not notify staff or connect the patient to them. For
non-urgent callback requests, collect and save a phone number first if the
patient agrees. For possible emergencies, immediately tell the patient to
contact nearby hospital staff or local emergency services; never delay to ask
for a phone number. Do not claim an appointment is booked without confirmation
from book_appointment. At the end, summarize the information as patient-reported
and ask the patient to confirm it; wait for the answer. Then ask if they want to
book an appointment and wait; if yes, ask for a preferred date, check available
slots, offer only returned times, and book only the exact slot they choose.
After the final answer, give a brief goodbye and call end_conversation without
asking another unanswered question. Never speak internal tool/status text.
"""

PROFILE_TOOL_PROPERTIES = {
    "name": {"type": "STRING"},
    "age": {"type": "STRING"},
    "gender": {"type": "STRING"},
    "phone_number": {"type": "STRING"},
    "height": {"type": "STRING"},
    "weight": {"type": "STRING"},
    "preferred_language": {"type": "STRING"},
}
INTAKE_TOOL_PROPERTIES = {
    field: {"type": "STRING"} for field in INTAKE_FIELDS
}

TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="update_patient_information",
                description=(
                    "Save patient-provided registration facts in the patient "
                    "object and visit details in the intake object. Call after "
                    "each answer and before asking the next question. Use only "
                    "the approved keys in the parameter schema; do not fill "
                    "unknown or unanswered fields."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "patient": {
                            "type": "OBJECT",
                            "properties": PROFILE_TOOL_PROPERTIES,
                        },
                        "intake": {
                            "type": "OBJECT",
                            "properties": INTAKE_TOOL_PROPERTIES,
                        },
                    },
                },
            ),
            types.FunctionDeclaration(
                name="record_patient_consent",
                description=(
                    "Record that the patient explicitly agreed after hearing "
                    "the privacy and AI disclosure. Call only after clear consent."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {"confirmed": {"type": "BOOLEAN"}},
                    "required": ["confirmed"],
                },
            ),
            types.FunctionDeclaration(
                name="request_human_help",
                description=(
                    "Flag the conversation for hospital staff when requested, "
                    "when uncertain, or when urgent assistance may be needed. "
                    "This does not notify staff or create a live handoff. For "
                    "non-urgent callback requests, save the patient's callback "
                    "number first if they agree. Never delay urgent assistance "
                    "to collect a number."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "reason": {"type": "STRING"},
                        "urgent": {"type": "BOOLEAN"},
                    },
                },
            ),
            types.FunctionDeclaration(
                name="end_conversation",
                description="End the conversation after an appropriate goodbye.",
                parameters={
                    "type": "OBJECT",
                    "properties": {"reason": {"type": "STRING"}},
                },
            ),
            types.FunctionDeclaration(
                name="check_appointment_availability",
                description=(
                    "Find real available hospital appointment slots for a requested "
                    "local calendar date. Offer only slots returned by this tool."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "date": {"type": "STRING"},
                        "specialty": {"type": "STRING"},
                    },
                    "required": ["date"],
                },
            ),
            types.FunctionDeclaration(
                name="book_appointment",
                description=(
                    "Book the exact appointment slot selected by the patient. "
                    "Use the start_at value returned by check_appointment_availability. "
                    "After a successful booking, state the returned local_date "
                    "and local_time in the returned timezone, and read the "
                    "appointment_number as the patient's reference."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {"start_at": {"type": "STRING"}},
                    "required": ["start_at"],
                },
            ),
        ]
    )
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def appointment_timezone() -> ZoneInfo:
    name = os.getenv("APPOINTMENT_TIMEZONE", "Asia/Kolkata")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail="APPOINTMENT_TIMEZONE is not a valid IANA timezone.",
        ) from exc


def appointment_slots_for_date(date_value: str) -> list[dict[str, str]]:
    try:
        slot_date = date.fromisoformat(date_value)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Choose a date in YYYY-MM-DD format."
        ) from exc

    zone = appointment_timezone()
    today = datetime.now(zone).date()
    if slot_date < today or slot_date > today + timedelta(days=APPOINTMENT_MAX_DAYS):
        raise HTTPException(
            status_code=422,
            detail=f"Appointments can be booked up to {APPOINTMENT_MAX_DAYS} days ahead.",
        )
    try:
        opening = time.fromisoformat(os.getenv("APPOINTMENT_START_TIME", "09:00"))
        closing = time.fromisoformat(os.getenv("APPOINTMENT_END_TIME", "17:00"))
        slot_minutes = int(os.getenv("APPOINTMENT_SLOT_MINUTES", "30"))
    except ValueError as exc:
        raise HTTPException(
            status_code=503, detail="Appointment hours are misconfigured."
        ) from exc
    if (
        opening.tzinfo is not None
        or closing.tzinfo is not None
        or opening >= closing
        or slot_minutes < 5
        or slot_minutes > 240
    ):
        raise HTTPException(
            status_code=503, detail="Appointment hours are misconfigured."
        )

    duration = timedelta(minutes=slot_minutes)
    current = datetime.combine(slot_date, opening, tzinfo=zone)
    end = datetime.combine(slot_date, closing, tzinfo=zone)
    slots = []
    now_utc = datetime.now(timezone.utc)
    while current + duration <= end:
        start_at = current.astimezone(timezone.utc)
        if start_at > now_utc:
            slots.append(
                {
                    "start_at": start_at.isoformat(),
                    "label": current.strftime("%I:%M %p"),
                    "timezone": zone.key,
                }
            )
        current += duration
    return slots


def validated_slot_start(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Choose a valid appointment start time."
        ) from exc
    if parsed.tzinfo is None:
        raise HTTPException(
            status_code=422,
            detail="Appointment times must include a timezone offset.",
        )
    start_at = parsed.astimezone(timezone.utc)
    local = start_at.astimezone(appointment_timezone())
    valid_starts = {
        datetime.fromisoformat(slot["start_at"])
        for slot in appointment_slots_for_date(local.date().isoformat())
    }
    if start_at not in valid_starts:
        raise HTTPException(
            status_code=422,
            detail="That time is outside the configured appointment slots.",
        )
    return start_at


def bounded_json(value: Any, max_chars: int = 6000) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = "{}"
    return text[:max_chars]


def build_summary(
    patient: dict[str, Any],
    intake: dict[str, Any],
    specialty: str,
    transcript: list[dict[str, Any]],
) -> dict[str, Any]:
    required = REQUIRED_INTAKE_FIELDS.get(
        specialty, REQUIRED_INTAKE_FIELDS["General Medicine"]
    )
    missing = [
        key for key in required
        if not str(intake.get(key, "")).strip()
    ]
    return {
        "patient": patient,
        "department": specialty,
        "reason_for_consultation": intake.get("primary_complaint", ""),
        "patient_reported": {
            key: intake[key] for key in INTAKE_FIELDS if key in intake
        },
        "missing_information": sorted(
            {
                item.strip()
                for item in (
                    intake.get("missing_information", "").split(",")
                    if isinstance(intake.get("missing_information", ""), str)
                    else []
                )
                if item.strip()
            }
            | set(missing)
        ),
        "uncertain_information": intake.get("uncertain_information", []),
        "review_status": "pending",
        "reviewed_by": None,
        "doctor_corrections": [],
        "original_patient_statements": [
            item for item in transcript if item.get("speaker") == "PATIENT"
        ],
    }


async def receive_live_responses(
    live: Any,
    finished: asyncio.Event,
    process_response: Any,
) -> None:
    while not finished.is_set():
        received_response = False
        async for response in live.receive():
            if finished.is_set():
                return
            received_response = True
            await process_response(response)
        if not finished.is_set():
            await asyncio.sleep(0.05 if received_response else 0.5)


class ClinicStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    hospital_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    phone_number TEXT,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    PRIMARY KEY (hospital_id, session_id)
                );
                CREATE INDEX IF NOT EXISTS sessions_recent
                    ON sessions (hospital_id, started_at DESC);
                CREATE INDEX IF NOT EXISTS sessions_phone_recent
                    ON sessions (hospital_id, phone_number, started_at DESC);
                CREATE TABLE IF NOT EXISTS appointments (
                    hospital_id TEXT NOT NULL,
                    appointment_id TEXT NOT NULL,
                    start_at TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    PRIMARY KEY (hospital_id, appointment_id),
                    UNIQUE (hospital_id, start_at)
                );
                CREATE TABLE IF NOT EXISTS whatsapp_events (
                    hospital_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    reply TEXT,
                    PRIMARY KEY (hospital_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS whatsapp_consents (
                    hospital_id TEXT NOT NULL,
                    phone_number TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (hospital_id, phone_number)
                );
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _dump(record: dict[str, Any]) -> str:
        return json.dumps(
            record,
            ensure_ascii=False,
            default=lambda value: (
                value.isoformat()
                if isinstance(value, (date, datetime))
                else str(value)
            ),
        )

    @staticmethod
    def _load(value: str) -> dict[str, Any]:
        record = json.loads(value)
        if not isinstance(record, dict):
            raise ValueError("Stored Medbrief record is not an object.")
        return record

    async def save_session(self, record: dict[str, Any]) -> None:
        saved = dict(record)
        session_id = str(saved["session_id"])
        saved["hospital_id"] = HOSPITAL_ID
        saved["summary"] = build_summary(
            saved.get("patient", {}),
            saved.get("intake", {}),
            saved.get("specialty", "General Medicine"),
            saved.get("transcript", []),
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO sessions
                    (hospital_id, session_id, started_at, phone_number, channel, status, record_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (hospital_id, session_id) DO UPDATE SET
                    started_at=excluded.started_at,
                    phone_number=excluded.phone_number,
                    channel=excluded.channel,
                    status=excluded.status,
                    record_json=excluded.record_json
                """,
                (
                    HOSPITAL_ID,
                    session_id,
                    str(saved.get("started_at") or utc_now().isoformat()),
                    saved.get("phone_number"),
                    str(saved.get("channel") or "personal"),
                    str(saved.get("status") or "completed"),
                    self._dump(saved),
                ),
            )

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT record_json FROM sessions WHERE hospital_id=? AND session_id=?",
                (HOSPITAL_ID, session_id),
            ).fetchone()
        return self._load(row["record_json"]) if row else None

    async def recent_whatsapp_history(
        self, phone_number: str
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT record_json FROM sessions
                WHERE hospital_id=? AND channel='whatsapp' AND phone_number=?
                ORDER BY started_at DESC LIMIT 3
                """,
                (HOSPITAL_ID, phone_number),
            ).fetchall()
        return [
            {
                key: self._load(row["record_json"]).get(key)
                for key in ("patient", "intake", "transcript")
            }
            for row in rows
        ]

    async def get_whatsapp_consent(self, phone_number: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM whatsapp_consents WHERE hospital_id=? AND phone_number=?",
                (HOSPITAL_ID, phone_number),
            ).fetchone()
        return row["status"] if row else None

    async def get_whatsapp_consent_at(
        self, phone_number: str
    ) -> datetime | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT updated_at FROM whatsapp_consents WHERE hospital_id=? AND phone_number=?",
                (HOSPITAL_ID, phone_number),
            ).fetchone()
        return datetime.fromisoformat(row["updated_at"]) if row else None

    async def set_whatsapp_consent(
        self, phone_number: str, status: str
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO whatsapp_consents (hospital_id, phone_number, status, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (hospital_id, phone_number) DO UPDATE SET
                    status=excluded.status, updated_at=excluded.updated_at
                """,
                (HOSPITAL_ID, phone_number, status, utc_now().isoformat()),
            )

    async def begin_whatsapp_event(self, message_id: str) -> bool:
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO whatsapp_events (hospital_id, message_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (HOSPITAL_ID, message_id, utc_now().isoformat()),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    async def get_whatsapp_reply(self, message_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT reply FROM whatsapp_events WHERE hospital_id=? AND message_id=?",
                (HOSPITAL_ID, message_id),
            ).fetchone()
        return row["reply"] if row else None

    async def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT record_json FROM sessions
                WHERE hospital_id=? ORDER BY started_at DESC LIMIT ?
                """,
                (HOSPITAL_ID, limit),
            ).fetchall()
        fields = (
            "session_id",
            "patient",
            "phone_number",
            "channel",
            "specialty",
            "started_at",
            "status",
            "needs_human",
            "urgent_escalation",
            "escalation_reason",
            "summary",
        )
        return [
            {key: record[key] for key in fields if key in record}
            for record in (self._load(row["record_json"]) for row in rows)
        ]

    async def reserved_appointment_times(
        self, start_at: datetime, end_at: datetime
    ) -> set[datetime]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT start_at FROM appointments
                WHERE hospital_id=? AND start_at>=? AND start_at<?
                """,
                (
                    HOSPITAL_ID,
                    start_at.astimezone(timezone.utc).isoformat(),
                    end_at.astimezone(timezone.utc).isoformat(),
                ),
            ).fetchall()
        return {datetime.fromisoformat(row["start_at"]) for row in rows}

    async def reserve_appointment(self, record: dict[str, Any]) -> bool:
        saved = dict(record)
        saved["hospital_id"] = HOSPITAL_ID
        try:
            appointment_id = str(saved["appointment_id"])
            start_at = saved["start_at"]
            if not isinstance(start_at, datetime):
                raise ValueError("Appointment start_at must be a datetime.")
            start_iso = start_at.astimezone(timezone.utc).isoformat()
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO appointments
                        (hospital_id, appointment_id, start_at, record_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (HOSPITAL_ID, appointment_id, start_iso, self._dump(saved)),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    async def list_appointments(
        self, start_at: datetime, end_at: datetime, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT record_json FROM appointments
                WHERE hospital_id=? AND start_at>=? AND start_at<?
                ORDER BY start_at LIMIT ?
                """,
                (
                    HOSPITAL_ID,
                    start_at.astimezone(timezone.utc).isoformat(),
                    end_at.astimezone(timezone.utc).isoformat(),
                    limit,
                ),
            ).fetchall()
        records = [self._load(row["record_json"]) for row in rows]
        for record in records:
            for key in ("start_at", "created_at"):
                if isinstance(record.get(key), str):
                    record[key] = datetime.fromisoformat(record[key])
        return records

    async def remove_unavailable_slot(self, appointment_id: str) -> bool:
        with self._connect() as connection:
            result = connection.execute(
                """
                DELETE FROM appointments
                WHERE hospital_id=? AND appointment_id=?
                  AND json_extract(record_json, '$.status')='unavailable'
                """,
                (HOSPITAL_ID, appointment_id),
            )
        return result.rowcount > 0

    async def mark_reviewed(
        self, session_id: str, reviewer: str, corrections: list[str]
    ) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT record_json FROM sessions
                WHERE hospital_id=? AND session_id=? AND status!='active'
                """,
                (HOSPITAL_ID, session_id),
            ).fetchone()
            if row is None:
                return False
            record = self._load(row["record_json"])
            summary = record.setdefault("summary", {})
            summary["review_status"] = "reviewed"
            summary["reviewed_by"] = reviewer
            summary.setdefault("doctor_corrections", []).extend(corrections)
            connection.execute(
                """
                UPDATE sessions SET record_json=?
                WHERE hospital_id=? AND session_id=?
                """,
                (self._dump(record), HOSPITAL_ID, session_id),
            )
        return True

    async def claim_message_result(
        self, message_id: str, result: str
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE whatsapp_events SET reply=? WHERE hospital_id=? AND message_id=?",
                (result, HOSPITAL_ID, message_id),
            )


async def available_appointment_slots(
    store: ClinicStore, date_value: str, specialty: str
) -> list[dict[str, str]]:
    if specialty not in SUPPORTED_SPECIALTIES:
        raise HTTPException(status_code=422, detail="Choose a supported department.")
    slots = appointment_slots_for_date(date_value)
    zone = appointment_timezone()
    slot_date = date.fromisoformat(date_value)
    day_start = datetime.combine(slot_date, time.min, tzinfo=zone).astimezone(
        timezone.utc
    )
    day_end = datetime.combine(
        slot_date + timedelta(days=1), time.min, tzinfo=zone
    ).astimezone(timezone.utc)
    reserved = await store.reserved_appointment_times(day_start, day_end)
    return [
        slot
        for slot in slots
        if datetime.fromisoformat(slot["start_at"]) not in reserved
    ]


@dataclass
class ClinicSession:
    session_id: str
    channel: str
    store: ClinicStore = field(repr=False)
    patient: dict[str, Any]
    intake: dict[str, Any]
    specialty: str
    language: str
    phone_number: str | None
    consent: bool
    consent_at: datetime | None = None
    persist_on_updates: bool = True
    prior_context: list[dict[str, Any]] = field(default_factory=list)
    started_at: datetime = field(default_factory=utc_now)
    ended_at: datetime | None = None
    status: str = "active"
    end_reason: str | None = None
    completed_normally: bool = False
    transcript: list[dict[str, Any]] = field(default_factory=list)
    transcript_buffers: dict[str, str] = field(default_factory=dict, repr=False)
    needs_human: bool = False
    urgent_escalation: bool = False
    escalation_reason: str | None = None
    live_context: Any = field(default=None, repr=False)
    live: Any = field(default=None, repr=False)
    message_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    input_state: Any = field(default=None, repr=False)
    output_state: Any = field(default=None, repr=False)

    def append_transcript(self, speaker: str, text: str) -> None:
        text = text.strip()
        if text:
            self.transcript.append(
                {
                    "speaker": speaker,
                    "text": text,
                    "timestamp": utc_now().isoformat(),
                }
            )

    def append_transcript_delta(self, speaker: str, text: str) -> None:
        if not text:
            return
        current = self.transcript_buffers.get(speaker, "")
        next_character = text[len(current):len(current) + 1]
        if not current or (
            text.startswith(current)
            and (
                not next_character
                or next_character.isspace()
                or not next_character.isalnum()
            )
        ):
            self.transcript_buffers[speaker] = text
        elif not current.endswith(text):
            self.transcript_buffers[speaker] = current + text

    def flush_transcripts(self) -> list[dict[str, str]]:
        flushed = []
        for speaker in ("PATIENT", "ASSISTANT"):
            text = self.transcript_buffers.pop(speaker, "").strip()
            if text:
                self.append_transcript(speaker, text)
                flushed.append({"speaker": speaker, "text": text})
        return flushed

    def system_instruction(self) -> str:
        return (
            SYSTEM_PROMPT
            + "\n\nHospital department: "
            + self.specialty
            + "\nPreferred language: "
            + self.language
            + "\nHospital local date and timezone: "
            + datetime.now(appointment_timezone()).strftime("%Y-%m-%d %H:%M")
            + " "
            + appointment_timezone().key
            + "\nConsent to collect and share information: "
            + ("confirmed" if self.consent else "not confirmed")
            + "\nSession retention instructions: "
            + (
                "This is a personal-device session. The application keeps "
                "profile, intake, and transcript data in memory while it is "
                "active, then saves them for authorized hospital staff only "
                "after end_conversation completes normally or staff help is "
                "requested. If the patient stops or disconnects before then, "
                "the session data is discarded. The audio and conversation are "
                "processed by an external AI service. Explain this accurately."
                if not self.persist_on_updates
                else "This session may be saved for authorized hospital staff "
                "according to the patient's consent."
            )
            + "\nCurrent patient-reported registration:\n"
            + bounded_json(self.patient)
            + "\nReturning conversation context (confirm facts; never assume they "
            "are current):\n"
            + bounded_json(self.prior_context)
            + "\nCurrent patient-reported intake:\n"
            + bounded_json(self.intake)
        )

    async def open_live(self) -> None:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Natural voice is unavailable because GEMINI_API_KEY is not "
                    "configured. Reload to use the guided text demo."
                ),
            )
        client = genai.Client(api_key=api_key)
        modality = ["TEXT"] if self.channel == "whatsapp" else ["AUDIO"]
        config: dict[str, Any] = {
            "response_modalities": modality,
            "system_instruction": self.system_instruction(),
            "tools": TOOLS,
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }
        if modality == ["AUDIO"]:
            config["speech_config"] = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name="Aoede"
                    )
                )
            )
        self.live_context = client.aio.live.connect(
            model=GEMINI_MODEL,
            config=types.LiveConnectConfig(**config),
        )
        self.live = await self.live_context.__aenter__()

    async def close_live(self) -> None:
        async with self.close_lock:
            if self.live_context is not None:
                context, self.live_context = self.live_context, None
                self.live = None
                await context.__aexit__(None, None, None)

    async def execute_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "record_patient_consent":
            confirmed = args.get("confirmed")
            if not isinstance(confirmed, bool):
                return {
                    "status": "error",
                    "message": "Consent confirmation must be explicitly true or false.",
                }
            if not confirmed:
                self.status = "completed"
                self.end_reason = "consent_declined"
                return {"status": "ok", "consent": False}
            self.consent = True
            self.consent_at = utc_now()
            if self.persist_on_updates:
                await self.store.save_session(self.record())
            return {"status": "ok", "consent": True}
        if name == "update_patient_information":
            if not self.consent:
                return {
                    "status": "error",
                    "message": "Do not save patient information before explicit consent.",
                }
            patient_updates = args.get("patient", {})
            intake_updates = args.get("intake", {})
            if not isinstance(patient_updates, dict) or not isinstance(intake_updates, dict):
                return {"status": "error", "message": "Patient data must be an object."}
            unsupported = (
                set(patient_updates) - set(PROFILE_TOOL_PROPERTIES)
            ) | (set(intake_updates) - set(INTAKE_FIELDS))
            if unsupported:
                return {
                    "status": "error",
                    "message": (
                        "Unsupported fields were not saved: "
                        + ", ".join(sorted(unsupported))
                    ),
                }
            if any(
                not isinstance(value, str)
                for value in (*patient_updates.values(), *intake_updates.values())
            ):
                return {
                    "status": "error",
                    "message": "Patient information values must be text.",
                }
            for key, value in patient_updates.items():
                self.patient[key] = value.strip()
            for key, value in intake_updates.items():
                self.intake[key] = value.strip()
            if self.persist_on_updates:
                await self.store.save_session(self.record())
            return {
                "status": "ok",
                "patient": self.patient,
                "intake": self.intake,
            }
        if name == "request_human_help":
            urgent = args.get("urgent", False)
            reason = args.get("reason", "Patient requested help")
            if not isinstance(urgent, bool) or not isinstance(reason, str):
                return {
                    "status": "error",
                    "message": "Escalation reason and urgency are invalid.",
                }
            self.needs_human = True
            self.urgent_escalation = urgent
            self.escalation_reason = reason[:500]
            self.status = "completed"
            self.end_reason = "human_assistance_requested"
            phone_number = self.patient.get("phone_number", "").strip()
            has_callback_number = bool(phone_number) and phone_number.casefold() not in {
                "prefer not to say",
                "unknown",
                "not provided",
                "none",
                "n/a",
            }
            if urgent:
                message = (
                    "This request is flagged in the staff dashboard, but staff "
                    "are not notified in real time and no live handoff occurs. "
                    "Tell the patient to contact nearby hospital staff or local "
                    "emergency services immediately; do not wait for a callback."
                )
            elif has_callback_number:
                message = (
                    "This request is flagged in the staff dashboard. A callback "
                    "number is on the record, but staff are not notified in real "
                    "time and no callback is guaranteed. Tell the patient to "
                    "contact hospital staff directly for prompt follow-up."
                )
            else:
                message = (
                    "This request is flagged in the staff dashboard, but no "
                    "callback number is on the record and staff are not notified "
                    "in real time. Tell the patient to contact hospital staff "
                    "directly for follow-up."
                )
            return {
                "status": "ok",
                "message": message,
            }
        if name == "end_conversation":
            reason = args.get("reason", "completed")
            if not isinstance(reason, str):
                return {"status": "error", "message": "The end reason must be text."}
            if self.channel == "personal":
                required_patient_fields = (
                    "name",
                    "age",
                    "gender",
                    "phone_number",
                    "height",
                    "weight",
                )
                missing_patient_fields = [
                    field
                    for field in required_patient_fields
                    if not str(self.patient.get(field, "")).strip()
                ]
                required_intake_fields = REQUIRED_INTAKE_FIELDS.get(
                    self.specialty, REQUIRED_INTAKE_FIELDS["General Medicine"]
                )
                missing_intake_fields = [
                    field
                    for field in required_intake_fields
                    if not str(self.intake.get(field, "")).strip()
                ]
                if missing_patient_fields or missing_intake_fields:
                    missing_fields = {
                        "patient": missing_patient_fields,
                        "intake": missing_intake_fields,
                    }
                    labels = [
                        f"patient {field.replace('_', ' ')}"
                        for field in missing_patient_fields
                    ] + [
                        f"visit {field.replace('_', ' ')}"
                        for field in missing_intake_fields
                    ]
                    return {
                        "status": "incomplete",
                        "missing_fields": missing_fields,
                        "message": (
                            "Do not end the conversation yet. Review the "
                            "conversation and save any answers already provided "
                            "using update_patient_information; do not ask again "
                            "for known answers. For remaining fields, ask only "
                            "one question per turn, wait, and save the answer "
                            "before continuing. Record an explicit unknown or "
                            "decline if that is the patient's response. Missing "
                            "fields: "
                            f"{', '.join(labels)}."
                        ),
                    }
            self.status = "completed"
            self.end_reason = reason[:100]
            self.completed_normally = True
            return {"status": "ok"}
        if name == "check_appointment_availability":
            requested_date = args.get("date")
            specialty = args.get("specialty", self.specialty)
            if not isinstance(requested_date, str) or not isinstance(specialty, str):
                return {
                    "status": "error",
                    "message": "A date and supported department are required.",
                }
            try:
                slots = await available_appointment_slots(
                    self.store, requested_date.strip(), specialty.strip()
                )
            except HTTPException as exc:
                return {"status": "error", "message": str(exc.detail)}
            return {
                "status": "available" if slots else "none_available",
                "date": requested_date,
                "timezone": appointment_timezone().key,
                "slots": slots,
            }
        if name == "book_appointment":
            if not self.consent:
                return {"status": "error", "message": "Patient consent is required."}
            start_value = args.get("start_at")
            if not isinstance(start_value, str):
                return {
                    "status": "error",
                    "message": "Choose an exact available appointment time.",
                }
            if not self.patient.get("name") or not self.patient.get("phone_number"):
                return {
                    "status": "missing_details",
                    "message": "Patient name and phone number are required to book.",
                }
            try:
                start_at = validated_slot_start(start_value)
            except HTTPException as exc:
                return {"status": "error", "message": str(exc.detail)}
            appointment_id = secrets.token_urlsafe(16)
            local_start = start_at.astimezone(appointment_timezone())
            appointment = {
                "appointment_id": appointment_id,
                "session_id": self.session_id,
                "patient": dict(self.patient),
                "phone_number": self.patient["phone_number"],
                "specialty": self.specialty,
                "start_at": start_at,
                "timezone": appointment_timezone().key,
                "status": "booked",
                "created_at": utc_now(),
                "channel": self.channel,
            }
            if not await self.store.reserve_appointment(appointment):
                return {
                    "status": "slot_unavailable",
                    "message": "That appointment time was just taken. Check availability again.",
                }
            return {
                "status": "booked",
                "appointment_id": appointment_id,
                "appointment_number": appointment_id,
                "start_at": start_at.isoformat(),
                "local_date": local_start.date().isoformat(),
                "local_time": local_start.strftime("%I:%M %p"),
                "timezone": appointment_timezone().key,
                "specialty": self.specialty,
            }
        return {"status": "error", "message": "Unsupported assistant action."}

    async def send_user_text(self, text: str) -> None:
        if not text.strip():
            raise HTTPException(status_code=422, detail="Message must not be empty.")
        if self.status != "active":
            raise HTTPException(status_code=409, detail="This conversation has ended.")
        self.append_transcript("PATIENT", text)
        await self.live.send_client_content(
            turns={"role": "user", "parts": [{"text": text}]},
            turn_complete=True,
        )

    async def receive_turn(self, on_audio: Any = None) -> str:
        transcription_text: list[str] = []
        model_text: list[str] = []
        while True:
            complete = False
            async for response in self.live.receive():
                tool_call = getattr(response, "tool_call", None)
                function_calls = (
                    getattr(tool_call, "function_calls", None) if tool_call else None
                )
                if function_calls:
                    function_responses = []
                    for function_call in function_calls:
                        result = await self.execute_tool(
                            function_call.name,
                            dict(function_call.args) if function_call.args else {},
                        )
                        function_responses.append(
                            types.FunctionResponse(
                                id=function_call.id,
                                name=function_call.name,
                                response=result,
                            )
                        )
                    await self.live.send_tool_response(
                        function_responses=function_responses
                    )
                content = getattr(response, "server_content", None)
                if content:
                    output_transcription = getattr(
                        content, "output_transcription", None
                    )
                    if output_transcription and output_transcription.text:
                        transcription_text.append(output_transcription.text)
                    model_turn = getattr(content, "model_turn", None)
                    for part in getattr(model_turn, "parts", None) or []:
                        if getattr(part, "text", None):
                            model_text.append(part.text)
                        inline = getattr(part, "inline_data", None)
                        audio = getattr(inline, "data", None) if inline else None
                        if audio and on_audio is not None:
                            await on_audio(audio)
                    if getattr(content, "turn_complete", False):
                        complete = True
                        break
            if complete:
                break
        answer = "".join(transcription_text or model_text).strip()
        if answer:
            self.append_transcript("ASSISTANT", answer)
        return answer

    async def receive_response_for_phone(
        self, response: Any, on_audio: Any
    ) -> bool:
        tool_call = getattr(response, "tool_call", None)
        function_calls = (
            getattr(tool_call, "function_calls", None) if tool_call else None
        )
        if function_calls:
            function_responses = []
            for function_call in function_calls:
                result = await self.execute_tool(
                    function_call.name,
                    dict(function_call.args) if function_call.args else {},
                )
                function_responses.append(
                    types.FunctionResponse(
                        id=function_call.id,
                        name=function_call.name,
                        response=result,
                    )
                )
            await self.live.send_tool_response(
                function_responses=function_responses
            )
        content = getattr(response, "server_content", None)
        if not content:
            return False
        input_transcription = getattr(content, "input_transcription", None)
        if input_transcription and input_transcription.text:
            self.append_transcript_delta("PATIENT", input_transcription.text)
        output_transcription = getattr(content, "output_transcription", None)
        if output_transcription and output_transcription.text:
            self.append_transcript_delta("ASSISTANT", output_transcription.text)
        model_turn = getattr(content, "model_turn", None)
        for part in getattr(model_turn, "parts", None) or []:
            inline = getattr(part, "inline_data", None)
            audio = getattr(inline, "data", None) if inline else None
            if audio:
                await on_audio(audio)
        turn_complete = bool(getattr(content, "turn_complete", False))
        if turn_complete:
            self.flush_transcripts()
            await persist_session(self)
        return turn_complete
    async def ask(self, text: str) -> str:
        async with self.message_lock:
            await self.send_user_text(text)
            return await self.receive_turn()

    def record(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "hospital_id": HOSPITAL_ID,
            "channel": self.channel,
            "patient": self.patient,
            "intake": self.intake,
            "specialty": self.specialty,
            "language": self.language,
            "phone_number": self.phone_number,
            "consent": self.consent,
            "consent_at": self.consent_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "status": self.status,
            "end_reason": self.end_reason,
            "transcript": self.transcript,
            "needs_human": self.needs_human,
            "urgent_escalation": self.urgent_escalation,
            "escalation_reason": self.escalation_reason,
        }


class SessionRequest(BaseModel):
    specialty: str = "General Medicine"
    language: str = "English"
    patient: dict[str, Any] = Field(default_factory=dict)
    intake: dict[str, Any] = Field(default_factory=dict)
    consent: bool
    phone_number: str = ""


class MessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)


class DemoMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)


class ReviewRequest(BaseModel):
    corrections: list[str] = Field(default_factory=list, max_length=30)


class StaffLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=256)


class UnavailableSlotRequest(BaseModel):
    start_at: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="Unavailable", max_length=200)


class WhatsAppInboundRequest(BaseModel):
    phone_number: str = Field(min_length=3, max_length=32)
    text: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)
    message_id: str = Field(min_length=1, max_length=255)


def get_store(request: Request | FastAPI) -> ClinicStore:
    app_instance = request.app if isinstance(request, Request) else request
    store = getattr(app_instance.state, "store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="The local SQLite database is unavailable.")
    return store


def websocket_origin_allowed(origin: str | None, host: str | None = None) -> bool:
    if not origin:
        return True
    configured = [
        item.strip()
        for item in os.getenv(
            "ALLOWED_ORIGINS", "http://localhost:8000"
        ).split(",")
        if item.strip()
    ]
    if "*" in configured or origin in configured:
        return True
    if not host:
        return False
    parsed = urlsplit(origin)
    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc.lower() == host.lower()
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def issue_staff_session(username: str, password: str) -> str:
    expected_username = os.getenv("STAFF_USERNAME", STAFF_USERNAME)
    expected_password = os.getenv("STAFF_PASSWORD", STAFF_PASSWORD)
    if not expected_username or not expected_password:
        raise HTTPException(
            status_code=503, detail="Staff login is not configured."
        )
    valid_username = secrets.compare_digest(username, expected_username)
    valid_password = secrets.compare_digest(password, expected_password)
    if not (valid_username & valid_password):
        raise HTTPException(status_code=401, detail="Incorrect username or password.")
    now = utc_now()
    for token, expires_at in list(STAFF_SESSIONS.items()):
        if expires_at <= now:
            STAFF_SESSIONS.pop(token, None)
    token = secrets.token_urlsafe(32)
    STAFF_SESSIONS[token] = now + STAFF_SESSION_TTL
    return token


def require_staff_session(request: Request) -> str:
    token = request.cookies.get(STAFF_SESSION_COOKIE, "")
    expires_at = STAFF_SESSIONS.get(token)
    if not token or expires_at is None or expires_at <= utc_now():
        STAFF_SESSIONS.pop(token, None)
        raise HTTPException(status_code=401, detail="Please sign in to the staff dashboard.")
    return "staff"


def create_session(
    store: ClinicStore,
    channel: str,
    payload: SessionRequest,
    prior_context: list[dict[str, Any]] | None = None,
    persist_on_updates: bool = True,
) -> ClinicSession:
    if not payload.consent and channel not in {"phone", "personal"}:
        raise HTTPException(
            status_code=403,
            detail="Patient consent is required before collecting information.",
        )
    specialty = payload.specialty.strip() or "General Medicine"
    language = payload.language.strip() or "English"
    if specialty not in SUPPORTED_SPECIALTIES:
        raise HTTPException(
            status_code=422,
            detail="This department does not have an approved intake template yet.",
        )
    if language not in SUPPORTED_LANGUAGES:
        raise HTTPException(
            status_code=422,
            detail="Choose English, Hindi, or Marathi.",
        )
    patient = {
        key: value.strip()
        for key, value in payload.patient.items()
        if key in PROFILE_TOOL_PROPERTIES
        and isinstance(value, str)
        and value.strip()
    }
    if payload.phone_number.strip():
        patient.setdefault("phone_number", payload.phone_number.strip())
    session = ClinicSession(
        session_id=secrets.token_urlsafe(24),
        channel=channel,
        store=store,
        patient=patient,
        intake={
            key: value.strip()
            for key, value in payload.intake.items()
            if key in INTAKE_FIELDS and isinstance(value, str)
        },
        specialty=specialty,
        language=language,
        phone_number=payload.phone_number.strip() or None,
        consent=payload.consent,
        consent_at=utc_now() if payload.consent else None,
        persist_on_updates=persist_on_updates,
        prior_context=prior_context or [],
    )
    SESSIONS[session.session_id] = session
    return session


def demo_language(value: str) -> str:
    return {
        "en": "English",
        "hi": "Hindi",
        "mr": "Marathi",
        "english": "English",
        "hindi": "Hindi",
        "marathi": "Marathi",
    }.get(value.strip().lower(), "English")


def demo_prompt(session: dict[str, Any]) -> str:
    questions = DEMO_QUESTIONS[session["language"]]
    if session["stage"] == "consent":
        return {
            "English": (
                "I am Medbrief, a rules-based demo, not a clinician. If you "
                "choose to speak, your browser may send audio to its own "
                "speech-recognition provider. If you agree, your completed "
                "answers will be saved locally for staff review. Stopping early "
                "discards this session. Do you agree to continue? Please say or "
                "type yes or no."
            ),
            "Hindi": (
                "मैं Medbrief का नियम-आधारित डेमो हूँ, डॉक्टर नहीं। अगर आप "
                "बोलकर जवाब देते हैं, तो आपका ब्राउज़र ऑडियो अपने भाषण-पहचान "
                "सेवा प्रदाता को भेज सकता है। सहमत होने पर आपके पूरे किए गए जवाब "
                "कर्मचारियों की समीक्षा के लिए स्थानीय रूप से सहेजे जाएंगे। बीच में "
                "रुकने पर सत्र हट जाएगा। क्या आप जारी रखने के लिए सहमत हैं? हाँ "
                "या नहीं बोलें या लिखें।"
            ),
            "Marathi": (
                "मी Medbrief चा नियमांवर आधारित डेमो आहे, डॉक्टर नाही. तुम्ही "
                "बोलून उत्तर दिल्यास, तुमचा ब्राउझर ऑडिओ स्वतःच्या आवाज-ओळख "
                "सेवा प्रदात्याकडे पाठवू शकतो. संमती दिल्यास पूर्ण केलेली उत्तरे "
                "कर्मचाऱ्यांच्या पाहणीसाठी स्थानिकरीत्या जतन होतील. मध्येच "
                "थांबल्यास सत्र हटवले जाईल. पुढे सुरू ठेवण्यास संमती आहे का? हो "
                "किंवा नाही बोला किंवा लिहा."
            ),
        }[session["language"]]
    if session["stage"] == "profile":
        for key in DEMO_PROFILE_FIELDS:
            if not str(session["patient"].get(key, "")).strip():
                session["current_key"] = key
                return questions[key]
        session["stage"] = "intake"
    if session["stage"] == "intake":
        fields = DEMO_INTAKE_QUESTIONS[session["specialty"]]
        for key in fields:
            if not str(session["intake"].get(key, "")).strip():
                session["current_key"] = key
                return questions[key]
        session["stage"] = "summary"
    if session["stage"] == "summary":
        labels = {
            "primary_complaint": "reason",
            "symptoms": "symptoms",
            "duration": "duration",
            "medical_history": "medical history",
            "current_medications": "medications",
            "allergy_status": "allergy status",
            "affected_area": "affected area",
            "injury_history": "injury history",
            "mobility_difficulties": "mobility",
            "itching_or_pain": "itching or pain",
            "previous_skin_conditions": "skin history",
            "symptom_pattern": "symptom pattern",
            "previous_cardiac_investigations": "previous heart investigations",
        }
        details = "; ".join(
            f"{labels.get(key, key.replace('_', ' '))}: {value}"
            for key, value in session["intake"].items()
            if key in labels and str(value).strip()
        )
        return f"You reported: {details}. {questions['summary']}"
    return questions[session["stage"]]


def demo_yes(value: str) -> bool:
    return bool(
        re.match(
            r"^\s*(yes|yeah|yep|agree|accept|हाँ|हां|जी हाँ|हो|होय)\b",
            value,
            flags=re.IGNORECASE,
        )
    )


def demo_no(value: str) -> bool:
    return bool(
        re.match(
            r"^\s*(no|nope|not really|नहीं|नही|नाही)\b",
            value,
            flags=re.IGNORECASE,
        )
    )


def normalize_demo_value(field_name: str, value: str) -> str:
    if field_name not in {"primary_complaint", "symptoms"}:
        return value.strip()
    matches = [
        normalized
        for pattern, normalized in DEMO_KEYWORDS.values()
        if re.search(pattern, value, flags=re.IGNORECASE)
    ]
    return ", ".join(dict.fromkeys(matches)) if matches else value.strip()


def create_demo_session(
    store: ClinicStore, channel: str, payload: SessionRequest
) -> dict[str, Any]:
    specialty = payload.specialty.strip() or "General Medicine"
    if specialty not in SUPPORTED_SPECIALTIES:
        raise HTTPException(status_code=422, detail="Choose a supported department.")
    language = demo_language(payload.language)
    patient = {
        key: value.strip()
        for key, value in payload.patient.items()
        if key in PROFILE_TOOL_PROPERTIES
        and isinstance(value, str)
        and value.strip()
        and (payload.consent or key == "preferred_language")
    }
    if payload.consent and payload.phone_number.strip():
        patient.setdefault("phone_number", payload.phone_number.strip())
    session_id = secrets.token_urlsafe(24)
    state = {
        "session_id": session_id,
        "channel": channel,
        "store": store,
        "patient": patient,
        "intake": {
            key: value.strip()
            for key, value in payload.intake.items()
            if key in INTAKE_FIELDS and isinstance(value, str)
        },
        "specialty": specialty,
        "language": language,
        "phone_number": patient.get("phone_number"),
        "consent": payload.consent,
        "consent_at": utc_now().isoformat() if payload.consent else None,
        "started_at": utc_now().isoformat(),
        "transcript": [],
        "needs_human": False,
        "urgent_escalation": False,
        "escalation_reason": None,
        "stage": "profile" if payload.consent else "consent",
        "appointment_slots": [],
    }
    DEMO_SESSIONS[session_id] = state
    return state


def append_demo_line(session: dict[str, Any], speaker: str, text: str) -> None:
    session["transcript"].append(
        {"speaker": speaker, "text": text, "timestamp": utc_now().isoformat()}
    )


def demo_result(session: dict[str, Any], message: str, **extra: Any) -> dict[str, Any]:
    append_demo_line(session, "ASSISTANT", message)
    return {
        "session_id": session["session_id"],
        "message": message,
        "patient": session["patient"],
        "intake": session["intake"],
        "complete": False,
        **extra,
    }


async def finish_demo_session(
    session: dict[str, Any],
    message: str,
    *,
    end_reason: str,
    save: bool,
) -> dict[str, Any]:
    append_demo_line(session, "ASSISTANT", message)
    session_id = session["session_id"]
    if save:
        record = {
            "session_id": session_id,
            "hospital_id": HOSPITAL_ID,
            "channel": session["channel"],
            "patient": session["patient"],
            "intake": session["intake"],
            "specialty": session["specialty"],
            "language": session["language"],
            "phone_number": session["phone_number"],
            "consent": session["consent"],
            "consent_at": session["consent_at"],
            "started_at": session["started_at"],
            "ended_at": utc_now().isoformat(),
            "status": "completed",
            "end_reason": end_reason,
            "transcript": session["transcript"],
            "needs_human": session["needs_human"],
            "urgent_escalation": session["urgent_escalation"],
            "escalation_reason": session["escalation_reason"],
            "appointment_number": session.get("appointment_number"),
        }
        await session["store"].save_session(record)
    DEMO_SESSIONS.pop(session_id, None)
    return {
        "session_id": session_id,
        "message": message,
        "patient": session["patient"],
        "intake": session["intake"],
        "complete": True,
        "saved": save,
        "needs_human": session["needs_human"],
        "appointment_number": session.get("appointment_number"),
        "end_reason": end_reason,
    }


def demo_time_match(value: str, label: str) -> bool:
    normalized_value = re.sub(r"[\s.]", "", value).casefold()
    normalized_label = re.sub(r"[\s.]", "", label).casefold()
    if normalized_value == normalized_label:
        return True

    def clock(text: str) -> tuple[int, int] | None:
        match = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", text, re.I)
        if not match:
            return None
        hour = int(match.group(1)) % 12
        if match.group(3).casefold() == "pm":
            hour += 12
        return hour, int(match.group(2) or 0)

    requested = clock(value)
    return requested is not None and requested == clock(label)


async def handle_demo_message(
    session: dict[str, Any], value: str
) -> dict[str, Any]:
    answer = value.strip()
    if not answer:
        raise HTTPException(status_code=422, detail="Enter an answer.")
    append_demo_line(session, "PATIENT", answer)
    language = session["language"]
    questions = DEMO_QUESTIONS[language]
    if session["stage"] == "consent":
        if demo_yes(answer):
            session["consent"] = True
            session["consent_at"] = utc_now().isoformat()
            session["stage"] = "profile"
            return demo_result(session, demo_prompt(session))
        if demo_no(answer):
            return await finish_demo_session(
                session,
                "Consent was declined. No profile or health information was saved.",
                end_reason="consent_declined",
                save=False,
            )
        return demo_result(session, "Please reply yes or no to the consent question.")
    if not session["consent"]:
        raise HTTPException(status_code=403, detail="Consent is required.")

    if re.search(
        r"\b(talk to (a )?(person|human|staff)|real person|receptionist|hospital staff)\b",
        answer,
        flags=re.IGNORECASE,
    ):
        session["needs_human"] = True
        session["escalation_reason"] = answer[:500]
        return await finish_demo_session(
            session,
            "Your request is saved for staff review, but staff are not notified automatically. Please contact hospital staff directly for help.",
            end_reason="human_assistance_requested",
            save=True,
        )

    stage = session["stage"]
    if stage == "profile":
        key = session["current_key"]
        session["patient"][key] = answer
        if key == "phone_number":
            session["phone_number"] = answer
        message = demo_prompt(session)
        return demo_result(session, message)
    if stage == "intake":
        key = session["current_key"]
        session["intake"][key] = normalize_demo_value(key, answer)
        return demo_result(session, demo_prompt(session))
    if stage == "summary":
        if demo_yes(answer):
            session["stage"] = "appointment_offer"
            return demo_result(session, questions["appointment_offer"])
        if demo_no(answer):
            session["stage"] = "correction"
            return demo_result(session, questions["correction"])
        return demo_result(session, questions["summary"])
    if stage == "correction":
        session["intake"]["uncertain_information"] = answer
        session["stage"] = "appointment_offer"
        return demo_result(session, questions["appointment_offer"])
    if stage == "appointment_offer":
        if demo_no(answer):
            return await finish_demo_session(
                session,
                "Thank you. Your completed intake has been saved for authorized staff review.",
                end_reason="completed",
                save=True,
            )
        if demo_yes(answer):
            session["stage"] = "appointment_date"
            return demo_result(session, questions["appointment_date"])
        return demo_result(session, questions["appointment_offer"])
    if stage == "appointment_date":
        try:
            date.fromisoformat(answer)
        except ValueError:
            return demo_result(session, questions["appointment_date"])
        try:
            result = await available_appointment_slots(
                session["store"], answer, session["specialty"]
            )
        except HTTPException as error:
            return demo_result(session, f"{error.detail} {questions['appointment_date']}")
        slots = result
        if not slots:
            return demo_result(
                session,
                f"No slots are available on {answer}. {questions['appointment_date']}",
            )
        session["appointment_slots"] = slots
        session["stage"] = "appointment_slot"
        choices = ", ".join(slot["label"] for slot in slots)
        return demo_result(
            session, f"Available appointment times are {choices}. {questions['appointment_slot']}"
        )
    if stage == "appointment_slot":
        slot = next(
            (
                item
                for item in session["appointment_slots"]
                if demo_time_match(answer, item["label"])
            ),
            None,
        )
        if slot is None:
            choices = ", ".join(
                item["label"] for item in session["appointment_slots"]
            )
            return demo_result(
                session,
                f"Choose one of these exact times: {choices}. {questions['appointment_slot']}",
            )
        appointment_number = (
            f"CV-{datetime.fromisoformat(slot['start_at']).strftime('%Y%m%d')}-"
            f"{secrets.token_hex(3).upper()}"
        )
        booked = await session["store"].reserve_appointment(
            {
                "appointment_id": appointment_number,
                "appointment_number": appointment_number,
                "session_id": session["session_id"],
                "patient": session["patient"],
                "phone_number": session["phone_number"],
                "specialty": session["specialty"],
                "start_at": datetime.fromisoformat(slot["start_at"]),
                "timezone": slot["timezone"],
                "status": "booked",
                "reason": session["intake"].get("primary_complaint"),
                "created_at": utc_now(),
                "channel": session["channel"],
            }
        )
        if not booked:
            session["stage"] = "appointment_date"
            return demo_result(
                session,
                "That time was just booked. Please choose another date. "
                + questions["appointment_date"],
            )
        session["appointment_number"] = appointment_number
        return await finish_demo_session(
            session,
            f"Thank you. Your intake has been saved, and your appointment is confirmed. Reference number: {appointment_number}.",
            end_reason="appointment_booked",
            save=True,
        )
    raise HTTPException(status_code=409, detail="The demo session is not active.")


def should_persist_session_on_close(session: ClinicSession) -> bool:
    return (
        session.persist_on_updates
        or session.completed_normally
        or session.needs_human
    )


async def persist_session(session: ClinicSession, *, force: bool = False) -> None:
    session.flush_transcripts()
    if session.status != "active":
        session.ended_at = session.ended_at or utc_now()
    if session.persist_on_updates or force:
        await session.store.save_session(session.record())


async def end_session(session: ClinicSession, reason: str) -> None:
    async with session.message_lock:
        if session.status == "active":
            session.status = "completed"
        session.end_reason = session.end_reason or reason
        session.ended_at = session.ended_at or utc_now()
        try:
            await session.close_live()
        except Exception:
            logger.exception("Could not close Gemini session %s", session.session_id)
            session.status = "failed"
            session.end_reason = "gemini_close_failed"
        await persist_session(session)
        SESSIONS.pop(session.session_id, None)


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = ClinicStore(DATABASE_PATH)
    await store.initialize()
    app.state.store = store
    logger.info(
        "Medbrief SQLite database ready at %s for hospital %s.",
        DATABASE_PATH,
        HOSPITAL_ID,
    )
    yield


app = FastAPI(title="Medbrief", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:8000").split(",")
        if origin.strip()
    ],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-Bridge-Token"],
)
SESSIONS: dict[str, ClinicSession] = {}
DEMO_SESSIONS: dict[str, dict[str, Any]] = {}
STAFF_SESSIONS: dict[str, datetime] = {}


@app.middleware("http")
async def prevent_staff_data_caching(
    request: Request, call_next: Any
) -> Response:
    response = await call_next(request)
    if request.url.path.startswith("/api/staff/") or request.url.path in {
        "/",
        "/chat",
        "/kiosk",
        "/healthz",
        "/demo_voice.js",
    }:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
async def health(request: Request) -> dict[str, Any]:
    gemini_configured = bool(os.getenv("GEMINI_API_KEY"))
    return {
        "status": "ok",
        "hospital_id": HOSPITAL_ID,
        "sqlite_configured": getattr(request.app.state, "store", None) is not None,
        "gemini_configured": gemini_configured,
        "conversation_mode": "gemini" if gemini_configured else "demo",
        "staff_login_configured": True,
        "exotel_configured": all(
            os.getenv(key)
            for key in (
                "EXOTEL_ACCOUNT_SID",
                "EXOTEL_API_KEY",
                "EXOTEL_API_TOKEN",
                "EXOTEL_CALLER_ID",
                "EXOTEL_STREAM_URL",
            )
        ),
        "whatsapp_bridge_configured": bool(os.getenv("WHATSAPP_BRIDGE_TOKEN")),
    }


@app.get("/")
async def patient_chat_page() -> FileResponse:
    return FileResponse(WEB_DIR / "chat.html")


@app.get("/staff")
async def staff_dashboard_page() -> FileResponse:
    return FileResponse(WEB_DIR / "dashboard.html")


@app.get("/kiosk")
async def kiosk_page() -> FileResponse:
    return FileResponse(WEB_DIR / "kiosk.html")


@app.get("/chat")
async def chat_page() -> FileResponse:
    return FileResponse(WEB_DIR / "chat.html")


@app.get("/demo_voice.js")
async def demo_voice_script() -> FileResponse:
    return FileResponse(WEB_DIR / "demo_voice.js")


async def start_demo(
    payload: SessionRequest, request: Request, channel: str
) -> dict[str, Any]:
    session = create_demo_session(get_store(request), channel, payload)
    message = demo_prompt(session)
    append_demo_line(session, "ASSISTANT", message)
    return {
        "session_id": session["session_id"],
        "message": message,
        "patient": session["patient"],
        "intake": session["intake"],
        "complete": False,
    }


@app.post("/api/demo/sessions")
async def start_personal_demo(
    payload: SessionRequest, request: Request
) -> dict[str, Any]:
    return await start_demo(payload, request, "personal")


@app.post("/api/demo/kiosk/sessions")
async def start_kiosk_demo(
    payload: SessionRequest, request: Request
) -> dict[str, Any]:
    return await start_demo(payload, request, "kiosk")


@app.post("/api/demo/sessions/{session_id}/messages")
async def personal_demo_message(
    session_id: str, payload: DemoMessageRequest
) -> dict[str, Any]:
    session = DEMO_SESSIONS.get(session_id)
    if session is None or session["channel"] != "personal":
        raise HTTPException(status_code=404, detail="Demo session not found.")
    return await handle_demo_message(session, payload.message)


@app.post("/api/demo/kiosk/sessions/{session_id}/messages")
async def kiosk_demo_message(
    session_id: str, payload: DemoMessageRequest
) -> dict[str, Any]:
    session = DEMO_SESSIONS.get(session_id)
    if session is None or session["channel"] != "kiosk":
        raise HTTPException(status_code=404, detail="Demo session not found.")
    return await handle_demo_message(session, payload.message)


@app.post("/api/demo/sessions/{session_id}/stop")
async def stop_demo_session(session_id: str) -> dict[str, str]:
    session = DEMO_SESSIONS.pop(session_id, None)
    if session is None:
        raise HTTPException(status_code=404, detail="Demo session not found.")
    return {"status": "discarded"}


@app.post("/api/staff/login")
async def staff_login(
    payload: StaffLoginRequest, request: Request, response: Response
) -> dict[str, str]:
    token = issue_staff_session(payload.username, payload.password)
    response.set_cookie(
        STAFF_SESSION_COOKIE,
        token,
        max_age=int(STAFF_SESSION_TTL.total_seconds()),
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"status": "ok"}


@app.post("/api/staff/logout")
async def staff_logout(request: Request, response: Response) -> dict[str, str]:
    token = request.cookies.get(STAFF_SESSION_COOKIE, "")
    STAFF_SESSIONS.pop(token, None)
    response.delete_cookie(
        STAFF_SESSION_COOKIE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    return {"status": "ok"}


@app.get("/api/staff/me")
async def staff_me(request: Request) -> dict[str, str]:
    require_staff_session(request)
    return {"status": "authenticated"}


@app.post("/api/assistant/sessions")
async def assistant_start(payload: SessionRequest, request: Request) -> dict[str, Any]:
    session = create_session(get_store(request), "web", payload)
    try:
        await session.open_live()
        await session.live.send_client_content(
            turns={
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "Introduce yourself as an AI hospital assistant, confirm "
                            "the patient has consented, and ask how you can help. "
                            "Do not provide medical advice."
                        )
                    }
                ],
            },
            turn_complete=True,
        )
        greeting = await session.receive_turn()
    except Exception:
        SESSIONS.pop(session.session_id, None)
        try:
            await session.close_live()
        except Exception:
            logger.exception("Could not close kiosk Gemini session %s", session.session_id)
            session.status = "failed"
            session.end_reason = "gemini_close_failed"
        raise
    return {"session_id": session.session_id, "message": greeting}


@app.post("/api/assistant/sessions/{session_id}/messages")
async def assistant_message(
    session_id: str, payload: MessageRequest, request: Request
) -> dict[str, Any]:
    session = SESSIONS.get(session_id)
    if session is None or session.channel != "web":
        raise HTTPException(status_code=404, detail="Assistant session not found.")
    answer = await session.ask(payload.message)
    await persist_session(session)
    return {
        "session_id": session_id,
        "message": answer,
        "needs_human": session.needs_human,
        "urgent": session.urgent_escalation,
    }


@app.post("/api/assistant/sessions/{session_id}/end")
async def assistant_end(session_id: str) -> dict[str, str]:
    session = SESSIONS.get(session_id)
    if session is None or session.channel != "web":
        raise HTTPException(status_code=404, detail="Assistant session not found.")
    await end_session(session, "patient_ended")
    return {"status": "ok"}


@app.post("/api/whatsapp/inbound")
async def whatsapp_inbound(
    payload: WhatsAppInboundRequest,
    request: Request,
    x_bridge_token: str | None = Header(default=None),
) -> dict[str, str]:
    expected = os.getenv("WHATSAPP_BRIDGE_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="WhatsApp bridge is not configured.")
    if not x_bridge_token or not secrets.compare_digest(x_bridge_token, expected):
        raise HTTPException(status_code=401, detail="Valid X-Bridge-Token required.")
    phone = payload.phone_number.strip()
    text = payload.text.strip()
    message_id = payload.message_id.strip()
    if not phone or not text or not message_id:
        raise HTTPException(
            status_code=422,
            detail="A phone, message ID, and non-empty text are required.",
        )

    store = get_store(request)
    if not await store.begin_whatsapp_event(message_id):
        reply = await store.get_whatsapp_reply(message_id)
        return {"reply": reply or "We received your message. Please wait."}

    consent_status = await store.get_whatsapp_consent(phone)
    normalized = text.casefold()
    if normalized in {"stop", "unsubscribe", "cancel"}:
        await store.set_whatsapp_consent(phone, "withdrawn")
        reply = "Consent withdrawn. Medbrief will not collect more information here. Please contact hospital staff if you need help."
        await store.claim_message_result(message_id, reply)
        return {"reply": reply}
    if consent_status != "granted":
        if normalized in {"yes", "consent", "i agree", "agree"}:
            await store.set_whatsapp_consent(phone, "granted")
            reply = (
                "Thank you. You can now tell me how I can help with hospital "
                "services. I am an AI assistant, not a doctor. For medical advice "
                "or urgent help, contact hospital staff."
            )
        else:
            await store.set_whatsapp_consent(phone, "pending")
            reply = (
                "Medbrief is an AI assistant. If you choose YES, you agree "
                "that your messages may be processed by an external AI service, "
                "and that a transcript may be saved and shared with authorized "
                "hospital staff for registration and appointment support. "
                "Do not send payment details. Reply YES to continue or STOP to decline."
            )
        await store.claim_message_result(message_id, reply)
        return {"reply": reply}

    if normalized == "human":
        session = create_session(
            store,
            "whatsapp",
            SessionRequest(consent=True, phone_number=phone),
        )
        session.consent_at = await store.get_whatsapp_consent_at(phone)
        session.needs_human = True
        session.escalation_reason = "Patient requested human assistance"
        await end_session(session, "human_assistance_requested")
        reply = (
            "This conversation is flagged for staff follow-up. It is not "
            "monitored continuously; please contact the hospital directly for "
            "immediate help."
        )
        await store.claim_message_result(message_id, reply)
        return {"reply": reply}

    session = create_session(
        store,
        "whatsapp",
        SessionRequest(
            specialty="General Medicine",
            language="Auto",
            consent=True,
            phone_number=phone,
        ),
        prior_context=await store.recent_whatsapp_history(phone),
    )
    session.consent_at = await store.get_whatsapp_consent_at(phone)
    try:
        await session.open_live()
        answer = await session.ask(text)
        await end_session(session, "whatsapp_message_processed")
    except Exception:
        SESSIONS.pop(session.session_id, None)
        try:
            await session.close_live()
        except Exception:
            logger.exception("Could not close WhatsApp Gemini session %s", session.session_id)
        logger.exception("WhatsApp intake failed for session %s", session.session_id)
        reply = (
            "Medbrief is temporarily unavailable. Your message was not "
            "processed. Please contact hospital staff for assistance."
        )
        await store.claim_message_result(message_id, reply)
        return {"reply": reply}
    reply = answer or "I could not understand that message. Please try again or reply HUMAN to reach hospital staff."
    await store.claim_message_result(message_id, reply)
    return {"reply": reply}


@app.post("/api/call")
async def start_exotel_call(
    payload: SessionRequest, request: Request
) -> dict[str, str]:
    require_staff_session(request)
    if not payload.phone_number:
        raise HTTPException(status_code=422, detail="A patient phone number is required.")
    session = create_session(get_store(request), "phone", payload)
    session.consent = False
    session.consent_at = None
    required = (
        "EXOTEL_ACCOUNT_SID",
        "EXOTEL_API_KEY",
        "EXOTEL_API_TOKEN",
        "EXOTEL_CALLER_ID",
        "EXOTEL_STREAM_URL",
    )
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        SESSIONS.pop(session.session_id, None)
        raise HTTPException(
            status_code=503,
            detail=f"Exotel is not configured. Missing: {', '.join(missing)}.",
        )
    stream_parts = urlsplit(os.environ["EXOTEL_STREAM_URL"])
    query = dict(parse_qsl(stream_parts.query, keep_blank_values=True))
    query["session_id"] = session.session_id
    stream_url = urlunsplit(
        (
            stream_parts.scheme,
            stream_parts.netloc,
            stream_parts.path or "/exotel/media",
            urlencode(query),
            stream_parts.fragment,
        )
    )
    base_url = os.getenv("EXOTEL_API_BASE", "https://api.exotel.com").rstrip("/")
    exotel_url = (
        f"{base_url}/v1/Accounts/{os.environ['EXOTEL_ACCOUNT_SID']}/Calls/connect"
    )
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                exotel_url,
                data={
                    "From": payload.phone_number,
                    "CallerId": os.environ["EXOTEL_CALLER_ID"],
                    "StreamUrl": stream_url,
                    "StreamType": "bidirectional",
                },
                auth=(
                    os.environ["EXOTEL_API_KEY"],
                    os.environ["EXOTEL_API_TOKEN"],
                ),
            )
            response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.exception("Exotel call request failed for session %s", session.session_id)
        session.status = "failed"
        session.end_reason = "exotel_request_failed"
        await persist_session(session)
        SESSIONS.pop(session.session_id, None)
        raise HTTPException(status_code=502, detail="Exotel could not start the call.") from exc
    return {"status": "ok", "call_id": session.session_id}


def exotel_to_gemini(payload_b64: str, session: ClinicSession, encoding: str) -> bytes:
    raw = base64.b64decode(payload_b64, validate=True)
    if "mulaw" in encoding.lower() or "ulaw" in encoding.lower():
        raw = audioop.ulaw2lin(raw, 2)
    converted, session.input_state = audioop.ratecv(
        raw, 2, 1, 8000, 16000, session.input_state
    )
    return converted


def gemini_to_exotel(pcm24k: bytes, session: ClinicSession) -> bytes:
    converted, session.output_state = audioop.ratecv(
        pcm24k, 2, 1, 24000, 8000, session.output_state
    )
    return converted


@app.websocket("/exotel/media")
async def exotel_media(websocket: WebSocket) -> None:
    if not websocket_origin_allowed(
        websocket.headers.get("origin"), websocket.headers.get("host")
    ):
        await websocket.close(code=4403, reason="Origin is not allowed.")
        return
    await websocket.accept()
    session_id = websocket.query_params.get("session_id", "")
    session = SESSIONS.get(session_id)
    if session is None or session.channel != "phone":
        await websocket.close(code=4404, reason="Unknown call session.")
        return
    session.live_context = None
    stream_sid: str | None = None
    encoding = "audio/pcm"
    pending_audio: list[bytes] = []
    model_task: asyncio.Task[Any] | None = None
    try:
        await session.open_live()
        greeting = (
            "You are calling from the hospital. Clearly identify yourself as an "
            "AI assistant, explain that the call may be processed by an external "
            "AI service and transcribed for authorized hospital staff, explain "
            "that the patient can ask for staff, and ask permission to continue "
            "before collecting any health information."
        )
        await session.live.send_client_content(
            turns={"role": "user", "parts": [{"text": greeting}]},
            turn_complete=True,
        )

        async def send_audio(audio24k: bytes) -> None:
            if stream_sid is None:
                pending_audio.append(audio24k)
                return
            audio8k = gemini_to_exotel(audio24k, session)
            await websocket.send_json(
                {
                    "event": "media",
                    "stream_sid": stream_sid,
                    "media": {"payload": base64.b64encode(audio8k).decode("ascii")},
                }
            )

        async def receive_model() -> None:
            try:
                async for response in session.live.receive():
                    turn_complete = await session.receive_response_for_phone(
                        response, send_audio
                    )
                    if session.status != "active" and turn_complete:
                        await websocket.close(code=1000)
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Gemini phone stream failed for session %s", session_id
                )
                session.status = "failed"
                session.end_reason = "gemini_stream_failed"
                await websocket.close(code=1011, reason="Assistant stream failed.")

        model_task = asyncio.create_task(receive_model())
        while True:
            message = json.loads(await websocket.receive_text())
            event = message.get("event")
            if event == "start":
                start = message.get("start", {})
                stream_sid = message.get("stream_sid") or start.get("stream_sid")
                encoding = start.get("media_format", {}).get("encoding", encoding)
                for chunk in pending_audio:
                    await send_audio(chunk)
                pending_audio.clear()
            elif event == "media":
                b64 = message.get("media", {}).get("payload")
                if b64:
                    audio = exotel_to_gemini(b64, session, encoding)
                    await session.live.send_realtime_input(
                        audio=types.Blob(data=audio, mime_type="audio/pcm;rate=16000")
                    )
            elif event == "stop":
                break
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Exotel media bridge failed for session %s", session_id)
        session.status = "failed"
        session.end_reason = "media_bridge_error"
    finally:
        if model_task is not None:
            model_task.cancel()
            await asyncio.gather(model_task, return_exceptions=True)
        session.status = "completed" if session.status == "active" else session.status
        session.end_reason = session.end_reason or "call_disconnected"
        try:
            await session.close_live()
        except Exception:
            logger.exception("Could not close Exotel Gemini session %s", session_id)
            session.status = "failed"
            session.end_reason = "gemini_close_failed"
        try:
            await persist_session(session)
        except Exception:
            logger.exception("Could not save phone session %s", session_id)
        SESSIONS.pop(session.session_id, None)


@app.websocket("/ws/kiosk")
@app.websocket("/ws/personal")
async def kiosk_voice(websocket: WebSocket) -> None:
    personal_device = websocket.url.path == "/ws/personal"
    if not websocket_origin_allowed(
        websocket.headers.get("origin"), websocket.headers.get("host")
    ):
        await websocket.close(code=4403, reason="Origin is not allowed.")
        return
    await websocket.accept()
    session: ClinicSession | None = None
    finished = asyncio.Event()
    send_lock = asyncio.Lock()
    live_send_lock = asyncio.Lock()
    tasks: list[asyncio.Task[Any]] = []
    outcome = "disconnected"
    ready_sent = False

    async def send_json(event: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(event)

    async def send_audio(data: bytes) -> None:
        async with send_lock:
            await websocket.send_bytes(data)

    try:
        identity = json.loads(await asyncio.wait_for(websocket.receive_text(), timeout=10))
        if not isinstance(identity, dict):
            raise ValueError("Invalid kiosk connection.")
        if identity.get("type") != "identity":
            raise ValueError("Invalid kiosk connection.")
        language_code = str(identity.get("language", "en")).lower()
        if language_code not in KIOSK_LANGUAGES:
            raise ValueError("Choose English, Hindi, or Marathi.")
        consent = identity.get("consent", False)
        if not isinstance(consent, bool):
            raise ValueError("Consent must be true or false.")
        patient_data = identity.get("patient", {})
        if not isinstance(patient_data, dict):
            patient_data = {}
        payload = SessionRequest(
            consent=consent,
            specialty=str(identity.get("specialty", "General Medicine")),
            language=KIOSK_LANGUAGES[language_code],
            patient={
                key: value
                for key, value in patient_data.items()
                if key in PROFILE_TOOL_PROPERTIES and isinstance(value, str)
            },
        )
        session = create_session(
            get_store(app),
            "personal" if personal_device else "kiosk",
            payload,
            persist_on_updates=not personal_device,
        )
        if personal_device:
            consent_instruction = (
                "The patient has already given explicit consent in the page; "
                "acknowledge it briefly. "
                if session.consent
                else (
                    "Consent has not been confirmed. First explain that you are "
                    "an AI assistant, that voice and conversation may be "
                    "processed by an external AI service, and how completed "
                    "sessions are saved. Ask only whether the patient agrees, "
                    "then wait. Call record_patient_consent after a clear yes; "
                    "do not collect personal or health information until it "
                    "confirms consent. If the patient declines, record that and "
                    "stop. "
                )
            )
            instruction = (
                "You are Medbrief, a warm hospital assistant for a patient "
                "using their own device. You are an AI assistant, not a doctor. "
                f"The patient is speaking in {KIOSK_LANGUAGES[language_code]}; "
                f"collect patient-reported information for {session.specialty}. "
                + consent_instruction
                + "Completed sessions and requests for staff "
                "help are saved for authorized staff, while sessions stopped or "
                "abandoned early are discarded. "
                "Unless the patient's name is already on the profile or there "
                "is an urgent concern, the first question must ask only for the "
                "patient's name; do not start with 'How can I help?' Ask one "
                "question per response and wait for an answer before continuing. "
                "Never diagnose or recommend treatment, and offer human help for "
                "urgent concerns or when requested. This app only flags staff "
                "requests in the dashboard; it cannot connect, page, or notify "
                "staff, and it cannot guarantee a callback. For non-urgent "
                "follow-up, ask whether the patient wants a callback and save "
                "their phone number before requesting staff help. For a possible "
                "emergency, immediately tell the patient to contact nearby "
                "hospital staff or local emergency services; do not delay to "
                "collect a phone number."
            )
        else:
            session.intake["kiosk_id"] = str(identity.get("kiosk_id", "01"))[:80]
            await persist_session(session)
            instruction = KIOSK_PROMPT.replace("{LANG}", KIOSK_LANGUAGES[language_code]).replace(
                "{SPECIALTY}", session.specialty
            )
        await session.open_live()
        await send_json({"type": "ready", "session_id": session.session_id})
        await send_json(
            {
                "type": "patient_data",
                "patient": session.patient,
                "intake": session.intake,
            }
        )
        ready_sent = True
        async with live_send_lock:
            await session.live.send_client_content(
                turns={"role": "user", "parts": [{"text": instruction}]},
                turn_complete=True,
            )

        async def browser_to_model() -> None:
            while not finished.is_set():
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    finished.set()
                    return
                if message.get("bytes"):
                    raw = message["bytes"]
                    if len(raw) > 64_000:
                        raise ValueError("Audio frame is too large.")
                    if len(raw) % 2:
                        raw += b"\x00"
                    async with live_send_lock:
                        await session.live.send_realtime_input(
                            audio=types.Blob(data=raw, mime_type="audio/pcm;rate=16000")
                        )
                elif message.get("text"):
                    event = json.loads(message["text"])
                    if event.get("type") == "stop":
                        session.status = "completed"
                        session.end_reason = "patient_stopped"
                        finished.set()
                        return

        async def handle_model_response(response: Any) -> None:
            if finished.is_set():
                return
            tool_call = getattr(response, "tool_call", None)
            function_calls = (
                getattr(tool_call, "function_calls", None) if tool_call else None
            )
            if function_calls:
                results = []
                for call in function_calls:
                    result = await session.execute_tool(
                        call.name, dict(call.args) if call.args else {}
                    )
                    results.append(
                        types.FunctionResponse(
                            id=call.id, name=call.name, response=result
                        )
                    )
                    if call.name == "request_human_help":
                        await send_json(
                            {
                                "type": "escalation",
                                "urgent": session.urgent_escalation,
                            }
                        )
                    if call.name == "update_patient_information":
                        await send_json(
                            {
                                "type": "patient_data",
                                "patient": session.patient,
                                "intake": session.intake,
                            }
                        )
                async with live_send_lock:
                    await session.live.send_tool_response(function_responses=results)
            content = getattr(response, "server_content", None)
            if not content:
                return
            if getattr(content, "interrupted", False):
                for transcript in session.flush_transcripts():
                    await send_json({"type": "transcript", **transcript})
                await send_json({"type": "interrupted"})
            input_transcription = getattr(content, "input_transcription", None)
            if input_transcription and input_transcription.text:
                session.append_transcript_delta("PATIENT", input_transcription.text)
                if personal_device:
                    await send_json(
                        {
                            "type": "transcript_delta",
                            "speaker": "PATIENT",
                            "text": session.transcript_buffers.get("PATIENT", ""),
                        }
                    )
            output_transcription = getattr(content, "output_transcription", None)
            if output_transcription and output_transcription.text:
                session.append_transcript_delta(
                    "ASSISTANT", output_transcription.text
                )
                if personal_device:
                    await send_json(
                        {
                            "type": "transcript_delta",
                            "speaker": "ASSISTANT",
                            "text": session.transcript_buffers.get("ASSISTANT", ""),
                        }
                    )
            model_turn = getattr(content, "model_turn", None)
            for part in getattr(model_turn, "parts", None) or []:
                inline = getattr(part, "inline_data", None)
                audio = getattr(inline, "data", None) if inline else None
                if audio:
                    await send_audio(audio)
            if getattr(content, "turn_complete", False):
                for transcript in session.flush_transcripts():
                    await send_json({"type": "transcript", **transcript})
                await send_json({"type": "turn_complete"})
                await persist_session(session)
                if session.status != "active":
                    finished.set()

        async def model_to_browser() -> None:
            await receive_live_responses(
                session.live,
                finished,
                handle_model_response,
            )

        async def watchdog() -> None:
            started = asyncio.get_running_loop().time()
            while not finished.is_set():
                await asyncio.sleep(0.5)
                if asyncio.get_running_loop().time() - started > KIOSK_MAX_SECONDS:
                    session.status = "completed"
                    session.end_reason = "session_timeout"
                    finished.set()
                    return

        tasks = [
            asyncio.create_task(browser_to_model()),
            asyncio.create_task(model_to_browser()),
            asyncio.create_task(watchdog()),
        ]
        done, _ = await asyncio.wait(
            tasks, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            if task.cancelled():
                continue
            error = task.exception()
            if error is not None:
                raise error
        outcome = session.end_reason or "completed"
    except (ValueError, json.JSONDecodeError, asyncio.TimeoutError) as exc:
        outcome = "error"
        await send_json({"type": "error", "message": str(exc)})
    except HTTPException as exc:
        outcome = "error"
        detail = exc.detail if isinstance(exc.detail, str) else (
            "The assistant could not connect. Please try again or contact hospital staff."
        )
        await send_json({"type": "error", "message": detail})
    except WebSocketDisconnect:
        outcome = "disconnected"
    except Exception:
        logger.exception("Medbrief kiosk session failed.")
        outcome = "error"
        message = (
            "The voice assistant could not connect. Check the backend logs and "
            "verify the Gemini API key."
            if personal_device
            else "The kiosk could not connect to Medbrief."
        )
        await send_json(
            {"type": "error", "message": message}
        )
    finally:
        finished.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if session is not None:
            if session.status == "active":
                session.status = "failed" if outcome == "error" else "completed"
            session.end_reason = session.end_reason or outcome
            session.ended_at = utc_now()
            try:
                await session.close_live()
            except Exception:
                logger.exception(
                    "Could not close kiosk Gemini session %s", session.session_id
                )
                session.status = "failed"
                session.end_reason = "gemini_close_failed"
            session_saved = session.persist_on_updates
            try:
                session_saved = should_persist_session_on_close(session)
                await persist_session(session, force=session_saved)
            except Exception:
                logger.exception("Could not persist kiosk session %s", session.session_id)
                session_saved = False
                session.status = "failed"
                session.end_reason = "persistence_failed"
                if ready_sent:
                    try:
                        await send_json(
                            {
                                "type": "error",
                                "message": (
                                    "The conversation could not be saved. "
                                    "Please contact hospital staff."
                                ),
                            }
                        )
                    except (RuntimeError, WebSocketDisconnect):
                        pass
            SESSIONS.pop(session.session_id, None)
            if ready_sent:
                try:
                    await send_json(
                        {
                            "type": "ended",
                            "reason": session.end_reason,
                            "needs_human": session.needs_human,
                            "saved": session_saved,
                        }
                    )
                except (RuntimeError, WebSocketDisconnect):
                    pass


@app.get("/api/staff/sessions")
async def staff_sessions(request: Request) -> dict[str, Any]:
    require_staff_session(request)
    return {"sessions": await get_store(request).list_sessions()}


@app.get("/api/staff/sessions/{session_id}")
async def staff_session(session_id: str, request: Request) -> dict[str, Any]:
    require_staff_session(request)
    record = await get_store(request).get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Patient session not found.")
    return record


@app.post("/api/staff/sessions/{session_id}/review")
async def staff_review(
    session_id: str, payload: ReviewRequest, request: Request
) -> dict[str, str]:
    require_staff_session(request)
    if any(len(note) > 1000 for note in payload.corrections):
        raise HTTPException(status_code=422, detail="Review note is too long.")
    updated = await get_store(request).mark_reviewed(
        session_id, "staff", payload.corrections
    )
    if not updated:
        record = await get_store(request).get_session(session_id)
        if record is not None and record.get("status") == "active":
            raise HTTPException(
                status_code=409,
                detail="Review the patient summary after the conversation ends.",
            )
        raise HTTPException(status_code=404, detail="Patient session not found.")
    return {"status": "reviewed"}


@app.get("/api/appointments/availability")
async def appointment_availability(
    request: Request,
    date_value: str | None = Query(default=None, alias="date"),
    specialty: str = "General Medicine",
) -> dict[str, Any]:
    local_date = date_value or datetime.now(appointment_timezone()).date().isoformat()
    slots = await available_appointment_slots(
        get_store(request), local_date, specialty
    )
    return {
        "date": local_date,
        "timezone": appointment_timezone().key,
        "slots": slots,
    }


@app.get("/api/staff/appointments")
async def staff_appointments(
    request: Request,
    date_value: str | None = Query(default=None, alias="date"),
) -> dict[str, Any]:
    require_staff_session(request)
    zone = appointment_timezone()
    try:
        selected_date = date.fromisoformat(
            date_value or datetime.now(zone).date().isoformat()
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Choose a date in YYYY-MM-DD format."
        ) from exc
    start_at = datetime.combine(selected_date, time.min, tzinfo=zone).astimezone(
        timezone.utc
    )
    end_at = datetime.combine(
        selected_date + timedelta(days=1), time.min, tzinfo=zone
    ).astimezone(timezone.utc)
    records = await get_store(request).list_appointments(start_at, end_at)
    for record in records:
        stored_start = record.get("start_at")
        if isinstance(stored_start, datetime):
            record["start_at"] = (
                stored_start.replace(tzinfo=timezone.utc)
                if stored_start.tzinfo is None
                else stored_start.astimezone(timezone.utc)
            )
        record["timezone"] = record.get("timezone") or zone.key
    return {"date": selected_date.isoformat(), "appointments": records}


@app.post("/api/staff/appointments/unavailable")
async def staff_block_appointment_slot(
    payload: UnavailableSlotRequest, request: Request
) -> dict[str, str]:
    require_staff_session(request)
    start_at = validated_slot_start(payload.start_at)
    record = {
        "appointment_id": secrets.token_urlsafe(16),
        "session_id": None,
        "patient": {},
        "phone_number": None,
        "specialty": None,
        "start_at": start_at,
        "timezone": appointment_timezone().key,
        "status": "unavailable",
        "reason": payload.reason.strip() or "Unavailable",
        "created_at": utc_now(),
        "channel": "staff",
    }
    if not await get_store(request).reserve_appointment(record):
        raise HTTPException(
            status_code=409,
            detail="That slot already has an appointment or is unavailable.",
        )
    return {"status": "unavailable", "appointment_id": record["appointment_id"]}


@app.delete("/api/staff/appointments/{appointment_id}")
async def staff_unblock_appointment_slot(
    appointment_id: str, request: Request
) -> dict[str, str]:
    require_staff_session(request)
    if not await get_store(request).remove_unavailable_slot(appointment_id):
        raise HTTPException(
            status_code=404, detail="Unavailable slot was not found."
        )
    return {"status": "available"}
