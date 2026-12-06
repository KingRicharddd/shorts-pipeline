"""`python -m engine --port 8791 --data <dir> --token <secret> [--demo] [--dev]` (run with `app\\` as the working directory).

The app leaves `--token` out and passes the secret in the environment variable SHORTS_PIPELINE_TOKEN instead."""
from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Optional

from . import __version__

TOKEN_ENV = "SHORTS_PIPELINE_TOKEN"  # where the app puts the token when --token is left out


def _wait_for_exit(pid: int, then) -> None:
    """Block until process `pid` ends, then call `then`. If the process can't be watched, do nothing (never kill a healthy engine)."""
    import time

    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return
        k32.WaitForSingleObject(handle, 0xFFFFFFFF)
        k32.CloseHandle(handle)
    else:
        while True:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(1.0)
    then()


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m engine", description="Shorts Pipeline engine (scan to the finished Short file; the app posts nothing).")
    p.add_argument("--port", type=int, default=8791, help="port on 127.0.0.1 (0 picks a free one; READY reports it)")
    p.add_argument("--data", required=True, help="folder for pipeline.db (created if missing); nothing is written elsewhere")
    p.add_argument("--token", default=None, help=f"shared secret every request must carry; empty string turns auth off. Left out: taken from the environment variable {TOKEN_ENV}")
    p.add_argument("--demo", action="store_true", help="on first run also seed sample jobs across the board")
    p.add_argument("--dev", action="store_true", help="report dev=true to the interface")
    p.add_argument("--speed", type=float, default=None, help="time multiplier for the fake workers (default env ENGINE_SPEED or 1)")
    p.add_argument("--parent-pid", type=int, default=None, help="exit when this process ends (the app window), so a crashed app never leaves the engine running")
    args = p.parse_args(argv)
    # The app passes the token in the environment, because a command line can be read by any program on the PC.
    # It is taken out of the environment at once, so the tools the engine runs (ffmpeg, yt-dlp, Higgsfield) never inherit it.
    from_env = os.environ.pop(TOKEN_ENV, None)
    token = args.token if args.token is not None else from_env
    if token is None or (args.token is None and not token):
        p.error(f'give --token <secret>, or set {TOKEN_ENV} (only an explicit --token "" turns auth off)')

    for stream in (sys.stderr, sys.stdout):
        try:
            stream.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("engine")

    from .api import make_server
    from .scheduler import Engine

    try:
        engine = Engine(args.data, speed=args.speed, demo=args.demo, dev=args.dev)
        engine.auto_kit = True  # titles, description, hashtags and covers as soon as a Short is approved
    except OSError as e:
        log.error("cannot open the data folder %r: %s", args.data, e)
        return 2
    try:
        server = make_server(engine, args.port, token)
    except OSError as e:
        log.error("cannot listen on 127.0.0.1:%s: %s", args.port, e)
        engine.stop()
        return 2
    engine.start()
    port = server.server_address[1]
    log.info("engine %s listening on 127.0.0.1:%s (data %s, speed x%s, pid %s)", __version__, port, os.path.abspath(args.data), engine.speed, os.getpid())
    if args.parent_pid:
        import threading

        def gone() -> None:
            log.warning("parent process %s ended; shutting down", args.parent_pid)
            server.shutdown()

        threading.Thread(target=_wait_for_exit, args=(args.parent_pid, gone), name="parent-watch", daemon=True).start()
    print(f"READY {port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
