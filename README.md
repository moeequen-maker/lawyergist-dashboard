# LawyerGist Pro Dashboard

A professional, hostable outreach dashboard for LawyerGist.

## What it does
- lawyer lead management
- free-profile claim outreach
- outbound SMS via Twilio
- outbound calls via Twilio
- inbound SMS handling with STOP/START logic
- claim tracking
- premium-interest tracking
- activity logs
- admin-token protection
- optional OpenAI SMS personalization

## Quick start

```bash
cp .env.example .env
# fill in your keys and links
./run.sh
```

Open:

```text
http://localhost:8000/?admin_token=YOUR_ADMIN_TOKEN
```

## Twilio setup
Point your Twilio number webhooks to:

- Voice webhook: `POST https://YOUR-DOMAIN/twilio/voice/incoming`
- Messaging webhook: `POST https://YOUR-DOMAIN/twilio/sms/incoming`
- Status callback: `POST https://YOUR-DOMAIN/twilio/status`

## Hosting
You can host this on:
- Railway
- Render
- DigitalOcean
- VPS with Docker
- any server that can run Python + FastAPI

## Docker

```bash
docker compose up --build
```

## CSV columns
Use these headers:

```text
first_name,last_name,firm_name,practice_area,city,state,phone,email,claim_url,notes
```

## Notes
- This app does not bypass consent rules.
- Use proper opt-in / compliance workflows before sending marketing outreach.
- For live calls and SMS, you must add real Twilio credentials.
