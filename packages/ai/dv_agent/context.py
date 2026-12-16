"""Ephemeral execution context. Application data is owned by the desktop host."""
import copy
import time


def now():
    return int(time.time() * 1000)


class ExecutionConfig:
    def __init__(self, config, host):
        self.settings = copy.deepcopy(config)
        self.host = host

    async def secret(self, key, *, allow_shared_model_key=True):
        kind, identifier = key.split(":", 1)
        args = {"id": identifier}
        if kind == "model" and not allow_shared_model_key:
            args["allowSharedModelKey"] = False
        return await self.host("credential." + kind, args)
