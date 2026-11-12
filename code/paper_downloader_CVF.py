"""paper_downloader_CVF.py"""

import urllib
from bs4 import BeautifulSoup
import pickle
import os
from slugify import slugify
import csv
import sys
root_folder = os.path.abspath(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(root_folder)
from lib.supplement_porcess import merge_main_supplement, move_main_and_supplement_2_one_directory, \
    move_main_and_supplement_2_one_directory_with_group, \
    rename_2_short_name, rename_2_short_name_within_group
from lib.cvf import get_paper_dict_list
from lib import csv_process
import time
from lib.my_request import urlopen_with_retry


def save_csv(year, conference, proxy_ip_port=None, is_findings=False):
    """Collect CVF paper metadata and write its CSV cache.

    Args:
        year (int): Conference year supported by the configured source.
        conference (str): Conference identifier, such as 'CVPR', 'ICCV', 'WACV', or 'ACCV', supported by the source.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.
        is_findings (bool): Select findings papers, which are configured for CVPR 2026 and later. Defaults to False.

    Returns:
        int: Number of paper records written.

    Raises:
        ValueError: The requested conference/year is unsupported or the proceedings structure is invalid.
    """
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if conference not in ['CVPR', 'ICCV', 'WACV', 'ACCV']:
        raise ValueError(f'{conference} is not found in '
                         f'https://openaccess.thecvf.com/menu, '
                         f'maybe a spelling mistake!')
    if is_findings and not (conference == "CVPR" and year>=2026):
        raise ValueError(f'ERROR: only CVPR {2026} and laters have finding papers!')
    csv_file_pathname = os.path.join(
        project_root_folder, 'csv', f'{conference}_{year}{"_findings" if is_findings else ""}.csv'
    )
    print(f'saving {conference}-{year}{"-findings" if is_findings else ""} paper urls into {csv_file_pathname}')
    with open(csv_file_pathname, 'w', newline='') as csvfile:
        fieldnames = ['title', 'main link', 'supplemental link', 'arxiv']
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        init_url = f'http://openaccess.thecvf.com/{conference}{year}'
        if conference == 'ICCV' and year == 2021:
            init_url = 'https://openaccess.thecvf.com/ICCV2021?day=all'
        elif conference == 'CVPR' and year >= 2022:
            init_url = f'https://openaccess.thecvf.com/CVPR{year}?day=all'
            if is_findings:
                init_url = f'https://openaccess.thecvf.com/CVPR{year}_findings?day=all'
        url_file_pathname = os.path.join(
            project_root_folder, 'urls', f'init_url_{conference}_{year}{"_findings" if is_findings else ""}.dat'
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
                url=init_url, headers=headers, proxy_ip_port=proxy_ip_port)
            with open(url_file_pathname, 'wb') as f:
                pickle.dump(content, f)

        soup = BeautifulSoup(content, 'html5lib')
        tmp_list = soup.find('div', {'id': 'content'}).find_all('dt')
        if len(tmp_list) <= 1:
            paper_different_days_list_bar = soup.find(
                'div', {'id': 'content'}).find_all('dd')
            paper_index = 0
            for group in paper_different_days_list_bar:
                # get group name
                a = group.find('a')
                print(a.text)
                group_link = urllib.parse.urljoin(init_url, a.get('href'))
                group_paper_dict_list, _ = get_paper_dict_list(
                    url=group_link
                )
                paper_index += len(group_paper_dict_list)
                for paper_dict in group_paper_dict_list:
                    writer.writerow(paper_dict)
            return paper_index
        else:
            paper_dict_list, content = get_paper_dict_list(
                url=init_url,
                content=content)
            for paper_dict in paper_dict_list:
                writer.writerow(paper_dict)
            return len(paper_dict_list)


def save_csv_workshops(year, conference, proxy_ip_port=None):
    """Collect workshop paper metadata and write its CSV cache.

    Args:
        year (int): Conference year supported by the configured source.
        conference (str): Conference identifier, such as 'CVPR', 'ICCV', 'WACV', or 'ACCV', supported by the source.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.

    Returns:
        int: Number of paper records written.
    """
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if conference not in ['CVPR', 'ICCV', 'WACV', 'ACCV']:
        raise ValueError(f'{conference} is not found in '
                         f'https://openaccess.thecvf.com/menu, '
                         f'maybe a spelling mistake!')
    csv_file_pathname = os.path.join(
        project_root_folder, 'csv', f'{conference}_WS_{year}.csv'
    )
    print(f'saving {conference}-WS-{year} paper urls into {csv_file_pathname}')
    with open(csv_file_pathname, 'w', newline='') as csvfile:
        fieldnames = ['group', 'title', 'main link', 'supplemental link',
                      'arxiv']
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()

        headers = {
            'User-Agent':
                'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:23.0) '
                'Gecko/20100101 Firefox/23.0'}

        init_url = f'https://openaccess.thecvf.com/' \
                   f'{conference}{year}_workshops/menu'
        url_file_pathname = os.path.join(
            project_root_folder, 'urls', f'init_url_{conference}_WS_{year}.dat'
        )
        if os.path.exists(url_file_pathname):
            with open(url_file_pathname, 'rb') as f:
                content = pickle.load(f)
        else:
            content = urlopen_with_retry(
                url=init_url, headers=headers, proxy_ip_port=proxy_ip_port)
            # content = open(f'..\\{conference}_WS_{year}.html', 'rb').read()
            with open(url_file_pathname, 'wb') as f:
                pickle.dump(content, f)
        soup = BeautifulSoup(content, 'html5lib')
        paper_group_list_bar = soup.find('div', {'id': 'content'}).find_all('dd')
        paper_index = 0
        for group in paper_group_list_bar:
            # get group name
            a = group.find('a')
            group_name = slugify(a.text)
            print(f'GROUP: {group_name}')

            group_link = urllib.parse.urljoin(init_url, a.get('href'))

            repeat_time = 3
            for r in range(repeat_time):
                try:
                    group_paper_dict_list, _ = get_paper_dict_list(
                        url=group_link,
                        group_name=group_name,
                        timeout=20,
                    )
                    time.sleep(1)
                    break
                except Exception as e:
                    if r + 1 == repeat_time:
                        print(f'ERROR: {str(e)}')
                        continue

            paper_index += len(group_paper_dict_list)
            for paper_dict in group_paper_dict_list:
                writer.writerow(paper_dict)
                csvfile.flush()
            time.sleep(10)
    return paper_index


def download_from_csv(
        year, conference, save_dir, is_download_main_paper=True,
        is_download_supplement=True, time_step_in_seconds=5,
        total_paper_number=None, is_workshops=False, downloader='IDM',
        proxy_ip_port=None, is_findings=False):
    """Download CVF papers using the cached CSV metadata.

    Main papers and bibliography files use the CSV downloader's main_paper directory; supplemental files use its
    supplement directory. A group column adds category subdirectories.

    Args:
        year (int): Conference year supported by the configured source.
        conference (str): Conference identifier, such as 'CVPR', 'ICCV', 'WACV', or 'ACCV', supported by the source.
        save_dir (str): Destination directory for downloaded files.
        is_download_main_paper (bool): Download main paper PDFs. Defaults to True.
        is_download_supplement (bool): Download available supplemental material. Defaults to True.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 5.
        total_paper_number (int | None): Expected paper count for progress reporting; None leaves the total unspecified.
            Defaults to None.
        is_workshops (bool): Select workshop papers instead of main-conference papers. Defaults to False.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.
        is_findings (bool): Select findings papers, which are configured for CVPR 2026 and later. Defaults to False.

    Returns:
        bool: True after the requested processing or download submission completes.
    """
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    postfix = f'{conference}_{year}'
    csv_filename = f'''{conference}{'_WS' if is_workshops else ""}_{year}'''\
        f'{"_findings" if is_findings else ""}.csv'
    if is_workshops:
        postfix = f'{conference}_WS_{year}'
    elif is_findings:
        postfix = f'{conference}_Findings_{year}'
    csv_file_path = os.path.join(
        project_root_folder,
        'csv',
        csv_filename
    )
    csv_process.download_from_csv(
        postfix=postfix,
        save_dir=save_dir,
        csv_file_path=csv_file_path,
        is_download_main_paper=is_download_main_paper,
        is_download_supplement=is_download_supplement,
        time_step_in_seconds=time_step_in_seconds,
        total_paper_number=total_paper_number,
        downloader=downloader,
        proxy_ip_port=proxy_ip_port

    )
    return True


def download_paper(
        year, conference, save_dir, is_download_main_paper=True,
        is_download_supplement=True, time_step_in_seconds=5,
        is_download_main_conference=True, is_download_workshops=True,
        is_download_findings=False,
        downloader='IDM', proxy_ip_port=None):
    """Download CVF papers and available supplemental material.

    Args:
        year (int): Conference year supported by the configured source.
        conference (str): Conference identifier, such as 'CVPR', 'ICCV', 'WACV', or 'ACCV', supported by the source.
        save_dir (str): Destination directory for downloaded files.
        is_download_main_paper (bool): Download main paper PDFs. Defaults to True.
        is_download_supplement (bool): Download available supplemental material. Defaults to True.
        time_step_in_seconds (int | float): Delay between successive download requests, in seconds. Defaults to 5.
        is_download_main_conference (bool): Process main-conference papers using the main-paper and supplement flags.
            Defaults to True.
        is_download_workshops (bool): Process workshop papers using the main-paper and supplement flags. Defaults to
            True.
        is_download_findings (bool): Process findings papers using the main-paper and supplement flags. Defaults to
            False.
        downloader (str | None): Download backend: 'IDM' or None for Python requests. Defaults to 'IDM'.
        proxy_ip_port (str | None): Proxy address, such as '127.0.0.1:7890'; None uses the default network settings.
            Defaults to None.
    """
    project_root_folder = os.path.abspath(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # main conference
    if is_download_main_conference:
        csv_file_path = os.path.join(
            project_root_folder, 'csv', f'{conference}_{year}.csv')
        if not os.path.exists(csv_file_path):
            total_paper_number = save_csv(
                year=year, conference=conference, proxy_ip_port=proxy_ip_port)
        else:
            with open(csv_file_path, newline='') as csvfile:
                myreader = csv.DictReader(csvfile, delimiter=',')
                total_paper_number = sum(1 for row in myreader)

        download_from_csv(
            year=year,
            conference=conference,
            save_dir=os.path.join(save_dir, f'{conference}_{year}'),
            is_download_main_paper=is_download_main_paper,
            is_download_supplement=is_download_supplement,
            time_step_in_seconds=time_step_in_seconds,
            total_paper_number=total_paper_number,
            is_workshops=False,
            downloader=downloader,
            proxy_ip_port=proxy_ip_port
        )

    # workshops
    if is_download_workshops:
        csv_file_path = os.path.join(
            project_root_folder, 'csv', f'{conference}_WS_{year}.csv')
        if not os.path.exists(csv_file_path):
            total_paper_number = save_csv_workshops(
                year=year, conference=conference, proxy_ip_port=proxy_ip_port)
        else:
            with open(csv_file_path, newline='') as csvfile:
                myreader = csv.DictReader(csvfile, delimiter=',')
                total_paper_number = sum(1 for row in myreader)
        download_from_csv(
            year=year,
            conference=conference,
            save_dir=os.path.join(save_dir, f'{conference}_WS_{year}'),
            is_download_main_paper=is_download_main_paper,
            is_download_supplement=is_download_supplement,
            time_step_in_seconds=time_step_in_seconds,
            total_paper_number=total_paper_number,
            is_workshops=True,
            downloader=downloader,
            proxy_ip_port=proxy_ip_port
        )

    # findings (only for CVPR 2026 and later)
    if is_download_findings:
        csv_file_path = os.path.join(
            project_root_folder, 'csv', f'{conference}_{year}_findings.csv')
        if not os.path.exists(csv_file_path):
            total_paper_number = save_csv(
                year=year, conference=conference, proxy_ip_port=proxy_ip_port,
                is_findings=True)
        else:
            with open(csv_file_path, newline='') as csvfile:
                myreader = csv.DictReader(csvfile, delimiter=',')
                total_paper_number = sum(1 for row in myreader)

        download_from_csv(
            year=year,
            conference=conference,
            save_dir=os.path.join(save_dir, f'{conference}_findings_{year}'),
            is_download_main_paper=is_download_main_paper,
            is_download_supplement=is_download_supplement,
            time_step_in_seconds=time_step_in_seconds,
            total_paper_number=total_paper_number,
            is_workshops=False,
            is_findings=True,
            downloader=downloader,
            proxy_ip_port=proxy_ip_port
        )


if __name__ == '__main__':
    year = 2022
    conference = 'ACCV'
    download_paper(
        year,
        conference=conference,
        save_dir=fr'D:\{conference}',
        is_download_main_paper=True,
        is_download_supplement=True,
        time_step_in_seconds=20,
        is_download_main_conference=True,
        is_download_workshops=True,
        is_download_findings=False,
        # proxy_ip_port='127.0.0.1:7897'
    )
    #
    # move_main_and_supplement_2_one_directory(
    #     main_path=rf'E:\{conference}\{conference}_{year}\main_paper',
    #     supplement_path=rf'E:\{conference}\{conference}_{year}\supplement',
    #     supp_pdf_save_path=rf'E:\{conference}\{conference}_{year}\main_paper'
    # )
    # move_main_and_supplement_2_one_directory_with_group(
    #     main_path=rf'E:\{conference}\{conference}_WS_{year}\main_paper',
    #     supplement_path=rf'E:\{conference}\{conference}_WS_{year}\supplement',
    #     supp_pdf_save_path=rf'E:\{conference}\{conference}_WS_{year}\main_paper'
    # )

    # rename to short filename for uploading to 123pan
    # rename_2_short_name(
    #     src_path=r'E:\CVPR\CVPR_2024\main_paper',
    #     save_path=r'E:\short_name_cvpr2024',
    #     target_max_length=128
    # )
    # rename_2_short_name_within_group(
    #     src_path=r'E:\CVPR\CVPR_WS_2024\main_paper',
    #     save_path=r'E:\short_name_cvpr2024_ws',
    #     target_max_length=128
    # )
    pass
