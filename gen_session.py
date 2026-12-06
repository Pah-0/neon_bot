"""Generate a neonize session database by pairing a new linked device.

Usage:
    PH_NUMBER=<number> python gen_session.py        pair-code (enter the code on the phone)
    python gen_session.py qr                        QR code (scan with the phone)

Environment:
    WA_DB                   session database path/URL (required)
    PH_NUMBER               phone number for pair-code mode
    FORCE_ANDROID_CLIENT    when true, pair as an Android phone-class
                            companion (receives view-once messages);
                            requires neonize >= 0.3.13.8

The script stops as soon as the client connects; the session database
is then ready to use (e.g. by setting WA_DB for the bot).
"""

import asyncio
import logging
import signal
import sys
import traceback

from decouple import config
from neonize.aioze.client import NewAClient
from neonize.aioze.events import ConnectedEv
from neonize.proto.waCompanionReg.WAWebProtobufsCompanionReg_pb2 import DeviceProps
from neonize.utils import log
from neonize.utils.enum import ClientType

log.setLevel(logging.DEBUG)

FORCE_ANDROID_CLIENT = config("FORCE_ANDROID_CLIENT", default=False, cast=bool)

client = NewAClient(
    config("WA_DB"),
    props=(
        DeviceProps(os="13", platformType=DeviceProps.ANDROID_PHONE)
        if FORCE_ANDROID_CLIENT
        else None
    ),
)
pn = config("PH_NUMBER", default="")

qr = len(sys.argv) > 1


@client.event(ConnectedEv)
async def on_connected(client: NewAClient, __: ConnectedEv):
    log.info("Connected; session saved, stopping.")
    await client.stop()


@client.paircode
async def on_paircode(client: NewAClient, code: str, connected: bool = True):
    log.info("Pair code: %s", code)


async def on_exit():
    await client.stop()


async def gen():
    loop = asyncio.get_running_loop()
    for signame in {"SIGINT", "SIGTERM", "SIGABRT"}:
        try:
            loop.add_signal_handler(
                getattr(signal, signame),
                lambda: asyncio.create_task(on_exit()),
            )
        except NotImplementedError:
            pass
    if not qr and pn:
        payload = client.prepare_pair_phone_payload(
            pn,
            show_push_notification=True,
            client_type=ClientType.ANDROID if FORCE_ANDROID_CLIENT else None,
        )
        await client.connect(payload)
    else:
        await client.connect()
    await client.idle()


if __name__ == "__main__":
    try:
        asyncio.run(gen())
    except Exception:
        traceback.print_exc()
