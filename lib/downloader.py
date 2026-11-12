"""
downloader.py
20210624
"""
import time
from lib import IDM
import requests
import os
import random
from tqdm import tqdm
from threading import Thread
from lib.proxy import get_proxy_4_requests
from lib import graceful_exit

# a downloaded file smaller than this is almost certainly an error page
# (e.g. the OpenReview rate-limit json) rather than a real paper, so it will
# be re-downloaded instead of being treated as a valid file
MIN_VALID_FILE_SIZE = 10 * 1024  # 10 KB


def is_valid_downloaded_file(file_path):
    """Check whether a downloaded file exists and meets the minimum valid size.

    Args:
        file_path (str): Full pathname of the downloaded file to validate.

    Returns:
        bool: True if the file exists and is at least MIN_VALID_FILE_SIZE bytes long.
    """
    return os.path.exists(file_path) and \
        os.path.getsize(file_path) >= MIN_VALID_FILE_SIZE


def shorten_title(name, head_words=2, tail_words=1):
    """Abbreviate a slugified paper title for compact download progress messages.

    For example, a long title can become 'prompt-optimization...reasoning'. Titles already short enough are returned
    unchanged.

    Args:
        name (str): Original filename or slugified paper title.
        head_words (int): Number of leading title words to retain. Defaults to 2.
        tail_words (int): Number of trailing title words to retain. Defaults to 1.

    Returns:
        str: Abbreviated title retaining the requested leading and trailing words.
    """
    words = name.split('-')
    if len(words) <= head_words + tail_words:
        return name
    return '-'.join(words[:head_words]) + '...' + '-'.join(words[-tail_words:])


def _download(urls, save_path, time_sleep_in_seconds=5, is_random_step=True,
              verbose=False, proxy_ip_port=None, cookies=None):
    """Start a requests download thread and wait for the configured scheduling interval.

    The download runs in a registered non-daemon thread. The scheduling delay does not wait for completion, and graceful
    shutdown waits for registered download threads.

    Args:
        urls (str): URL of the file to download.
        save_path (str): Full destination pathname of the downloaded file.
        time_sleep_in_seconds (int | float): Delay after submitting a download, in seconds. Defaults to 5.
        is_random_step (bool): Randomize each delay between 0.5 and 1.5 times the configured interval. Defaults to True.
        verbose (bool): Print additional progress or diagnostic information. Defaults to False.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.
        cookies (dict[str, str] | None): Cookies forwarded to the requests backend; None sends no explicit cookies.
            Defaults to None.
    """

    # do not start new downloads after the first Ctrl+C
    if graceful_exit.is_stop_requested():
        return

    def __download(urls, save_path, proxy_ip_port, cookies):
        """Stream a file with bounded HTTP retries and report download failures.

        Args:
            urls (str): URL of the file to download.
            save_path (str): Full destination pathname of the downloaded file.
            proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            cookies (dict[str, str] | None): Cookies forwarded to the requests backend; None sends no explicit cookies.
        """
        head, tail = os.path.split(save_path)
        # debug
        # print(f'downloading {tail}')
        proxies = get_proxy_4_requests(proxy_ip_port)
        headers = {'User-Agent':
                   'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                   'AppleWebKit/537.36 (KHTML, like Gecko) '
                   'Chrome/149.0.0.0 Safari/537.36'}
        max_retry_time = 5
        r = None
        for retry in range(max_retry_time):
            r = requests.get(urls, stream=True, proxies=proxies,
                             cookies=cookies, headers=headers)
            if r.status_code == 200:
                break
            if r.status_code == 429:
                # OpenReview rate limits the API to 5 requests per ~17
                # seconds, wait a while and retry
                print(f'[429 rate limited] retrying {shorten_title(tail)} '
                      f'in 30 seconds ({retry + 1}/{max_retry_time})...')
                r.close()
                time.sleep(30)
                continue
            print(f'failed to download {shorten_title(tail)}: '
                  f'HTTP {r.status_code}')
            r.close()
            return
        if r.status_code != 200:
            print(f'failed to download {shorten_title(tail)}: still rate '
                  f'limited after {max_retry_time} retries')
            return
        content_type = r.headers.get('content-type', '')
        if 'json' in content_type.lower() or 'html' in content_type.lower():
            # error pages (e.g. the rate-limit json) are never valid files
            print(f'failed to download {shorten_title(tail)}: got an error '
                  f'page (content-type: {content_type})')
            r.close()
            return
        content_length = r.headers.get('content-length')
        if content_length is None:
            print(f'\twarning: no content-length header for '
                  f'{shorten_title(tail)}')
            length = None  # tqdm will not show the percentage
        else:
            # file size in MB
            length = round(int(content_length) / 1024**2, 2)
        if '' != head:
            os.makedirs(head, exist_ok=True)
        # remove the file left by a previous failed run, otherwise the new
        # content would be appended after the junk
        if os.path.exists(save_path):
            os.remove(save_path)
        process_bar = tqdm(
            colour='blue', total=length, unit='MB',
            desc=shorten_title(tail), initial=0)
        for part in r.iter_content(1024 ** 2):
            # update the progress bar with the real bytes downloaded, so
            # that it never exceeds 100%
            process_bar.update(len(part) / 1024**2)
            with open(save_path, 'ab') as file:
                file.write(part)
        r.close()

    # set daemon as False to continue downloading even if the main threading
    # has been killed due to KeyboardInterrupt
    t = Thread(
        target=__download, args=(urls, save_path, proxy_ip_port, cookies),
        daemon=False)
    graceful_exit.register_thread(t)
    t.start()

    if is_random_step:
        time_sleep_in_seconds = random.uniform(
            0.5 * time_sleep_in_seconds,
            1.5 * time_sleep_in_seconds,
        )
    if verbose:
        print(f'\t random sleep {time_sleep_in_seconds: .2f} seconds')
    time.sleep(time_sleep_in_seconds)


class Downloader(object):
    def __init__(self, downloader=None, is_random_step=True,
                 proxy_ip_port=None):
        """Configure a download backend, request proxy, and scheduling interval behavior.

        Args:
            downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to None.
            is_random_step (bool): Randomize each delay between 0.5 and 1.5 times the configured interval. Defaults to
                True.
            proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
                Defaults to None.

        Raises:
            ValueError: downloader is neither None nor 'IDM' (case-insensitive).
        """
        super(Downloader, self).__init__()
        if downloader is not None and downloader.lower() not in ['idm']:
            raise ValueError(
                f'''ERROR: Unsupported downloader: {downloader}, '''
                f'''we currently only support'''
                f''' None (means python's requests) or "IDM" '''
            )

        self.downloader = downloader
        self.is_random_step = is_random_step
        self.proxy_ip_port = proxy_ip_port

    def download(self, urls, save_path, time_sleep_in_seconds=5, cookies=None):
        """Submit a file download to the configured backend.

        Existing files that satisfy the minimum-size check are skipped. With the requests backend, the download runs in
        a registered thread; IDM receives an external download request.

        Args:
            urls (str): URL of the file to download.
            save_path (str): Full destination pathname of the downloaded file.
            time_sleep_in_seconds (int | float): Delay after submitting a download, in seconds. Defaults to 5.
            cookies (dict[str, str] | None): Cookies forwarded to the requests backend; None sends no explicit cookies.
                Defaults to None.
        """
        # do not start new downloads after the first Ctrl+C
        if graceful_exit.is_stop_requested():
            return
        # also re-download suspiciously small files left by previous failed
        # runs (e.g. the 287-byte rate-limit error pages)
        if not is_valid_downloaded_file(save_path):
            if self.downloader is None:
                _download(
                    urls=urls,
                    save_path=save_path,
                    time_sleep_in_seconds=time_sleep_in_seconds,
                    is_random_step=self.is_random_step,
                    proxy_ip_port=self.proxy_ip_port,
                    cookies=cookies
                )
            elif self.downloader.lower() == 'idm':
                IDM.download(
                    urls=urls,
                    save_path=save_path,
                    time_sleep_in_seconds=time_sleep_in_seconds,
                    is_random_step=self.is_random_step
                )
