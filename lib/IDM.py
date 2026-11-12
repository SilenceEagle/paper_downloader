import subprocess
import os
import time
import random
from lib import graceful_exit


def download(urls, save_path, time_sleep_in_seconds=5, is_random_step=True,
             verbose=False):
    """Submit a download URL and destination filename to Internet Download Manager.

    The function starts the IDM command without waiting for the transfer to finish, then sleeps for the configured
    scheduling interval.

    Args:
        urls (str): URL of the file to download.
        save_path (str): Full destination pathname of the downloaded file.
        time_sleep_in_seconds (int | float): Delay after submitting a download, in seconds. Defaults to 5.
        is_random_step (bool): Randomize each delay between 0.5 and 1.5 times the configured interval. Defaults to True.
        verbose (bool): Print additional progress or diagnostic information. Defaults to False.
    """
    # do not start new downloads after the first Ctrl+C
    if graceful_exit.is_stop_requested():
        return
    idm_path = r'"C:\Program Files (x86)\Internet Download Manager\IDMan.exe"'  # should replace by the local IDM path
    basic_command = [idm_path, '/d', 'xxxx', '/p', 'xxx', '/f', 'xxxx', '/n']
    head, tail = os.path.split(save_path)
    if '' != head:
        os.makedirs(head, exist_ok=True)
    basic_command[2] = urls
    basic_command[4] = head
    basic_command[6] = tail
    p = subprocess.Popen(' '.join(basic_command))
    # p.wait()
    if is_random_step:
        time_sleep_in_seconds = random.uniform(
            0.5 * time_sleep_in_seconds,
            1.5 * time_sleep_in_seconds,
        )
    if verbose:
        print(f'\t random sleep {time_sleep_in_seconds: .2f} seconds')
    time.sleep(time_sleep_in_seconds)


