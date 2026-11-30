import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from medbrief_backend import (
    INTAKE_FIELDS,
    STAFF_SESSIONS,
    STAFF_SESSION_COOKIE,
    ClinicStore,
    ClinicSession,
    SessionRequest,
    app,
    appointment_slots_for_date,
    build_summary,
    create_session,
    create_demo_session,
    demo_prompt,
    handle_demo_message,
    health,
    issue_staff_session,
    persist_session,
    receive_live_responses,
    resolve_database_path,
    require_staff_session,
    should_persist_session_on_close,
    stop_demo_session,
    validated_slot_start,
    websocket_origin_allowed,
)


class EmptyStore:
    def __init__(self):
        self.last_record = None
        self.appointments = {}
        self.appointment_records = []

    async def save_session(self, record):
        self.last_record = record

    async def reserved_appointment_times(self, start_at, end_at):
        return {
            start
            for start in self.appointments
            if start_at <= start < end_at
        }

    async def reserve_appointment(self, record):
        start_at = record["start_at"]
        if start_at in self.appointments:
            return False
        self.appointments[start_at] = record
        return True

    async def list_appointments(self, start_at, end_at):
        return self.appointment_records


class FakeLive:
    def __init__(self, turns):
        self.turns = iter(turns)
        self.receive_count = 0

    async def receive(self):
        self.receive_count += 1
        for response in next(self.turns):
            yield response


class MedbriefSafetyTests(unittest.IsolatedAsyncioTestCase):
    def test_legacy_database_file_is_renamed_without_losing_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy_path = root / "data" / "clinicvoice.sqlite3"
            legacy_path.parent.mkdir()
            legacy_path.write_bytes(b"existing database")

            database_path = resolve_database_path(str(legacy_path), root)

            self.assertEqual(database_path, root / "data" / "medbrief.sqlite3")
            self.assertFalse(legacy_path.exists())
            self.assertEqual(database_path.read_bytes(), b"existing database")
    def setUp(self):
        self.store = EmptyStore()

    def test_home_and_staff_routes_serve_the_patient_and_dashboard_pages(self):
        client = TestClient(app)

        home = client.get("/")
        staff = client.get("/staff")
        chat_alias = client.get("/chat")
        kiosk = client.get("/kiosk")
        voice_script = client.get("/demo_voice.js")

        self.assertEqual(home.status_code, 200)
        self.assertIn("<title>Medbrief | Personal assistant</title>", home.text)
        self.assertEqual(home.headers.get("cache-control"), "no-store")
        self.assertIn("Personal assistant", home.text)
        self.assertEqual(staff.status_code, 200)
        self.assertIn("<title>Medbrief | Staff workspace</title>", staff.text)
        self.assertIn("Staff workspace", staff.text)
        self.assertIn("admin123", staff.text)
        self.assertEqual(chat_alias.status_code, 200)
        self.assertEqual(chat_alias.headers.get("cache-control"), "no-store")
        self.assertIn("Personal assistant", chat_alias.text)
        self.assertIn('id="callbackPhone"', home.text)
        self.assertIn("incomplete session will be discarded", home.text)
        self.assertIn("No hosted AI key or local model is configured", home.text)
        self.assertIn("ask for consent before collecting information", home.text)
        self.assertEqual(kiosk.status_code, 200)
        self.assertIn("ask for consent before collecting information", kiosk.text)
        self.assertIn("No hosted AI key or local model is configured", kiosk.text)
        self.assertIn('src="/demo_voice.js"', home.text)
        self.assertIn("https://clinicvoice-bkcw.onrender.com/", kiosk.text)
        self.assertEqual(voice_script.status_code, 200)
        self.assertEqual(voice_script.headers.get("cache-control"), "no-store")
        self.assertIn("listenOnce", voice_script.text)

    async def test_missing_gemini_key_error_directs_to_text_demo(self):
        session = create_session(
            self.store, "personal", SessionRequest(consent=True)
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            with self.assertRaises(HTTPException) as raised:
                await session.open_live()
        self.assertIn("guided text demo", raised.exception.detail)

    def test_personal_websocket_reports_safe_startup_errors(self):
        client = TestClient(app)
        with (
            patch("medbrief_backend.get_store", return_value=self.store),
            patch.object(
                ClinicSession,
                "open_live",
                new=AsyncMock(
                    side_effect=HTTPException(
                        status_code=503, detail="Assistant service is unavailable."
                    )
                ),
            ),
            patch.dict(os.environ, {"ALLOWED_ORIGINS": "http://testserver"}),
        ):
            with client.websocket_connect("/ws/personal") as websocket:
                websocket.send_json(
                    {
                        "type": "identity",
                        "consent": True,
                        "language": "en",
                        "specialty": "General Medicine",
                    }
                )
                response = websocket.receive_json()

        self.assertEqual(
            response,
            {"type": "error", "message": "Assistant service is unavailable."},
        )

    def test_summary_keeps_unknown_allergy_status_explicit(self):
        summary = build_summary(
            {"name": "Patient"},
            {"primary_complaint": "Patient reports knee pain"},
            "Orthopaedics",
            [{"speaker": "PATIENT", "text": "My knee hurts."}],
        )

        self.assertNotIn("allergy_status", summary["patient_reported"])
        self.assertIn("allergy_status", summary["missing_information"])
        self.assertEqual(
            summary["original_patient_statements"][0]["text"],
            "My knee hurts.",
        )

    def test_non_phone_session_requires_consent(self):
        with self.assertRaises(HTTPException) as raised:
            create_session(
                self.store,
                "kiosk",
                SessionRequest(consent=False),
            )

        self.assertEqual(raised.exception.status_code, 403)

    async def test_phone_session_can_start_without_consent_but_cannot_save_intake(self):
        session = create_session(
            self.store,
            "phone",
            SessionRequest(consent=False),
        )

        result = await session.execute_tool(
            "update_patient_information",
            {"intake": {"primary_complaint": "Chest discomfort"}},
        )
        self.assertEqual(result["status"], "error")
        self.assertNotIn("primary_complaint", session.intake)

    async def test_explicit_consent_unlocks_patient_reported_updates(self):
        session = create_session(
            self.store,
            "phone",
            SessionRequest(consent=False),
        )

        result = await session.execute_tool(
            "record_patient_consent",
            {"confirmed": True},
        )
        self.assertTrue(result["consent"])
        self.assertTrue(session.consent)

        await session.execute_tool(
            "update_patient_information",
            {
                "intake": {
                    "primary_complaint": "Patient reports knee pain",
                    "allergy_status": "Unknown",
                }
            },
        )
        self.assertEqual(
            session.intake["primary_complaint"],
            "Patient reports knee pain",
        )
        self.assertEqual(session.intake["allergy_status"], "Unknown")

    async def test_registration_and_symptoms_are_saved_as_they_are_collected(self):
        session = create_session(
            self.store,
            "kiosk",
            SessionRequest(consent=True),
        )

        result = await session.execute_tool(
            "update_patient_information",
            {
                "patient": {
                    "name": "A patient",
                    "age": "42",
                    "gender": "Woman",
                    "phone_number": "5550100",
                    "height": "165 cm",
                    "weight": "62 kg",
                },
                "intake": {
                    "primary_complaint": "Patient reports a headache",
                    "symptoms": "Headache since yesterday",
                },
            },
        )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.store.last_record["patient"]["age"], "42")
        self.assertEqual(self.store.last_record["patient"]["height"], "165 cm")
        self.assertEqual(
            self.store.last_record["intake"]["symptoms"],
            "Headache since yesterday",
        )

    async def test_stopped_personal_device_session_discards_partial_data(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=True),
            persist_on_updates=False,
        )

        await session.execute_tool("record_patient_consent", {"confirmed": True})
        await session.execute_tool(
            "update_patient_information",
            {
                "patient": {"name": "A patient"},
                "intake": {"primary_complaint": "Patient reports a headache"},
            },
        )
        session.append_transcript("PATIENT", "My head hurts.")
        await persist_session(session)

        self.assertIsNone(self.store.last_record)
        session.status = "completed"
        session.end_reason = "patient_stopped"
        self.assertFalse(should_persist_session_on_close(session))
        await persist_session(
            session, force=should_persist_session_on_close(session)
        )
        self.assertIsNone(self.store.last_record)
        self.assertEqual(session.patient["name"], "A patient")
        self.assertEqual(session.intake["primary_complaint"], "Patient reports a headache")

    async def test_normally_completed_personal_session_is_saved_once_complete(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=True),
            persist_on_updates=False,
        )
        await session.execute_tool(
            "update_patient_information",
            {
                "patient": {
                    "name": "A patient",
                    "age": "42",
                    "gender": "Woman",
                    "phone_number": "5550100",
                    "height": "165 cm",
                    "weight": "62 kg",
                },
                "intake": {
                    "primary_complaint": "Patient reports a headache",
                    "symptoms": "Headache since yesterday",
                    "duration": "Since yesterday",
                    "medical_history": "Patient reports no relevant history",
                    "current_medications": "Patient reports none",
                    "allergy_status": "No known allergies",
                },
            },
        )
        session.append_transcript("PATIENT", "My head hurts.")
        result = await session.execute_tool(
            "end_conversation", {"reason": "intake_confirmed"}
        )

        self.assertEqual(result, {"status": "ok"})
        self.assertTrue(should_persist_session_on_close(session))
        await persist_session(
            session, force=should_persist_session_on_close(session)
        )

        self.assertEqual(self.store.last_record["patient"]["name"], "A patient")
        self.assertEqual(
            self.store.last_record["intake"]["primary_complaint"],
            "Patient reports a headache",
        )
        self.assertEqual(
            self.store.last_record["intake"]["symptoms"],
            "Headache since yesterday",
        )
        self.assertEqual(
            self.store.last_record["transcript"][0]["text"],
            "My head hurts.",
        )
        self.assertTrue(session.completed_normally)

    async def test_personal_session_cannot_complete_without_registration_fields(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=True, patient={"name": "A patient"}),
            persist_on_updates=False,
        )

        result = await session.execute_tool(
            "end_conversation", {"reason": "intake_confirmed"}
        )

        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(
            result["missing_fields"],
            {
                "patient": ["age", "gender", "phone_number", "height", "weight"],
                "intake": [
                    "primary_complaint",
                    "symptoms",
                    "duration",
                    "medical_history",
                    "current_medications",
                    "allergy_status",
                ],
            },
        )
        self.assertFalse(session.completed_normally)
        self.assertEqual(session.status, "active")
        self.assertFalse(should_persist_session_on_close(session))

    async def test_personal_session_cannot_complete_without_saved_visit_details(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(
                consent=True,
                patient={
                    "name": "A patient",
                    "age": "42",
                    "gender": "Woman",
                    "phone_number": "5550100",
                    "height": "165 cm",
                    "weight": "62 kg",
                },
            ),
            persist_on_updates=False,
        )

        result = await session.execute_tool(
            "end_conversation", {"reason": "intake_confirmed"}
        )

        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(
            result["missing_fields"],
            {
                "patient": [],
                "intake": [
                    "primary_complaint",
                    "symptoms",
                    "duration",
                    "medical_history",
                    "current_medications",
                    "allergy_status",
                ],
            },
        )
        self.assertFalse(session.completed_normally)
        self.assertEqual(session.status, "active")
        self.assertFalse(should_persist_session_on_close(session))

    async def test_updates_reject_fields_outside_approved_schema(self):
        session = create_session(
            self.store,
            "kiosk",
            SessionRequest(consent=True),
        )
        result = await session.execute_tool(
            "update_patient_information",
            {
                "intake": {
                    "diagnosis": "Made up diagnosis",
                    "primary_complaint": "Patient reports a headache",
                }
            },
        )
        self.assertEqual(result["status"], "error")
        self.assertEqual(session.intake, {})
        self.assertNotIn("diagnosis", INTAKE_FIELDS)

    async def test_consent_requires_an_explicit_boolean(self):
        session = create_session(
            self.store,
            "phone",
            SessionRequest(consent=False),
        )
        result = await session.execute_tool(
            "record_patient_consent",
            {"confirmed": "false"},
        )

        self.assertEqual(result["status"], "error")
        self.assertFalse(session.consent)

    async def test_personal_session_can_start_and_ask_for_consent_in_conversation(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=False),
            persist_on_updates=False,
        )

        rejected_update = await session.execute_tool(
            "update_patient_information",
            {"patient": {"name": "A patient"}},
        )
        consent_result = await session.execute_tool(
            "record_patient_consent", {"confirmed": True}
        )

        self.assertEqual(rejected_update["status"], "error")
        self.assertNotIn("name", session.patient)
        self.assertEqual(consent_result["status"], "ok")
        self.assertTrue(session.consent)
        self.assertIsNone(self.store.last_record)

    async def test_human_help_stops_automated_intake(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=True),
            persist_on_updates=False,
        )
        result = await session.execute_tool(
            "request_human_help",
            {"reason": "Patient reports chest pain", "urgent": True},
        )

        self.assertTrue(session.needs_human)
        self.assertEqual(session.status, "completed")
        self.assertEqual(session.end_reason, "human_assistance_requested")
        self.assertIn("notified in real time", result["message"])
        self.assertIn("immediately", result["message"])
        self.assertTrue(should_persist_session_on_close(session))

    async def test_nonurgent_callback_request_requires_phone_to_be_on_record(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=True),
            persist_on_updates=False,
        )
        await session.execute_tool(
            "update_patient_information",
            {"patient": {"phone_number": "5550100"}},
        )

        result = await session.execute_tool(
            "request_human_help",
            {"reason": "Patient requests a callback", "urgent": False},
        )

        self.assertIn("callback number is on the record", result["message"])
        self.assertIn("not notified in real time", result["message"])

    async def test_human_help_without_callback_number_does_not_claim_staff_can_call(self):
        session = create_session(
            self.store,
            "personal",
            SessionRequest(consent=True),
            persist_on_updates=False,
        )

        result = await session.execute_tool(
            "request_human_help",
            {"reason": "Patient requests a callback", "urgent": False},
        )

        self.assertIn("no callback number is on the record", result["message"])
        self.assertIn("not notified in real time", result["message"])

    async def test_live_receiver_stays_open_across_response_turns(self):
        finished = asyncio.Event()
        live = FakeLive([[{"turn": 1}], [{"turn": 2}]])
        responses = []

        async def process(response):
            responses.append(response)
            if response["turn"] == 2:
                finished.set()

        await receive_live_responses(live, finished, process)

        self.assertEqual(responses, [{"turn": 1}, {"turn": 2}])
        self.assertEqual(live.receive_count, 2)

    def test_live_transcription_chunks_are_buffered_into_full_turns(self):
        session = create_session(
            self.store,
            "kiosk",
            SessionRequest(consent=True),
        )

        session.append_transcript_delta("PATIENT", "My knee")
        session.append_transcript_delta("PATIENT", " hurts when I walk.")
        session.append_transcript_delta(
            "PATIENT", "My knee hurts when I walk."
        )
        flushed = session.flush_transcripts()

        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0]["text"], "My knee hurts when I walk.")
        self.assertEqual(len(session.transcript), 1)

    async def test_appointment_booking_uses_and_reserves_real_slot(self):
        zone = ZoneInfo("Asia/Kolkata")
        next_day = (datetime.now(zone).date() + timedelta(days=1)).isoformat()
        with patch.dict(
            os.environ,
            {
                "APPOINTMENT_TIMEZONE": "Asia/Kolkata",
                "APPOINTMENT_START_TIME": "09:00",
                "APPOINTMENT_END_TIME": "10:00",
                "APPOINTMENT_SLOT_MINUTES": "30",
            },
        ):
            slots = appointment_slots_for_date(next_day)
            self.assertEqual(len(slots), 2)
            self.assertEqual(validated_slot_start(slots[0]["start_at"]).isoformat(), slots[0]["start_at"])

            first = create_session(
                self.store,
                "kiosk",
                SessionRequest(
                    consent=True,
                    patient={"name": "A patient", "phone_number": "5550100"},
                ),
            )
            booked = await first.execute_tool(
                "book_appointment", {"start_at": slots[0]["start_at"]}
            )
            self.assertEqual(booked["status"], "booked")
            self.assertEqual(
                booked["appointment_number"], booked["appointment_id"]
            )
            booked_start = validated_slot_start(booked["start_at"]).astimezone(zone)
            self.assertEqual(booked["local_date"], booked_start.date().isoformat())
            self.assertEqual(
                booked["local_time"], booked_start.strftime("%I:%M %p")
            )

            second = create_session(
                self.store,
                "kiosk",
                SessionRequest(
                    consent=True,
                    patient={"name": "Another patient", "phone_number": "5550101"},
                ),
            )
            conflict = await second.execute_tool(
                "book_appointment", {"start_at": slots[0]["start_at"]}
            )
            self.assertEqual(conflict["status"], "slot_unavailable")

    def test_staff_appointment_times_return_utc_and_hospital_timezone(self):
        self.store.appointment_records = [
            {
                "appointment_id": "reference",
                "start_at": datetime(2026, 12, 1, 6, 30),
                "status": "booked",
            }
        ]
        client = TestClient(app)
        with (
            patch("medbrief_backend.get_store", return_value=self.store),
            patch("medbrief_backend.require_staff_session"),
            patch.dict(os.environ, {"APPOINTMENT_TIMEZONE": "Asia/Kolkata"}),
        ):
            response = client.get(
                "/api/staff/appointments?date=2026-12-01"
            )

        self.assertEqual(response.status_code, 200)
        appointment = response.json()["appointments"][0]
        start_at = datetime.fromisoformat(appointment["start_at"])
        self.assertEqual(
            start_at.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%I:%M %p"),
            "12:00 PM",
        )
        self.assertEqual(appointment["timezone"], "Asia/Kolkata")

    def test_staff_session_cookie_replaces_api_key_auth(self):
        with patch.dict(
            os.environ,
            {"STAFF_USERNAME": "staff", "STAFF_PASSWORD": "long-test-password"},
        ):
            token = issue_staff_session("staff", "long-test-password")
            try:
                request = Request(
                    {
                        "type": "http",
                        "method": "GET",
                        "path": "/api/staff/me",
                        "headers": [
                            (
                                b"cookie",
                                f"{STAFF_SESSION_COOKIE}={token}".encode(),
                            )
                        ],
                    }
                )
                self.assertEqual(require_staff_session(request), "staff")
            finally:
                STAFF_SESSIONS.pop(token, None)

    def test_unsupported_specialty_does_not_fall_back_to_general_medicine(self):
        with self.assertRaises(HTTPException) as raised:
            create_session(
                self.store,
                "web",
                SessionRequest(consent=True, specialty="Neurology"),
            )

        self.assertEqual(raised.exception.status_code, 422)

    def test_browser_websocket_origin_must_be_allowlisted(self):
        with patch.dict(os.environ, {"ALLOWED_ORIGINS": "https://clinic.example"}):
            self.assertTrue(websocket_origin_allowed("https://clinic.example"))
            self.assertFalse(websocket_origin_allowed("https://untrusted.example"))
            self.assertTrue(websocket_origin_allowed(None))

    def test_browser_websocket_allows_same_origin_host_alias(self):
        with patch.dict(os.environ, {"ALLOWED_ORIGINS": ""}):
            self.assertTrue(
                websocket_origin_allowed(
                    "http://127.0.0.1:8000", "127.0.0.1:8000"
                )
            )
            self.assertFalse(
                websocket_origin_allowed(
                    "http://localhost:8000", "127.0.0.1:8000"
                )
            )
            self.assertFalse(
                websocket_origin_allowed(
                    "http://127.0.0.1:9000", "127.0.0.1:8000"
                )
            )


class MedbriefDemoModeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = ClinicStore(Path(self.temp_dir.name) / "medbrief.sqlite3")
        await self.store.initialize()

    async def asyncTearDown(self):
        self.temp_dir.cleanup()

    async def test_demo_keywords_and_unmatched_answers_are_saved_after_completion(self):
        session = create_demo_session(
            self.store, "personal", SessionRequest(consent=True)
        )
        self.assertIn("full name", demo_prompt(session))

        for answer in ("Omkar Ghatge", "34", "prefer not to say", "7666139232", "unknown", "unknown"):
            await handle_demo_message(session, answer)

        await handle_demo_message(session, "I am having fever")
        await handle_demo_message(session, "I feel weak and tired today")
        await handle_demo_message(session, "Since this morning")
        await handle_demo_message(session, "No relevant medical history")
        await handle_demo_message(session, "No current medicines")
        summary = await handle_demo_message(session, "No known allergies")
        self.assertIn("fever", summary["message"])

        await handle_demo_message(session, "yes")
        result = await handle_demo_message(session, "no")

        saved = await self.store.get_session(session["session_id"])
        self.assertTrue(result["saved"])
        self.assertEqual(saved["intake"]["primary_complaint"], "fever")
        self.assertEqual(saved["intake"]["symptoms"], "I feel weak and tired today")
        self.assertEqual(saved["status"], "completed")

    async def test_declined_consent_and_stopped_sessions_are_not_saved(self):
        declined = create_demo_session(
            self.store,
            "personal",
            SessionRequest(consent=False, patient={"name": "Must not be retained"}),
        )
        demo_prompt(declined)
        result = await handle_demo_message(declined, "no")
        self.assertFalse(result["saved"])
        self.assertEqual(declined["patient"], {})
        self.assertIsNone(await self.store.get_session(declined["session_id"]))

        stopped = create_demo_session(
            self.store, "kiosk", SessionRequest(consent=True)
        )
        demo_prompt(stopped)
        await handle_demo_message(stopped, "A patient")
        await stop_demo_session(stopped["session_id"])
        self.assertIsNone(await self.store.get_session(stopped["session_id"]))

    async def test_unchecked_demo_consent_discloses_audio_processing_before_intake(self):
        session = create_demo_session(
            self.store,
            "personal",
            SessionRequest(consent=False, patient={"name": "Must not be retained"}),
        )

        prompt = demo_prompt(session)
        self.assertIn("speech-recognition provider", prompt)
        self.assertIn("saved locally for staff review", prompt)
        self.assertIn("Stopping early discards this session", prompt)
        self.assertNotIn("name", session["patient"])

        result = await handle_demo_message(session, "yes")

        self.assertTrue(session["consent"])
        self.assertIn("full name", result["message"])
        self.assertIsNone(await self.store.get_session(session["session_id"]))

    async def test_sqlite_rejects_duplicate_appointment_times(self):
        start_at = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)
        record = {
            "appointment_id": "demo-reference",
            "start_at": start_at,
            "status": "unavailable",
        }
        self.assertTrue(await self.store.reserve_appointment(record))
        duplicate = {**record, "appointment_id": "another-reference"}
        self.assertFalse(await self.store.reserve_appointment(duplicate))

        reserved = await self.store.reserved_appointment_times(
            start_at - timedelta(minutes=1), start_at + timedelta(minutes=1)
        )
        appointments = await self.store.list_appointments(
            start_at - timedelta(minutes=1), start_at + timedelta(minutes=1)
        )
        self.assertEqual(reserved, {start_at})
        self.assertEqual(appointments[0]["start_at"], start_at)

    async def test_health_switches_conversation_mode_when_gemini_key_is_set(self):
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(store=self.store))
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            demo = await health(request)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            gemini = await health(request)

        self.assertEqual(demo["conversation_mode"], "demo")
        self.assertEqual(gemini["conversation_mode"], "gemini")
        self.assertTrue(demo["sqlite_configured"])


if __name__ == "__main__":
    unittest.main()
