import asyncio
import logging
import sys

from .protocol import Peer
from .windows import contain_process_tree


async def main():
    from .app import Application

    peer = Peer()
    app = Application(peer)
    peer.handler = app.handle
    try:
        await peer.run()
    finally:
        await app.close()


def entry():
    if sys.argv[1:] == ["--local-worker"]:
        from .local_worker import main as run_worker
        run_worker()
        return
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
