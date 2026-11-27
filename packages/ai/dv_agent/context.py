"""Ephemeral execution context. Application data is owned by the desktop host."""
import copy
import time


def now():
    return int(time.time() * 1000)


class ExecutionConfig:
    def __init__(self, config, host):
        self.settings = copy.deepcopy(config)
        self.host = host

    async def secret(self, key):
        kind, identifier = key.split(":", 1)
        return await self.host("credential." + kind, {"id": identifier})
