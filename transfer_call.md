# SIP Call Transfer Guide

This project uses LiveKit SIP REFER for cold transfers through Telnyx.

## Environment

```env
LIVEKIT_URL=wss://...
LIVEKIT_API_KEY=...
LIVEKIT_API_SECRET=...

TELNYX_SIP_DOMAIN=sip.telnyx.com
TELNYX_USERNAME=your_telnyx_sip_username
TELNYX_PASSWORD=your_telnyx_sip_password
TELNYX_OUTBOUND_NUMBER=+15551234567
SIP_TRUNK_ID=ST_XXXXXXXXXXXX
DEFAULT_TRANSFER_NUMBER=+15557654321
```

Use E.164 numbers, including the leading `+` and country code.

## Setup

In Telnyx, create an FQDN SIP connection, point it at the SIP endpoint shown in
your LiveKit project, configure credential authentication, assign an outbound
voice profile, and associate your Telnyx phone number with the connection.

Then create or update the LiveKit outbound trunk:

```powershell
uv run python setup_trunk.py
```

If the script creates a trunk, copy the printed `SIP_TRUNK_ID` into `.env` and
`config.json`.

## Run and test

Start the worker:

```powershell
uv run python agent.py dev
```

From another terminal, initiate an outbound call:

```powershell
uv run python make_call.py --to +15551234567
```

Ask the agent to transfer you to a human. The agent sends a SIP REFER to
`sip:<DEFAULT_TRANSFER_NUMBER>@sip.telnyx.com`.

## Troubleshooting

| Error | Check |
|---|---|
| 401/407 authentication failure | Confirm `TELNYX_USERNAME` and `TELNYX_PASSWORD` match the FQDN connection credentials, then rerun `setup_trunk.py`. |
| 408 timeout | Confirm `TELNYX_SIP_DOMAIN=sip.telnyx.com`, the destination is allowed by the outbound voice profile, and the number uses E.164 format. |
| Transfer disconnects without ringing | Confirm external SIP transfers are enabled for the Telnyx connection and inspect Telnyx SIP Call Flow logs. |
| Missing trunk | Add the `SIP_TRUNK_ID` printed by `setup_trunk.py` to `.env` and `config.json`. |
