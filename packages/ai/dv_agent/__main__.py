import asyncio
import logging
import sys

from .app import Application
from .protocol import Peer
from .windows import contain_process_tree


async def main():
    peer = Peer()
    app = Application(peer)
    peer.handler = app.handle
    try:
        await peer.run()
    finally:
        await app.close()


def entry():
    logging.basicConfig(stream=sys.stderr, level=logging.CRITICAL)
    contain_process_tree()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        print("AI backend stopped unexpectedly; credentials omitted.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    entry()
