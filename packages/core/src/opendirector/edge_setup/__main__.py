"""Protected installer child: structured progress out, cancellation on stdin."""
import argparse
import json
import os
import signal
import sys
import threading

from . import SetupError, download_model, plan_install, validate_offline
from .checks import network_smoke, preflight


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('plan', 'download', 'verify', 'preflight', 'network-check'))
    parser.add_argument('--destination', required=True)
    arguments = parser.parse_args(argv)
    stop = threading.Event()

    def emit(kind, **data):
        print(json.dumps({'version': 1, 'type': kind, **data}, ensure_ascii=True), flush=True)

    def cancel_input():
        # os.read avoids holding Python's buffered stdin lock in a daemon
        # thread while the installer exits with its input pipe still open.
        pending = b''
        while chunk := os.read(sys.stdin.fileno(), 4096):
            pending += chunk
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                if len(line) > 4096:
                    stop.set()
                    return
                try:
                    if json.loads(line) == {'action': 'cancel'}:
                        stop.set()
                        return
                except (ValueError, UnicodeError):
                    continue
            if len(pending) > 4096:
                stop.set()
                return
        if arguments.action == 'download':
            stop.set()

    threading.Thread(target=cancel_input, daemon=True).start()
    for name in ('SIGINT', 'SIGTERM'):
        signal.signal(getattr(signal, name), lambda *_: stop.set())
    try:
        if arguments.action == 'plan':
            result = plan_install(arguments.destination)
        elif arguments.action == 'preflight':
            result = preflight(arguments.destination)
        else:
            operation = {'download': download_model, 'verify': validate_offline, 'network-check': network_smoke}[arguments.action]
            result = operation(arguments.destination, cancelled=stop.is_set,
                               progress=lambda value: emit('progress', **value))
        emit('complete', action=arguments.action, result=result)
        return 0
    except SetupError as error:
        emit('error', code=error.code, facts=error.facts)
        return 2 if error.code == 'cancelled' else 1
    except (OSError, ValueError):
        emit('error', code='setup_failed', facts={})
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
