"""
graceful_exit.py
20260804

Provide a graceful exit mechanism for all download scripts:
    - the first Ctrl+C stops starting new downloads, and waits for the
      in-flight downloads to finish, printing how many downloads are still
      running every few seconds;
    - the second Ctrl+C exits immediately.

The SIGINT handler is installed automatically when this module is imported,
and the in-flight downloads are joined automatically at exit (via atexit),
so every script that imports lib.downloader or lib.my_request supports this
mechanism without any further changes.
"""

import os
import time
import signal
import threading
import atexit

_stop_requested = False
_lock = threading.Lock()
_inflight_threads = []
_status_print_interval_in_seconds = 10


def is_stop_requested():
    """Check whether graceful shutdown has been requested.

    Returns:
        bool: True after a stop request has been recorded.
    """
    with _lock:
        return _stop_requested


def register_thread(thread):
    """Register a download thread to be awaited during graceful shutdown.

    Args:
        thread (threading.Thread): Download thread that must finish before normal process exit.
    """
    _inflight_threads.append(thread)


def has_inflight_downloads():
    """Check whether any registered download thread is still running.

    Returns:
        bool: True if at least one registered thread is alive.
    """
    return any(t.is_alive() for t in _inflight_threads)


def _start_status_printer():
    """Start a daemon thread that periodically reports pending downloads."""
    def _print_status():
        """Periodically report active download threads until all pending downloads finish."""
        while has_inflight_downloads():
            time.sleep(_status_print_interval_in_seconds)
            alive = [t for t in _inflight_threads if t.is_alive()]
            if alive:
                print(f'\nwaiting for the remaining {len(alive)} paper(s) '
                      f'to finish downloading...', flush=True)
    threading.Thread(target=_print_status, daemon=True).start()


def wait_for_inflight_downloads():
    """Wait for every active registered download thread to finish."""
    alive = [t for t in _inflight_threads if t.is_alive()]
    if not alive:
        return
    print(f'\nwaiting for {len(alive)} in-flight download(s) to finish...',
          flush=True)
    for t in alive:
        t.join()
    print('all in-flight downloads finished.', flush=True)


def _print_prompt(message):
    """Print a shutdown message surrounded by visible separators.

    Args:
        message (str): Shutdown or progress message to display.
    """
    print('\n' + '=' * 60, flush=True)
    print(message, flush=True)
    print('=' * 60, flush=True)


def _sigint_handler(signum, frame):
    """Stop scheduling downloads on the first interrupt and force exit on the second.

    When downloads are running, the first interrupt stops new work and reports pending transfers. If no transfer is
    running, exit immediately; a second interrupt forces process termination.

    Args:
        signum (int): Received signal number.
        frame (types.FrameType | None): Interrupted frame supplied by the signal module.

    Raises:
        SystemExit: The first interrupt arrives with no in-flight downloads.
    """
    global _stop_requested
    with _lock:
        if _stop_requested:
            # the second Ctrl+C: force exit immediately
            _print_prompt('force exit!')
            os._exit(1)
        if not has_inflight_downloads():
            # no download is running, just stop the whole script
            _print_prompt('Ctrl+C pressed, no in-flight download, exiting...')
            raise SystemExit(0)
        _stop_requested = True
    _print_prompt(
        'Ctrl+C pressed: stop starting new downloads and wait for\n'
        'in-flight downloads to finish.\n'
        'Press Ctrl+C again to force exit immediately.')
    _start_status_printer()


def _install():
    """Install the SIGINT handler when importing from the main Python thread."""
    try:
        signal.signal(signal.SIGINT, _sigint_handler)
    except ValueError:
        # not in the main thread, skip installing
        pass


_install()
atexit.register(wait_for_inflight_downloads)
