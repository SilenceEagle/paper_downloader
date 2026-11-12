"""paper_downloader_RSS.py
20240322"""
import time
import urllib
import ssl
from urllib.error import HTTPError
from bs4 import BeautifulSoup
import pickle
import os
from tqdm import tqdm
from slugify import slugify
import csv
import sys
from datetime import datetime

root_folder = os.path.abspath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(root_folder)
from lib import csv_process
from lib.my_request import urlopen_with_retry


def ssl_context_for(url):
    """Select the configured TLS context for an RSS website.

    Some roboticsproceedings.org and roboticsconference.org certificates lack the Authority Key Identifier extension,
    which stricter OpenSSL versions reject. The implementation uses an unverified context only for its configured hosts.

    Args:
        url (str): URL whose hostname determines the TLS context.

    Returns:
        ssl.SSLContext | None: Unverified context for a configured RSS host, or None to retain default verification.
    """
    for host in ('roboticsproceedings.org', 'roboticsconference.org'):
        if host in url:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context
    return None


def get_paper_pdf_link(abs_url):
    """Find a paper's PDF link on its abstract page.

    Use conference-site metadata for papers that have not yet appeared in the roboticsproceedings.org index.

    Args:
        abs_url (str): Paper abstract page URL.

    Returns:
        str | None: Anchor href, an empty string when the PDF container is absent, or None if its anchor has no href.
    """
    headers = {
                'User-Agent':
                    'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:23.0) '
                    'Gecko/20100101 Firefox/23.0'}
    content = urlopen_with_retry(url=abs_url, headers=headers,
                                 ssl_context=ssl_context_for(abs_url))
    soup = BeautifulSoup(content, 'html5lib')
    paper_pdf_div = soup.find('div', {'class': 'paper-pdf'})
    if paper_pdf_div is None:
        return ""
    paper_pdf_div = paper_pdf_div.find('a').get('href')
    return paper_pdf_div


def save_csv(year):
    """Collect RSS paper metadata and write its CSV cache.

    Args:
        year (int): Conference year supported by the configured source.

    Returns:
        int | None: Number of paper records written, or None when collection cannot complete.
    """
    conference = "RSS"
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    csv_file_pathname = os.path.join(
        project_root_folder, 'csv', f'{conference}_{year}.csv'
    )
    error_log = []
    paper_index = 0
    with open(csv_file_pathname, 'w', newline='') as csvfile:
        fieldnames = ['title', 'main link', 'supplemental link']
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        is_from_proceed = True  
        # True to get papaers from "https://www.roboticsproceedings.org"
        # False to get papers from "https://roboticsconference.org/"
        init_url = f'https://www.roboticsproceedings.org/rss' \
                   f'{year-2004 :0>2d}/index.html'
        # determine whether this year's papers had been added to 
        # "https://www.roboticsproceedings.org"
        # If not, get papers from "https://roboticsconference.org/"
        try:
            headers = {
                'User-Agent':
                    'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:23.0) '
                    'Gecko/20100101 Firefox/23.0'}
            req = urllib.request.Request(url=init_url, headers=headers)
            print(f'Try to open {init_url}...')
            urllib.request.urlopen(req, timeout=20,
                                   context=ssl_context_for(init_url))
        except HTTPError as e:
            if e.code == 404:  # not added
                print(f'Not found {init_url}, try to get papers from '
                      f'"https://roboticsconference.org/"')
                current_year = datetime.now().year
                if year == current_year:
                    init_url = f'https://roboticsconference.org/program/papers/'
                else:
                    init_url = f'https://roboticsconference.org/{year}/program/papers/'
                is_from_proceed = False
        url_file_pathname = os.path.join(
            project_root_folder, 'urls', 
            f'init_url_{conference}_{year}_'
            f'''{'proc' if is_from_proceed else 'conf'}.dat'''
        )
        if os.path.exists(url_file_pathname):
            with open(url_file_pathname, 'rb') as f:
                content = pickle.load(f)
        else:
            headers = {
                'User-Agent':
                    'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:23.0) '
                    'Gecko/20100101 Firefox/23.0'}
            content = urlopen_with_retry(
                url=init_url, headers=headers,
                ssl_context=ssl_context_for(init_url))
            if content is None:
                print(f'Failed to open {init_url}, please check your network '
                      f'connection or proxy server setting!')
                return
            with open(url_file_pathname, 'wb') as f:
                pickle.dump(content, f)

        soup = BeautifulSoup(content, 'html5lib')
        if is_from_proceed:
            paper_list = soup.find('div', {'class': 'content'}).find_all('tr')
        else:
            paper_list = soup.find('table', {'id': 'myTable'}).find_all('tr')
        paper_list_bar = tqdm(paper_list)
        paper_index = 0
        title_index = 0
        for i, paper in enumerate(paper_list_bar):
            paper_dict = {'title': '',
                          'main link': '',
                          'supplemental link': ''}
            # get title
            try:
                if not is_from_proceed and i == 0:
                    # header
                    fields = paper.find_all('th')
                    fields = [f.text.lower() for f in fields]
                    title_index = fields.index('title')
                tds = paper.find_all('td')
                if len(tds) < 2:  # seperator
                    continue
                if is_from_proceed:
                    title = slugify(tds[0].a.text)
                    main_link = tds[1].a.get('href')
                    main_link = urllib.parse.urljoin(init_url, main_link)
                else:
                    title = slugify(tds[title_index].a.text)
                    abs_link = tds[title_index].a.get('href')
                    abs_link = urllib.parse.urljoin(init_url, abs_link)
                    main_link = get_paper_pdf_link(abs_link)
                
                if not main_link:
                    error_log.append(
                        [f'Warning: Failed to get main link for paper {title}'])
                    continue
                paper_dict['title'] = title
                paper_dict['main link'] = main_link
                paper_index += 1
                paper_list_bar.set_description_str(
                    f'Collected paper {paper_index}: {title}')
                writer.writerow(paper_dict)
                csvfile.flush()  # write to file immediately
            except Exception as e:
                print(f'Warning: {str(e)}')

    #  write error log
    print('write error log')
    log_file_pathname = os.path.join(
        project_root_folder, 'log', 'download_err_log.txt'
    )
    with open(log_file_pathname, 'w') as f:
        for log in tqdm(error_log):
            for e in log:
                if e is not None:
                    f.write(e)
                else:
                    f.write('None')
                f.write('\n')

            f.write('\n')
    return paper_index


def download_from_csv(
        year, save_dir, time_step_in_seconds=5, total_paper_number=None,
        csv_filename=None, downloader='IDM', is_random_step=True,
        proxy_ip_port=None):
    """Download RSS papers using the cached CSV metadata.

    Main papers and bibliography files use the CSV downloader's main_paper directory; supplemental files use its
    supplement directory. A group column adds category subdirectories.

    Args:
        year (int): Conference year supported by the configured source.
        save_dir (str): Destination directory for downloaded files.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 5.
        total_paper_number (int | None): Expected paper count for progress reporting; None leaves the total unspecified.
            Defaults to None.
        csv_filename (str | None): CSV pathname to read; None selects the default conference/year CSV file. Defaults to
            None.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.
        is_random_step (bool): Randomize each delay between 0.5 and 1.5 times the configured interval. Defaults to True.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.
    """
    conference = "RSS"
    postfix = f'{conference}_{year}'
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    csv_file_path = os.path.join(
        project_root_folder, 'csv',
        f'{conference}_{year}.csv' if csv_filename is None else csv_filename)
    csv_process.download_from_csv(
        postfix=postfix,
        save_dir=save_dir,
        csv_file_path=csv_file_path,
        is_download_supplement=False,
        time_step_in_seconds=time_step_in_seconds,
        total_paper_number=total_paper_number,
        downloader=downloader,
        is_random_step=is_random_step,
        proxy_ip_port=proxy_ip_port
    )


if __name__ == '__main__':
    year = 2026
    total_paper_number = save_csv(year)
    # total_paper_number = 134
    download_from_csv(year, save_dir=fr'E:\RSS\RSS_{year}',
                        time_step_in_seconds=15,
                        total_paper_number=total_paper_number)
    time.sleep(2)

    pass
