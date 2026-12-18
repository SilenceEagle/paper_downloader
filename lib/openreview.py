"""
openreview.py
20230104
"""

import time
import sys
import ssl
import tempfile
from dataclasses import dataclass
from typing import Optional, Union
import requests
from tqdm import tqdm
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.keys import Keys
from selenium.common.exceptions import InvalidSessionIdException
from selenium.common.exceptions import NoSuchElementException
from selenium.common.exceptions import NoSuchWindowException
from selenium.common.exceptions import StaleElementReferenceException
from selenium.common.exceptions import TimeoutException
from selenium.common.exceptions import SessionNotCreatedException
import os
import shutil
# https://stackoverflow.com/questions/295135/turn-a-string-into-a-valid-filename
from slugify import slugify
from lib.downloader import Downloader, shorten_title, \
    is_valid_downloaded_file
from lib import graceful_exit
import urllib
import base64
import atexit
import random
import re
import json
from datetime import datetime, timezone
from lib.arxiv import get_pdf_link_from_arxiv

try:
    import undetected_chromedriver as uc
    _HAS_UNDETECTED_CHROMEDRIVER = True
except ImportError:
    _HAS_UNDETECTED_CHROMEDRIVER = False

# browsers opened by this module, quit at exit even when the script is
# interrupted by Ctrl+C (SystemExit skips the normal driver.quit() calls,
# leaving zombie chrome processes that lock the user profile directory)
_opened_drivers = []
_OPENREVIEW_PROFILE_DIR = os.path.join(os.path.expanduser('~'), '.openreview_chrome_profile')
_OPENREVIEW_403_BACKOFF = 15
_OPENREVIEW_RECOVERY_DELAYS = (30, 60, 120)


class _OpenReviewAccessBlocked(RuntimeError):
    """Stop the whole invocation when verified PDF access cannot be recovered."""


class _OpenReviewVerificationTimeout(ValueError):
    """The manual verification window expired before the conference was ready."""


def _openReviewJournalPath() -> str:
    """Locate the persistent download journal beside the existing error log.

    Returns:
        str: Absolute JSON Lines journal pathname.
    """
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'log', 'openreview_downloads.jsonl')


def _recordOpenReviewDownload(
        driver: object, url: str, savePath: str, error: Optional[str] = None, *, sourceUrl: Optional[str] = None,
        ) -> None:
    """Append a failure or completed-file event without overwriting earlier runs.

    Args:
        driver (selenium.webdriver.Chrome): Browser providing the conference URL.
        url (str): Paper PDF URL, without cookies or authentication headers.
        savePath (str): Exact destination filename used by the existing workflow.
        error (str | None): Failure reason; None records a completed local file.
        sourceUrl (str | None): Captured conference URL to use when the browser may have closed.

    Raises:
        OSError: The journal cannot be persisted.
    """
    path = _openReviewJournalPath()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if sourceUrl is None:
        sourceUrl = getattr(driver, 'current_url', '')
    record = {
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'url': url, 'save_path': os.path.abspath(savePath), 'filename': os.path.basename(savePath),
        'source_url': sourceUrl if isinstance(sourceUrl, str) else '',
        'status': 'failed' if error is not None else 'completed', 'error': error,
    }
    with open(path, 'a+b') as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b'\n':
                stream.write(b'\n')
        stream.write((json.dumps(record, ensure_ascii=True) + '\n').encode('utf-8'))
        stream.flush()


def _sleepOpenReview(seconds: float) -> None:
    """Wait in short slices so graceful shutdown interrupts cooldowns promptly.

    Args:
        seconds (float): Nonnegative cooldown duration in seconds.

    Raises:
        SystemExit: A graceful stop is requested.
    """
    remaining = max(0, seconds)
    while remaining > 0:
        if graceful_exit.is_stop_requested():
            raise SystemExit(0)
        step = min(1, remaining)
        time.sleep(step)
        remaining -= step
    if graceful_exit.is_stop_requested():
        raise SystemExit(0)


def _openReviewPageState(driver: object, paperSourceUrl: Optional[str] = None) -> dict:
    """Check rendered papers and common verification pages without reading cookies.

    Args:
        driver (selenium.webdriver.Chrome): Conference or recovery tab.
        paperSourceUrl (str | None): Original conference URL when checking a recovery tab.

    Returns:
        dict: Conference identity, readiness of notes, tabs and paper links, verification status,
            and a short title and URL without query parameters.
    """
    result = driver.execute_script('''
        const source = arguments[0] ? new URL(arguments[0]) : null;
        const page = new URL(location.href);
        const atSource = !source || (page.origin === source.origin && page.pathname === source.pathname
            && page.searchParams.get('id') === source.searchParams.get('id'));
        const atHome = !!source && page.origin === source.origin && page.pathname === '/' && !atSource;
        const notes = document.getElementById('notes');
        const papers = !!notes?.querySelector('a[href*="forum?id="], a.pdf-link[href]');
        const title = document.title;
        const markers = document.querySelectorAll(
            '.cf-turnstile, #challenge-running, #challenge-form, [id^="cf-chl-"], '
            + 'iframe[src*="challenges.cloudflare.com"], input[type="password"]');
        const signIn = ['/login', '/login/', '/challenge', '/challenge/'].includes(page.pathname)
            || (!!source && /^https?:$/.test(page.protocol) && page.origin !== source.origin);
        const challenge = signIn || Array.from(markers).some(el => el.getClientRects().length
            && getComputedStyle(el).visibility !== 'hidden') || (!papers
            && /just a moment|attention required|verify you are human|verifying your browser/i.test(title));
        // VenueHomepage activates a tab only after all asynchronous category counts have arrived.
        const tabList = notes && notes.querySelector('.tabs-container [role="tablist"]');
        const acceptedTabsReady = !!notes && (!tabList || !!tabList.querySelector('li.active'))
            && Array.from(document.querySelectorAll('ul.nav-tabs > li, #notes > div > div:first-child > ul > li'))
                .some(tab => /accept/i.test(tab.innerText));
        return {notes: !!notes, ready: papers && !challenge, challenge, acceptedTabsReady, atSource, atHome,
            title: title.slice(0, 120), url: /^https?:$/.test(location.protocol)
                ? (location.origin + location.pathname).slice(0, 240) : location.protocol};
    ''', paperSourceUrl)
    return result if isinstance(result, dict) else {'ready': False, 'challenge': False}


def _fetchOpenReviewPdf(driver: object, url: str, probe: bool = False) -> object:
    """Fetch a PDF or inspect its signature through the current browser session.

    Args:
        driver (selenium.webdriver.Chrome): Browser carrying its live session cookies.
        url (str): PDF URL to request.
        probe (bool): Read only the PDF signature and cancel the response stream. Defaults to False.

    Returns:
        int | dict | str: Base64 length for a full download, or structured probe/error details.
    """
    return driver.execute_async_script('''
        const [url, probe, callback] = arguments;
        let timer;
        const done = result => { clearTimeout(timer); callback(result); };
        const options = {credentials: 'include'};
        if (probe) {
            options.cache = 'no-store';
            options.headers = {Range: 'bytes=0-1023'};
            const controller = new AbortController();
            options.signal = controller.signal;
            timer = setTimeout(() => controller.abort(), 20000);
        }
        const retrySeconds = value => {
            if (!value) return 0;
            const number = Number(value);
            return Number.isFinite(number) ? Math.max(0, number)
                : Math.max(0, (Date.parse(value) - Date.now()) / 1000) || 0;
        };
        fetch(url, options).then(async r => {
            const ct = r.headers.get('content-type') || '';
            if (!r.ok || ct.includes('json') || ct.includes('html')) {
                const info = {error: !r.ok ? 'HTTP ' + r.status : 'error page: ' + ct,
                    status: r.status, content_type: ct,
                    challenge: r.headers.get('cf-mitigated') === 'challenge',
                    ray_id: r.headers.get('cf-ray') || '',
                    retry_after: retrySeconds(r.headers.get('retry-after'))};
                if (r.body) await r.body.cancel();
                done(info);
                return;
            }
            if (probe) {
                if (!r.body) { done({error: 'Empty PDF response'}); return; }
                const reader = r.body.getReader();
                let bytes = [];
                try {
                    while (bytes.length < 5) {
                        const chunk = await reader.read();
                        if (chunk.done) break;
                        bytes.push(...chunk.value.subarray(0, 5 - bytes.length));
                    }
                } finally { await reader.cancel(); }
                done({ok: String.fromCharCode(...bytes) === '%PDF-', status: r.status});
                return;
            }
            const blob = await r.blob();
            const reader = new FileReader();
            reader.onerror = () => done({error: 'Could not read PDF response'});
            reader.onload = () => {
                window.__openreview_dl = reader.result.split(',')[1];
                done(window.__openreview_dl.length);
            };
            reader.readAsDataURL(blob);
        }).catch(err => done({error: err.message}));
    ''', url, probe)


def _conferenceWindowHandles(driver: object, original: str) -> list:
    """List live windows while the original conference tab is available.

    Args:
        driver (selenium.webdriver.Chrome): Active download session.
        original (str): Handle that holds the current conference page.

    Returns:
        list[str]: Window handles in the current session.

    Raises:
        _OpenReviewAccessBlocked: The original conference tab was closed.
    """
    handles = driver.window_handles
    if original not in handles:
        raise _OpenReviewAccessBlocked('The original conference tab was closed. Rerun the downloader to resume.')
    return handles


def _recoverOpenReviewAccess(driver: object, pdfUrl: str, retryAfter: float = 0) -> None:
    """Pause all paper transfers until both a conference list and the failed PDF work.

    Observe the recovery tab while its paper list loads. Give a detected verification
    or sign-in its own deadline and keep PDF probes spaced by the server-aware cooldowns.

    Args:
        driver (selenium.webdriver.Chrome): Existing browser; no new instance is created.
        pdfUrl (str): Failed paper URL used for a small, signature-checked probe.
        retryAfter (float): Server-requested minimum delay in seconds. Defaults to 0.

    Raises:
        _OpenReviewAccessBlocked: Recovery checks are exhausted without verified access.
        SystemExit: A graceful stop is requested while paused.
    """
    original = None
    recoveryHandle = None
    lastError = 'Conference list or PDF access is still unavailable'
    print('Repeated HTTP 403: pausing all downloads. Use the recovery tab for any verification or sign-in.',
          flush=True)
    try:
        original = driver.current_window_handle
        sourceUrl = driver.current_url
        reloadConference = False
        for attempt, delay in enumerate(_OPENREVIEW_RECOVERY_DELAYS, 1):
            delay = max(delay, retryAfter)
            print(f'Paused: waiting {delay:g}s before access check {attempt}/{len(_OPENREVIEW_RECOVERY_DELAYS)}...',
                  flush=True)
            _sleepOpenReview(delay)
            handles = _conferenceWindowHandles(driver, original)
            try:
                if recoveryHandle not in handles:
                    if recoveryHandle is not None:
                        print('Recovery tab closed. Opening a replacement in the same browser.', flush=True)
                    driver.switch_to.window(original)
                    driver.switch_to.new_window('tab')
                    recoveryHandle = driver.current_window_handle
                    driver.get(sourceUrl)
                else:
                    driver.switch_to.window(recoveryHandle)
                    if reloadConference:
                        # A delayed challenge or the paper list can appear during the previous cooldown.
                        state = _openReviewPageState(driver, sourceUrl)
                        if not state.get('challenge') and not (state.get('atSource') and state.get('ready')):
                            driver.get(sourceUrl)
                reloadConference = False
                wait_until_pass_challenge(driver, paperSourceUrl=sourceUrl)
                _conferenceWindowHandles(driver, original)
                probe = _fetchOpenReviewPdf(driver, pdfUrl, probe=True)
                if isinstance(probe, dict) and probe.get('ok') is True:
                    return
                lastError = str(probe.get('error', 'PDF signature check failed')) if isinstance(probe, dict) \
                    else 'Unexpected PDF probe response'
                retryAfter = _openReviewRetryAfter(probe)
                print(f'Conference list loaded, but the PDF probe failed: {lastError}', flush=True)
            except _OpenReviewVerificationTimeout as exc:
                lastError = str(exc)
                break
            except (InvalidSessionIdException, _OpenReviewAccessBlocked):
                raise
            except NoSuchWindowException:
                _conferenceWindowHandles(driver, original)
                lastError = 'The recovery window disappeared during the access check'
                reloadConference = True
                print(f'{lastError} ({attempt}/{len(_OPENREVIEW_RECOVERY_DELAYS)}).', flush=True)
            except TimeoutException as exc:
                lastError = (exc.msg or 'Conference navigation timed out').splitlines()[0]
                reloadConference = True
                print(f'Access not restored: {lastError}', flush=True)
            except Exception as exc:
                lastError = f'{type(exc).__name__}: {(str(exc).splitlines() or ["Access check failed"])[0]}'
                print(f'Access check failed: {lastError}', flush=True)
        raise _OpenReviewAccessBlocked(
            f'OpenReview access did not recover: {lastError}. Stopping this invocation; '
            'failed PDFs remain in log/openreview_downloads.jsonl. Retry later without deleting valid files.')
    except _OpenReviewAccessBlocked:
        raise
    except (InvalidSessionIdException, NoSuchWindowException) as exc:
        raise _OpenReviewAccessBlocked(
            'The original browser session or conference tab is unavailable. Rerun the downloader to resume.') from exc
    except Exception as exc:
        raise _OpenReviewAccessBlocked(f'OpenReview recovery could not run: {exc}') from exc
    finally:
        failureInProgress = sys.exc_info()[0] is not None
        cleanupError = None
        try:
            if recoveryHandle is not None and recoveryHandle != original and recoveryHandle in driver.window_handles:
                driver.switch_to.window(recoveryHandle)
                driver.close()
        except NoSuchWindowException:
            pass  # The owned tab closed between enumeration and cleanup.
        except Exception as exc:
            cleanupError = exc
            print(f'Could not close the recovery tab: {type(exc).__name__}', flush=True)
        try:
            if original is not None:
                _conferenceWindowHandles(driver, original)
                driver.switch_to.window(original)
        except Exception as exc:
            cleanupError = exc
            print(f'Could not restore the original tab: {type(exc).__name__}', flush=True)
        if cleanupError is not None and not failureInProgress:
            raise _OpenReviewAccessBlocked('Could not return safely to the conference tab. Rerun to resume.') \
                from cleanupError


def _openReviewRetryAfter(result: object) -> float:
    """Read a finite, nonnegative server delay from a structured browser result.

    Args:
        result (object): Browser fetch or probe result.

    Returns:
        float: Requested delay in seconds, or zero if absent or invalid.
    """
    try:
        value = float(result.get('retry_after', 0)) if isinstance(result, dict) else 0
        return value if 0 <= value < float('inf') else 0
    except (TypeError, ValueError):
        return 0


def _register_driver_for_cleanup(driver):
    """Register an owned browser for cleanup when the Python process exits.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
    """
    _opened_drivers.append(driver)


def _cleanup_opened_drivers():
    """Close all registered browsers without interrupting cleanup of the remaining sessions."""
    for driver in list(_opened_drivers):
        _closeOpenReviewDriver(driver)


atexit.register(_cleanup_opened_drivers)


def _findChromeBinary() -> str:
    """Choose one installed Chrome executable for version detection and both backends.

    Returns:
        str: Absolute Chrome executable pathname.

    Raises:
        RuntimeError: No supported Chrome executable can be found.
    """
    candidates = [
        os.path.join(os.environ.get('PROGRAMFILES', 'C:/Program Files'),
                     'Google', 'Chrome', 'Application', 'chrome.exe'),
        os.path.join(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)'),
                     'Google', 'Chrome', 'Application', 'chrome.exe'),
        os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Google', 'Chrome', 'Application', 'chrome.exe'),
    ]
    for executable in ('google-chrome', 'google-chrome-stable', 'chrome', 'chromium', 'chromium-browser'):
        path = shutil.which(executable)
        if path:
            candidates.append(path)
    candidates.append('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    for path in candidates:
        if os.path.isfile(path):
            return os.path.abspath(path)
    raise RuntimeError('Cannot find the Chrome executable. Install Google Chrome first.')


def _readChromeBinaryVersion(binaryPath: str) -> str:
    """Read the version of an executable instead of staged update directories.

    Args:
        binaryPath (str): Exact Chrome executable selected for startup.

    Returns:
        str: Four-component executable version.

    Raises:
        RuntimeError: The executable version cannot be read reliably.
    """
    import subprocess

    try:
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes

            versionApi = ctypes.WinDLL('version', use_last_error=True)
            versionApi.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
            versionApi.GetFileVersionInfoSizeW.restype = wintypes.DWORD
            versionApi.GetFileVersionInfoW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            ]
            versionApi.GetFileVersionInfoW.restype = wintypes.BOOL
            versionApi.VerQueryValueW.argtypes = [
                wintypes.LPCVOID, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
            ]
            versionApi.VerQueryValueW.restype = wintypes.BOOL
            size = versionApi.GetFileVersionInfoSizeW(binaryPath, None)
            if not size:
                raise ctypes.WinError(ctypes.get_last_error())
            buffer = ctypes.create_string_buffer(size)
            if not versionApi.GetFileVersionInfoW(binaryPath, 0, size, buffer):
                raise ctypes.WinError(ctypes.get_last_error())
            pointer = ctypes.c_void_p()
            length = wintypes.UINT()
            if not versionApi.VerQueryValueW(buffer, '\\', ctypes.byref(pointer), ctypes.byref(length)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not pointer.value or length.value < 13 * ctypes.sizeof(wintypes.DWORD):
                raise ValueError('Invalid executable version resource')
            info = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD * 13)).contents
            if info[0] != 0xFEEF04BD:
                raise ValueError('Invalid executable version signature')
            return '.'.join(str(part) for part in (info[2] >> 16, info[2] & 0xFFFF, info[3] >> 16, info[3] & 0xFFFF))
        result = subprocess.run([binaryPath, '--version'], capture_output=True, text=True, check=True, timeout=5)
        match = re.search(r'\b\d+\.\d+\.\d+\.\d+\b', result.stdout)
        if match:
            return match.group()
        raise ValueError('Executable returned no four-component version')
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f'Cannot read the actual Chrome executable version: {binaryPath}: {exc}') from exc


def _get_chrome_full_version(binaryPath: Optional[str] = None):
    """Read the actual Chrome executable version, ignoring staged update folders.

    Args:
        binaryPath (str | None): Selected executable; None discovers an installed Chrome binary.

    Returns:
        str | None: Executable version, or None if Chrome cannot be located or inspected.
    """
    try:
        return _readChromeBinaryVersion(binaryPath or _findChromeBinary())
    except RuntimeError as exc:
        print(f'Chrome version detection failed: {exc}', flush=True)
        return None


def _getChromeDriverResource(
        url: str, *, proxies: Optional[dict], timeout: tuple, stream: bool = False,
        ) -> requests.Response:
    """Fetch ChromeDriver metadata or an archive with certificate verification.

    Args:
        url (str): HTTPS URL for the metadata or archive.
        proxies (dict | None): Requests proxy mapping, or None for environment defaults.
        timeout (tuple): Connection and read timeouts in seconds.
        stream (bool): Whether to leave the response body open for streaming.

    Returns:
        requests.Response: Verified response to be closed by the caller.

    Raises:
        requests.RequestException: The connection or certificate verification failed.
    """
    try:
        return requests.get(url, proxies=proxies, timeout=timeout, stream=stream)
    except requests.exceptions.SSLError as exc:
        if (sys.platform != 'win32' or 'CERTIFICATE_VERIFY_FAILED' not in str(exc).upper()
                or os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE')):
            raise

    print('ChromeDriver TLS verification failed with the default CA bundle. Retrying with Windows trusted CAs.',
          flush=True)
    # Requests accepts a CA file path. Close the PEM before reopening it on Windows.
    with tempfile.TemporaryDirectory() as directory:
        caBundle = os.path.join(directory, 'windows-ca.pem')
        with open(caBundle, 'w', encoding='ascii') as pem:
            for certificate in ssl.create_default_context().get_ca_certs(binary_form=True):
                pem.write(ssl.DER_cert_to_PEM_cert(certificate))
        return requests.get(url, proxies=proxies, timeout=timeout, stream=stream, verify=caBundle)


def _resolveChromeDriver(proxyIpPort: Optional[str] = None, chromeVersion: Optional[str] = None) -> str:
    """Find or download ChromeDriver without external shell version detection.

    Args:
        proxyIpPort (str | None): Proxy for metadata and binary downloads,
            for example '127.0.0.1:7890'. Defaults to None.
        chromeVersion (str | None): Version of the selected Chrome executable; None detects it automatically.

    Returns:
        str: Path to a cached or downloaded Windows ChromeDriver executable.

    Raises:
        RuntimeError: Chrome cannot be found or all driver downloads fail.
    """
    import glob
    import io
    import zipfile

    from lib.proxy import get_proxy_4_requests

    chromeVersion = chromeVersion or _get_chrome_full_version()
    if chromeVersion is None:
        raise RuntimeError('Cannot determine the Chrome executable version. Check the installed Google Chrome binary.')
    print(f'Installed Chrome: {chromeVersion}', flush=True)
    projectRoot = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    driverDir = os.path.join(projectRoot, 'urls', 'chromedriver', chromeVersion)
    driverPath = os.path.join(driverDir, 'chromedriver.exe')
    cachedPaths = [driverPath, _cached_mirror_chromedriver(chromeVersion)]
    chromeBuild = '.'.join(chromeVersion.split('.')[:3])
    # Reuse matching webdriver-manager caches regardless of their age. Older
    # Chrome major/build versions must not be used with the current browser.
    cachePattern = os.path.join(
        os.path.expanduser('~'), '.wdm', 'drivers', 'chromedriver', '*', f'{chromeBuild}.*', '**', 'chromedriver.exe')
    cachedPaths.extend(glob.glob(cachePattern, recursive=True))
    for cachedPath in cachedPaths:
        if cachedPath and os.path.isfile(cachedPath) and os.path.getsize(cachedPath) > 0:
            print(f'Using cached ChromeDriver: {cachedPath}', flush=True)
            return cachedPath

    proxies = get_proxy_4_requests(proxyIpPort)
    driverVersion = chromeVersion
    metadataUrl = 'https://googlechromelabs.github.io/chrome-for-testing/latest-patch-versions-per-build.json'
    print('Resolving a matching ChromeDriver version (connect timeout 5s, read timeout 15s)...', flush=True)
    try:
        with _getChromeDriverResource(metadataUrl, proxies=proxies, timeout=(5, 15)) as response:
            response.raise_for_status()
            driverVersion = response.json().get('builds', {}).get(chromeBuild, {}).get('version', chromeVersion)
        if '.'.join(driverVersion.split('.')[:3]) != chromeBuild:
            raise ValueError(f'Driver metadata does not match Chrome build {chromeBuild}')
    except (requests.RequestException, ValueError, TypeError) as exc:
        print(f'ChromeDriver metadata lookup failed ({exc}); trying Chrome version {chromeVersion}.', flush=True)
        driverVersion = chromeVersion

    sources = (
        'https://storage.googleapis.com/chrome-for-testing-public',
        'https://registry.npmmirror.com/-/binary/chrome-for-testing',
    )
    failures = []
    for source in sources:
        downloadUrl = f'{source}/{driverVersion}/win64/chromedriver-win64.zip'
        print(f'Downloading ChromeDriver {driverVersion}: {downloadUrl}', flush=True)
        try:
            downloadStarted = time.monotonic()
            with _getChromeDriverResource(downloadUrl, proxies=proxies, stream=True, timeout=(5, 20)) as response:
                response.raise_for_status()
                with io.BytesIO() as archiveData:
                    with tqdm(
                        total=int(response.headers.get('Content-Length') or 0) or None,
                        unit='B', unit_scale=True, desc='ChromeDriver',
                    ) as progress:
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            if time.monotonic() - downloadStarted > 45:
                                raise requests.Timeout('ChromeDriver download exceeded 45 seconds')
                            if chunk:
                                archiveData.write(chunk)
                                progress.update(len(chunk))
                    archiveData.seek(0)
                    with zipfile.ZipFile(archiveData) as archive:
                        executable = archive.read('chromedriver-win64/chromedriver.exe')
            if not executable.startswith(b'MZ'):
                raise ValueError('The downloaded ChromeDriver is not a Windows executable')
            os.makedirs(driverDir, exist_ok=True)
            tempPath = driverPath + '.tmp'
            try:
                with open(tempPath, 'wb') as stream:
                    stream.write(executable)
                os.replace(tempPath, driverPath)
            finally:
                if os.path.exists(tempPath):
                    os.remove(tempPath)
            print(f'ChromeDriver ready: {driverPath}', flush=True)
            return driverPath
        except (requests.RequestException, OSError, ValueError, zipfile.BadZipFile, KeyError) as exc:
            failures.append(str(exc))
            print(f'ChromeDriver download failed: {exc}', flush=True)
    raise RuntimeError(
        f'Could not prepare ChromeDriver for Chrome {chromeVersion}. '
        f'Check the network/proxy and retry. Details: {"; ".join(failures)}')


def _get_chrome_major_version():
    """Read the installed Chrome major version.

    Returns:
        int | None: Installed Chrome major version, or None if Chrome cannot be found.
    """
    full_version = _get_chrome_full_version()
    if full_version is None:
        return None
    return int(full_version.split('.')[0])


def _mirror_chromedriver_dir(chromeVersion: Optional[str] = None):
    """Locate the mirror cache directory for the installed Chrome version.

    Args:
        chromeVersion (str | None): Selected executable version; None detects it automatically.

    Returns:
        str | None: Version-specific cache directory, or None if Chrome cannot be found.
    """
    full_version = chromeVersion or _get_chrome_full_version()
    if full_version is None:
        return None
    return os.path.join(os.path.expanduser('~'), '.cache',
                        'chromedriver_mirror', full_version)


def _cached_mirror_chromedriver(chromeVersion: Optional[str] = None):
    """Find an existing mirrored driver for the installed Chrome version.

    Args:
        chromeVersion (str | None): Selected executable version; None detects it automatically.

    Returns:
        str | None: Path to an existing cached executable, or None if no matching cache exists.
    """
    cache_dir = _mirror_chromedriver_dir(chromeVersion)
    if cache_dir is None:
        return None
    exe_path = os.path.join(cache_dir, 'chromedriver.exe')
    if os.path.exists(exe_path):
        return exe_path
    return None


def _latest_mirror_build_for(major):
    """Find the newest mirrored ChromeDriver build for a given major version.

    Args:
        major (int): Installed Chrome major version to match.

    Returns:
        str | None: Newest available mirrored version with the requested major, or None on failure.
    """
    import requests
    try:
        resp = requests.get(
            'https://registry.npmmirror.com/-/binary/chrome-for-testing/',
            timeout=30, verify=False)
        if resp.status_code != 200:
            return None
        names = [e.get('name', '').rstrip('/') for e in resp.json()
                 if isinstance(e, dict) and e.get('name')]
        same_major = sorted(
            (n for n in names if n.startswith(f'{major}.')),
            key=lambda v: tuple(int(x) for x in v.split('.')),
            reverse=True)
        return same_major[0] if same_major else None
    except Exception as e:
        print(f'failed to list the mirror chromedriver versions: {e}')
        return None


def _download_chromedriver_from_mirror():
    """Download and cache a ChromeDriver binary from the configured mirror.

    This legacy mirror helper downloads a same-major Windows driver and skips TLS certificate verification. It reuses a
    matching existing cache and reports failures without raising them.

    Returns:
        str | None: Cached or downloaded executable pathname, or None if preparation fails.
    """
    import zipfile
    import urllib3
    import requests
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    full_version = _get_chrome_full_version()
    if full_version is None:
        print('cannot find the installed Chrome version, abort the '
              'chromedriver mirror download')
        return None
    cache_dir = os.path.join(os.path.expanduser('~'), '.cache',
                             'chromedriver_mirror', full_version)
    exe_path = os.path.join(cache_dir, 'chromedriver.exe')
    if os.path.exists(exe_path):
        return exe_path
    major = int(full_version.split('.')[0])
    build = _latest_mirror_build_for(major)
    if build is None:
        print(f'no chromedriver of Chrome {major} found on the npmmirror '
              f'mirror, abort the mirror download')
        return None
    if build != full_version:
        print(f'the mirror does not have chromedriver {full_version} yet, '
              f'using {build} (same Chrome major, safe)')
    base_url = 'https://registry.npmmirror.com/-/binary/chrome-for-testing/'
    zip_url = f'{base_url}{build}/win64/chromedriver-win64.zip'
    print(f'downloading chromedriver {build} from {zip_url} ...')
    try:
        # the mirror is trusted; verification is disabled because the
        # network's TLS-interception CA is not in Python's trust store
        resp = requests.get(zip_url, stream=True, timeout=60, verify=False)
        if resp.status_code != 200:
            print(f'chromedriver mirror download failed, HTTP '
                  f'{resp.status_code}')
            return None
        os.makedirs(cache_dir, exist_ok=True)
        zip_path = os.path.join(cache_dir, 'chromedriver-win64.zip')
        with open(zip_path, 'wb') as f:
            for chunk in resp.iter_content(1024 * 1024):
                if chunk:
                    f.write(chunk)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(cache_dir)
        os.remove(zip_path)
        extracted_dir = os.path.join(cache_dir, 'chromedriver-win64')
        extracted = os.path.join(extracted_dir, 'chromedriver.exe')
        if os.path.exists(extracted):
            os.replace(extracted, exe_path)
            # the zip also contains LICENSE/NOTICE files in the same dir
            shutil.rmtree(extracted_dir, ignore_errors=True)
        if not os.path.exists(exe_path):
            print('chromedriver.exe not found inside the downloaded zip, '
                  'abort the mirror download')
            return None
        print(f'chromedriver downloaded to {exe_path}')
        return exe_path
    except Exception as e:
        print(f'chromedriver mirror download failed: {e}')
        return None


def _repair_broken_profile(profile_dir):
    """Remove profile databases associated with failed Chrome startup attempts.

    Files such as Account Web Data, History, Web Data, and Top Sites are removed so Chrome can recreate them. Missing
    directories and individual removal failures are ignored.

    Args:
        profile_dir (str): Path to the persistent Chrome user-data directory.
    """
    default_dir = os.path.join(profile_dir, 'Default')
    if not os.path.isdir(default_dir):
        return
    for name in os.listdir(default_dir):
        if name.startswith('Account Web Data') or \
                name.startswith('History') or \
                name.startswith('Web Data') or \
                name == 'Top Sites':
            path = os.path.join(default_dir, name)
            try:
                os.remove(path)
                print(f'repaired broken profile: removed {path}')
            except Exception:
                pass


def _force_gc(driver):
    """Request browser garbage collection to limit memory growth during long downloads.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
    """
    try:
        driver.execute_cdp_cmd('HeapProfiler.collectGarbage', {})
    except Exception:
        pass


def _profileBrowserPids(profileDir: str) -> list:
    """Inspect browsers using a profile without terminating any process.

    Args:
        profileDir (str): Absolute Chrome user-data directory.

    Returns:
        list[int]: Browser process IDs referencing the profile.

    Raises:
        RuntimeError: Windows process ownership cannot be inspected safely.
    """
    if os.name != 'nt':
        return []
    import json
    import subprocess

    script = (
        "$ErrorActionPreference='Stop'; $profilePath=[Console]::In.ReadToEnd(); "
        "@(Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -match '^chrome(?:driver)?\\.exe$' -and $_.CommandLine -and "
        "$_.CommandLine.Contains($profilePath) } | Select-Object -ExpandProperty ProcessId) "
        '| ConvertTo-Json -Compress'
    )
    try:
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
            input=profileDir, capture_output=True, text=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW, check=True,
        )
        values = json.loads(result.stdout.strip() or '[]')
        return values if isinstance(values, list) else [values]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError('Cannot inspect Chrome profile ownership; existing browsers were left untouched.') from exc


def _assertProfileAvailable(profileDir: str) -> None:
    """Refuse to reuse a profile that belongs to another running browser.

    Args:
        profileDir (str): Chrome user-data directory to inspect.

    Raises:
        RuntimeError: The profile is still used by an existing browser.
    """
    pids = _profileBrowserPids(profileDir)
    if pids:
        raise RuntimeError(f'Chrome profile is in use by process(es) {pids}: {profileDir}. Close that session first.')


def _acquireProfileLease(profileDir: str) -> object:
    """Lock a shared profile for this invocation without changing browser data.

    Args:
        profileDir (str): Persistent Chrome profile directory.

    Returns:
        BinaryIO: Open lock file; closing it releases the lease.

    Raises:
        RuntimeError: Another downloader already owns the profile lease.
    """
    os.makedirs(profileDir, exist_ok=True)
    # A sibling lock stays held while a broken profile directory is renamed.
    stream = open(profileDir + '.paper_downloader.lock', 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            if os.path.getsize(stream.name) == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except OSError as exc:
        stream.close()
        raise RuntimeError(f'Another downloader is using the Chrome profile: {profileDir}') from exc


def _closeOpenReviewDriver(driver: object) -> None:
    """Close only a browser explicitly owned by the current invocation.

    Args:
        driver (selenium.webdriver.Chrome): Owned or partially started browser.
    """
    try:
        driver.quit()
    except Exception as exc:
        print(f'Could not close an owned OpenReview browser: {exc}')
    finally:
        _opened_drivers[:] = [item for item in _opened_drivers if item is not driver]


def _cleanupBrowserAttempt(options: object, service: Optional[object] = None) -> None:
    """Dispose resources retained by a failed UC or Selenium startup attempt.

    Args:
        options (ChromeOptions): UC retains its partial instance in _session.
        service (Service | None): Explicitly owned Selenium driver service.
    """
    partialDriver = getattr(options, '_session', None)
    if partialDriver is not None:
        _closeOpenReviewDriver(partialDriver)
        if service is None:
            service = getattr(partialDriver, 'service', None)
    if service is not None:
        import subprocess

        process = getattr(service, 'process', None)
        try:
            # UC may already have killed the service. Contacting its shutdown
            # endpoint again can reset the connection and hide the startup error.
            if process is None or process.poll() is None:
                service.stop()
        except Exception as exc:
            print(f'Could not stop an owned ChromeDriver service normally: {exc}', flush=True)
        finally:
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                except (OSError, subprocess.SubprocessError) as exc:
                    print(f'Could not terminate the owned ChromeDriver service: {exc}', flush=True)


def _waitForProfileRelease(profileDir: str, timeout: float = 5.0) -> None:
    """Allow asynchronous owned-browser shutdown before checking profile availability.

    Processes still referencing the profile after the deadline are left untouched.

    Args:
        profileDir (str): Profile used by the failed startup attempt.
        timeout (float): Maximum polling time in seconds. Defaults to 5.

    Raises:
        RuntimeError: Profile ownership cannot be inspected or processes remain after the deadline.
    """
    deadline = time.monotonic() + timeout
    while True:
        pids = _profileBrowserPids(profileDir)
        if not pids:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f'Chrome profile is still in use after startup cleanup by process(es) {pids}: {profileDir}. '
                'Remaining browsers were left untouched; close that session before retrying.')
        time.sleep(min(0.2, remaining))


def get_driver(proxy_ip_port=None):
    """Start the shared OpenReview browser, preferring UC with Selenium fallback.

    Args:
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'.

    Returns:
        selenium.webdriver.Chrome: Owned browser; quit() releases its profile lease.

    Raises:
        RuntimeError: The profile is occupied or both browser backends fail.
    """
    profileDir = _OPENREVIEW_PROFILE_DIR
    lease = _acquireProfileLease(profileDir)
    driver = None
    ucError = None
    try:
        _assertProfileAvailable(profileDir)
        binaryPath = _findChromeBinary()
        chromeVersion = _get_chrome_full_version(binaryPath)
        if chromeVersion is None:
            raise RuntimeError(f'Cannot determine the Chrome executable version: {binaryPath}')
        print(f'Using Chrome executable: {binaryPath}', flush=True)
        driverPath = _resolveChromeDriver(proxyIpPort=proxy_ip_port, chromeVersion=chromeVersion)
        if _HAS_UNDETECTED_CHROMEDRIVER:
            for attempt in range(3):
                options = uc.ChromeOptions()
                options.binary_location = binaryPath
                if os.name == 'nt':
                    options.add_argument('--use-angle=d3d11')
                    # 防止 Windows 锁屏/遮挡时挂起 Chrome 渲染，保证 Cloudflare JS 能继续跑
                    options.add_argument('--disable-features=CalculateNativeWinOcclusion')
                    options.add_argument('--disable-backgrounding-occluded-windows')
                    options.add_argument('--disable-renderer-backgrounding')
                    options.add_argument('--disable-background-timer-throttling')
                if proxy_ip_port is not None:
                    options.add_argument(f'--proxy-server={proxy_ip_port}')
                print(f'Starting OpenReview with undetected_chromedriver (attempt {attempt + 1}/3)...', flush=True)
                try:
                    driver = uc.Chrome(
                        options=options, user_data_dir=profileDir,
                        version_main=int(chromeVersion.split('.')[0]), driver_executable_path=driverPath,
                        browser_executable_path=binaryPath,
                    )
                    break
                except BaseException as exc:
                    _cleanupBrowserAttempt(options)
                    _waitForProfileRelease(profileDir)
                    if not isinstance(exc, Exception):
                        raise
                    ucError = exc
                    if 'only supports Chrome version' in str(exc) or 'Current browser version is' in str(exc):
                        print('Chrome/ChromeDriver version mismatch; leaving the persistent profile unchanged.')
                        break
                    if not isinstance(exc, SessionNotCreatedException) or attempt == 2:
                        break
                    if attempt == 0:
                        print(f'UC startup failed ({exc}); repairing the owned profile and retrying...')
                        _repair_broken_profile(profileDir)
                    else:
                        # Preserve the broken profile instead of deleting user data.
                        backup = profileDir + '.broken-' + time.strftime('%Y%m%d-%H%M%S')
                        try:
                            os.rename(profileDir, backup)
                            os.makedirs(profileDir, exist_ok=True)
                            print(f'Preserved the broken Chrome profile at {backup}.')
                        except OSError as backupError:
                            print(f'Could not back up the Chrome profile: {backupError}')
                            break
        else:
            print('undetected_chromedriver is unavailable; falling back to Selenium.', flush=True)

        if driver is None:
            if ucError is not None:
                print(f'UC startup failed ({ucError}); falling back to Selenium.', flush=True)
            _assertProfileAvailable(profileDir)
            options = webdriver.ChromeOptions()
            options.binary_location = binaryPath
            options.add_argument(f'--user-data-dir={profileDir}')
            options.add_argument('--start-maximized')
            options.add_argument('--disable-blink-features=AutomationControlled')
            if os.name == 'nt':
                options.add_argument('--use-angle=d3d11')
                # 防止 Windows 锁屏/遮挡时挂起 Chrome 渲染
                options.add_argument('--disable-features=CalculateNativeWinOcclusion')
                options.add_argument('--disable-backgrounding-occluded-windows')
                options.add_argument('--disable-renderer-backgrounding')
                options.add_argument('--disable-background-timer-throttling')
            if proxy_ip_port is not None:
                options.add_argument(f'--proxy-server={proxy_ip_port}')
            service = Service(executable_path=driverPath)
            print('Starting OpenReview with Selenium...', flush=True)
            try:
                driver = webdriver.Chrome(options=options, service=service)
            except BaseException as exc:
                _cleanupBrowserAttempt(options, service)
                if not isinstance(exc, Exception):
                    raise
                raise RuntimeError(f'OpenReview browser startup failed. UC: {ucError}; Selenium: {exc}') from exc

        driver.set_script_timeout(600)
        originalQuit = driver.quit
        closed = False

        def quitAndRelease() -> None:
            """Close the owned browser once and release its persistent profile lease."""
            nonlocal closed
            if closed:
                return
            closed = True
            try:
                originalQuit()
            finally:
                lease.close()
                _opened_drivers[:] = [item for item in _opened_drivers if item is not driver]

        driver.quit = quitAndRelease
        _register_driver_for_cleanup(driver)
        return driver
    except BaseException:
        if driver is not None:
            _closeOpenReviewDriver(driver)
        lease.close()
        raise


def wait_until_pass_challenge(
        driver: object, timeout_in_seconds: float = 900, *, requireAcceptedTabs: bool = False,
        paperSourceUrl: Optional[str] = None,
        ) -> None:
    """Wait for the conference to load, including verification that appears after navigation.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
        timeout_in_seconds (float): Seconds allowed from the first observation of manual verification.
        requireAcceptedTabs (bool): Wait for NeurIPS accepted groups to load before returning.
        paperSourceUrl (str | None): Require a paper link at this conference before probing PDF access.

    Raises:
        TimeoutException: The conference did not load within the initial 20 seconds.
        ValueError: The conference did not return before the verification deadline.
        SystemExit: A graceful stop is requested while waiting.
    """
    waitingForUser = False
    reopenedFromHome = False
    deadline = time.monotonic() + 20
    target = 'accepted paper tabs' if requireAcceptedTabs else 'conference notes'
    if paperSourceUrl:
        target = 'conference paper links'
    print(f'Waiting for OpenReview {target}...', flush=True)
    while True:
        if graceful_exit.is_stop_requested():
            raise SystemExit(0)
        state = _openReviewPageState(driver, paperSourceUrl)
        if state.get('challenge') and not waitingForUser:
            waitingForUser = True
            deadline = time.monotonic() + timeout_in_seconds
            print(f'OpenReview requires verification. Complete the check or sign in in this browser window. '
                  f'Waiting up to {timeout_in_seconds:g} seconds for the conference to return.', flush=True)
        if paperSourceUrl and state.get('atHome') and not state.get('challenge') and not reopenedFromHome:
            # Sign-in can land on the OpenReview homepage instead of restoring the conference and its tab.
            print('Recovery tab reached the OpenReview homepage. Reopening the original conference.', flush=True)
            reopenedFromHome = True
            driver.get(paperSourceUrl)
            continue
        if paperSourceUrl:
            ready = state.get('atSource') and state.get('ready')
        else:
            ready = state.get('notes') and (not requireAcceptedTabs or state.get('acceptedTabsReady'))
        if ready and not state.get('challenge'):
            if waitingForUser:
                print('Verification complete. The conference is ready.', flush=True)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f"url={state.get('url', 'unknown')}, title={state.get('title', 'unknown')}"
            if paperSourceUrl:
                detail += f", conference_match={bool(state.get('atSource'))}, paper_link={bool(state.get('ready'))}"
            if waitingForUser:
                raise _OpenReviewVerificationTimeout(
                    f'Manual verification: OpenReview {target} did not return within {timeout_in_seconds:g}s '
                    f'of the verification prompt ({detail}).')
            raise TimeoutException(f'OpenReview {target} did not load within 20s ({detail}).')
        _sleepOpenReview(min(1 if waitingForUser else 0.5, remaining))


def _refresh_clearance_token(driver):
    """Refresh browser clearance in a temporary tab while preserving the active page.

    The temporary tab is closed and the original window is restored in a finally block, keeping the current paper DOM
    available to the download loop.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
    """
    current_handle = driver.current_window_handle
    url = driver.current_url
    driver.switch_to.new_window('tab')
    try:
        driver.get(url)
        wait_until_pass_challenge(driver)
    finally:
        driver.close()
        driver.switch_to.window(current_handle)


def _download_pdf_via_browser(driver, url, save_path):
    """Download a file through the active browser session and its live cookies.

    Back off after the first HTTP 403 and pause all work after a second consecutive
    rejection until conference and PDF probes succeed. Persist failures immediately.
    Write to a .part file and publish only the complete browser payload.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
        url (str): Source page or download URL.
        save_path (str): Full destination pathname of the downloaded file.

    Returns:
        tuple[bool, str | None]: (True, None) on success, or (False, error_message) on failure.

    Raises:
        _OpenReviewAccessBlocked: Repeated rejections do not recover; subsequent papers must not start.
        SystemExit: A graceful stop is requested during download backoff or verification.
    """
    head, tail = os.path.split(save_path)
    if head:
        os.makedirs(head, exist_ok=True)
    part_path = save_path + '.part'
    if os.path.exists(part_path):
        os.remove(part_path)
    max_retry_time = 5
    forbiddenCount = 0
    lastWasForbidden = False
    timeout_retry_count = 0
    for retry in range(max_retry_time):
        if graceful_exit.is_stop_requested():
            raise SystemExit(0)
        try:
            result = _fetchOpenReviewPdf(driver, url)
        except TimeoutException:
            # the download took longer than the script timeout, retry it
            # (up to 2 times) in case the connection was just slow
            timeout_retry_count += 1
            if timeout_retry_count > 2:
                return False, 'script timeout (the download is too slow)'
            print(f'[script timeout] retrying {shorten_title(tail)} '
                  f'({timeout_retry_count}/2)...')
            forbiddenCount = 0
            lastWasForbidden = False
            _sleepOpenReview(5)
            continue
        if isinstance(result, dict) or (isinstance(result, str) and result.startswith('ERR:')):
            err_msg = str(result.get('error', 'Invalid PDF response')) if isinstance(result, dict) else result[4:]
            statusMatch = re.search(r'\bHTTP (\d{3})\b', err_msg)
            status = result.get('status') if isinstance(result, dict) else None
            status = status or (int(statusMatch.group(1)) if statusMatch else None)
            if status == 403:
                lastWasForbidden = True
                forbiddenCount += 1
                diagnostics = {key: result[key] for key in ('content_type', 'challenge', 'ray_id') if key in result} \
                    if isinstance(result, dict) else {}
                detail = err_msg + (f'; {json.dumps(diagnostics)}' if diagnostics else '')
                _recordOpenReviewDownload(driver, url, save_path, detail)
                if forbiddenCount >= 2:
                    _recoverOpenReviewAccess(driver, url, _openReviewRetryAfter(result))
                    forbiddenCount = 0
                    if retry + 1 < max_retry_time:
                        print('Conference papers and PDF access verified. Retrying the same paper.', flush=True)
                else:
                    delay = max(_OPENREVIEW_403_BACKOFF, _openReviewRetryAfter(result))
                    print(f'[HTTP 403] backing off {delay:g}s before retrying {shorten_title(tail)}...', flush=True)
                    _sleepOpenReview(delay)
                continue
            forbiddenCount = 0
            lastWasForbidden = False
            if status == 429 and retry + 1 < max_retry_time:
                m = re.search(r'in (\d+) seconds', err_msg)
                wait = max(int(m.group(1)) + 5 if m else 30, _openReviewRetryAfter(result))
                print(f'[429 rate limited] retrying {shorten_title(tail)} '
                      f'in {wait} seconds ({retry + 1}/{max_retry_time})...')
                _sleepOpenReview(wait)
                continue
            return False, err_msg
        try:
            b64_len = int(result)
            # read the base64 string back in chunks to avoid huge webdriver
            # messages; chunk sizes are multiples of 4 so base64 decoding
            # never splits a unit
            offset = 0
            chunk = 1024 * 1024
            with open(part_path, 'wb') as f:
                while offset < b64_len:
                    part = driver.execute_script(
                        'return window.__openreview_dl.substring('
                        'arguments[0], arguments[1]);',
                        offset, min(offset + chunk, b64_len))
                    if part == '':
                        break
                    f.write(base64.b64decode(part))
                    offset += len(part)
            if offset < b64_len:
                return False, 'browser download incomplete'
            os.replace(part_path, save_path)
            _recordOpenReviewDownload(driver, url, save_path)
            return True, None
        finally:
            driver.execute_script('delete window.__openreview_dl;')
    if lastWasForbidden:
        raise _OpenReviewAccessBlocked('HTTP 403 retry budget exhausted; stop this invocation and retry later.')
    return False, f'Download retry budget exhausted after {max_retry_time} attempts'


def __download_papers_given_divs(driver, divs, save_dir, paper_postfix,
                                 time_step_in_seconds=10, downloader='IDM',
                                 proxy_ip_port=None):
    """Download the papers represented by a rendered OpenReview element list.

    Skip valid existing files, convert arXiv abstract links when needed, and preserve the configured scheduling
    interval. None uses browser downloads; IDM receives external requests.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
        divs (list[WebElement]): Rendered elements containing paper titles and PDF links.
        save_dir (str): Destination directory for downloaded files.
        paper_postfix (str): Conference/year filename suffix, such as 'CORL_2026'.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 10.
        downloader (str | None): Download backend: 'IDM' or None for browser downloads. Defaults to 'IDM'.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.

    Returns:
        tuple[list[tuple], int]: Error records and the number of nonempty paper elements considered.

    Raises:
        _OpenReviewAccessBlocked: Repeated HTTP 403 responses require stopping all groups and pages.
    """
    error_log = []
    sourceUrl = driver.current_url
    downloader = Downloader(downloader=downloader, proxy_ip_port=proxy_ip_port)
    # the OpenReview website now requires the Cloudflare challenge/login
    # cookies for all requests, so forward the browser cookies to the
    # downloader (only used by the None|"request" downloader; IDM cannot
    # send cookies and will be rejected with 403)
    cookies = {c['name']: c['value'] for c in driver.get_cookies()}

    # scroll to top of page
    # https://stackoverflow.com/questions/45576958/scrolling-to-top-of-the-page-in-python-using-selenium
    driver.find_element(By.TAG_NAME, 'body').send_keys(
        Keys.CONTROL + Keys.HOME)
    time.sleep(0.3)

    # titles = [d.text for d in divs]
    titles = []
    for d in divs:
        for i in range(3):  # temp workaround
            try:
                titles.append(d.text)    
                break
            except Exception as e:
                if i == 2:
                    print(f'\tget Exception: {str(e)}')
                time.sleep(0.3)
                       
    valid_divs = []
    for i, t in enumerate(titles):
        if len(t):
            valid_divs.append(divs[i])
    num_papers = len(valid_divs)
    print('found number of papers:', num_papers)
    name = None
    paperRecords = []
    for index, paper in enumerate(valid_divs):
        if graceful_exit.is_stop_requested():
            print('stop requested, stop downloading new papers...')
            break
        is_get_paper = False
        try:
            a_hrefs = paper.find_elements(By.TAG_NAME, "a")
            name = slugify(a_hrefs[0].text.strip())
            if a_hrefs[1].get_attribute('class') == 'pdf-link':
                # has pdf button
                link = a_hrefs[1].get_attribute('href')
                link = urllib.parse.urljoin('https://openreview.net', link)
            else:
                # raise ValueError('pdf link not found!')
                print('\tWarning: pdf link not found, skip this download...')
                if name is not None:
                    error_log.append((name, str(index)))
                else:
                    error_log.append((str(index), str(index)))
                continue
                # TODO: find pdf link in paper abstract page
            if name == '':
                continue
            is_get_paper = True
        except Exception as e:
            print(f'\tget Exception: {str(e)}')
            print('\tskip this download...')
            if name is not None:
                error_log.append((name, str(index)))
            else:
                error_log.append((str(index), str(index)))
        if not is_get_paper:
            continue
        paperRecords.append((index, name, link))

    # Verification can cause React to rerender. Retain strings rather than
    # stale WebElements before starting any transfer or recovery navigation.
    for index, name, link in paperRecords:
        if graceful_exit.is_stop_requested():
            break
        # name = slugify(paper.find_element_by_class_name('note_content_title').text)
        # link = paper.find_element_by_class_name('note_content_pdf').get_attribute('href')
        pdf_name = name + '_' + paper_postfix + '.pdf'
        if is_valid_downloaded_file(os.path.join(save_dir, pdf_name)):
            _recordOpenReviewDownload(driver, link, os.path.join(save_dir, pdf_name), sourceUrl=sourceUrl)
            continue
        # also re-download suspiciously small files left by previous failed
        # runs (e.g. the 287-byte rate-limit error pages)
        if not is_valid_downloaded_file(os.path.join(save_dir, pdf_name)):
            print('Downloading paper {}/{}: {}'.format(index + 1, num_papers,
                                                       shorten_title(name)))
            # get pdf link of arxiv if the original link is on arxiv.org
            if "arxiv.org/abs" in link:
                link = get_pdf_link_from_arxiv(abs_link=link)
            # try 1 times
            success_flag = False
            downloadError = None
            if downloader.downloader is None:
                # download through the browser's own network stack, which
                # always carries the live clearance cookies; python
                # requests gets HTTP 403 once the clearance token has been
                # refreshed by a new challenge after the cookies were
                # captured
                this_save_path = os.path.join(save_dir, pdf_name)
                try:
                    success_flag, err_msg = _download_pdf_via_browser(
                        driver, link, this_save_path)
                except _OpenReviewAccessBlocked as exc:
                    _recordOpenReviewDownload(driver, link, this_save_path, str(exc), sourceUrl=sourceUrl)
                    raise
                except (InvalidSessionIdException, NoSuchWindowException) as exc:
                    reason = 'The conference tab or browser session closed during download. Rerun to resume.'
                    _recordOpenReviewDownload(driver, link, this_save_path, reason, sourceUrl=sourceUrl)
                    raise _OpenReviewAccessBlocked(reason) from exc
                except (SystemExit, KeyboardInterrupt):
                    _recordOpenReviewDownload(driver, link, this_save_path, 'Interrupted before completion',
                                              sourceUrl=sourceUrl)
                    raise
                except Exception as e:
                    success_flag, err_msg = False, str(e)
                downloadError = err_msg
                if success_flag:
                    size = os.path.getsize(this_save_path)
                    print(f'\tdownloaded {shorten_title(name)}_'
                          f'{paper_postfix}.pdf '
                          f'({round(size / 1024)} KB)')
                else:
                    print(f'Error: {shorten_title(name)} - {err_msg}')
                    _recordOpenReviewDownload(driver, link, this_save_path, err_msg or 'Download failed',
                                              sourceUrl=sourceUrl)
                # pace the interval between two download requests with the
                # given time_step_in_seconds (randomly sampled 0.5t~1.5t,
                # same as the requests path), to stay under the OpenReview
                # API rate limit of 5 requests per ~17 seconds
                step = time_step_in_seconds
                if downloader.is_random_step:
                    step = random.uniform(
                        0.5 * time_step_in_seconds,
                        1.5 * time_step_in_seconds)
                time.sleep(step)
            else:
                for d_iter in range(1):
                    try:
                        downloader.download(
                            urls=link,
                            save_path=os.path.join(save_dir, pdf_name),
                            time_sleep_in_seconds=time_step_in_seconds,
                            cookies=cookies
                        )
                        success_flag = True
                        break
                    except Exception as e:
                        downloadError = str(e)
                        print('Error: ' + name + ' - ' + str(e))
            if not success_flag:
                error_log.append((name, link, downloadError or 'Download failed'))
    return error_log, num_papers


def __get_into_pages_given_number(driver, page_number, pages, wait_fn,
                                  condition=None, pages_xpath=None):
    """Navigate to a page number, advancing the visible pagination window when needed.

    Click the page directly when its number is visible. Otherwise advance the window through its highest visible page
    number or the next-page button until the target can be selected. The optional pagination XPath allows elements to be
    refreshed after each navigation.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
        page_number (int): Target page number.
        pages (list[WebElement]): Pagination list elements from the selected paper group.
        wait_fn (Callable): Callback accepting the browser and condition after a navigation step.
        condition (str | None): Optional panel identifier passed to the navigation wait callback. Defaults to None.
        pages_xpath (str | None): Pagination locator used to refresh its elements; None disables window navigation.
            Defaults to None.

    Returns:
        WebElement | None: Clicked pagination item, or None if navigation cannot reach the target.
    """
    wait_fn(driver, condition)
    for page in pages:
        if page.text.isnumeric() and int(page.text) == page_number:
            page_link = page.find_element(By.TAG_NAME, "a")
            page_link.click()
            wait_fn(driver, condition)
            return page
    if pages_xpath is None:
        return None
    # the target page is not in the visible window, flip forward
    last_active = None
    for _ in range(page_number + 10):
        dom_page = _get_current_page_from_dom(driver, pages_xpath)
        if dom_page is not None and dom_page == last_active:
            return None  # the page did not advance, give up
        if dom_page is not None:
            last_active = dom_page
        numbers = [int(li.text) for li in pages if li.text.isnumeric()]
        if not numbers:
            return None
        if page_number in numbers:
            # the target page is visible now, click it directly
            for page in pages:
                if page.text.isnumeric() and int(page.text) == page_number:
                    page_link = page.find_element(By.TAG_NAME, "a")
                    page_link.click()
                    wait_fn(driver, condition)
                    return page
        # jump the window forward via its highest visible page number, or
        # flip one page with the "›" button if the window cannot advance
        jump_to = numbers[-1] if numbers[-1] > (dom_page or 0) else None
        next_button = None
        for li in pages:
            if '›' in li.text:
                next_button = li
                break
        try:
            if jump_to is not None and jump_to < page_number:
                for li in pages:
                    if li.text.isnumeric() and int(li.text) == jump_to:
                        driver.execute_script(
                            'arguments[0].click()',
                            li.find_element(By.TAG_NAME, 'a'))
                        break
            elif next_button is not None:
                driver.execute_script(
                    'arguments[0].click()',
                    next_button.find_element(By.TAG_NAME, 'a'))
            else:
                return None
        except Exception:
            return None
        wait_fn(driver, condition)
        pages = driver.find_elements(By.XPATH, pages_xpath)
    return None


def _get_current_page_from_dom(driver, pages_xpath):
    """Read the selected page number from the active pagination element.

    The DOM is authoritative after a challenge or tab reset; an in-memory counter may still refer to the page that was
    selected before the panel re-rendered.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
        pages_xpath (str): XPath selecting the pagination list items for the active paper group.

    Returns:
        int | None: Active page number, or None if the active entry cannot be read.
    """
    try:
        lis = driver.find_elements(By.XPATH, pages_xpath)
        for li in lis:
            cls = li.get_attribute('class') or ''
            if 'active' in cls or 'selected' in cls:
                text = li.find_element(By.TAG_NAME, 'a').text
                if text.isnumeric():
                    return int(text)
    except Exception:
        pass
    return None


def _sync_current_page(driver, pages_xpath, current_page):
    """Synchronize the expected page number with the browser DOM.

    Args:
        driver (selenium.webdriver.Chrome): Active browser session.
        pages_xpath (str): XPath selecting the pagination list items for the active paper group.
        current_page (int): Expected current page number, used when the DOM does not expose an active page.

    Returns:
        int: Page number read from the DOM, or current_page if no active entry is available.
    """
    dom_page = _get_current_page_from_dom(driver, pages_xpath)
    if dom_page is not None and dom_page != current_page:
        print(f'[page re-sync] the browser shows page {dom_page} instead of '
              f'{current_page}, continuing from there...')
    if dom_page is None:
        return current_page
    return dom_page


@dataclass(frozen=True)
class _OpenReviewLayout:
    """Describe DOM locators and navigation behavior independently of venues."""

    paperXPath: str
    paginationXPath: str
    groupMode: str = 'id'
    paginate: bool = True
    forceClick: bool = False
    legacyWait: bool = False


@dataclass(frozen=True)
class _OpenReviewGroup:
    """Store stable group metadata without retaining Selenium elements."""

    key: str
    label: str
    saveDir: str


_OPENREVIEW_TABS = '//ul[@class="nav nav-tabs"]/li | //*[@id="notes"]/div/div[1]/ul/li'
_DIRECT_PAPERS = "//*[@id='{panelId}']//*[contains(concat(' ', normalize-space(@class), ' '), ' note ')]"
_DIRECT_PAGES = "//*[@id='{panelId}']/nav/ul/li"
_NESTED_PAPERS = "//*[@id='{panelId}']/div/div/ul/li"
_NESTED_PAGES = "//*[@id='{panelId}']/div/div/nav/ul/li"


def _tabPanelId(link: object) -> str:
    """Extract the controlled panel ID from an OpenReview tab link.

    Args:
        link (selenium.webdriver.remote.webelement.WebElement): Tab anchor.

    Returns:
        str: Panel ID, or an empty string if the link has no target.
    """
    return link.get_attribute('aria-controls') or urllib.parse.urlparse(link.get_attribute('href') or '').fragment


def _findGroupLink(driver: object, key: str, byText: bool = False) -> Optional[object]:
    """Find a fresh tab anchor by its panel ID or displayed paper type.

    Args:
        driver (selenium.webdriver.Chrome): Active browser.
        key (str): Panel ID or paper type.
        byText (bool): Match displayed text instead of the panel ID.

    Returns:
        WebElement | None: Matching anchor, if present.
    """
    for tab in driver.find_elements(By.XPATH, _OPENREVIEW_TABS):
        try:
            link = tab.find_element(By.TAG_NAME, 'a')
            if byText:
                text = tab.text.lower()
                if key.lower() in text and not ('poster' in key.lower() and 'spotlight' in text):
                    return link
            elif _tabPanelId(link) == key:
                return link
        except (NoSuchElementException, StaleElementReferenceException):
            continue
    return None


def _resolveOpenReviewGroups(
    driver: object, layout: _OpenReviewLayout, saveDir: str,
    groupId: Optional[str], downloadGroups: Union[str, list],
) -> list:
    """Resolve requested groups while preserving historical destination rules.

    Args:
        driver (selenium.webdriver.Chrome): Active browser.
        layout (_OpenReviewLayout): Group selection strategy.
        saveDir (str): Caller-provided destination directory.
        groupId (str | None): Single requested group, if applicable.
        downloadGroups (str | list[str]): NeurIPS filter or 'all'.

    Returns:
        list[_OpenReviewGroup]: Stable group IDs, labels, and destinations.

    Raises:
        ValueError: The requested paper type has no matching OpenReview tab or panel.
    """
    wait = WebDriverWait(driver, 20)
    if layout.groupMode == 'text':
        link = _findGroupLink(driver, groupId, byText=True)
        if link is None:
            try:
                link = wait.until(lambda browser: _findGroupLink(browser, groupId, byText=True))
            except TimeoutException as exc:
                raise ValueError(f'No OpenReview paper tab found for {groupId!r}') from exc
        panelId = _tabPanelId(link)
        if not panelId:
            raise ValueError(f'No OpenReview panel found for {groupId!r}')
        return [_OpenReviewGroup(panelId, groupId, saveDir)]
    if layout.groupMode != 'accepted':
        return [_OpenReviewGroup(groupId, groupId, saveDir)]

    filters = [downloadGroups] if isinstance(downloadGroups, str) else list(downloadGroups)
    filters = [value.lower() for value in filters]
    wait.until(EC.presence_of_element_located((By.XPATH, _OPENREVIEW_TABS)))
    # Accepted tabs may be hidden until their lists finish loading.
    wait.until(lambda browser: any('accept' in tab.text.lower()
                                 for tab in browser.find_elements(By.XPATH, _OPENREVIEW_TABS)))
    groups = []
    for tab in driver.find_elements(By.XPATH, _OPENREVIEW_TABS):
        label = tab.text
        if 'accept' not in label.lower():
            continue
        if 'all' not in filters and not any(value in label.lower() for value in filters):
            continue
        panelId = _tabPanelId(tab.find_element(By.TAG_NAME, 'a'))
        if panelId:
            groups.append(_OpenReviewGroup(panelId, label, os.path.join(saveDir, slugify(label))))
    return groups


def _waitOpenReviewPanel(driver: object, panelId: str, layout: _OpenReviewLayout) -> None:
    """Reveal a panel without depending on the presence of pagination.

    Args:
        driver (selenium.webdriver.Chrome): Active browser.
        panelId (str): Selected panel ID.
        layout (_OpenReviewLayout): Layout and legacy waiting settings.

    Raises:
        SystemExit: A graceful stop is requested before waiting for the panel.
    """
    if graceful_exit.is_stop_requested():
        raise SystemExit(0)
    wait = WebDriverWait(driver, 20)
    wait.until(EC.presence_of_element_located((By.ID, panelId)), message=f'Panel {panelId} is missing')
    for attempt in range(3):
        if driver.find_element(By.ID, panelId).is_displayed():
            break
        driver.find_element(By.TAG_NAME, 'body').send_keys(Keys.CONTROL + Keys.END)
        time.sleep(0.3)
        if driver.find_element(By.ID, panelId).is_displayed():
            break
        link = _findGroupLink(driver, panelId)
        if link is not None:
            print(f'Reopening hidden OpenReview panel {panelId}, attempt {attempt + 1}/3...')
            driver.execute_script('arguments[0].click()', link)
    wait.until(EC.visibility_of_element_located((By.ID, panelId)), message=f'Panel {panelId} remains hidden')
    driver.find_element(By.TAG_NAME, 'body').send_keys(Keys.CONTROL + Keys.END)
    time.sleep(0.3)


def _paperListSignature(driver: object, paperXPath: str) -> Optional[tuple]:
    """Read stable first/last paper text to distinguish asynchronously loaded pages.

    Args:
        driver (selenium.webdriver.Chrome): Active browser.
        paperXPath (str): Scoped paper list locator.

    Returns:
        tuple[str, str] | None: First and last text, or None while unavailable.
    """
    try:
        papers = driver.find_elements(By.XPATH, paperXPath)
        return (papers[0].text, papers[-1].text) if papers else None
    except StaleElementReferenceException:
        return None


def _describeOpenReviewState(driver: object, panelId: str, layout: _OpenReviewLayout) -> str:
    """Describe the selected panel without dumping native browser stack traces.

    Args:
        driver (selenium.webdriver.Chrome): Active browser.
        panelId (str): Expected group panel ID.
        layout (_OpenReviewLayout): Paper and pagination locators.

    Returns:
        str: URL, visible panel state, current page, and element counts.
    """
    try:
        panel = driver.find_elements(By.ID, panelId)
        visible = bool(panel and panel[0].is_displayed())
        pagesXPath = layout.paginationXPath.format(panelId=panelId)
        page = _get_current_page_from_dom(driver, pagesXPath)
        paperCount = len(driver.find_elements(By.XPATH, layout.paperXPath.format(panelId=panelId)))
        pageCount = len(driver.find_elements(By.XPATH, pagesXPath))
        url = str(driver.current_url)
        url = url.split(',', 1)[0] + ',<fixture>' if url.startswith('data:') else url[:240]
        title = str(getattr(driver, 'title', ''))[:120]
        return (
            f'url={url}; title={title}; panel={panelId}; visible={visible}; '
            f'current_page={page}; papers={paperCount}; pagination_buttons={pageCount}'
        )
    except Exception as exc:
        return f'Browser state unavailable: {type(exc).__name__}'


def _restoreOpenReviewPage(
    driver: object, baseUrl: str, panelId: str, layout: _OpenReviewLayout,
    targetPage: int, reloadPage: bool = False,
) -> bool:
    """Restore an exact group/page after a reset or disappearing pagination.

    Args:
        driver (selenium.webdriver.Chrome): Existing browser to reuse.
        baseUrl (str): Conference URL to reload on the final recovery attempt.
        panelId (str): Expected paper group.
        layout (_OpenReviewLayout): DOM and pagination settings.
        targetPage (int): Page that must actually be selected before returning.
        reloadPage (bool): Reload the conference before selecting its group.

    Returns:
        bool: True only if the requested page is reached.
    """
    if graceful_exit.is_stop_requested():
        return False
    print(f'Restoring OpenReview panel {panelId}, page {targetPage} (reload={reloadPage})...')
    try:
        if reloadPage:
            driver.get(baseUrl)
            wait_until_pass_challenge(driver, requireAcceptedTabs=layout.groupMode == 'accepted')
        link = _findGroupLink(driver, panelId)
        if link is not None:
            driver.execute_script('arguments[0].click()', link)
        _waitOpenReviewPanel(driver, panelId, layout)
        pagesXPath = layout.paginationXPath.format(panelId=panelId)
        if targetPage == 1 and _get_current_page_from_dom(driver, pagesXPath) in (None, 1):
            return True
        if not layout.paginate:
            return False
        pages = WebDriverWait(driver, 20).until(
            lambda browser: browser.find_elements(By.XPATH, pagesXPath),
            message=f'Pagination for {panelId} did not reappear',
        )

        def waitForPanel(browser: object, condition: Optional[str] = None) -> None:
            """Wait for the restored panel during page-number navigation.

            Args:
                browser (selenium.webdriver.Chrome): Active browser.
                condition (str | None): Requested panel ID.
            """
            _waitOpenReviewPanel(browser, condition or panelId, layout)

        result = __get_into_pages_given_number(
            driver, targetPage, pages, waitForPanel, condition=panelId, pages_xpath=pagesXPath)
        return result is not None and _get_current_page_from_dom(driver, pagesXPath) == targetPage
    except (TimeoutException, NoSuchElementException, StaleElementReferenceException) as exc:
        reason = (getattr(exc, 'msg', '') or type(exc).__name__).splitlines()[0]
        print(f'Page restoration failed: {reason}; {_describeOpenReviewState(driver, panelId, layout)}')
        return False


def _readOpenReviewPapers(
    driver: object, panelId: str, layout: _OpenReviewLayout, blockedSignature: Optional[tuple] = None,
    expectedPage: Optional[int] = None, baseUrl: Optional[str] = None,
) -> list:
    """Read a rendered paper list with at most three attempts.

    Args:
        driver (selenium.webdriver.Chrome): Active browser.
        panelId (str): Selected panel ID.
        layout (_OpenReviewLayout): Paper locator and waiting settings.
        blockedSignature (tuple | None): Previous page data that must not be reused.
        expectedPage (int | None): Page to restore if the panel resets while waiting.
        baseUrl (str | None): Conference URL used for the final recovery attempt.

    Returns:
        list[WebElement]: Paper elements, or an empty list after exhaustion.
    """
    papersXPath = layout.paperXPath.format(panelId=panelId)
    pagesXPath = layout.paginationXPath.format(panelId=panelId)
    for attempt in range(3):
        if graceful_exit.is_stop_requested():
            return []
        try:
            _waitOpenReviewPanel(driver, panelId, layout)
            observedPage = _get_current_page_from_dom(driver, pagesXPath) if layout.paginate else 1
            if expectedPage is not None and expectedPage > 1 and observedPage is None:
                if not _restoreOpenReviewPage(driver, baseUrl, panelId, layout, expectedPage):
                    raise TimeoutException(f'Cannot verify expected page {expectedPage}; pagination is unavailable')
            if expectedPage is not None and observedPage is not None and observedPage != expectedPage:
                if not _restoreOpenReviewPage(driver, baseUrl, panelId, layout, expectedPage):
                    raise TimeoutException(f'Expected page {expectedPage}, but the panel reset to {observedPage}')
            if layout.legacyWait:
                WebDriverWait(driver, 20).until(EC.presence_of_element_located((
                    By.XPATH, _DIRECT_PAPERS.format(panelId=panelId))), message='Legacy paper notes are missing')
            WebDriverWait(driver, 20).until(
                EC.presence_of_element_located((By.XPATH, papersXPath)), message='Paper list did not load')
            if blockedSignature is not None:
                WebDriverWait(driver, 20).until(
                    lambda browser: _paperListSignature(browser, papersXPath) != blockedSignature,
                    message='Paper list still contains the previous page',
                )
            papers = driver.find_elements(By.XPATH, papersXPath)
            if papers:
                # Touch the list before dispatching to detect stale page data.
                _ = papers[0].text
                _ = papers[-1].text
                if expectedPage is not None and layout.paginate:
                    observedPage = _get_current_page_from_dom(driver, pagesXPath)
                    if observedPage is not None and observedPage != expectedPage:
                        raise TimeoutException(
                            f'Panel changed to page {observedPage} while reading page {expectedPage}')
                    if expectedPage > 1 and observedPage is None:
                        raise TimeoutException(f'Pagination disappeared while reading page {expectedPage}')
                return papers
        except (TimeoutException, NoSuchElementException, StaleElementReferenceException) as exc:
            reason = (getattr(exc, 'msg', '') or type(exc).__name__).splitlines()[0]
            print(f'Paper list attempt {attempt + 1}/3 failed for {panelId}: {reason}; '
                  f'{_describeOpenReviewState(driver, panelId, layout)}')
        if attempt < 2:
            if expectedPage is not None and baseUrl is not None:
                _restoreOpenReviewPage(driver, baseUrl, panelId, layout, expectedPage, reloadPage=attempt == 1)
                # A restored first page legitimately has its original signature.
                # Later pages must still differ from the preceding page's data.
                if expectedPage == 1:
                    blockedSignature = None
            time.sleep(1)
    return []


def _writeOpenReviewErrors(errors: list) -> None:
    """Write one invocation's aggregated errors to the existing log location.

    Args:
        errors (list[tuple]): Paper, group, or page download error records.
    """
    logDir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'log')
    os.makedirs(logDir, exist_ok=True)
    print(f'Writing OpenReview download error log ({len(errors)} error(s))...')
    with open(os.path.join(logDir, 'download_err_log.txt'), 'w', encoding='utf-8') as stream:
        for error in errors:
            stream.write('\n'.join(str(value) for value in error) + '\n\n')


def retry_failed_downloads(time_step_in_seconds=30, proxy_ip_port=None, browserDriver=None):
    """Retry unresolved browser PDF failures from the persistent download journal.

    Reuse the recorded PDF URLs and full destination paths. Valid existing files
    are marked completed without redownloading. Recovery uses the same bounded
    HTTP 403 pause checks as conference downloads and never switches backends.

    Args:
        time_step_in_seconds (int | float): Fixed delay between pending papers. Defaults to 30 seconds.
        proxy_ip_port (str | None): Proxy for a newly created browser. Defaults to None.
        browserDriver (selenium.webdriver.Chrome | None): Borrowed browser; None creates and closes one.

    Returns:
        int: Number of pending records resolved, including files already valid on disk.

    Raises:
        ValueError: The requested spacing is not finite and nonnegative.
        _OpenReviewAccessBlocked: Verification cannot restore access; remaining records stay pending.
        SystemExit: A graceful stop is requested.
    """
    if (isinstance(time_step_in_seconds, bool) or not isinstance(time_step_in_seconds, (int, float))
            or not 0 <= time_step_in_seconds < float('inf')):
        raise ValueError('Retry spacing must be a finite nonnegative number.')
    path = _openReviewJournalPath()
    if not os.path.exists(path):
        print('No OpenReview download journal exists; nothing to retry.')
        return 0
    pending = {}
    with open(path, encoding='utf-8') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                print('Ignoring an incomplete OpenReview journal line.', flush=True)
                continue
            if not isinstance(row, dict):
                continue
            url, savePath = row.get('url'), row.get('save_path')
            if not isinstance(url, str) or not isinstance(savePath, str):
                continue
            if urllib.parse.urlparse(url).scheme not in ('http', 'https') or not os.path.isabs(savePath):
                continue
            key = (url, os.path.normcase(savePath))
            if row.get('status') == 'failed':
                pending[key] = row
            elif row.get('status') == 'completed':
                pending.pop(key, None)
    print(f'Found {len(pending)} unresolved OpenReview paper(s).', flush=True)
    driver = browserDriver
    resolved = 0
    errors = []
    try:
        for row in pending.values():
            if graceful_exit.is_stop_requested():
                raise SystemExit(0)
            url, savePath = row['url'], row['save_path']
            if is_valid_downloaded_file(savePath):
                _recordOpenReviewDownload(driver, url, savePath)
                resolved += 1
                continue
            if driver is None:
                driver = get_driver(proxy_ip_port=proxy_ip_port)
            sourceUrl = row.get('source_url', '')
            if not isinstance(sourceUrl, str) or urllib.parse.urlparse(sourceUrl).scheme not in ('http', 'https'):
                raise ValueError('The pending paper has no valid conference URL; rerun its conference entry point.')
            try:
                if driver.current_url != sourceUrl:
                    driver.get(sourceUrl)
                    wait_until_pass_challenge(driver)
                success, error = _download_pdf_via_browser(driver, url, savePath)
            except BaseException as exc:
                reason = str(exc) or type(exc).__name__
                _recordOpenReviewDownload(driver, url, savePath, reason, sourceUrl=sourceUrl)
                errors.append((os.path.basename(savePath), url, reason))
                raise
            if success:
                resolved += 1
            else:
                _recordOpenReviewDownload(driver, url, savePath, error or 'Download failed', sourceUrl=sourceUrl)
                errors.append((os.path.basename(savePath), url, error))
            _sleepOpenReview(time_step_in_seconds)
    finally:
        failureInProgress = sys.exc_info()[0] is not None
        try:
            try:
                _writeOpenReviewErrors(errors)
            except Exception as exc:
                if not failureInProgress:
                    raise
                print(f'Could not write the OpenReview retry error log: {exc}', flush=True)
        finally:
            if browserDriver is None and driver is not None:
                _closeOpenReviewDriver(driver)
    return resolved


def _downloadOpenReviewPapers(
    saveDir: str, year: int, baseUrl: str, conference: str, layout: _OpenReviewLayout,
    groupId: Optional[str] = None, startPage: int = 1, timeStep: Union[int, float] = 10,
    downloader: Optional[str] = 'IDM', proxyIpPort: Optional[str] = None,
    downloadGroups: Union[str, list] = 'all', browserDriver: Optional[object] = None,
) -> None:
    """Run the shared serial OpenReview workflow for one or more paper groups.

    Args:
        saveDir (str): Destination root supplied by the public entry point.
        year (int): Conference year used in filenames and progress messages.
        baseUrl (str): OpenReview conference homepage URL.
        conference (str): Filename suffix prefix, preserving caller spelling.
        layout (_OpenReviewLayout): DOM locators and navigation settings.
        groupId (str | None): Single group ID or paper type.
        startPage (int): First page to process in each selected group.
        timeStep (int | float): Existing inter-download delay in seconds.
        downloader (str | None): 'IDM' or None for browser downloads.
        proxyIpPort (str | None): Browser and driver-download proxy address.
        downloadGroups (str | list[str]): Accepted-group filter for NeurIPS.
        browserDriver (selenium.webdriver.Chrome | None): Borrowed browser.
            Supplied browsers remain owned by the caller.

    Raises:
        ValueError: The starting page or requested paper group is invalid.
        RuntimeError: Navigation cannot reach the intended page.
    """
    if isinstance(startPage, bool) or not isinstance(startPage, int) or startPage < 1:
        raise ValueError(f'start_page must be an integer >= 1, but got {startPage!r}')
    if graceful_exit.is_stop_requested():
        print('Stop requested, skip OpenReview downloads.')
        return
    driver = browserDriver if browserDriver is not None else get_driver(proxy_ip_port=proxyIpPort)
    errors = []
    try:
        driver.get(baseUrl)
        wait_until_pass_challenge(driver, requireAcceptedTabs=layout.groupMode == 'accepted')
        groups = _resolveOpenReviewGroups(driver, layout, saveDir, groupId, downloadGroups)
        for group in groups:
            if graceful_exit.is_stop_requested():
                break
            os.makedirs(group.saveDir, exist_ok=True)
            panelId = group.key
            paperXPath = layout.paperXPath.format(panelId=panelId)
            pagesXPath = layout.paginationXPath.format(panelId=panelId)
            navigationState = {'page': 1, 'signature': None, 'blocked': None}
            link = _findGroupLink(driver, panelId)
            if link is not None and (layout.forceClick or layout.groupMode in ('text', 'accepted')):
                driver.find_element(By.TAG_NAME, 'body').send_keys(Keys.CONTROL + Keys.HOME)
                link.click()

            def waitForGroup(browser: object, condition: Optional[str] = None) -> None:
                """Wait for the selected panel during pagination.

                Args:
                    browser (selenium.webdriver.Chrome): Active browser.
                    condition (str | None): Panel ID; defaults to this group.
                """
                _waitOpenReviewPanel(browser, condition or panelId, layout)
                observedPage = _get_current_page_from_dom(browser, pagesXPath)
                if observedPage is not None and observedPage != navigationState['page']:
                    previous = navigationState['signature']
                    navigationState['blocked'] = None
                    if previous is not None:
                        try:
                            WebDriverWait(browser, 20).until(
                                lambda current: _paperListSignature(current, paperXPath) != previous)
                        except TimeoutException:
                            # Let the bounded reader retry, then skip this page
                            # rather than downloading the previous page again.
                            navigationState['blocked'] = previous
                    navigationState['page'] = observedPage
                    navigationState['signature'] = _paperListSignature(browser, paperXPath)

            # Initial list readiness also makes optional pagination detection
            # reliable; React renders its papers and navigation together.
            firstPapers = _readOpenReviewPapers(driver, panelId, layout, expectedPage=1, baseUrl=baseUrl)
            firstPageFailed = not firstPapers
            navigationState['signature'] = _paperListSignature(driver, paperXPath)
            if graceful_exit.is_stop_requested():
                break
            pages = driver.find_elements(By.XPATH, pagesXPath) if layout.paginate else []
            totalPages = 1
            if pages:
                if '»' in pages[-1].text:
                    driver.execute_script('arguments[0].click()', pages[-1].find_element(By.TAG_NAME, 'a'))
                    waitForGroup(driver, panelId)
                    WebDriverWait(driver, 20).until(lambda browser: browser.find_elements(By.XPATH, pagesXPath))
                    pages = driver.find_elements(By.XPATH, pagesXPath)
                    totalPages = get_max_page_number(get_pages_str(pages))
                    driver.execute_script('arguments[0].click()', pages[0].find_element(By.TAG_NAME, 'a'))
                    waitForGroup(driver, panelId)
                    pages = driver.find_elements(By.XPATH, pagesXPath)
                    firstPapers = None  # Navigation invalidates captured elements.
                else:
                    totalPages = get_max_page_number(get_pages_str(pages))
            if startPage > totalPages:
                print(f'{conference} {group.label}: page {startPage} not found ({totalPages} page(s)).')
                continue
            currentPage = startPage
            if pages:
                page = __get_into_pages_given_number(
                    driver, currentPage, pages, waitForGroup, condition=panelId, pages_xpath=pagesXPath)
                if page is None:
                    errors.append((group.label, str(startPage), 'Could not reach starting page'))
                    continue
                currentPage = _sync_current_page(driver, pagesXPath, currentPage)
                if currentPage != startPage:
                    raise RuntimeError(f'Could not reach starting page {startPage}; current page is {currentPage}')
                firstPapers = [] if firstPageFailed and currentPage == 1 else None
            while currentPage <= totalPages:
                if graceful_exit.is_stop_requested():
                    break
                print(f'Downloading {conference} {year} {group.label}, page {currentPage}/{totalPages}...')
                _force_gc(driver)
                papers = firstPapers if currentPage == 1 and firstPapers is not None else None
                firstPapers = None
                if papers is None:
                    papers = _readOpenReviewPapers(
                        driver, panelId, layout, navigationState['blocked'], expectedPage=currentPage, baseUrl=baseUrl)
                if graceful_exit.is_stop_requested():
                    break
                if papers:
                    navigationState.update(
                        page=currentPage, signature=_paperListSignature(driver, paperXPath), blocked=None)
                    pageErrors, _ = __download_papers_given_divs(
                        driver=driver, divs=papers, save_dir=group.saveDir,
                        paper_postfix=f'{conference}_{year}', time_step_in_seconds=timeStep,
                        downloader=downloader, proxy_ip_port=proxyIpPort)
                    errors.extend(pageErrors)
                else:
                    errors.append((group.label, str(currentPage), 'Paper list unavailable after 3 attempts'))
                    print(f'Skipping unavailable page {currentPage} after 3 attempts.')
                if graceful_exit.is_stop_requested() or currentPage >= totalPages:
                    break
                nextPage = currentPage + 1
                try:
                    pages = driver.find_elements(By.XPATH, pagesXPath)
                    nextButton = next((page for page in pages if '›' in page.text), None)
                    if nextButton is None:
                        raise NoSuchElementException(f'Next-page button missing before page {nextPage}')
                    driver.execute_script('arguments[0].click()', nextButton.find_element(By.TAG_NAME, 'a'))
                    waitForGroup(driver, panelId)
                    currentPage = _sync_current_page(driver, pagesXPath, nextPage)
                    if currentPage < nextPage:
                        print(f'Returning to page {nextPage} after the panel was reset...')
                        pages = driver.find_elements(By.XPATH, pagesXPath)
                        __get_into_pages_given_number(
                            driver, nextPage, pages, waitForGroup, condition=panelId, pages_xpath=pagesXPath)
                        currentPage = _sync_current_page(driver, pagesXPath, currentPage)
                    if currentPage != nextPage:
                        raise TimeoutException(f'Could not reach page {nextPage}; current page is {currentPage}')
                except (TimeoutException, NoSuchElementException, StaleElementReferenceException) as exc:
                    reason = (getattr(exc, 'msg', '') or type(exc).__name__).splitlines()[0]
                    print(f'Page navigation needs recovery: {reason}; '
                          f'{_describeOpenReviewState(driver, panelId, layout)}')
                    restored = False
                    for reloadPage in (False, True):
                        if _restoreOpenReviewPage(driver, baseUrl, panelId, layout, nextPage, reloadPage):
                            currentPage = nextPage
                            navigationState.update(page=nextPage, signature=None, blocked=None)
                            restored = True
                            break
                    if not restored:
                        detail = _describeOpenReviewState(driver, panelId, layout)
                        errors.append((group.label, str(nextPage), f'Page navigation failed after recovery; {detail}'))
                        print(f'Stopping incomplete group {group.label}: cannot restore page {nextPage}; {detail}')
                        break
    except Exception as exc:
        errors.append((conference, baseUrl, str(exc)))
        raise
    finally:
        failureInProgress = sys.exc_info()[0] is not None
        try:
            try:
                _writeOpenReviewErrors(errors)
            except Exception as logError:
                if not failureInProgress:
                    raise
                print(f'Could not write the OpenReview error log: {logError}')
        finally:
            if browserDriver is None:
                _closeOpenReviewDriver(driver)


def download_nips_papers_given_url(
        save_dir, year, base_url, conference='NIPS', start_page=1,
        time_step_in_seconds=10, download_groups='all', downloader='IDM',
        proxy_ip_port=None):
    """Download OpenReview papers using the shared conference workflow.

    Args:
        save_dir (str): Destination directory; group subdirectories follow the existing conference rules.
        year (int): Conference year used to select the page layout and filename suffix.
        base_url (str): OpenReview conference homepage URL, optionally including a group fragment.
        conference (str): Conference name used verbatim in paper filename suffixes.
        start_page (int): First page to download in each group. Must be at least 1.
        time_step_in_seconds (int | float): Delay between download requests in seconds.
        download_groups (str | list[str]): NeurIPS group filter, such as 'oral', ['poster'], or 'all'.
        downloader (str | None): 'IDM' for the external downloader, or None for browser downloads.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'.

    Returns:
        None: Papers are downloaded or submitted to IDM; errors are logged.
    """
    layout = _OpenReviewLayout(
        _DIRECT_PAPERS,
        "//*[@id='accepted-papers']/nav[1]/ul/li" if year < 2023 else "//*[@id='{panelId}']//nav[1]/ul/li",
        groupMode='accepted', forceClick=True,
    )
    _downloadOpenReviewPapers(
        save_dir, year, base_url, conference, layout, startPage=start_page,
        timeStep=time_step_in_seconds, downloader=downloader, proxyIpPort=proxy_ip_port,
        downloadGroups=download_groups,
    )


def download_iclr_papers_given_url_and_group_id(
        save_dir, year, base_url, group_id, conference='ICLR', start_page=1,
        time_step_in_seconds=10, downloader='IDM', proxy_ip_port=None,
        is_have_pages=True, is_need_click_group_button=False):
    """Download OpenReview papers using the shared conference workflow.

    Args:
        save_dir (str): Destination directory; group subdirectories follow the existing conference rules.
        year (int): Conference year used to select the page layout and filename suffix.
        base_url (str): OpenReview conference homepage URL, optionally including a group fragment.
        group_id (str): Requested panel ID or paper type, according to the conference entry point.
        conference (str): Conference name used verbatim in paper filename suffixes.
        start_page (int): First page to download in each group. Must be at least 1.
        time_step_in_seconds (int | float): Delay between download requests in seconds.
        downloader (str | None): 'IDM' for the external downloader, or None for browser downloads.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'.
        is_have_pages (bool): Detect pagination when True; process a single page when False.
        is_need_click_group_button (bool): Explicitly click the selected group tab before reading papers.

    Returns:
        None: Papers are downloaded or submitted to IDM; errors are logged.
    """
    layout = _OpenReviewLayout(
        _DIRECT_PAPERS if year <= 2023 else _NESTED_PAPERS,
        _DIRECT_PAGES if year <= 2023 else _NESTED_PAGES,
        paginate=is_have_pages, forceClick=is_need_click_group_button, legacyWait=year <= 2023,
    )
    _downloadOpenReviewPapers(
        save_dir, year, base_url, conference, layout, groupId=group_id, startPage=start_page,
        timeStep=time_step_in_seconds, downloader=downloader, proxyIpPort=proxy_ip_port,
    )


def download_icml_papers_given_url_and_group_id(
        save_dir, year, base_url, group_id, conference='ICML', start_page=1,
        time_step_in_seconds=10, downloader='IDM', proxy_ip_port=None):
    """Download OpenReview papers using the shared conference workflow.

    Args:
        save_dir (str): Destination directory; group subdirectories follow the existing conference rules.
        year (int): Conference year used to select the page layout and filename suffix.
        base_url (str): OpenReview conference homepage URL, optionally including a group fragment.
        group_id (str): Requested panel ID or paper type, according to the conference entry point.
        conference (str): Conference name used verbatim in paper filename suffixes.
        start_page (int): First page to download in each group. Must be at least 1.
        time_step_in_seconds (int | float): Delay between download requests in seconds.
        downloader (str | None): 'IDM' for the external downloader, or None for browser downloads.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'.

    Returns:
        None: Papers are downloaded or submitted to IDM; errors are logged.
    """
    layout = _OpenReviewLayout(_NESTED_PAPERS, _NESTED_PAGES, groupMode='text', forceClick=True)
    _downloadOpenReviewPapers(
        save_dir, year, base_url, conference, layout, groupId=group_id, startPage=start_page,
        timeStep=time_step_in_seconds, downloader=downloader, proxyIpPort=proxy_ip_port,
    )


def download_corl_papers_given_url_and_group_id(
    save_dir: str,
    year: int,
    base_url: str,
    group_id: str,
    conference: str = 'CORL',
    start_page: int = 1,
    time_step_in_seconds: Union[int, float] = 10,
    downloader: Optional[str] = 'IDM',
    proxy_ip_port: Optional[str] = None,
    browserDriver: Optional[webdriver.Chrome] = None,
) -> None:
    """Download OpenReview papers using the shared conference workflow.

    Args:
        save_dir (str): Destination directory; group subdirectories follow the existing conference rules.
        year (int): Conference year used to select the page layout and filename suffix.
        base_url (str): OpenReview conference homepage URL, optionally including a group fragment.
        group_id (str): Requested panel ID or paper type, according to the conference entry point.
        conference (str): Conference name used verbatim in paper filename suffixes.
        start_page (int): First page to download in each group. Must be at least 1.
        time_step_in_seconds (int | float): Delay between download requests in seconds.
        downloader (str | None): 'IDM' for the external downloader, or None for browser downloads.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'.
        browserDriver (selenium.webdriver.Chrome | None): Caller-owned browser to reuse; None creates a browser.

    Returns:
        None: Papers are downloaded or submitted to IDM; errors are logged.
    """
    layout = _OpenReviewLayout(_NESTED_PAPERS, _NESTED_PAGES, groupMode='text', forceClick=True)
    _downloadOpenReviewPapers(
        save_dir, year, base_url, conference, layout, groupId=group_id, startPage=start_page,
        timeStep=time_step_in_seconds, downloader=downloader, proxyIpPort=proxy_ip_port, browserDriver=browserDriver,
    )


def get_pages_str(pages):
    """Collect the displayed text of pagination elements.

    Args:
        pages (list[WebElement]): Pagination list elements from the selected paper group.

    Returns:
        list[str]: Pagination labels in their original DOM order.
    """
    page_str_list = [p.text for p in pages]
    # print(f'Current page navigation bar:\n{page_str_list}')
    return page_str_list


def get_max_page_number(page_str_list):
    """Read the final page number in a contiguous run of pagination labels.

    Args:
        page_str_list (list[str]): Ordered pagination labels containing a run of numeric entries.

    Returns:
        int: Last number in the first contiguous numeric run of pagination labels.
    """
    is_find_number = False
    for i, page_str in enumerate(page_str_list):
        if not page_str.isnumeric() and is_find_number:
            return int(page_str_list[i-1])
        if page_str.isnumeric():
            is_find_number = True
    return int(page_str_list[-1])


def download_papers_given_url_and_group_id(
        save_dir, year, base_url, group_id, conference, start_page=1,
        time_step_in_seconds=10, downloader='IDM', proxy_ip_port=None,
        is_have_pages=True, is_need_click_group_button=False):
    """Download OpenReview papers using the shared conference workflow.

    Args:
        save_dir (str): Destination directory; group subdirectories follow the existing conference rules.
        year (int): Conference year used to select the page layout and filename suffix.
        base_url (str): OpenReview conference homepage URL, optionally including a group fragment.
        group_id (str): Requested panel ID or paper type, according to the conference entry point.
        conference (str): Conference name used verbatim in paper filename suffixes.
        start_page (int): First page to download in each group. Must be at least 1.
        time_step_in_seconds (int | float): Delay between download requests in seconds.
        downloader (str | None): 'IDM' for the external downloader, or None for browser downloads.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'.
        is_have_pages (bool): Detect pagination when True; process a single page when False.
        is_need_click_group_button (bool): Explicitly click the selected group tab before reading papers.

    Returns:
        None: Papers are downloaded or submitted to IDM; errors are logged.
    """
    layout = _OpenReviewLayout(
        _DIRECT_PAPERS if year <= 2023 else _NESTED_PAPERS,
        _DIRECT_PAGES if year <= 2023 else _NESTED_PAGES,
        paginate=is_have_pages, forceClick=is_need_click_group_button, legacyWait=False,
    )
    _downloadOpenReviewPapers(
        save_dir, year, base_url, conference, layout, groupId=group_id, startPage=start_page,
        timeStep=time_step_in_seconds, downloader=downloader, proxyIpPort=proxy_ip_port,
    )



if __name__ == "__main__":
    year = 2023
    save_dir = rf'E:\ICML_{year}'
    base_url = 'https://openreview.net/group?id=ICML.cc/2023/Conference'
    # download_nips_papers_given_url(
    #     save_dir, year, base_url,
    #     start_page=1,
    #     time_step_in_seconds=10,
    #     downloader='IDM')
    # download_icml_papers_given_url_and_group_id(
    #     save_dir, year, base_url, group_id='oral', start_page=1,
    #     time_step_in_seconds=10, )
