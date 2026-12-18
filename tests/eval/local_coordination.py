"""Keep room coordination inside a test server's own process.

A server started for an evaluation or a browser journey has no Hub of its
own, and the Hub in daily use must not be what a test reads rooms from or
binds its temporary stores to. Left as it is, startup marks the import into
the shared repositories as pending and every read of rooms answers 503 for
as long as the server lives.

`install()` replaces the binding step, before the application's lifespan
runs, with one that leaves the local stores as the authority: they live in
the server's own data folder, which the harness makes temporary. Nothing in
the application changes: a server started without this still answers 503
when it has no Hub.
"""
from __future__ import annotations


def install():
    from src import shared_coordination

    def configure(group_coordinator=None):
        shared_coordination._bound = False
        shared_coordination._pending = False
        return shared_coordination.status()

    async def resume_import_async(group_coordinator):
        return shared_coordination.status()

    shared_coordination.configure = configure
    shared_coordination.resume_import = lambda group_coordinator: shared_coordination.status()
    shared_coordination.resume_import_async = resume_import_async
    return shared_coordination
