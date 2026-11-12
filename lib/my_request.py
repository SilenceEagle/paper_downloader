"""
my_request.py
20240412
"""

import urllib
import random
from urllib.error import URLError, HTTPError
from lib.proxy import set_proxy_4_urllib_request
from lib import graceful_exit


def urlopen_with_retry(url, headers=dict(), retry_time=3, time_out=20,
                       raise_error_if_failed=True, proxy_ip_port=None,
                       ssl_context=None):
    """Fetch URL content with request headers and bounded retries.

    Args:
        url (str): URL to fetch.
        headers (dict[str, str]): HTTP request headers. Defaults to an empty dictionary.
        retry_time (int): Maximum number of request attempts. Defaults to 3.
        time_out (int | float): Timeout for each URL request, in seconds. Defaults to 20.
        raise_error_if_failed (bool): Raise ValueError after all attempts fail instead of returning None. Defaults to
            True.
        proxy_ip_port (str | None): Proxy address with an optional protocol prefix; None leaves the urllib opener
            unchanged.
            Defaults to None.
        ssl_context (ssl.SSLContext | None): Custom TLS context; None uses the default verified context. Defaults to
            None.

    Returns:
        bytes | None: Response body, or None after exhausted retries when raise_error_if_failed is False.

    Raises:
        ValueError: All attempts fail and raise_error_if_failed is True.
        SystemExit: A graceful stop is requested before a request attempt.
    """
    set_proxy_4_urllib_request(proxy_ip_port)
    req = urllib.request.Request(url=url, headers=headers)
    for r in range(retry_time):
        # stop retrying after the first Ctrl+C
        if graceful_exit.is_stop_requested():
            raise SystemExit(0)
        try:
            content = urllib.request.urlopen(
                req, timeout=time_out, context=ssl_context).read()
            return content
        except HTTPError as e:
            print('The server couldn\'t fulfill the request.')
            print('Error code: ', e.code)
            s = random.randint(min(3**(r+1), 27), min(7**(r+1), 30))
            print(f'random sleeping {s} seconds and doing {r + 1}/{retry_time}'
                  f'-th retrying...')
        except URLError as e:
            print('We failed to reach a server.')
            print('Reason: ', e.reason)
            s = random.randint(min(3**(r+1), 27), min(7**(r+1), 30))
            print(f'random sleeping {s} seconds and doing {r + 1}/{retry_time}'
                  f'-th retrying...')
    if raise_error_if_failed:
        raise ValueError(f'Failed to open {url} after trying {retry_time} '
                         f'times!')
    else:
        return None


