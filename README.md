# Medbrief demo

This folder is an independent demo copy. It does not modify the original
Medbrief project. It uses SQLite for local persistence and starts without
MongoDB, an AI key, Python installed on the host, or a `.env` file.

## Start with Docker

Install Docker Desktop, then from this folder run:

```sh
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000) for the patient chat,
[http://localhost:8000/kiosk](http://localhost:8000/kiosk) for the kiosk, or
[http://localhost:8000/staff](http://localhost:8000/staff) for the staff
dashboard. Stop the app with `Ctrl+C`; run `docker compose down` to stop it
later. The first build needs an internet connection to download the base
container and Python packages. After the image has been built, the app backend
starts without an AI model key. Spoken answers use the browser's speech
recognition, which may send audio to the browser provider's service.

If port 8000 is already in use, set `MEDBRIEF_PORT` in `.env` to an
available host port (for example `8002`) and open that port instead.

The SQLite database is stored in `data/medbrief.sqlite3` and mounted into
the container, so completed sessions and appointments survive container
restarts. Incomplete sessions are kept only in memory and discarded if stopped
before completion.

## Demo sign-in

- Username: `admin`
- Password: `admin123`

These public demo credentials are deliberately simple. This is a demonstration
only: change them using `STAFF_USERNAME` and `STAFF_PASSWORD` before exposing
the app publicly, and never enter real patient information.

## Conversation modes

With no `GEMINI_API_KEY`, chat and kiosk provide a spoken demo using browser
speech recognition and speech output. The conversation logic remains
rules-based: it asks fixed questions and matches a small keyword list (for
example, “I am having fever” records “fever”). If no keyword matches, the
patient's complete answer is saved in that field. This does not provide natural
conversation and may misunderstand answers; it is less capable than the full
prototype at [clinicvoice-bkcw.onrender.com](https://clinicvoice-bkcw.onrender.com/).
Natural, flexible conversation requires a hosted AI model key or a configured
local model.

To switch to Gemini Live voice mode, copy `.env.example` to `.env`, add a valid
`GEMINI_API_KEY`, and restart the container:

```sh
docker compose up --build
```

The key is never included in the repository or image. Gemini processes
conversation audio externally. For another hosted or local AI voice provider,
the backend needs an adapter for that provider; this demo includes Gemini as
the optional natural-conversation provider.

## Configuration

Docker Compose has defaults for every setting needed to start. `.env.example`
lists optional environment variables; a `.env` file is not required. Compose
automatically reads `.env` when present. To override defaults, set environment
variables or create a local `.env` file. Do not commit credentials.

Key settings:

- `DATABASE_PATH`: local SQLite file; in Docker the path is fixed to
  `/app/data/medbrief.sqlite3`.
- `STAFF_USERNAME` and `STAFF_PASSWORD`: demo login defaults above.
- `GEMINI_API_KEY` and `GEMINI_MODEL`: enable the Gemini Live voice experience.
- `APPOINTMENT_TIMEZONE`, `APPOINTMENT_START_TIME`,
  `APPOINTMENT_END_TIME`, and `APPOINTMENT_SLOT_MINUTES`: configure the
  internal appointment calendar.

## Data and demo limitations

- Completed intake sessions, staff-help requests, appointment bookings, and
  staff schedule blocks are saved in the local SQLite database. Stopping an
  intake before completion discards that partial session.
- The default voice demo runs in English, Hindi, or Marathi for its fixed
  prompts. Browser speech recognition may send audio to the browser's provider;
  the intake itself uses only its built-in keyword rules. Unmatched answers
  are retained verbatim as the patient's report, not interpreted as a diagnosis.
- Appointment slots are internal demo slots and are not synchronized with an
  external hospital calendar or HIS/EHR.
- Staff-help requests appear in the dashboard but do not notify staff or
  guarantee a callback. Patients must contact hospital staff directly for
  urgent help.
- The dashboard displays session transcripts and patient-reported data. Use
  only synthetic demo information unless the system has been reviewed and
  approved for real patient data.

Run the backend tests with:

```sh
python -m unittest medbrief_backend_tests
```
