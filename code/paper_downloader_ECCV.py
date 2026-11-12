"""paper_downloader_ECCV.py"""

import urllib
import urllib.parse
from bs4 import BeautifulSoup
import pickle
import os
import re
import time
from tqdm import tqdm
from slugify import slugify
import csv
import json
import sys
from typing import Optional

import requests

root_folder = os.path.abspath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(root_folder)
from lib.supplement_porcess import move_main_and_supplement_2_one_directory
import lib.springer as springer
from lib import csv_process
from lib.downloader import Downloader, shorten_title
from lib.my_request import urlopen_with_retry
from lib import graceful_exit
from lib.proxy import get_proxy_4_requests


_ECCV_2026_URL = 'https://eccv.ecva.net/Conferences/2026/AcceptedPapers'
_ECCV_2026_FIELDS = ['title', 'main link', 'supplemental link']


class _EccvMetadataClient:
    """Fetch ECCV metadata serially with a minimum gap between all attempts."""

    def __init__(self, session: requests.Session, interval: float, proxy: Optional[str] = None) -> None:
        """Configure a request session and its rate limit.

        Args:
            session (requests.Session): Session owned by the metadata collector.
            interval (float): Minimum seconds between a completed request and the next attempt.
            proxy (str | None): Optional proxy address, such as '127.0.0.1:7890'.
        """
        self.session = session
        self.interval = interval
        self.proxies = get_proxy_4_requests(proxy)
        self.lastFinished = None
        self.retryDelay = 0.0

    def fetch(self, url: str) -> bytes:
        """Fetch one HTML page with three bounded, rate-limited attempts.

        Args:
            url (str): Accepted-papers or individual paper-detail URL.

        Returns:
            bytes: Successful response body.

        Raises:
            requests.RequestException: All attempts fail or the server rejects a request permanently.
            SystemExit: A graceful stop is requested.
        """
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0'}
        for attempt in range(3):
            if graceful_exit.is_stop_requested():
                raise SystemExit(0)
            if self.lastFinished is not None:
                remaining = max(self.interval, self.retryDelay) - (time.monotonic() - self.lastFinished)
                if remaining > 0:
                    print(f'Waiting {remaining:.1f}s before requesting ECCV metadata...', flush=True)
                    time.sleep(remaining)
            if graceful_exit.is_stop_requested():
                raise SystemExit(0)
            self.retryDelay = 0.0
            print(f'Fetching ECCV metadata ({attempt + 1}/3): {url}', flush=True)
            try:
                with self.session.get(url, headers=headers, proxies=self.proxies, timeout=(5, 30)) as response:
                    if response.status_code in (429, 503):
                        retryAfter = response.headers.get('Retry-After', '')
                        self.retryDelay = float(retryAfter) if retryAfter.isdigit() else max(10.0, self.interval)
                    response.raise_for_status()
                    return response.content
            except requests.RequestException as exc:
                response = getattr(exc, 'response', None)
                permanent = response is not None and response.status_code in (400, 401, 403, 404)
                if permanent or attempt == 2:
                    raise
                print(f'ECCV metadata request failed: {exc}', flush=True)
            finally:
                self.lastFinished = time.monotonic()
        raise RuntimeError('ECCV request retry loop ended unexpectedly')


def _parseEccv2026Accepted(content: bytes, baseUrl: str = _ECCV_2026_URL) -> list:
    """Extract and deduplicate paper-detail URLs from the official accepted list.

    Args:
        content (bytes): Accepted-papers HTML.
        baseUrl (str): URL used to resolve relative links.

    Returns:
        list[dict[str, str]]: Paper metadata in first-occurrence order.

    Raises:
        ValueError: No ECCV 2026 paper-detail links can be found.
    """
    soup = BeautifulSoup(content, 'html.parser')
    papers = []
    seen = set()
    for anchor in soup.find_all('a', href=True):
        url = urllib.parse.urljoin(baseUrl, anchor['href'])
        parsed = urllib.parse.urlparse(url)
        match = re.fullmatch(r'/virtual/2026/(poster|oral|spotlight)/(\d+)/?', parsed.path)
        if not match or parsed.netloc.lower() != urllib.parse.urlparse(baseUrl).netloc.lower():
            continue
        url = urllib.parse.urlunparse(parsed._replace(path=parsed.path.rstrip('/'), query='', fragment=''))
        title = anchor.get_text(' ', strip=True)
        if not title or url in seen:
            continue
        seen.add(url)
        row = anchor.find_parent('tr')
        authors = row.select_one('.indented') if row else None
        keywords = row.select_one('.elc-keywords') if row else None
        project = row.select_one('a.elc-project-link[href]') if row else None
        papers.append({
            'title': title, 'detail url': url,
            'authors': authors.get_text(' ', strip=True) if authors else '',
            'keywords': keywords.get_text(' ', strip=True) if keywords else '',
            'presentation': match.group(1), 'poster id': match.group(2),
            'project url': urllib.parse.urljoin(baseUrl, project['href']) if project else '',
            'main link': '', 'supplemental link': '', 'collection error': '',
        })
    if not papers:
        raise ValueError('No ECCV 2026 paper-detail links found; the accepted-list page may be unavailable or changed.')
    return papers


def _parseEccv2026Detail(content: bytes, detailUrl: str) -> dict:
    """Read actual paper and supplement resources from a paper-detail page.

    Args:
        content (bytes): Paper-detail HTML.
        detailUrl (str): Detail URL used to resolve relative resource links.

    Returns:
        dict[str, str]: Main PDF URL, optional supplement URL, and the displayed title.

    Raises:
        ValueError: The page contains no identifiable main paper PDF link.
    """
    soup = BeautifulSoup(content, 'html.parser')
    heading = soup.select_one('h1.event-title')
    result = {'main link': '', 'supplemental link': ''}
    if heading:
        result['title'] = heading.get_text(' ', strip=True)
    citation = soup.find('meta', attrs={'name': 'citation_pdf_url'})
    if citation and citation.get('content'):
        candidate = urllib.parse.urljoin(detailUrl, citation['content'])
        if urllib.parse.urlparse(candidate).scheme in ('http', 'https'):
            result['main link'] = candidate
    candidates = []
    for anchor in soup.find_all('a', href=True):
        url = urllib.parse.urljoin(detailUrl, anchor['href'])
        if urllib.parse.urlparse(url).scheme not in ('http', 'https'):
            continue
        text = anchor.get_text(' ', strip=True).lower()
        if 'supplement' in text or re.search(r'\bsupp\b', text):
            result['supplemental link'] = result['supplemental link'] or url
            continue
        if any(word in text for word in ('poster', 'slide', 'appendix')):
            continue
        pdfPath = urllib.parse.urlparse(url).path.lower()
        if pdfPath.endswith('.pdf') or pdfPath.endswith('/pdf') or 'pdf' in text:
            score = 2 if 'paper' in text else 1
            candidates.append((score, url))
    if not result['main link'] and candidates:
        result['main link'] = max(candidates, key=lambda item: item[0])[1]
    if not result['main link']:
        raise ValueError(f'No main paper PDF link found on {detailUrl}')
    return result


def _loadEccv2026Checkpoint(metadataPath: str) -> dict:
    """Load successful detail records from separate JSON Lines metadata caches.

    Args:
        metadataPath (str): Final metadata cache pathname, separate from the download CSV.

    Returns:
        dict[str, dict]: Previously resolved rows indexed by canonical detail URL.
    """
    rows = {}
    for path in (metadataPath, metadataPath + '.partial'):
        if not os.path.exists(path):
            continue
        with open(path, encoding='utf-8') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    # An interruption may leave the last checkpoint line incomplete.
                    continue
                if not isinstance(row, dict):
                    continue
                url = row.get('detail url')
                mainLink = row.get('main link')
                if (isinstance(url, str) and isinstance(mainLink, str)
                        and urllib.parse.urlparse(mainLink).scheme in ('http', 'https')):
                    rows[url] = row
    return rows


def _saveEccv2026Csv(interval: float, refresh: bool, proxy: Optional[str]) -> int:
    """Collect ECCV 2026 detail metadata before making the final CSV available.

    Args:
        interval (float): Minimum gap between completed metadata requests and the next attempt.
        refresh (bool): Refresh the accepted list and all detail pages instead of reusing cached results.
        proxy (str | None): Proxy address used by metadata requests.

    Returns:
        int: Number of accepted paper rows written, including rows with unresolved PDF URLs.

    Raises:
        ValueError: The interval is invalid or the accepted list cannot be parsed.
        requests.RequestException: The accepted-list page cannot be retrieved.
        SystemExit: Collection is interrupted; its partial CSV is retained for resuming.
    """
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 0 < interval < float('inf'):
        raise ValueError('Metadata request interval must be a finite number greater than zero.')
    projectRoot = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    csvDir = os.path.join(projectRoot, 'csv')
    cacheDir = os.path.join(projectRoot, 'urls', 'ECCV_2026')
    os.makedirs(csvDir, exist_ok=True)
    os.makedirs(cacheDir, exist_ok=True)
    csvPath = os.path.join(csvDir, 'ECCV_2026.csv')
    acceptedPath = os.path.join(cacheDir, 'accepted.html')
    metadataPath = os.path.join(cacheDir, 'metadata.jsonl')
    previous = {} if refresh else _loadEccv2026Checkpoint(metadataPath)
    failed = 0
    with requests.Session() as session:
        client = _EccvMetadataClient(session, interval, proxy)
        papers = None
        if not refresh and os.path.exists(acceptedPath):
            with open(acceptedPath, 'rb') as stream:
                accepted = stream.read()
            try:
                papers = _parseEccv2026Accepted(accepted)
            except ValueError:
                print('Cached ECCV accepted list is invalid; fetching a fresh copy.', flush=True)
        if papers is None:
            accepted = client.fetch(_ECCV_2026_URL)
            papers = _parseEccv2026Accepted(accepted)
            with open(acceptedPath, 'wb') as stream:
                stream.write(accepted)
        print(f'Found {len(papers)} unique ECCV 2026 papers; collecting detail URLs before downloading PDFs.')
        partialPath = csvPath + '.partial'
        # Match older save_csv output exactly; additional metadata belongs in the sidecar cache.
        with open(partialPath, 'w', newline='') as stream, \
                open(metadataPath + '.partial', 'w', encoding='utf-8') as metadataStream:
            writer = csv.DictWriter(stream, fieldnames=_ECCV_2026_FIELDS)
            writer.writeheader()
            stream.flush()
            progress = tqdm(papers, desc='Collecting ECCV 2026 metadata')
            for row in progress:
                if graceful_exit.is_stop_requested():
                    raise SystemExit(0)
                detailUrl = row['detail url']
                progress.set_description(f'Collecting {row["poster id"]}: {shorten_title(slugify(row["title"]))}')
                detailPath = os.path.join(cacheDir, f'{row["presentation"]}_{row["poster id"]}.html')
                if detailUrl in previous:
                    cached = previous[detailUrl]
                    row['main link'] = cached['main link']
                    row['supplemental link'] = cached.get('supplemental link', '')
                    row['title'] = cached.get('title', row['title'])
                else:
                    try:
                        content = None
                        if not refresh and os.path.exists(detailPath):
                            with open(detailPath, 'rb') as detailStream:
                                content = detailStream.read()
                            try:
                                parsed = _parseEccv2026Detail(content, detailUrl)
                            except ValueError:
                                content = None
                        if content is None:
                            content = client.fetch(detailUrl)
                            parsed = _parseEccv2026Detail(content, detailUrl)
                        row.update(parsed)
                        with open(detailPath, 'wb') as detailStream:
                            detailStream.write(content)
                    except (requests.RequestException, ValueError) as exc:
                        failed += 1
                        row['main link'] = 'error'
                        row['collection error'] = str(exc)
                        print(f'Could not collect ECCV paper {row["poster id"]}: {exc}', flush=True)
                metadataStream.write(json.dumps(row, ensure_ascii=True) + '\n')
                metadataStream.flush()
                writer.writerow({
                    'title': slugify(row['title']),
                    'main link': row['main link'],
                    'supplemental link': row['supplemental link'],
                })
                stream.flush()
        os.replace(partialPath, csvPath)
        os.replace(metadataPath + '.partial', metadataPath)
    print(f'ECCV 2026 CSV ready: {csvPath}; {len(papers) - failed} resolved, {failed} failed.')
    return len(papers)


def save_csv(year, time_step_in_seconds=3, refresh_paper_list=False, proxy_ip_port=None):
    """Collect ECCV papers into the existing three-column download CSV format.

    Columns are title, main link, and supplemental link; titles are slugified as in older years.
    ECCV 2026 detail URLs and collection errors are retained separately under urls/ECCV_2026/.

    Args:
        year (int): Conference year supported by the configured source.
        time_step_in_seconds (int | float): Minimum gap between ECCV 2026 metadata requests, including retries.
            Must be greater than zero. Defaults to 3 seconds; ignored for older sources.
        refresh_paper_list (bool): Refresh ECCV 2026 pages rather than using cached HTML and resolved metadata.
            Defaults to False; ignored for older sources.
        proxy_ip_port (str | None): Proxy address for ECCV 2026 metadata requests. Defaults to None.

    Returns:
        int: Number of paper records written; unresolved ECCV 2026 PDF URLs use the existing 'error' sentinel.

    Raises:
        ValueError: ECCV 2026 metadata spacing is invalid or the accepted list contains no identifiable papers.
        requests.RequestException: The ECCV 2026 accepted list cannot be retrieved after bounded retries.
        SystemExit: Metadata collection is interrupted; successful detail records remain cached.
    """
    if year == 2026:
        return _saveEccv2026Csv(time_step_in_seconds, refresh_paper_list, proxy_ip_port)
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    csv_file_pathname = os.path.join(
        project_root_folder, 'csv', f'ECCV_{year}.csv')
    with open(csv_file_pathname, 'w', newline='') as csvfile:
        fieldnames = ['title', 'main link', 'supplemental link']
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        headers = {
            'User-Agent':
                'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:23.0) '
                'Gecko/20100101 Firefox/23.0'}
        dat_file_pathname = os.path.join(
            project_root_folder, 'urls', f'init_url_ECCV_{year}.dat')
        if year >= 2018:
            init_url = f'https://www.ecva.net/papers.php'
            if os.path.exists(dat_file_pathname):
                with open(dat_file_pathname, 'rb') as f:
                    content = pickle.load(f)
            else:
                content = urlopen_with_retry(url=init_url, headers=headers)
                with open(dat_file_pathname, 'wb') as f:
                    pickle.dump(content, f)
            soup = BeautifulSoup(content, 'html5lib')
            paper_list_bar = tqdm(soup.find_all(['dt', 'dd']))
            paper_index = 0
            paper_dict = {'title': '',
                          'main link': '',
                          'supplemental link': ''}
            for paper in paper_list_bar:
                is_new_paper = False

                # get title
                try:
                    if 'dt' == paper.name and \
                            'ptitle' == paper.get('class')[0] and \
                            year == int(paper.a.get('href').split('_')[1][:4]):  # title:
                        # this_year = int(paper.a.get('href').split('_')[1][:4])
                        title = slugify(paper.text.strip())
                        paper_dict['title'] = title
                        paper_index += 1
                        paper_list_bar.set_description_str(
                            f'Downloading paper {paper_index}: {shorten_title(title)}')
                    elif '' != paper_dict['title'] and 'dd' == paper.name:
                        all_as = paper.find_all('a')
                        for a in all_as:
                            if 'pdf' == slugify(a.text.strip()):
                                main_link = urllib.parse.urljoin(init_url,
                                                                 a.get('href'))
                                paper_dict['main link'] = main_link
                                is_new_paper = True
                            elif 'supp' in slugify(a.text.strip()):
                                supp_link = urllib.parse.urljoin(init_url,
                                                                 a.get('href'))
                                paper_dict['supplemental link'] = supp_link
                                break
                except:
                    pass
                if is_new_paper:
                    writer.writerow(paper_dict)
                    paper_dict = {'title': '',
                                  'main link': '',
                                  'supplemental link': ''}
        else:
            init_url = f'http://www.eccv{year}.org/main-conference/'
            if os.path.exists(dat_file_pathname):
                with open(dat_file_pathname, 'rb') as f:
                    content = pickle.load(f)
            else:
                content = urlopen_with_retry(url=init_url, headers=headers)
                with open(dat_file_pathname, 'wb') as f:
                    pickle.dump(content, f)
            soup = BeautifulSoup(content, 'html5lib')
            paper_list_bar = tqdm(
                soup.find('div', {'class': 'entry-content'}).find_all(['p']))
            paper_index = 0
            paper_dict = {'title': '',
                          'main link': '',
                          'supplemental link': ''}
            for paper in paper_list_bar:
                try:
                    if len(paper.find_all(['strong'])) and len(
                            paper.find_all(['a'])) and len(
                            paper.find_all(['img'])):
                        paper_index += 1
                        title = slugify(paper.find('strong').text)
                        paper_dict['title'] = title
                        paper_list_bar.set_description_str(
                            f'Downloading paper {paper_index}: {shorten_title(title)}')
                        main_link = paper.find('a').get('href')
                        paper_dict['main link'] = main_link
                        writer.writerow(paper_dict)
                        paper_dict = {'title': '',
                                      'main link': '',
                                      'supplemental link': ''}
                except Exception as e:
                    print(f'ERROR: {str(e)}')
    return paper_index


def download_from_csv(
        year, save_dir, is_download_supplement=True, time_step_in_seconds=5,
        total_paper_number=None,
        is_workshops=False, downloader='IDM', proxy_ip_port=None):
    """Download ECCV papers using the cached CSV metadata.

    Main papers and bibliography files use the CSV downloader's main_paper directory; supplemental files use its
    supplement directory. A group column adds category subdirectories.

    Args:
        year (int): Conference year supported by the configured source.
        save_dir (str): Destination directory for downloaded files.
        is_download_supplement (bool): Download available supplemental material. Defaults to True.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 5.
        total_paper_number (int | None): Expected paper count for progress reporting; None leaves the total unspecified.
            Defaults to None.
        is_workshops (bool): Select workshop papers instead of main-conference papers. Defaults to False.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.
        proxy_ip_port (str | None): Optional proxy used by the requests downloader. Defaults to None.
    """
    postfix = f'ECCV_{year}'
    if is_workshops:
        postfix = f'ECCV_WS_{year}'
    csv_file_name = f'ECCV_{year}.csv' if not is_workshops else \
        f'ECCV_WS_{year}.csv'
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    csv_file_name = os.path.join(project_root_folder, 'csv', csv_file_name)
    csv_process.download_from_csv(
        postfix=postfix,
        save_dir=save_dir,
        csv_file_path=csv_file_name,
        is_download_supplement=is_download_supplement,
        time_step_in_seconds=time_step_in_seconds,
        total_paper_number=total_paper_number,
        downloader=downloader,
        proxy_ip_port=proxy_ip_port,
    )


def download_from_springer(
        year, save_dir, is_workshops=False, time_sleep_in_seconds=5,
        downloader='IDM'):
    """Download ECCV proceedings or workshop volumes from Springer.

    Args:
        year (int): Conference year supported by the configured source.
        save_dir (str): Destination directory for downloaded files.
        is_workshops (bool): Select workshop papers instead of main-conference papers. Defaults to False.
        time_sleep_in_seconds (int | float): Delay after submitting a download, in seconds. Defaults to 5.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.

    Raises:
        ValueError: The requested year has no configured Springer proceedings URLs.
    """
    os.makedirs(save_dir, exist_ok=True)
    if 2018 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-030-01246-5',
                'https://link.springer.com/book/10.1007/978-3-030-01216-8',
                'https://link.springer.com/book/10.1007/978-3-030-01219-9',
                'https://link.springer.com/book/10.1007/978-3-030-01225-0',
                'https://link.springer.com/book/10.1007/978-3-030-01228-1',
                'https://link.springer.com/book/10.1007/978-3-030-01231-1',
                'https://link.springer.com/book/10.1007/978-3-030-01234-2',
                'https://link.springer.com/book/10.1007/978-3-030-01237-3',
                'https://link.springer.com/book/10.1007/978-3-030-01240-3',
                'https://link.springer.com/book/10.1007/978-3-030-01249-6',
                'https://link.springer.com/book/10.1007/978-3-030-01252-6',
                'https://link.springer.com/book/10.1007/978-3-030-01258-8',
                'https://link.springer.com/book/10.1007/978-3-030-01261-8',
                'https://link.springer.com/book/10.1007/978-3-030-01264-9',
                'https://link.springer.com/book/10.1007/978-3-030-01267-0',
                'https://link.springer.com/book/10.1007/978-3-030-01270-0'
            ]
        else:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-030-11009-3',
                'https://link.springer.com/book/10.1007/978-3-030-11012-3',
                'https://link.springer.com/book/10.1007/978-3-030-11015-4',
                'https://link.springer.com/book/10.1007/978-3-030-11018-5',
                'https://link.springer.com/book/10.1007/978-3-030-11021-5',
                'https://link.springer.com/book/10.1007/978-3-030-11024-6'
            ]
    elif 2016 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007%2F978-3-319-46448-0',
                'https://link.springer.com/book/10.1007%2F978-3-319-46475-6',
                'https://link.springer.com/book/10.1007%2F978-3-319-46487-9',
                'https://link.springer.com/book/10.1007%2F978-3-319-46493-0',
                'https://link.springer.com/book/10.1007%2F978-3-319-46454-1',
                'https://link.springer.com/book/10.1007%2F978-3-319-46466-4',
                'https://link.springer.com/book/10.1007%2F978-3-319-46478-7',
                'https://link.springer.com/book/10.1007%2F978-3-319-46484-8'
            ]
        else:
            urls_list = [
                'https://link.springer.com/book/10.1007%2F978-3-319-46604-0',
                'https://link.springer.com/book/10.1007%2F978-3-319-48881-3',
                'https://link.springer.com/book/10.1007%2F978-3-319-49409-8'
            ]
    elif 2014 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-319-10590-1',
                'https://link.springer.com/book/10.1007/978-3-319-10605-2',
                'https://link.springer.com/book/10.1007/978-3-319-10578-9',
                'https://link.springer.com/book/10.1007/978-3-319-10593-2',
                'https://link.springer.com/book/10.1007/978-3-319-10602-1',
                'https://link.springer.com/book/10.1007/978-3-319-10599-4',
                'https://link.springer.com/book/10.1007/978-3-319-10584-0'
            ]
        else:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-319-16178-5',
                'https://link.springer.com/book/10.1007/978-3-319-16181-5',
                'https://link.springer.com/book/10.1007/978-3-319-16199-0',
                'https://link.springer.com/book/10.1007/978-3-319-16220-1'
            ]
    elif 2012 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-642-33718-5',
                'https://link.springer.com/book/10.1007/978-3-642-33709-3',
                'https://link.springer.com/book/10.1007/978-3-642-33712-3',
                'https://link.springer.com/book/10.1007/978-3-642-33765-9',
                'https://link.springer.com/book/10.1007/978-3-642-33715-4',
                'https://link.springer.com/book/10.1007/978-3-642-33783-3',
                'https://link.springer.com/book/10.1007/978-3-642-33786-4'
            ]
        else:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-642-33863-2',
                'https://link.springer.com/book/10.1007/978-3-642-33868-7',
                'https://link.springer.com/book/10.1007/978-3-642-33885-4'
            ]
    elif 2010 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-642-15549-9',
                'https://link.springer.com/book/10.1007/978-3-642-15552-9',
                'https://link.springer.com/book/10.1007/978-3-642-15558-1',
                'https://link.springer.com/book/10.1007/978-3-642-15561-1',
                'https://link.springer.com/book/10.1007/978-3-642-15555-0',
                'https://link.springer.com/book/10.1007/978-3-642-15567-3'
            ]
        else:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-642-35749-7',
                'https://link.springer.com/book/10.1007/978-3-642-35740-4'
            ]
    elif 2008 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/978-3-540-88682-2',
                'https://link.springer.com/book/10.1007/978-3-540-88688-4',
                'https://link.springer.com/book/10.1007/978-3-540-88690-7',
                'https://link.springer.com/book/10.1007/978-3-540-88693-8'
            ]
        else:
            urls_list = []
    elif 2006 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/11744023',
                'https://link.springer.com/book/10.1007/11744047',
                'https://link.springer.com/book/10.1007/11744078',
                'https://link.springer.com/book/10.1007/11744085'
            ]
        else:
            urls_list = [
                'https://link.springer.com/book/10.1007/11754336'
            ]
    elif 2004 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/b97865',
                'https://link.springer.com/book/10.1007/b97866',
                'https://link.springer.com/book/10.1007/b97871',
                'https://link.springer.com/book/10.1007/b97873'
            ]
        else:
            urls_list = [

            ]
    elif 2002 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/3-540-47969-4',
                'https://link.springer.com/book/10.1007/3-540-47967-8',
                'https://link.springer.com/book/10.1007/3-540-47977-5',
                'https://link.springer.com/book/10.1007/3-540-47979-1'
            ]
        else:
            urls_list = [

            ]
    elif 2000 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/3-540-45054-8',
                'https://link.springer.com/book/10.1007/3-540-45053-X'
            ]
        else:
            urls_list = [

            ]
    elif 1998 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/BFb0055655',
                'https://link.springer.com/book/10.1007/BFb0054729'
            ]
        else:
            urls_list = [

            ]
    elif 1996 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/BFb0015518',
                'https://link.springer.com/book/10.1007/3-540-61123-1'
            ]
        else:
            urls_list = [

            ]
    elif 1994 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/3-540-57956-7',
                'https://link.springer.com/book/10.1007/BFb0028329'
            ]
        else:
            urls_list = [

            ]
    elif 1992 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/3-540-55426-2'
            ]
        else:
            urls_list = [

            ]
    elif 1990 == year:
        if not is_workshops:
            urls_list = [
                'https://link.springer.com/book/10.1007/BFb0014843'
            ]
        else:
            urls_list = [

            ]
    else:
        raise ValueError(f'ECCV {year} is current not available!')
    for url in urls_list:
        __download_from_springer(
            url, save_dir, year, is_workshops=is_workshops,
            time_sleep_in_seconds=time_sleep_in_seconds,
            downloader=downloader)


def __download_from_springer(
        url, save_dir, year, is_workshops=False, time_sleep_in_seconds=5,
        downloader='IDM'):
    """Download the papers listed in one Springer proceedings volume.

    Retry metadata retrieval up to three times and append ECCV_WS_YEAR instead of ECCV_YEAR to workshop filenames.
    Existing destination files are skipped.

    Args:
        url (str): Source page or download URL.
        save_dir (str): Destination directory for downloaded files.
        year (int): Conference year supported by the configured source.
        is_workshops (bool): Select workshop papers instead of main-conference papers. Defaults to False.
        time_sleep_in_seconds (int | float): Delay after submitting a download, in seconds. Defaults to 5.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.
    """
    downloader = Downloader(downloader)
    for i in range(3):
        try:
            papers_dict = springer.get_paper_name_link_from_url(url)
            break
        except Exception as e:
            print(str(e))
    # total_paper_number = len(papers_dict)
    pbar = tqdm(papers_dict.keys())
    postfix = f'ECCV_{year}'
    if is_workshops:
        postfix = f'ECCV_WS_{year}'

    for name in pbar:
        pbar.set_description(f'Downloading paper {name}')
        if not os.path.exists(os.path.join(save_dir, f'{name}_{postfix}.pdf')):
            downloader.download(
                papers_dict[name],
                os.path.join(save_dir, f'{name}_{postfix}.pdf'),
                time_sleep_in_seconds)


if __name__ == '__main__':
    year = 2026
    # total_paper_number = save_csv(year, time_step_in_seconds=3)
    total_paper_number = 2834
    download_from_csv(year,
                      save_dir=fr'D:\ECCV_{year}',
                      is_download_supplement=True,
                      time_step_in_seconds=30,
                      total_paper_number=total_paper_number,
                      is_workshops=False)
    # move_main_and_supplement_2_one_directory(
    #     main_path=f'E:\\ECCV_{year}\\main_paper',
    #     supplement_path=f'E:\\ECCV_{year}\\supplement',
    #     supp_pdf_save_path=f'E:\\ECCV_{year}\\main_paper'
    # )
    # for year in range(2018, 2017, -2):
    #     # download_from_springer(
    #     #     save_dir=f'F:\\ECCV_{year}',
    #     #     year=year,
    #     #     is_workshops=False, time_sleep_in_seconds=30)
    #     download_from_springer(
    #         save_dir=f'F:\\ECCV_WS_{year}',
    #         year=year,
    #         is_workshops=True, time_sleep_in_seconds=30)
    # pass
