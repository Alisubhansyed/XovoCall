# XovoCall — AI Outbound Calling Agent

This project provides a production-ready solution for making outbound AI phone calls using LiveKit and Telnyx SIP trunks. The AI agent can place calls, wait for an answer, and hold a natural conversation with the recipient.

## 📂 Project Structure

| File | Description |
|------|-------------|
| `agent.py` | The main AI worker. It runs in the background, waits for dispatch jobs, and places outbound calls. |
| `make_call.py` | A utility script to trigger calls. It dispatches the agent to a unique room with the target phone number. |
| `setup_trunk.py` | Script to create or update the LiveKit SIP trunk with Telnyx credentials. |
| `transfer_call.md` | Guide for configuring and using SIP transfers. |
| `.env` | Local environment variables and secrets (ignored by Git). |
| `requirements.txt` | List of Python dependencies. |

---

## 🚀 Installation & Setup

### 1. Prerequisites

Ensure you have the following installed:
- **Python 3.9+**
- **uv** (recommended for fast package management) - [Install uv](https://github.com/astral-sh/uv)

### 2. LiveKit & Telnyx Credentials

You will need the following accounts:

1.  **LiveKit Cloud Account**: Get your Project URL, API Key, and Secret from [cloud.livekit.io](https://cloud.livekit.io).
2.  **Telnyx Account**:
    *   Buy a phone number in the Telnyx Mission Control Portal.
    *   Create an FQDN SIP connection pointed at your LiveKit SIP endpoint.
    *   Configure credential authentication and an outbound voice profile.
    *   Save the SIP username, password, and Telnyx number in E.164 format.
3.  **OpenAI / Deepgram Keys**:
    *   OpenAI API Key (for LLM and optional TTS)
    *   Deepgram API Key (for STT)

### 3. Installation Steps

1.  **Clone/Copy the project** to your local machine.
2.  **Open a terminal** in the project folder (`livekit-outbound-calls`).
3.  **Install dependencies** using `uv`:

    ```powershell
    # Create virtual environment
    uv venv

    # Install required packages
    uv pip install -r requirements.txt
    ```

### 4. Configuration

1.  **Create your env file**:
    ```powershell
    cp .env.example .env.local
    ```
2.  **Edit `.env.local`** and fill in your keys:
    ```env
    LIVEKIT_URL=wss://...
    LIVEKIT_API_KEY=...
    LIVEKIT_API_SECRET=...
    OPENAI_API_KEY=...
    DEEPGRAM_API_KEY=...
    
    # Telnyx SIP Config
    TELNYX_SIP_DOMAIN=sip.telnyx.com
    TELNYX_USERNAME=...
    TELNYX_PASSWORD=...
    TELNYX_OUTBOUND_NUMBER=+1...
    SIP_TRUNK_ID=ST_...
    ```
3.  **Configure the trunk**:
    *   Run `uv run python setup_trunk.py` to create the LiveKit outbound trunk.
    *   Copy the returned `SIP_TRUNK_ID` (starts with `ST_...`) into `.env` and `config.json`.

---

## 📞 How to Use

### Step 1: Start the Background Agent

Open a PowerShell terminal and run:

```powershell
uv run python agent.py start
```

*   **Wait** until you see the message: `INFO:livekit.agents:registered worker ...`
*   **Keep this terminal open.** This agent will listen for call requests.

### Step 2: Make a Call

Open a **separate** terminal window (keep the first one running) and run:

```powershell
uv run python make_call.py --to +919988776655 (your number)
```

*(Replace `+919988776655` with the actual number you want to call)*

### What Happens Next?

1.  `make_call.py` sends a "dispatch" request to LiveKit.
2.  LiveKit assigns the job to your running `agent.py`.
3.  The agent joins a secure room (e.g., `call-9148...`).
4.  The agent dials the phone number via the Telnyx SIP trunk.
5.  **When the user answers**, the agent will start listening and speaking.
6.  **Call Transfer**: You can ask the agent to transfer you.
    *   *Default*: "Transfer me." -> Transfers to the configured default number.
    *   *Custom*: "Transfer me to +1..." -> Transfers to the specific number.
    *   For detailed setup and troubleshooting, see [transfer_call.md](transfer_call.md).

---

## 🛠️ Troubleshooting

- **Agent not starting?**
    - Check `.env.local` is correct.
    - Ensure dependencies are installed (`uv pip install ...`).

- **Call not connecting?**
    - Check `SIP_TRUNK_ID` in `.env` or `config.json`.
    - Verify your Telnyx SIP credentials, outbound voice profile, allowed destinations, and balance.
    - Ensure the phone number includes the country code (e.g., `+91`).

- **No audio?**
    - Check OpenAI/Deepgram API keys.
    - Check the agent logs for errors.
