import asyncio
import os

from dotenv import load_dotenv
from livekit import api


load_dotenv(".env")


async def main():
    trunk_id = os.getenv("SIP_TRUNK_ID")
    address = os.getenv("TELNYX_SIP_DOMAIN", "sip.telnyx.com")
    username = os.getenv("TELNYX_USERNAME")
    password = os.getenv("TELNYX_PASSWORD")
    number = os.getenv("TELNYX_OUTBOUND_NUMBER")

    placeholders = {"...", "your_username", "your_password", "+91XXXXXXXXXX"}
    missing = [
        name
        for name, value in (
            ("TELNYX_USERNAME", username),
            ("TELNYX_PASSWORD", password),
            ("TELNYX_OUTBOUND_NUMBER", number),
        )
        if not value or value in placeholders
    ]
    if missing:
        print(f"Error: missing required .env values: {', '.join(missing)}")
        return

    trunk = api.SIPOutboundTrunkInfo(
        name="Telnyx Outbound Trunk",
        address=address,
        auth_username=username,
        auth_password=password,
        numbers=[number],
        # This makes Telnyx choose credential authentication on the first
        # INVITE instead of matching a shared LiveKit Cloud source IP.
        headers_to_attributes={"X-Telnyx-Username": username},
    )

    print(f"{'Updating' if trunk_id else 'Creating'} Telnyx SIP trunk")
    print(f"  Address: {address}")
    print(f"  Username: {username}")
    print(f"  Numbers: [{number}]")

    lkapi = api.LiveKitAPI()
    try:
        if trunk_id:
            result = await lkapi.sip.update_outbound_trunk(trunk_id, trunk)
        else:
            result = await lkapi.sip.create_outbound_trunk(
                api.CreateSIPOutboundTrunkRequest(trunk=trunk)
            )

        print("\nTelnyx SIP trunk configured successfully.")
        print(f"SIP_TRUNK_ID={result.sip_trunk_id}")
        if not trunk_id:
            print("Add the SIP_TRUNK_ID above to .env and config.json.")
    except Exception as e:
        print(f"\nFailed to configure Telnyx trunk: {e}")
    finally:
        await lkapi.aclose()


if __name__ == "__main__":
    asyncio.run(main())
